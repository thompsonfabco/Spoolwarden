"""Linux PostgreSQL acceptance cases. Run explicitly in a single worker with revision 5 of the rig."""
from __future__ import annotations

import os
from uuid import uuid4

import pytest

from pg_fixture import authority, bind, isolated_pg_paths, load_rig, point_at, second_cluster, unavailable_pg  # noqa: F401
from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store import conninfo, datastore_epoch, datastore_identity
from spoolwarden.enterprise.store.restore import pg_dump_restore

# These cases supply isolated authority records and use a Linux PostgreSQL server.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name != "posix", reason="Linux Hub only")]


@pytest.fixture(scope="module")
def copies(tmp_path_factory):
    rig = load_rig()
    stage = tmp_path_factory.mktemp("at02-pg") / "rig"
    owner = uuid4().hex
    # Reuse the exact recreation, promotion and teardown protocol from the reviewed rig.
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


@pytest.mark.parametrize("case,reason", [
    ("AT02-4a", "identity_mismatch"),
    ("AT02-4b", "identity_mismatch"),
    ("AT02-4c", "stale_dataset"),
    ("AT02-4d", "stale_dataset"),
    ("AT02-4f", "stale_dataset"),
])
def test_wrong_database_before_write(copies, case, reason, tmp_path, monkeypatch):
    rig, results = copies
    target = results[case]
    source = results["primary_initial"]
    with authority(tmp_path, monkeypatch):
        record = bind(source, target.get("record_epoch", source["epoch"]))
        point_at(tmp_path, target["port"])
        psql = rig._find_pg_binary("psql")
        before = rig._inspect_state(psql, target["port"])
        if case == "AT02-4a":
            assert before["system_identifier"] != record.system_identifier
            assert before["epoch"] == record.epoch and before["cutover_id"] == record.cutover_id
        elif case == "AT02-4b":
            assert not before["has_singleton_table"]
        else:
            assert before["system_identifier"] == record.system_identifier
            assert before["epoch"] < record.epoch
        # Exercise the actual writer. A real write here increments the singleton on the wrong cluster.
        with pytest.raises(dm.DatastoreRefused) as caught:
            datastore_epoch._raise_epoch(None)
        assert caught.value.reason == reason and caught.value.action
        assert rig._inspect_state(psql, target["port"]) == before
        assert dm.read_mode().record == record


def test_at02_4f_revalidate(copies, tmp_path, monkeypatch):
    """The current root contract refuses to rebind a promoted stale target."""
    _, results = copies
    target = results["AT02-4f"]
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
        assert refused.value.reason == "cutover_row"
        assert path.read_bytes() == before[1] and path.stat().st_ino == before[0].st_ino
        assert path.stat().st_mtime_ns == before[0].st_mtime_ns
        assert dm.read_mode().record == state.record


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
    """Pair the rig's manual restore with the full-schema product dump and independent epoch copy."""
    rig = load_rig()
    with authority(tmp_path, monkeypatch):
        with pg_role_conn("postgres") as admin:
            system = admin.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0]
            admin.execute(rig.SINGLETON_DDL_PATH.read_text(encoding="utf-8"))
            admin.execute("INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) "
                          "VALUES ('cutover-rig-001', 1, 1)")
        bound = bind({"database": pg_db, "system_identifier": system,
                      "cutover_id": "cutover-rig-001", "generation": 1}, 1)
        archive = tmp_path / "product.dump"
        pg_dump_restore.dump_to_file(archive)
        assert archive.stat().st_size and pg_dump_restore.manifest_sidecar_path(archive).is_file()
        with pg_role_conn("sw_service_r") as reader:
            epoch = reader.execute("SELECT epoch FROM sw_meta.datastore_singleton").fetchone()[0]
        assert epoch == dm.read_mode().record.epoch == bound.epoch + 1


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
