"""The inventory roles and the datastore identity row in the product schema: access against the contract, the row's
protection, the start-up check of every login, a remote database whose administrator has not run the new role script, and
restores of older, unbound and bound dumps."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

import sw_leftovers
import sw_pg
from spoolwarden import datastore_mode as dm, hostlayout
from spoolwarden.apply.systemd_units import INVENTORY_DB_UNITS
from spoolwarden.enterprise import store as hub_store
from spoolwarden.enterprise.store import cluster, conninfo, datastore_identity, health, migrate, pool, remote, render, restore
from spoolwarden.enterprise.store.errors import StoreError, StoreUnavailable
from at02.pg_fixture import pin_etc
from enterprise_no_skip import WIN_PG_SKIP
from test_enterprise_pg_migrations import _fresh_owner_db
from test_enterprise_pg_remote import _CUSTOM_ROLES, _extract_hostssl_line, _generate_tls_pki, _free_tcp_port, _valid_cfg
from test_enterprise_pg_restore_scope import _ci, _dump, _release, _seed_policy, _seed_user

# The store opens for a Hub in the split layout, as every Enterprise Hub is today.
pytestmark = [pytest.mark.datastore_legacy_split, pytest.mark.skipif(os.name == "nt", reason=WIN_PG_SKIP)]

_CONTRACT = Path(__file__).resolve().parents[2] / "docs/architecture/datastore_singleton.sql"   # the reference schema
# What the previous release printed for the database administrator, with the role names of _REMOTE_ROLES.
_OLD_SCRIPT = Path(__file__).parent / "data/enterprise/dba_script_schema39.sql"
# A remote database with its own login names. The renderer knows the four definer roles by their default names only.
_REMOTE_ROLES = {key: f"sw_{key}" if key in remote.DEFINER_ROLE_KEYS else name for key, name in _CUSTOM_ROLES.items()}
# A Hub set up by the previous release: its database.xml names no inventory role, so the defaults apply.
_PREVIOUS_ROLES = {**_REMOTE_ROLES, **{key: conninfo.DEFAULT_ROLES[key] for key in conninfo.OPTIONAL_ROLE_KEYS}}
# the roles the reference schema names
_CONTRACT_ROLES = ("sw_owner", "sw_service_r", "sw_service_w", "sw_web_r", "sw_helper_r", "sw_helper_w", "sw_backup")
_INVENTORY = ("sw_inventory_r", "sw_inventory_w")               # the roles the contract does not know yet
_EPOCH_ROLES = {"sw_owner", "sw_service_w", "sw_helper_w"}      # the roles that may raise the epoch
_DB_CREDS = f"{hostlayout.ETC_DIR}/enterprise/db"                # the default folder of the role credentials
_BIND = ("INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) VALUES ('c-1', 1, 7)")  # the only row


def _access(conn, role):
    """Everything `role` may do with the identity row, its schema and its function."""
    row = conn.execute(
        "SELECT has_schema_privilege(%(r)s, 'sw_meta', 'USAGE'), has_schema_privilege(%(r)s, 'sw_meta', 'CREATE'), "
        "has_function_privilege(%(r)s, 'sw_meta.raise_datastore_epoch()', 'EXECUTE')", {"r": role}).fetchone()
    table = tuple(conn.execute("SELECT has_table_privilege(%s, 'sw_meta.datastore_singleton', %s)", (role, what)).fetchone()[0]
                  for what in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"))
    return row, table


def _public_grants(conn):
    return conn.execute(
        "SELECT 'schema' FROM pg_namespace, aclexplode(nspacl) a WHERE nspname = 'sw_meta' AND a.grantee = 0 UNION ALL "
        "SELECT 'table' FROM pg_class, aclexplode(relacl) a WHERE oid = 'sw_meta.datastore_singleton'::regclass AND a.grantee = 0 "
        "UNION ALL SELECT 'function' FROM pg_proc p, aclexplode(coalesce(proacl, acldefault('f', proowner))) a "
        "WHERE pronamespace = 'sw_meta'::regnamespace AND a.grantee = 0").fetchall()


def _forced(conn):
    return conn.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                        "WHERE oid = 'sw_meta.datastore_singleton'::regclass").fetchone()


def test_the_rendered_access_is_the_contracts_plus_the_two_inventory_readers(pg_cluster, pg_db, pg_role_conn):
    import psycopg

    contract = f"t_contract_{uuid4().hex[:12]}"
    root = psycopg.connect(pg_cluster.conninfo("postgres"), autocommit=True)
    root.execute(f"CREATE DATABASE {contract} OWNER sw_owner TEMPLATE template0")
    try:
        with psycopg.connect(pg_cluster.conninfo(contract)) as conn:
            conn.execute(_CONTRACT.read_text(encoding="utf-8"))
        for name in (contract, pg_db):
            with psycopg.connect(pg_cluster.conninfo(name, "sw_owner")) as conn:
                conn.execute(_BIND)
        with psycopg.connect(pg_cluster.conninfo(contract)) as want, psycopg.connect(pg_cluster.conninfo(pg_db)) as got:
            for role in _CONTRACT_ROLES:
                assert _access(got, role) == _access(want, role), role
            for role in _INVENTORY:
                assert _access(got, role) == _access(want, "sw_service_r"), role
            assert _forced(got) == _forced(want) == (True, True)
            assert _public_grants(got) == _public_grants(want) == []
        for role in (*_CONTRACT_ROLES, *_INVENTORY):        # what the policies let each role see
            with psycopg.connect(pg_cluster.conninfo(pg_db, role)) as conn:
                assert conn.execute("SELECT cutover_id, epoch FROM sw_meta.datastore_singleton").fetchall() == [("c-1", 7)], role
            if role in _CONTRACT_ROLES:
                with psycopg.connect(pg_cluster.conninfo(contract, role)) as conn:
                    assert conn.execute("SELECT count(*) FROM sw_meta.datastore_singleton").fetchone() == (1,), role
    finally:
        root.execute(f"DROP DATABASE IF EXISTS {contract} WITH (FORCE)")
        root.close()


def _refused(conn, statement):
    with pytest.raises(Exception) as caught:
        conn.execute(statement)
    assert getattr(caught.value, "sqlstate", None) == "42501", (statement, caught.value)
    conn.rollback()


def test_no_role_removes_the_row_and_only_the_epoch_function_changes_it(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    owner.execute(_BIND)
    owner.commit()
    for role in ("sw_owner", "postgres"):
        conn = owner if role == "sw_owner" else pg_role_conn(role)
        for statement in ("DELETE FROM sw_meta.datastore_singleton", "TRUNCATE sw_meta.datastore_singleton",
                          "TRUNCATE sw_meta.datastore_singleton CASCADE"):
            _refused(conn, statement)
    epoch = 7
    for role in (*_CONTRACT_ROLES, *_INVENTORY):
        conn = owner if role == "sw_owner" else pg_role_conn(role)
        if role != "sw_owner":
            for statement in (_BIND, "UPDATE sw_meta.datastore_singleton SET epoch = 99",
                              "DELETE FROM sw_meta.datastore_singleton", "TRUNCATE sw_meta.datastore_singleton"):
                conn.execute("SET TRANSACTION READ WRITE")
                _refused(conn, statement)
        conn.execute("SET TRANSACTION READ WRITE")
        if role in _EPOCH_ROLES:
            epoch += 1
            assert conn.execute("SELECT sw_meta.raise_datastore_epoch()").fetchone() == (epoch,), role
            conn.commit()
        else:
            _refused(conn, "SELECT sw_meta.raise_datastore_epoch()")
    assert owner.execute("SELECT cutover_id, generation, epoch FROM sw_meta.datastore_singleton").fetchall() == [("c-1", 1, epoch)]


def _every_login_passes_its_start_up_check():
    import psycopg

    cfg = conninfo.load_config()
    for key in conninfo.LOGIN_ROLE_KEYS:
        if key == "owner":      # it has no store: apply connects with these settings, and this check guards its dumps
            with psycopg.connect(**cluster._owner_connect_kwargs(cluster.read_database_config())) as conn, conn.cursor() as cur:
                datastore_identity.verify_target(cur)
                assert conn.execute("SELECT current_user::text").fetchone() == (cfg.roles[key],)
            continue
        with closing(pool._OnDemandConnector(cfg, key, pool.PoolSpec(pooled=False, max_size=1))) as login:
            with login.connection() as conn:
                read_only = key in conninfo.READ_ONLY_LOGIN_KEYS
                assert conn.execute("SELECT current_user::text, current_setting('default_transaction_read_only')").fetchone() == (
                    cfg.roles[key], "on" if read_only else "off")
                conn.rollback()


def test_all_nine_logins_pass_the_start_up_check_on_a_local_database(pg_db):
    assert len(conninfo.LOGIN_ROLE_KEYS) == 9
    _every_login_passes_its_start_up_check()


@pytest.mark.datastore_record
def test_all_nine_logins_verify_the_identity_of_a_bound_database(pg_db, pg_role_conn, tmp_path, monkeypatch):
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "authority" / dm.RECORD_NAME)
    dm.forget_cache()
    dm.ensure_folder()
    owner = pg_role_conn("sw_owner")
    owner.execute(_BIND)
    owner.commit()
    _release(owner)
    system = pg_role_conn("postgres").execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0]
    with dm.record_lock():
        dm.write_record(dm.transition(None, dm.ENTERPRISE_PG, database_name=pg_db, system_identifier=system,
                                      cutover_id="c-1", epoch=7))
    try:
        _every_login_passes_its_start_up_check()
    finally:
        dm.forget_cache()


# ---------------------------------------------------------------- an optional role that is absent


def _policy_roles(conn):
    return {role for (roles,) in conn.execute("SELECT roles::text[] FROM pg_policies") for role in roles}


@pytest.mark.parametrize("missing", [("inventory_r",), ("inventory_r", "inventory_w")])
def test_nothing_is_rendered_for_an_absent_optional_role(pg_role_conn, missing):
    owner = pg_role_conn("sw_owner")
    names = {f"sw_{key}" for key in missing}
    assert names <= _policy_roles(owner)
    for key in missing:
        owner.execute("UPDATE ops.process_role SET role = %s WHERE process = %s", (f"absent_{key}", key))
    render.apply_manifest(owner)
    render.check_rls_gate(owner)            # its replay of the policies uses the same filtered roles
    roles = _policy_roles(owner)
    assert not names & roles and not any(role.startswith("absent_") for role in roles)
    assert {"sw_service_r", "sw_backup"} <= roles
    owner.rollback()


@pytest.mark.parametrize("key", ["service_r", "web_r", "helper_w", "backup"])
def test_an_absent_mandatory_role_still_fails_the_render(pg_role_conn, key):
    owner = pg_role_conn("sw_owner")
    owner.execute("UPDATE ops.process_role SET role = %s WHERE process = %s", (f"absent_{key}", key))
    with pytest.raises(Exception, match=f"absent_{key}"):
        render.apply_manifest(owner)
        render.check_rls_gate(owner)
    owner.rollback()


def test_only_the_exact_mark_makes_a_role_optional(tmp_path):
    from spoolwarden.enterprise.store.render import manifests

    source = Path(manifests.__file__).parents[1] / "manifest.xml"
    text = source.read_text(encoding="utf-8")
    assert manifests._load_manifest(source).optional_roles == {"inventory_r", "inventory_w"}
    changed = tmp_path / "manifest.xml"
    for value in ("false", "yes", "True", ""):      # anything else leaves the role mandatory, so its absence fails the render
        changed.write_text(text.replace('optional="true"', f'optional="{value}"'), encoding="utf-8")
        assert manifests._load_manifest(changed).optional_roles == frozenset(), value


def test_an_update_that_fails_in_the_gate_leaves_schema_39_and_the_next_one_finishes(pg_cluster, pg_template_db, monkeypatch):
    def refuse(_conn):
        raise StoreError("refused by the test")

    with _fresh_owner_db(pg_cluster) as (_name, owner):
        assert migrate.run_migrations(owner, to_version=39, pre_dump=False) == 39
        owner.commit()
        with monkeypatch.context() as patch:
            patch.setattr(render, "check_rls_gate", refuse)
            with pytest.raises(StoreError, match="refused by the test"):
                migrate.run_migrations(owner, pre_dump=False)
        owner.rollback()
        assert owner.execute("SELECT version FROM ops.schema_state").fetchone() == (39,)
        assert owner.execute("SELECT to_regnamespace('sw_meta')").fetchone() == (None,)
        assert owner.execute("SELECT count(*) FROM ops.process WHERE name LIKE 'inventory%'").fetchone() == (0,)
        owner.rollback()
        assert migrate.run_migrations(owner, pre_dump=False) == migrate.schema_requirement()[0]
        owner.commit()
        assert _forced(owner) == (True, True)


@contextmanager
def _remote_layout(pg_cluster, tmp_path, monkeypatch, script, roles=_REMOTE_ROLES, named=tuple(_REMOTE_ROLES)):
    """A TLS cluster set up by `script` alone, reached as a remote database with a certificate for every login.
    `roles`: the role names; `named`: the role keys that database.xml names (the others take their defaults)."""
    from spoolwarden.enterprise.store import server_ca
    bins = Path(pg_cluster.bin_dir)
    root = sw_pg.pg_data_root("inv", tmp_path)
    data = root / "pgdata"
    sock = sw_leftovers.own(tempfile.mkdtemp(prefix="swinv-"))  # short: a socket path has 108 bytes at most
    host = "pg.remote.test"
    pki = _generate_tls_pki(tmp_path / "pki", host, [roles[key] for key in remote.LOGIN_ROLE_KEYS])
    creds = tmp_path / "creds"
    creds.mkdir(mode=0o700)
    for key in remote.LOGIN_ROLE_KEYS:
        for suffix in ("crt", "key"):
            shutil.copy(pki[f"{roles[key]}_{suffix}"], creds / f"{key}.{suffix}")
    port = _free_tcp_port()         # after the slow key generation, so that it stays free until the server takes it
    cfg = _valid_cfg(host=host, hostaddr="127.0.0.1", port=port, sslrootcert=str(pki["ca"]), client_cidr="127.0.0.1/32",
                     roles=dict(roles))
    new_script = remote.render_dba_script(cfg)
    server = sw_pg.PgCluster(socket_dir=sock, port=port, bin_dir=bins, major=pg_cluster.major,
                             log_path=root / "pg.log", data_dir=data)

    def run_script(text):
        (tmp_path / "roles.sql").write_text(text, encoding="utf-8")
        return subprocess.run([str(bins / "psql"), "-X", "-h", str(sock), "-p", str(port), "-U", "postgres",
                               "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-f", str(tmp_path / "roles.sql")],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    try:
        subprocess.run([str(bins / "initdb"), "-D", str(data), "-U", "postgres", "--auth=trust", "--no-sync", "-E", "UTF8",
                        "--locale=C"], check=True, capture_output=True, timeout=60)
        with (data / "postgresql.conf").open("a", encoding="utf-8") as conf:
            conf.write(f"\nlisten_addresses = '127.0.0.1'\nunix_socket_directories = '{sock}'\nmax_connections = 60\n"
                       f"reserved_connections = 4\nssl = on\nssl_ca_file = '{pki['ca']}'\n"
                       f"ssl_cert_file = '{pki['server_crt']}'\nssl_key_file = '{pki['server_key']}'\n")
        (data / "pg_hba.conf").write_text(f"local all postgres trust\n{_extract_hostssl_line(new_script)}\n"
                                          "host all all 0.0.0.0/0 reject\n", encoding="utf-8")
        server.start()
        done = run_script(script(new_script))
        assert done.returncode == 0, done.stderr
        etc = tmp_path / "remote-etc"
        pin_etc(tmp_path, monkeypatch, etc.name)
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        xml = conninfo.database_xml_path()
        xml.parent.mkdir(parents=True)
        xml.write_text(
            f'<enterprise-database version="1"><server mode="remote" host="{host}" hostaddr="127.0.0.1" port="{port}" '
            f'dbname="spoolwarden_hub" sslmode="verify-full" sslrootcert="{pki["ca"]}" auth="cert" min_tls="TLSv1.3" '
            f'client_cidr="127.0.0.1/32" credentials_dir="{creds}"/><roles '
            + " ".join(f'{key}="{roles[key]}"' for key in named) + "/></enterprise-database>\n",
            encoding="utf-8")
        server_ca.sync(str(pki["ca"]))    # apply's copy of the CA file (D676)
        hub_store.reset_for_tests()
        health._reset_health_state_for_tests()

        def apply():
            hub_store.reset_for_tests()
            return cluster.migrate_and_import_events(db_cfg=cluster.read_database_config(), import_events=False)[0]

        def query(statement):
            import psycopg
            with psycopg.connect(server.conninfo("spoolwarden_hub")) as conn:
                return conn.execute(statement).fetchall()

        yield SimpleNamespace(apply=apply, query=query, run_script=run_script, new_script=new_script)
    finally:
        hub_store.reset_for_tests()
        server.stop()
        shutil.rmtree(sock, ignore_errors=True)
        if root != tmp_path:
            shutil.rmtree(root, ignore_errors=True)


_GRANTS_OF = ("SELECT n.nspname::text, c.relname::text, a.privilege_type FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace, "
              "aclexplode(c.relacl) a JOIN pg_roles r ON r.oid = a.grantee WHERE r.rolname = '{}' ORDER BY 1, 2, 3")   # per role
# attributes, limit and settings of every role of the remote database
_ROLE_STATE = ("SELECT r.rolname::text, r.rolcanlogin, r.rolconnlimit, r.rolinherit, r.rolsuper, coalesce(s.setconfig, '{}')::text "
               "FROM pg_roles r LEFT JOIN pg_db_role_setting s ON s.setrole = r.oid WHERE r.rolname ~ '^(hub|sw)_' ORDER BY 1")


def test_a_remote_database_set_up_by_the_role_script_serves_all_nine_logins(pg_cluster, tmp_path, monkeypatch):
    with _remote_layout(pg_cluster, tmp_path, monkeypatch, lambda new: new) as hub:
        assert hub.apply() == migrate.schema_requirement()[0]
        _every_login_passes_its_start_up_check()
        assert health.status_row()["state"] == "ok"
        before = hub.query(_ROLE_STATE)
        assert {row[0] for row in before} == set(_REMOTE_ROLES.values())
        limits = {row[0]: row[2] for row in before}
        assert (limits["hub_inventory_r"], limits["hub_inventory_w"]) == (9, 7)
        again = hub.run_script(hub.new_script)              # the administrator runs it once more
        assert again.returncode == 0, again.stderr
        assert hub.query(_ROLE_STATE) == before
        assert hub.apply() == migrate.schema_requirement()[0]
        _every_login_passes_its_start_up_check()


def test_a_remote_database_from_the_previous_script_works_and_gets_the_roles_later(
        pg_cluster, tmp_path, monkeypatch, capsys):
    from spoolwarden import cli, config, hub_view, status

    from spoolwarden.enterprise.store.health import summary

    # this test is about the missing roles: the note on the server's lock setting depends on the test cluster
    monkeypatch.setattr(summary, "NOTE_CHECKS", tuple(r for r in summary.NOTE_CHECKS if r.name == "roles_missing"))
    old = _OLD_SCRIPT.read_text(encoding="utf-8")
    assert "inventory" not in old
    named = tuple(key for key in _REMOTE_ROLES if key not in conninfo.OPTIONAL_ROLE_KEYS)
    with _remote_layout(pg_cluster, tmp_path, monkeypatch, lambda _new: old, _PREVIOUS_ROLES, named) as hub:
        assert "inventory" not in conninfo.database_xml_path().read_text(encoding="utf-8")
        version = migrate.schema_requirement()[0]
        assert hub.apply() == version       # the update: migration, render and gate in one transaction
        assert hub.apply() == version       # a later apply
        assert hub.query("SELECT rolname FROM pg_roles WHERE rolname LIKE '%inventory%'") == []
        policies = hub.query("SELECT roles::text FROM pg_policies")
        assert policies and not any("inventory" in roles for (roles,) in policies)
        assert hub.query("SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                         "WHERE oid = 'sw_meta.datastore_singleton'::regclass") == [(True, True)]
        main = health.status_row()
        assert main["state"] == "ok"
        row = main["notes"][0]
        assert main["notes"] == [{"state": "info", "key": "hub.enterprise-db-roles",
                                  "text": "Remote database roles missing: ask your database administrator to rerun the role script",
                                  "fix": "Print the role script: sudo spoolwarden enterprise db dba-script"}]
        panel = health.db_panel_summary()
        assert panel["connected"] and panel["roles_missing"] == ["sw_inventory_r", "sw_inventory_w"]
        settings = config.load()
        settings["modules"] = {**settings.get("modules", {}), "enterprise": True}
        assert [(r.state, r.text) for r in status.enterprise_db_rows(settings)] == [
            (status.OK, main["text"]), (status.INFO, row["text"])]
        with monkeypatch.context() as patch:        # GET /api/hub, which the phone page and the Android app read
            patch.setattr(status, "collect", lambda cfg, *_: status.enterprise_db_rows(cfg))
            assert hub_view.checks(settings) == [{"group": "Hub", "state": "ok", "text": main["text"]},
                                                 {"group": "Hub", "state": "note", "text": row["text"], "fix": row["fix"]}]
        monkeypatch.setattr(cli.context, "_is_root", lambda: True)
        capsys.readouterr()
        assert cli.main(["enterprise", "db", "status"]) == 0
        assert "Remote database roles missing" in " ".join(capsys.readouterr().out.split())
        # the command prints the script that adds them
        assert cli.main(["enterprise", "db", "dba-script"]) == 0
        printed = capsys.readouterr().out
        assert printed == hub.new_script
        done = hub.run_script(printed)
        assert done.returncode == 0, done.stderr
        assert hub.query(_GRANTS_OF.format("sw_inventory_r")) == []
        assert hub.apply() == version
        for role in ("sw_inventory_r", "sw_inventory_w"):
            assert ("sw_meta", "datastore_singleton", "SELECT") in hub.query(_GRANTS_OF.format(role))
        assert "notes" not in health.status_row() and health.db_panel_summary()["roles_missing"] == []
        _every_login_passes_its_start_up_check()


# ---------------------------------------------------------------- dumps of other versions and other Hubs


def _state(conn):
    """What a refused restore must leave alone."""
    out = (conn.execute("SELECT oid FROM pg_class WHERE oid = 'identity.app_user'::regclass").fetchone(),
           conn.execute("SELECT id, username, xmin::text FROM identity.app_user ORDER BY id").fetchall(),
           conn.execute("SELECT count(*) FROM restore_state.restore_pending").fetchone(),
           conn.execute("SELECT count(*) FROM sw_meta.datastore_singleton").fetchone(), _forced(conn))
    conn.rollback()
    return out


def _restore(pg_cluster, database, tmp_path, dump):
    target = _ci(pg_cluster, database)
    return restore.run(dump, target_conninfo=target, live_conninfo=target, marker_path=tmp_path / "pending.xml",
                       work_dir=tmp_path / "work")


def test_a_dump_of_schema_39_restores_and_gets_the_empty_protected_table(pg_cluster, pg_db, pg_role_conn, tmp_path):
    import psycopg

    dump = tmp_path / "schema39.dump"
    with _fresh_owner_db(pg_cluster) as (source, owner):
        assert migrate.run_migrations(owner, to_version=39, pre_dump=False) == 39
        owner.commit()
        assert owner.execute("SELECT to_regnamespace('sw_meta')").fetchone() == (None,)
        _seed_policy(owner)
        _seed_user(owner, "usr_schema390000001", "from_schema_39")
        with psycopg.connect(pg_cluster.conninfo(source, "sw_backup")) as backup:
            restore.dump_to_file(dump, conn=backup)
    live = pg_role_conn("sw_owner")
    _seed_policy(live)
    _seed_user(live, "usr_schema390000001", "live_name")       # an account must exist live, and keeps its live name
    _release(live)
    assert _restore(pg_cluster, pg_db, tmp_path, dump).ok
    admin = pg_role_conn("postgres")
    assert admin.execute("SELECT version FROM ops.schema_state").fetchone() == (migrate.schema_requirement()[0],)
    assert admin.execute("SELECT username, display_name FROM identity.app_user WHERE id = 'usr_schema390000001'").fetchone() == (
        "live_name", "from_schema_39")
    assert admin.execute("SELECT count(*) FROM sw_meta.datastore_singleton").fetchone() == (0,) and _forced(admin) == (True, True)
    assert {name for (name,) in admin.execute("SELECT process FROM ops.process_role")} == set(migrate.PROCESS_ROLE_KEYS)
    _refused(admin, "TRUNCATE sw_meta.datastore_singleton")      # also ends its transaction, which the gate would wait for
    render.check_rls_gate(pg_role_conn("sw_owner"))


def test_an_archive_without_the_row_restores_and_keeps_the_table_protected(pg_cluster, pg_db, pg_role_conn, tmp_path):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_zerorow00000001", "in_the_archive")
    dump = tmp_path / "unbound.dump"
    _dump(pg_role_conn, dump)
    assert restore.read_dump_manifest(restore.manifest_sidecar_path(dump)).row_counts["sw_meta.datastore_singleton"] == 0
    owner.execute("DELETE FROM identity.credential_password")
    owner.commit()
    _release(owner)
    assert _restore(pg_cluster, pg_db, tmp_path, dump).ok
    admin = pg_role_conn("postgres")
    assert admin.execute("SELECT count(*) FROM sw_meta.datastore_singleton").fetchone() == (0,) and _forced(admin) == (True, True)
    assert admin.execute("SELECT count(*) FROM identity.app_user WHERE username = 'in_the_archive'").fetchone() == (1,)
    admin.rollback()
    render.check_rls_gate(pg_role_conn("sw_owner"))


@pytest.mark.parametrize("sidecar", [True, False], ids=["sidecar", "no-sidecar"])
def test_an_archive_with_the_row_is_refused_and_changes_nothing(
        pg_cluster, pg_template_db, pg_db, pg_role_conn, tmp_path, monkeypatch, sidecar):
    import psycopg

    source = f"t_bound_{uuid4().hex[:12]}"
    dump = tmp_path / "bound.dump"
    sw_pg._clone_database(pg_cluster, pg_template_db, source, psycopg, psycopg.sql)
    try:
        with psycopg.connect(pg_cluster.conninfo(source, "sw_owner")) as bound:
            _seed_policy(bound)
            bound.execute(_BIND)
        with psycopg.connect(pg_cluster.conninfo(source, "sw_backup")) as backup:
            restore.dump_to_file(dump, conn=backup)
    finally:
        sw_pg._drop_database(pg_cluster, source, psycopg, psycopg.sql)
    live = pg_role_conn("sw_owner")
    _seed_policy(live)
    _seed_user(live, "usr_staying00000001", "staying")
    _release(live)
    if not sidecar:
        restore.manifest_sidecar_path(dump).unlink()
    steps = []
    monkeypatch.setattr(restore, "_after_step_hook", lambda step, *_: steps.append(step))
    admin = pg_role_conn("postgres")
    before = _state(admin)
    with pytest.raises(StoreError, match="datastore identity row"):
        _restore(pg_cluster, pg_db, tmp_path, dump)
    assert _state(admin) == before
    assert not (tmp_path / "pending.xml").exists() and not (tmp_path / "work").exists()
    assert steps == ([] if sidecar else [0, 1])         # with the sidecar count not even the marker was written
    render.check_rls_gate(pg_role_conn("sw_owner"))


# ---------------------------------------------------------------- credentials of the inventory units


def test_the_unit_credential_carries_database_xml_and_a_lost_source_reads_as_missing(tmp_path, monkeypatch):
    xml = tmp_path / "etc" / "enterprise" / "database.xml"
    monkeypatch.setattr(conninfo, "database_xml_path", lambda: xml)     # its account cannot read this file
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
    carried = creds / conninfo.DATABASE_XML_CREDENTIAL
    carried.write_text('<enterprise-database version="1"><server mode="local" dbname="spoolwarden" port="5499"/>'
                       "</enterprise-database>", encoding="utf-8")
    assert conninfo.load_config().port == 5499
    carried.write_text(conninfo.MISSING_CREDENTIAL, encoding="utf-8")   # what systemd passes when the source is gone
    with pytest.raises(StoreUnavailable) as missing:
        conninfo.load_config()
    assert missing.value.reason == "config_missing"


def test_a_lost_role_credential_is_not_used_as_a_certificate(tmp_path, monkeypatch):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
    cfg = SimpleNamespace(credentials_dir=_DB_CREDS)
    (creds / "inventory_w.key").write_text("key", encoding="utf-8")
    (creds / "inventory_w.crt").write_text(conninfo.MISSING_CREDENTIAL, encoding="utf-8")
    assert conninfo._resolve_credential_file(cfg, "inventory_w", "key") == str(creds / "inventory_w.key")
    assert conninfo._resolve_credential_file(cfg, "inventory_w", "crt") == f"{_DB_CREDS}/inventory_w.crt"


@pytest.mark.parametrize("auth,suffixes", [("cert", ("crt", "key")), ("scram-sha-256", ("pass",))])
def test_the_inventory_dropins_name_only_the_credentials_that_exist(auth, suffixes):
    present = {f"{_DB_CREDS}/inventory_r.{suffix}" for suffix in suffixes}
    dropins = remote.render_inventory_dropins(_valid_cfg(auth=auth), INVENTORY_DB_UNITS, present.__contains__)
    assert {path.parent.name for path in dropins} == {f"{unit}.d" for unit in INVENTORY_DB_UNITS}
    for text in dropins.values():
        assert "IPAddressAllow=10.20.0.15/32\n" in text
        loaded = re.findall(r"^LoadCredential=(\S+?):(\S+)$", text, re.MULTILINE)
        assert {source for _name, source in loaded} == present
        defaults = re.findall(r"^SetCredential=(\S+?):(\S+)$", text, re.MULTILINE)
        assert defaults == [(name, conninfo.MISSING_CREDENTIAL) for name, _source in loaded]
