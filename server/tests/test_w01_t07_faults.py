"""The faults a guest run found in database mode: a start without the database, a record that is older than the seals,
an apply with nothing to change and a Checks row that called failing SIEM forwarding "working". With them, what such an
apply still has to check and to see."""
from __future__ import annotations

import contextlib
import dataclasses
import logging
import shutil
import sys
import threading
import time
from datetime import datetime, timezone

import pytest
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from spoolwarden import config, datastore_mode as dm, readiness

SERIAL = "01P00A000000001"  # the saved Bambu printer that has to come back by itself
ADDRESS = "192.0.2.10"      # its documentation-range address: nothing answers there

OUTAGES = ("away", "slow", "login_refused", "full")  # the ways a database can fail a start
RELATIONS = ("SELECT format('%I.%I', n.nspname, c.relname) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
             "WHERE c.relkind IN ('r', 'p', 'v') AND n.nspname NOT LIKE 'pg\\_%' "
             "AND n.nspname <> 'information_schema'")  # every table, partition and view of the product
LOGINS = ("sw_service_r", "sw_service_w", "sw_web_r", "sw_helper_r", "sw_helper_w", "sw_inventory_r", "sw_inventory_w")  # logins


@contextlib.contextmanager
def outage(cluster, database, kind):
    """The test's database fails the Hub in one way until the block ends."""
    import psycopg

    with psycopg.connect(cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True) as admin:
        def end_sessions():
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", (database,))

        held = None  # the connection holding the lock of the "slow" database
        try:
            if kind == "away":
                admin.execute(f'ALTER DATABASE "{database}" ALLOW_CONNECTIONS false')
            elif kind == "login_refused":
                for role in LOGINS:
                    admin.execute(f"ALTER ROLE {role} NOLOGIN")
            elif kind == "full":
                admin.execute(f'ALTER DATABASE "{database}" CONNECTION LIMIT 0')
            end_sessions()
            if kind == "slow":
                held = psycopg.connect(cluster.conninfo(dbname=database, user="postgres"))
                held.execute("LOCK TABLE restore_state.restore_pending IN ACCESS EXCLUSIVE MODE")
            yield
        finally:
            if held is not None:
                held.close()
            for role in LOGINS:
                admin.execute(f"ALTER ROLE {role} LOGIN")
            admin.execute(f'ALTER DATABASE "{database}" ALLOW_CONNECTIONS true')
            admin.execute(f'ALTER DATABASE "{database}" CONNECTION LIMIT -1')


def _until(check, seconds=30.0):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "not reached"
        time.sleep(0.1)


@pytest.mark.parametrize(("kind", "before_main"), [*((kind, False) for kind in OUTAGES), ("away", True)])
def test_a_converted_hub_starts_without_its_database(moved_pg, pg_cluster, pg_db, monkeypatch, kind, before_main):
    from spoolwarden import __main__ as hub
    from spoolwarden.bridge import connection, registry
    from spoolwarden.bridge.klipper.manager import KlipperFamily
    from spoolwarden.enterprise import store

    monkeypatch.setattr(config, "START_SHORT", threading.Event())
    config.save({"modules": {"printers": True, "klipper": True, "enterprise": True}})
    registry.upsert(registry.Printer(SERIAL, "Bench", ip=ADDRESS, access_code="12345678", configured=True))
    managers = []  # the printer manager the Hub made
    start = connection.Manager.start

    def quick_start(self, interval=15):
        managers.append(self)
        start(self, 0.1)

    monkeypatch.setattr(connection.Manager, "start", quick_start)
    monkeypatch.setattr(connection.PrinterConnection, "start", lambda self: None)   # no MQTT to nowhere
    monkeypatch.setattr(connection.PrinterConnection, "stop", lambda self: None)
    monkeypatch.setattr(KlipperFamily, "sync_every", 0.1, raising=False)
    seen = {}  # what the started Hub answered
    down = None  # the outage in force

    def begin():
        nonlocal down
        down = outage(pg_cluster, pg_db, kind)
        down.__enter__()
        store.reset_for_tests()                  # as a new process: no connection is open yet
        readiness._cache = None

    def end():
        nonlocal down
        if down is not None:
            down.__exit__(None, None, None)
            down = None

    def serve(app, _camera_hub, **_options):
        if not before_main:
            begin()
        try:
            with TestClient(app) as client:
                first = client.get("/api/ready")
                seen["away"] = (first.status_code, first.json().get("reason"))
                assert SERIAL not in managers[0]._conns
                end()
                _until(lambda: SERIAL in managers[0]._conns)
                readiness._cache = None
                seen["back"] = client.get("/api/ready").json()["mode"]
        finally:
            end()

    monkeypatch.setattr(hub, "serve", serve)
    monkeypatch.setattr(sys, "argv", ["spoolwarden"])
    if before_main:
        begin()                                  # main() itself finds no database
    try:
        hub.main()
    finally:
        end()
    assert seen["away"][0] == 503 and seen["away"][1]
    assert seen["back"] == dm.ENTERPRISE_PG
    assert not (config.paths().state / "printers.xml").exists()     # nothing fell back to files


