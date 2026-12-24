"""Linux PostgreSQL acceptance cases. Run explicitly in a single worker with the PostgreSQL rig."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from contextlib import closing
from dataclasses import replace
from uuid import uuid4

import pytest

from .pg_fixture import (_product_cluster, authority, bind, isolated_pg_paths, load_rig, point_at, second_cluster,  # noqa: F401
                         tls_service_hub, unavailable_pg)
from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import conninfo, datastore_epoch, datastore_identity, server_ca
from spoolwarden.enterprise.store.restore import pg_dump_restore

# These cases supply isolated authority records and use a Linux PostgreSQL server.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name != "posix", reason="Linux Hub only")]


@pytest.fixture(scope="module")
def copies(tmp_path_factory):
    rig = load_rig()
    stage = tmp_path_factory.mktemp("at02-pg") / "rig"
    owner = uuid4().hex
    # Reuse the exact recreation, promotion and teardown protocol from the PostgreSQL rig.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("SW_RIG_OWNER", owner)
        results = rig.run_all(stage, keep=True)["results"]
        try:
            yield rig, results
        finally:
            rig.teardown_stage(stage, owner=owner)


def test_unavailable_database(unavailable_pg, tmp_path):
    xml = conninfo.database_xml_path()
    assert xml.exists() == (unavailable_pg == "AT02-2")
    assert dm.probe_database(xml)[0] == dm.DB_NO_ANSWER
    assert dm.read_mode().mode == dm.ENTERPRISE_PG
    database = tmp_path / "inventory.db"
    with pytest.raises(dm.DatastoreRefused) as refused:
        dm.guard_store("I01", database, backend="sqlite")
    assert refused.value.reason == "sealed_source" and not database.exists()


def _standby_rows(rig, psql, port):
    """Compare actual row versions in both rig tables without waiting for statistics flushes."""
    return rig._psql_query(psql, port, "spoolwarden", """
        SELECT 'binding', s.xmin::text, s.ctid::text, row_to_json(s)::text
          FROM sw_meta.datastore_singleton AS s
        UNION ALL
        SELECT 'event', e.xmin::text, e.ctid::text, row_to_json(e)::text
          FROM sw_rig.fixture_events AS e
        ORDER BY 1, 2, 3, 4
    """)


@pytest.mark.parametrize("case,reason", [
    ("AT02-4a", "identity_mismatch"),
    ("AT02-4b", "identity_mismatch"),
    ("AT02-4c", "stale_dataset"),
    ("AT02-4d", "stale_dataset"),
    # The transition to RECOVERY_REQUIRED and subsequent re-binding are deferred.
    pytest.param("AT02-4f", "stale_dataset", id="AT02-4f-bound-stale_dataset-ENTERPRISE_PG-transition-deferred"),
])
def test_wrong_database_before_write(copies, case, reason, tmp_path, monkeypatch):
    rig, results = copies
    target = results[case]
    source = results["primary_initial"]
    with authority(tmp_path, monkeypatch):
        record = bind(source, target.get("record_epoch", source["epoch"]))
        point_at(tmp_path, target["port"])
        record_bytes = dm.record_path().read_bytes()
        psql = rig._find_pg_binary("psql")
        before = rig._inspect_state(psql, target["port"])
        if case == "AT02-4a":
            assert before["system_identifier"] != record.system_identifier
            assert before["epoch"] == record.epoch and before["cutover_id"] == record.cutover_id
        elif case == "AT02-4b":
            # A pre-cutover dump has no singleton table. The bound reader maps this to identity_mismatch.
            assert not before["has_singleton_table"]
        else:
            assert before["system_identifier"] == record.system_identifier
            assert before["epoch"] < record.epoch
        if case == "AT02-4f":
            import psycopg

            # The promoted standby serves queries but missed the primary's final epoch raise.
            rows = _standby_rows(rig, psql, target["port"])
            assert before["in_recovery"] is False
            assert before["epoch"] + 1 == record.epoch == results["primary"]["epoch"]
            # The rig lacks the restore table that pool.run_self_check reads before checking
            # identity. Verify each role here and exercise live readiness on the full schema below.
            cfg = conninfo.load_config()
            # the rig applies the contract file, written before the inventory roles: give them the product's reads
            rig._psql_query(psql, target["port"], "spoolwarden",
                            "GRANT USAGE ON SCHEMA sw_meta TO sw_inventory_r, sw_inventory_w; "
                            "GRANT SELECT ON sw_meta.datastore_singleton TO sw_inventory_r, sw_inventory_w; "
                            "CREATE POLICY inventory_read ON sw_meta.datastore_singleton FOR SELECT "
                            "TO sw_inventory_r, sw_inventory_w USING (singleton_id = 1)")
            roles = {role for pair in conninfo.PROCESS_ROLE_MAP.values() for role in pair if role}
            for role in sorted(roles):
                params = conninfo.build_conninfo_params(cfg, role)
                with psycopg.connect(**params) as conn, conn.cursor() as cursor:
                    with pytest.raises(dm.DatastoreRefused) as refused:
                        datastore_identity.verify_target(cursor)
                assert (refused.value.mode, refused.value.reason) == (dm.ENTERPRISE_PG, "stale_dataset"), role
                assert refused.value.action == dm.ACTIONS["stale_dataset"]
        # Exercise the actual writer. A real write here increments the singleton on the wrong cluster.
        with pytest.raises(dm.DatastoreRefused) as caught:
            datastore_epoch._raise_epoch(None)
        assert caught.value.reason == reason and caught.value.action
        if case == "AT02-4b":
            assert caught.value.detail == "missing cutover table"
        if case == "AT02-4f":
            from spoolwarden.api import middleware

            assert caught.value.mode == dm.ENTERPRISE_PG
            response = middleware._to_response(caught.value)
            assert response.status_code == 503
            body = json.loads(response.body)
            assert body["reason"] == "stale_dataset" and body["action"] == dm.ACTIONS["stale_dataset"]
            # AT02-4f(a): root rejects a bound record before probing the database.
            # recovery_required is the command refusal reason. The record stays ENTERPRISE_PG.
            with pytest.raises(dm.DatastoreRefused) as blocked:
                dm.revalidate(roots=[tmp_path])
            assert (blocked.value.mode, blocked.value.reason) == (dm.ENTERPRISE_PG, "recovery_required")
            assert _standby_rows(rig, psql, target["port"]) == rows
        assert dm.record_path().read_bytes() == record_bytes
        assert rig._inspect_state(psql, target["port"]) == before
        assert dm.read_mode().record == record


def test_at02_4f_stale_store_readiness(pg_db, pg_role_conn, tmp_path, monkeypatch):
    """Coverage limit: readiness, Checks and the mounted API use a separate full-schema database
    one epoch behind. The promoted standby above exercises the API error mapper directly.
    """
    from starlette.testclient import TestClient
    from spoolwarden import api
    from spoolwarden.enterprise import store
    from spoolwarden.enterprise.store import health, pool

    rig = load_rig()
    with authority(tmp_path, monkeypatch):
        with pg_role_conn("postgres") as admin:
            system = admin.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0]
            admin.execute("INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) "
                          "VALUES ('cutover-rig-001', 1, 3)")
        bind({"database": pg_db, "system_identifier": system,
              "cutover_id": "cutover-rig-001", "generation": 1}, 4)
        before = dm.record_path().read_bytes()
        store.reset_for_tests()
        try:
            with pytest.raises(dm.DatastoreRefused) as refused:
                with closing(pool.open_store("service")):
                    pytest.fail("opened a stale store")
            assert (refused.value.mode, refused.value.reason) == (dm.ENTERPRISE_PG, "stale_dataset")
            panel = health.db_panel_summary()
            assert not panel["connected"] and panel["store_refusal"]["reason"] == "stale_dataset"
            row = health.status_row()
            assert row["key"] == "hub.enterprise-db" and row["state"] == "fail"
            assert "stale_dataset" in row["text"] and row["fix"] == dm.ACTIONS["stale_dataset"]
            # This public route checks the policy store before offering any factors.
            with TestClient(api.create_app(enabled_modules=frozenset({"enterprise"}))) as client:
                reply = client.get("/api/auth/factors/available")
            assert reply.status_code == 503
            body = reply.json()
            assert body["error"] == dm.REFUSAL_CODE and body["mode"] == dm.ENTERPRISE_PG
            assert body["reason"] == "stale_dataset" and body["action"] == dm.ACTIONS["stale_dataset"]
        finally:
            store.reset_for_tests()
        assert dm.record_path().read_bytes() == before
        with pg_role_conn("sw_service_r") as reader:
            assert reader.execute("SELECT epoch FROM sw_meta.datastore_singleton").fetchone() == (3,)


def test_at02_4f_revalidate(copies, tmp_path, monkeypatch):
    """AT02-4f(b): fresh root detects cutover_row. Re-binding is deferred."""
    rig, results = copies
    target = results["AT02-4f"]
    psql = rig._find_pg_binary("psql")
    db_before = rig._inspect_state(psql, target["port"])
    rows_before = _standby_rows(rig, psql, target["port"])
    with authority(tmp_path, monkeypatch):
        # The writer case above tests the stale bound target. On a fresh authority the
        # root rules see its cutover row and must not bless it by revalidating.
        xml = point_at(tmp_path, target["port"])
        assert dm.probe_database(xml)[0] == dm.DB_ROW
        dm.establish(roots=[tmp_path])
        state = dm.read_mode()
        assert (state.mode, state.reason) == (dm.RECOVERY_REQUIRED, "cutover_row")
        path = dm.record_path()
        before = path.stat(), path.read_bytes()
        with pytest.raises(dm.DatastoreRefused) as refused:
            dm.revalidate(roots=[tmp_path])
        assert (refused.value.mode, refused.value.reason) == (dm.RECOVERY_REQUIRED, "cutover_row")
        assert path.read_bytes() == before[1] and path.stat().st_ino == before[0].st_ino
        assert path.stat().st_mtime_ns == before[0].st_mtime_ns
        assert dm.read_mode().record == state.record
        assert rig._inspect_state(psql, target["port"]) == db_before
        assert _standby_rows(rig, psql, target["port"]) == rows_before


def test_at02_4e_current_copy_limit(copies, tmp_path, monkeypatch):
    """Use the manually restored same-cluster dump while its saved epoch still equals the record."""
    import psycopg

    _, results = copies
    target = results["AT02-4c"]
    with authority(tmp_path, monkeypatch):
        record = bind(results["primary_initial"], target["epoch"])
        point_at(tmp_path, target["port"])
        params = conninfo.build_conninfo_params(conninfo.load_config(), "service_r")
        with psycopg.connect(**params) as conn, conn.cursor() as cursor:
            observed = datastore_identity.verify_target(cursor)
            assert observed.epoch == record.epoch
        pytest.xfail("AT02-4e known limit: a hand copy at the current epoch is indistinguishable")


def test_at02_4c_product_dump(pg_db, pg_role_conn, tmp_path, monkeypatch):
    """Check the product dump and epoch copy. The rig restores a separate dump, so this is not a round trip."""
    rig = load_rig()
    with authority(tmp_path, monkeypatch):
        with pg_role_conn("postgres") as admin:
            system = admin.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0]
            admin.execute("INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) "
                          "VALUES ('cutover-rig-001', 1, 1)")
        bound = bind({"database": pg_db, "system_identifier": system,
                      "cutover_id": "cutover-rig-001", "generation": 1}, 1)
        archive = tmp_path / "product.dump"
        pg_dump_restore.dump_to_file(archive)
        assert archive.stat().st_size and pg_dump_restore.manifest_sidecar_path(archive).is_file()
        with pg_role_conn("sw_service_r") as reader:
            epoch = reader.execute("SELECT epoch FROM sw_meta.datastore_singleton").fetchone()[0]
        assert epoch == dm.read_mode().record.epoch == bound.epoch + 2    # raised before the dump and after it


_WRITERS = ("service_w", "helper_w", "owner", "inventory_w")     # every login that can write to the database


def _add_witness(port, name):
    import psycopg

    with psycopg.connect(host="127.0.0.1", port=port, dbname="spoolwarden", user="sw_owner") as conn:
        conn.execute("INSERT INTO identity.app_user (id, username, display_name, email, source, role_id, active) "
                     "VALUES (%s, %s, %s, '', 'local', 'viewer', true)", (f"usr_{name.replace('_', '')}", name, name))


def _observe(port):
    """The identity row, the witnesses with their row versions, and the next transaction id: any write moves the last
    one, a rolled-back write included (autovacuum is off on both clusters)."""
    import psycopg

    with psycopg.connect(host="127.0.0.1", port=port, dbname="spoolwarden", user="postgres") as conn:
        return {
            "system": conn.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0],
            "row": conn.execute("SELECT cutover_id, generation, epoch, xmin::text FROM sw_meta.datastore_singleton").fetchall(),
            "witnesses": conn.execute("SELECT username, xmin::text FROM identity.app_user WHERE username LIKE 'witness%' "
                                      "ORDER BY 1").fetchall(),
            "next_xid": conn.execute("SELECT pg_snapshot_xmax(pg_current_snapshot())::text").fetchone()[0],
        }


def _restore_by_hand(bins, archive, port):
    """Load the whole archive, the identity row included, as an administrator with the plain tools would. Returns the
    digest of the bytes given to pg_restore."""
    import psycopg
    from psycopg import sql

    payload = archive.read_bytes()
    toc = subprocess.run([str(bins["psql"].with_name("pg_restore")), "--list"], input=payload, capture_output=True, check=True)
    tables = re.findall(r"^\d+; \d+ \d+ TABLE DATA (\S+) (\S+) ", toc.stdout.decode(), re.MULTILINE)
    assert ("sw_meta", "datastore_singleton") in tables
    with psycopg.connect(host="127.0.0.1", port=port, dbname="spoolwarden", user="postgres") as conn:
        assert conn.execute("SELECT count(*) FROM sw_meta.datastore_singleton").fetchone() == (0,)
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute(sql.SQL("TRUNCATE {} CASCADE").format(sql.SQL(", ").join(     # the rows the migrations seeded
            sql.Identifier(*name) for name in tables if name != ("sw_meta", "datastore_singleton"))))
    done = subprocess.run(
        [str(bins["psql"].with_name("pg_restore")), "--data-only", "--exit-on-error", "--single-transaction",
         "-h", "127.0.0.1", "-p", str(port), "-U", "postgres", "-d", "spoolwarden"],
        input=payload, capture_output=True, env={**os.environ, "PGOPTIONS": "-c session_replication_role=replica"})
    assert (done.returncode, done.stderr.decode()) == (0, "")
    return hashlib.sha256(payload).hexdigest()


def test_at02_4c_one_archive(tmp_path, monkeypatch):
    """One product archive from the dump to the refusal: written by the product, restored by hand into a copy with the
    same system identifier and database name, and refused there to every writer."""
    import psycopg
    from spoolwarden.enterprise import store
    from spoolwarden.enterprise.store import pool

    def log_in(key):
        """The login as the product opens it. The owner has no store of its own: it connects directly, and the
        binding check is what guards its dumps and drains."""
        cfg = conninfo.load_config()
        if key == "owner":
            with psycopg.connect(conninfo.build_conninfo(cfg, key)) as conn, conn.cursor() as cur:
                datastore_identity.verify_target(cur)
                return conn.execute("SELECT current_user::text").fetchone()[0]
        with closing(pool._OnDemandConnector(cfg, key, pool.PoolSpec(pooled=False, max_size=1, timeout=2.0))) as login:
            with login.connection() as conn:
                user = conn.execute("SELECT current_user::text").fetchone()[0]
                conn.rollback()
        return user

    def write_through(process):
        with closing(pool.open_store(process)) as opened, opened._write_connector.connection():
            pass

    rig = load_rig()
    bins = rig._pg_bins()
    stage, owner = tmp_path / "archive", uuid4().hex
    rig._init_stage_marker(stage, owner)
    monkeypatch.setattr(helper_client, "root_process", lambda: True)    # a backup runs as root: no helper socket here
    try:
        with authority(tmp_path, monkeypatch):
            # 1. a source migrated by the product's runner, cloned while it is unbound, then bound at epoch E
            _, _, source = _product_cluster(rig, bins, stage / "source")
            with psycopg.connect(host="127.0.0.1", port=source, dbname="postgres", user="postgres", autocommit=True) as conn:
                conn.execute("ALTER SYSTEM SET autovacuum = off")
                conn.execute("SELECT pg_reload_conf()")
            target = rig._clone_same_sysid(bins, source, stage / "target" / "pgdata", stage / "target" / "sock")
            epoch = 5
            with psycopg.connect(host="127.0.0.1", port=source, dbname="spoolwarden", user="sw_owner") as conn:
                conn.execute("INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) "
                             "VALUES ('cutover-archive-1', 1, %s)", (epoch,))
            point_at(tmp_path, source)
            first = bind({"database": "spoolwarden", "system_identifier": _observe(source)["system"],
                          "cutover_id": "cutover-archive-1", "generation": 1}, epoch)
            _add_witness(source, "witness_a")

            # 2. one product dump; witness B is committed while it runs, after its snapshot
            archive = tmp_path / "product.dump"
            metadata = pg_dump_restore._query_dump_metadata

            def after_the_snapshot(*args):
                found = metadata(*args)
                _add_witness(source, "witness_b")
                return found

            with monkeypatch.context() as patch:
                patch.setattr(pg_dump_restore, "_query_dump_metadata", after_the_snapshot)
                pg_dump_restore.dump_to_file(archive)
            receipt = pg_dump_restore.read_dump_manifest(pg_dump_restore.manifest_sidecar_path(archive))

            # 3. the dump raised the epoch before and after: row and record at E+2, every other field as before
            record = dm.read_mode().record
            assert record == replace(first, epoch=epoch + 2)
            at_source = _observe(source)
            assert [row[:3] for row in at_source["row"]] == [("cutover-archive-1", 1, epoch + 2)]
            assert [name for name, _xmin in at_source["witnesses"]] == ["witness_a", "witness_b"]
            # the control: the source lets every writer in
            assert [log_in(key) for key in _WRITERS] == [f"sw_{key}" for key in _WRITERS]

            # 4. the same bytes, loaded by hand into the empty target
            assert _restore_by_hand(bins, archive, target) == receipt.sha256
            at_target = _observe(target)
            assert at_target["system"] == at_source["system"] == record.system_identifier
            assert [row[:3] for row in at_target["row"]] == [("cutover-archive-1", 1, epoch + 1)]
            assert [name for name, _xmin in at_target["witnesses"]] == ["witness_a"]
            with psycopg.connect(host="127.0.0.1", port=target, dbname="spoolwarden", user="postgres") as conn:
                counts = {name: conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in receipt.row_counts}
            assert counts == receipt.row_counts and counts["sw_meta.datastore_singleton"] == 1

            # 5. every writer meets the older copy (E+1, raised before the dump) with the record at E+2
            point_at(tmp_path, target)
            record_bytes = dm.record_path().read_bytes()
            store.reset_for_tests()
            attempts = {key: lambda key=key: log_in(key) for key in _WRITERS}
            attempts.update({f"store:{name}": lambda name=name: write_through(name) for name in ("service", "helper")})
            attempts["epoch"] = lambda: datastore_epoch._raise_epoch(None)
            for name, attempt in attempts.items():
                with pytest.raises(dm.DatastoreRefused) as refused:
                    attempt()
                fields = dm.refusal_fields(refused.value)
                assert (fields["mode"], fields["reason"], fields["action"]) == (
                    dm.ENTERPRISE_PG, "stale_dataset", dm.ACTIONS["stale_dataset"]), name
                assert _observe(target) == at_target, name
            assert _observe(source) == at_source
            assert dm.record_path().read_bytes() == record_bytes
            dm.forget_cache()
            assert dm.read_mode().record == record
            print(json.dumps({"archive_sha256": receipt.sha256, "tables_counted": len(counts), "source": at_source,
                              "target": at_target, "record_epoch": record.epoch, "refused": sorted(attempts)}))
    finally:
        store.reset_for_tests()
        rig.teardown_stage(stage, owner=owner)


def test_nv16(copies):
    """The rig checks error classes and the actual writable SELECT result, then rolls it back."""
    _, results = copies
    evidence = results["NV16"]
    assert "read-only transaction" in evidence["sw_service_w_ro_err"]
    assert "permission denied" in evidence["sw_backup_err"]
    assert "permission denied" in evidence["sw_helper_r_err"]
    assert evidence["sw_service_w_rw_ok"] and results["primary"]["epoch"] == 4


def test_at02_4a_remote_delegate(copies, tmp_path, monkeypatch):
    import psycopg

    _, results = copies
    source = results["primary"]
    with authority(tmp_path, monkeypatch):
        record = bind(source, source["epoch"])
        with second_cluster(tmp_path, remote=True, source=source) as target:
            assert target["system_identifier"] != record.system_identifier
            assert target["epoch"] == record.epoch and target["cutover_id"] == record.cutover_id
            params = conninfo.build_conninfo_params(conninfo.load_config(), "service_w")
            with psycopg.connect(**params) as conn:
                assert conn.execute("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()").fetchone() == (True,)
                assert conn.execute("SELECT current_user, system_identifier::text FROM pg_control_system()").fetchone() == (
                    "at02_delegate", target["system_identifier"])
            with pytest.raises(dm.DatastoreRefused) as refused:
                datastore_epoch._raise_epoch(None)
            assert refused.value.reason == "identity_mismatch"
            assert dm.read_mode().record == record


def test_service_store_over_tls_through_the_delegate_role(tmp_path, monkeypatch):
    """`pool.open_store("service")` reads as sw_service_r and writes as the delegate role, both over verified TLS with
    client certificates, to a database on loopback that the Hub reaches only that way."""
    import psycopg
    from spoolwarden.enterprise import store as hub_store
    from spoolwarden.enterprise.store import errors, pool
    from spoolwarden.enterprise.store.repos import events as repo
    from datetime import datetime, timezone
    from test_enterprise_pg_remote import _generate_tls_pki

    with authority(tmp_path, monkeypatch), tls_service_hub(tmp_path) as hub:
        bind({"database": "spoolwarden", "system_identifier": hub["state"]["system_identifier"],
              "cutover_id": "c-1", "generation": 1}, 7)
        cfg = conninfo.load_config()
        assert cfg.mode == "remote"
        assert (cfg.roles["service_r"], cfg.roles["service_w"]) == ("sw_service_r", "at02_delegate")
        hub_store.reset_for_tests()
        with closing(pool.open_store("service")) as st:
            for connector, login in ((st._read_connector, "sw_service_r"), (st._write_connector, "at02_delegate")):
                with connector.connection() as conn:
                    row = conn.execute("SELECT current_user, ssl, client_dn FROM pg_stat_ssl s JOIN pg_stat_activity a "
                                       "USING (pid) WHERE pid = pg_backend_pid()").fetchone()
                    conn.rollback()
                assert row[0] == login and row[1] is True and f"CN={login}" in row[2]
            with st.write.task("maintenance") as tx:
                event_id = repo.append_via_api(tx, at=datetime.now(timezone.utc), kind="spool.moved", severity="info",
                                               subject=("spool", "1", ""), actor=("device", "", ""),
                                               data={"spool": "1", "after_location": "Shelf B"})
            with st.read.task("status") as tx:
                seen = [(row.id, row.kind) for row in repo.read(tx, kinds=("spool.moved",))]
                assert seen == [(event_id, "spool.moved")]
            with st._read_connector.connection() as conn:
                assert conn.execute("SELECT epoch FROM sw_meta.datastore_singleton").fetchone() == (7,)
                conn.rollback()
        # a client without TLS, and one without a certificate, are refused by the server itself
        params = dict(host="127.0.0.1", port=hub["port"], dbname="spoolwarden", user="at02_delegate", connect_timeout=5)
        with pytest.raises(psycopg.OperationalError, match="no encryption"):
            psycopg.connect(sslmode="disable", **params)
        with pytest.raises(psycopg.OperationalError, match="certificate"):
            psycopg.connect(sslmode="require", **params)
        # a CA that did not sign the server certificate: verify-full refuses it
        other = _generate_tls_pki(tmp_path / "other-ca", hub["host"], [])["ca"]
        text = hub["xml"].read_text(encoding="utf-8")
        assert text.count(str(hub["ca"])) == 1
        hub["xml"].write_text(text.replace(str(hub["ca"]), str(other)), encoding="utf-8")
        server_ca.sync(str(other))
        try:
            with pytest.raises(errors.StoreUnavailable) as refused:
                pool.open_store("service")
            assert "SSL error" in str(refused.value)  # the other CA has the same name but cannot have signed it
        finally:
            hub["xml"].write_text(text, encoding="utf-8")
            server_ca.sync(str(hub["ca"]))
        with closing(pool.open_store("service")):
            pass
