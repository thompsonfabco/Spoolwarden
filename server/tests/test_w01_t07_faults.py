"""The faults a guest run found in database mode: a start without the database, a record that is older than the seals,
an apply with nothing to change and a Checks row that called failing SIEM forwarding "working"."""
from __future__ import annotations

import contextlib
import sys
import threading
import time

import pytest
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from spoolwarden import config, datastore_mode as dm, readiness

SERIAL = "01P00A000000001"  # the saved Bambu printer that has to come back by itself
ADDRESS = "192.0.2.10"      # its documentation-range address: nothing answers there

OUTAGES = ("away", "slow", "login_refused", "full")  # the ways a database can fail a start
LOGINS = ("sw_service_r", "sw_service_w")            # the Hub's own database logins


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


@pytest.mark.parametrize("kind", OUTAGES)
def test_a_converted_hub_starts_without_its_database(moved_pg, pg_cluster, pg_db, monkeypatch, kind):
    from spoolwarden import __main__ as hub
    from spoolwarden.bridge import connection, registry
    from spoolwarden.bridge.klipper.manager import KlipperFamily
    from spoolwarden.enterprise import store

    monkeypatch.setattr(config, "START_SHORT", threading.Event())
    config.save({"modules": {"printers": True, "klipper": True, "enterprise": True}})
    registry.configure(SERIAL, ADDRESS, "12345678")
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

    def serve(app, _camera_hub, **_options):
        down = outage(pg_cluster, pg_db, kind)
        down.__enter__()
        store.reset_for_tests()                  # as a new process: no connection is open yet
        readiness._cache = None
        try:
            with TestClient(app) as client:
                first = client.get("/api/ready")
                seen["away"] = (first.status_code, first.json().get("reason"))
                assert SERIAL not in managers[0]._conns
                down.__exit__(None, None, None)
                down = None
                _until(lambda: SERIAL in managers[0]._conns)
                readiness._cache = None
                seen["back"] = client.get("/api/ready").json()["mode"]
        finally:
            if down is not None:
                down.__exit__(None, None, None)

    monkeypatch.setattr(hub, "serve", serve)
    monkeypatch.setattr(sys, "argv", ["spoolwarden"])
    hub.main()
    assert seen["away"][0] == 503 and seen["away"][1]
    assert seen["back"] == dm.ENTERPRISE_PG
    assert not (config.paths().state / "printers.xml").exists()     # nothing fell back to files


@pytest.mark.parametrize("kind", OUTAGES)
def test_the_inventory_service_starts_without_its_database(moved_pg, pg_cluster, pg_db, monkeypatch, tmp_path, kind):
    import uvicorn

    from spoolwarden import native_inventory_service as native
    from spoolwarden.enterprise import store

    seen = []  # the status /ready answered with

    def run(app, **_options):
        with TestClient(app) as client:
            seen.append(client.get("/ready").status_code)

    monkeypatch.setattr(uvicorn, "run", run)
    monkeypatch.setattr(native, "_arm_end", lambda asked: None)
    monkeypatch.setattr(sys, "argv", ["inventory", str(tmp_path / "inventory.db")])
    with outage(pg_cluster, pg_db, kind):
        store.reset_for_tests()
        native.main()
    assert seen == [503]
    assert not (tmp_path / "inventory.db").exists()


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
    assert readiness.probe() == {"ready": True, "mode": dm.LEGACY_SPLIT}
    dm.seal_path(old_record / "config.xml").write_text("cutover", encoding="utf-8")
    answer = readiness.probe()
    assert answer["ready"] is False and answer["mode"] == dm.RECOVERY_REQUIRED
    assert answer["reason"] == "sealed_source" and "datastore migrate --resume" in answer["action"]


@pytest.mark.skipif(sys.platform == "win32", reason="the Windows Hub is always HOME")
def test_a_sealed_store_under_an_old_record_names_the_command(old_record):
    store_file = old_record / "config.xml"
    dm.seal_path(store_file).write_text("cutover", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as refused:
        dm.guard_store("C01", store_file)
    assert refused.value.reason == "sealed_source" and "datastore migrate --resume" in refused.value.action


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
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres")) as reader:
        reader.execute("SELECT * FROM restore_state.restore_pending")      # a running Hub's open read
        started = time.monotonic()
        run()                                   # a render would wait for it, and fail after its 10 s lock timeout
        assert time.monotonic() - started < 5
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as conn:
        conn.execute("REVOKE SELECT ON restore_state.restore_pending FROM sw_service_r")
    assert not may_read()
    run()
    assert may_read()                           # a right taken by hand is still given back