@pytest.fixture
def old_record(monkeypatch, tmp_path):
    """A record that says the stores are files, in folders of this test's own."""
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setattr(dm, "seal_roots", lambda: (etc,))
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.LEGACY_SPLIT))
    monkeypatch.setattr(readiness, "_cache", None)
    return etc


@pytest.mark.skipif(sys.platform == "win32", reason="the Windows Hub is always HOME")
def test_a_seal_under_an_old_record_is_not_ready(old_record):
    assert readiness.probe() == {"ready": True, "mode": dm.LEGACY_SPLIT, "action": dm.SPLIT_ACTION}
    dm.seal_path(old_record / "config.xml").write_text("cutover", encoding="utf-8")
    answer = readiness.probe()
    assert answer["ready"] is False and answer["mode"] == dm.RECOVERY_REQUIRED
    assert answer["reason"] == "sealed_source" and "datastore migrate --resume" in answer["action"]


@pytest.mark.parametrize(("failures", "status", "text"), [(0, "OK", "working"), (1, "INFO", "Network is unreachable")])
def test_the_checks_row_tells_the_last_delivery_failure(monkeypatch, failures, status, text):
    from spoolwarden import status as checks
    from spoolwarden.enterprise import siem

    monkeypatch.setattr(dm, "enterprise_auth_forced", lambda: True)
    monkeypatch.setattr(siem, "status", lambda: {
        "forwarding": True, "waiting": 36, "not_delivered": 0, "failures": failures, "failing": False,
        "last_error": "syslog: [Errno 101] Network is unreachable" if failures else "", "cursor_error": "",
        "warnings": []})
    (row,) = checks.siem_rows({})
    assert row.state == getattr(checks, status) and text in row.text


def test_a_render_with_nothing_to_change_locks_nothing(pg_store, pg_cluster, pg_db):
    import psycopg

    from spoolwarden.enterprise.store import migrate

    def run():
        with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner")) as conn:
            migrate.run_migrations(conn)

    def may_read():
        with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres")) as conn:
            return conn.execute("SELECT has_table_privilege('sw_service_r', 'restore_state.restore_pending', "
                                "'SELECT')").fetchone()[0]

    run()
    assert may_read()
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as owner:
        owner.execute("SET ROLE sw_owner")
        _a_year_of_partitions(owner)
    run()                                       # renders: the partitions get their rights
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres")) as reader:
        for (name,) in reader.execute(RELATIONS).fetchall():    # a running Hub's open reads, of everything
            reader.execute(f"SELECT * FROM {name} LIMIT 0")
        started = time.monotonic()
        run()                                   # an exclusive lock would wait for them, and fail after its lock timeout
        # The shortest lock timeout of a run is 5 s and these locks are never released, so a run that waited for one
        # took at least that; a loaded machine alone has taken 2.4 s.
        assert time.monotonic() - started < 5
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as conn:
        conn.execute("REVOKE SELECT ON restore_state.restore_pending FROM sw_service_r")
    assert not may_read()
    run()
    assert may_read()                           # a right taken by hand is still given back


def _a_year_of_partitions(owner):
    """Twelve past months of every table the manifest partitions by month."""
    from spoolwarden.enterprise.store import render

    now = datetime.now(timezone.utc)
    partitioned = [t for t in render._load_manifest().tables.values() if t.partition == "month"]  # those tables
    assert partitioned
    for table in partitioned:
        for back in range(1, 13):
            year, month = divmod(now.year * 12 + now.month - 1 - back, 12)
            after_year, after = divmod(year * 12 + month + 1, 12)
            owner.execute(
                f'CREATE TABLE "{table.schema}"."{table.name}_y{year:04d}m{month + 1:02d}" PARTITION OF '
                f'"{table.schema}"."{table.name}" FOR VALUES FROM (\'{year:04d}-{month + 1:02d}-01+00\') '
                f"TO ('{after_year:04d}-{after + 1:02d}-01+00')")


@pytest.fixture
def migrate_command(pg_cluster, pg_db, monkeypatch, capsys):
    """`spoolwarden enterprise db migrate` on the test's database: no bootstrap runs before it. Gives a function that
    runs it and returns the exit code, everything it printed and the refusal behind it ("" for none): the command
    words every role refusal as an unavailable database."""
    from spoolwarden import cli
    from spoolwarden.cli import enterprise_ops
    from spoolwarden.enterprise import db_cli
    from spoolwarden.enterprise.auth import helper_client

    refused = []  # the errors the command turned into its message
    handle = db_cli._handle_store_error

    def record(exc, **kwargs):
        refused.append(str(exc))
        return handle(exc, **kwargs)

    monkeypatch.setattr(db_cli, "_handle_store_error", record)

    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", lambda kind, data: None)

    def run(*options):
        capsys.readouterr()
        refused.clear()
        code = cli.main(["enterprise", "db", "migrate", *options])
        printed = capsys.readouterr()
        return code, printed.out + printed.err, "".join(refused)

    return run


def _as_superuser(cluster, database, statement):
    import psycopg

    with psycopg.connect(cluster.conninfo(dbname=database, user="postgres"), autocommit=True) as conn:
        cursor = conn.execute(statement)
        return cursor.fetchall() if cursor.description else []


# one row per right changed by hand: the statement, its undoing and the gate's words
BY_HAND = [
    *(pytest.param(f"ALTER ROLE {role} BYPASSRLS", f"ALTER ROLE {role} NOBYPASSRLS",
                   f"role {role} is superuser or bypasses RLS", id=f"bypassrls-{role}")
      for role in ("sw_views", "sw_api")),
    # a login role's flag is told alone, before the gate's list
    pytest.param("ALTER ROLE sw_service_w BYPASSRLS", "ALTER ROLE sw_service_w NOBYPASSRLS",
                 "role sw_service_w has forbidden privilege(s): BYPASSRLS", id="bypassrls-sw_service_w"),
    pytest.param("ALTER ROLE sw_ctx SUPERUSER", "ALTER ROLE sw_ctx NOSUPERUSER",
                 "role sw_ctx is superuser or bypasses RLS", id="superuser-sw_ctx"),
    *(pytest.param(f"GRANT EXECUTE ON FUNCTION pg_catalog.pg_advisory_lock(bigint) TO {who}",
                   f"REVOKE EXECUTE ON FUNCTION pg_catalog.pg_advisory_lock(bigint) FROM {who}",
                   f"{who} may execute pg_advisory_lock(bigint)", id=f"advisory_lock-{who}")
      for who in ("sw_service_r", "PUBLIC")),
    pytest.param("GRANT EXECUTE ON FUNCTION pg_catalog.lo_create(oid) TO PUBLIC",
                 "REVOKE EXECUTE ON FUNCTION pg_catalog.lo_create(oid) FROM PUBLIC",
                 "PUBLIC may execute lo_create(oid)", id="lo_create-PUBLIC"),
]


@pytest.mark.parametrize(("change", "undo", "words"), BY_HAND)
def test_a_repeated_apply_still_refuses_what_the_gate_refuses(migrate_command, pg_cluster, pg_db, change, undo, words):
    code, printed, _ = migrate_command()
    assert code == 0, printed
    try:
        _as_superuser(pg_cluster, pg_db, change)
        repeated = migrate_command()                        # the note still fits: nothing the digest reads has changed
        code, _, why = repeated
        assert code != 0 and ("RLS gate failed" in why or "forbidden privilege" in words) and words in why, repeated
        _as_superuser(pg_cluster, pg_db, "COMMENT ON SCHEMA ops IS NULL")
        assert migrate_command() == repeated                # the same words as a full render's gate
    finally:
        _as_superuser(pg_cluster, pg_db, undo)              # roles are the whole cluster's
    code, printed, _ = migrate_command()
    assert code == 0, printed


def test_what_the_gate_finds_is_written_again(migrate_command, pg_cluster, pg_db, monkeypatch):
    from spoolwarden.enterprise.store.render import fingerprint

    assert migrate_command()[0] == 0
    _as_superuser(pg_cluster, pg_db, "REVOKE SELECT ON restore_state.restore_pending FROM sw_service_r")
    monkeypatch.setattr(fingerprint, "unchanged", lambda cur, roles: True)     # a digest that missed the change
    code, printed, _ = migrate_command()
    assert code == 0, printed
    assert _as_superuser(pg_cluster, pg_db, "SELECT has_table_privilege('sw_service_r', "
                                            "'restore_state.restore_pending', 'SELECT')")[0][0]


def _views_with(cluster, database, column):
    return _as_superuser(cluster, database, "SELECT count(*) FROM information_schema.columns c JOIN "
                         "information_schema.views v USING (table_schema, table_name) "
                         f"WHERE c.column_name = '{column}'")[0][0]


def test_a_column_added_by_hand_reaches_the_views(migrate_command, pg_cluster, pg_db):
    assert migrate_command()[0] == 0
    _as_superuser(pg_cluster, pg_db, "ALTER TABLE identity.app_user ADD COLUMN t07_by_hand text")
    assert _views_with(pg_cluster, pg_db, "t07_by_hand") == 0
    code, printed, _ = migrate_command()
    assert code == 0, printed
    assert _views_with(pg_cluster, pg_db, "t07_by_hand") > 0


def test_a_column_of_a_migration_without_a_render_reaches_the_views(migrate_command, pg_cluster, pg_db, monkeypatch,
                                                                   tmp_path):
    from spoolwarden.enterprise.store import migrate

    assert migrate_command()[0] == 0
    newer = tmp_path / "newer-migrations"  # this release's migrations and one that adds a column
    shutil.copytree(migrate.MIGRATIONS_DIR, newer)
    number = migrate.discover_migrations()[-1].version + 1  # the added one's
    (newer / f"{number:04d}_t07_column.sql").write_text(
        "-- kind: expand\nALTER TABLE identity.app_user ADD COLUMN t07_migrated text;\n", encoding="utf-8")
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", newer)
    code, printed, _ = migrate_command("--no-render")
    assert code == 0, printed
    assert _views_with(pg_cluster, pg_db, "t07_migrated") == 0
    code, printed, _ = migrate_command()                       # nothing is pending any more
    assert code == 0, printed
    assert _views_with(pg_cluster, pg_db, "t07_migrated") > 0


def test_an_announcement_without_the_database_is_one_line(moved_pg, pg_cluster, pg_db, caplog):
    from spoolwarden.__main__ import discovery_callback
    from spoolwarden.enterprise import store

    class Manager:
        def state(self, serial):
            return ""

    found = discovery_callback(Manager())
    with outage(pg_cluster, pg_db, "away"):
        store.reset_for_tests()
        with caplog.at_level(logging.WARNING, logger="spoolwarden.__main__"):
            found({"serial": SERIAL, "ip": ADDRESS})        # raised, the listener would log a traceback
            found({"serial": SERIAL, "ip": ADDRESS})
    lines = [r for r in caplog.records if r.name == "spoolwarden.__main__"]  # what the callback logged
    assert len(lines) == 1 and "database_unavailable" in lines[0].getMessage() and not lines[0].exc_info


def test_the_gate_renders_each_table_once(pg_cluster, pg_db, monkeypatch):
    import psycopg

    from spoolwarden.enterprise.store.render import privilege_matrix, rls_policies

    rendered = []  # the tables the gate rendered, one entry per render
    render = rls_policies._render_table_grants_and_rls

    def counted(rec, sql, manifest, tbl, *args, **kwargs):
        rendered.append((tbl.schema, tbl.name))
        return render(rec, sql, manifest, tbl, *args, **kwargs)

    for module in (rls_policies, privilege_matrix):
        monkeypatch.setattr(module, "_render_table_grants_and_rls", counted)
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner")) as conn:
        rls_policies.check_rls_gate(conn)
    assert rendered and len(rendered) == len(set(rendered))     # twice each takes a repeated apply past two seconds
