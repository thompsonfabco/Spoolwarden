"""DB-01 acceptance points that held but had no test: AT03-2, -6, -9, -10 and AT04-4, -9."""
from __future__ import annotations

import datetime as dt
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import psycopg
import pytest
import uvicorn
from psycopg import sql
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg  # noqa: F401
from spoolwarden import config, datastore_mode as dm, event_sink, events, inventory_backends, readiness
from spoolwarden import native_inventory_service as nis
from spoolwarden.enterprise import policy, siem
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.siem import config as siem_config, pump as siem_pump, transport as siem_transport
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.enterprise.store import drill, restore
from spoolwarden.enterprise.store.inventory_repo import PostgresStoreProvider
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.import_adapters import core
from spoolwarden.inventory import import_rows, observations
from spoolwarden.inventory.sqlite_repository import SqliteObservations
from test_enterprise_pg_drill import _seed_basic_state
from test_w01_t03_5 import Away
from test_w01_t03_9 import _bambu, _report, _sql, source  # noqa: F401

# the 30 inventory operations of the review's probe (it also sent a field delete, which no route supports)
OPERATIONS = [
    ("GET", "health"), ("GET", "info"), ("GET", "spool"), ("GET", "spool/1"), ("POST", "spool"), ("PATCH", "spool/1"),
    ("DELETE", "spool/1"), ("PUT", "spool/1/use"), ("GET", "filament"), ("GET", "filament/1"), ("POST", "filament"),
    ("PATCH", "filament/1"), ("DELETE", "filament/1"), ("GET", "vendor"), ("POST", "vendor"), ("PATCH", "vendor/1"),
    ("DELETE", "vendor/1"), ("GET", "location"), ("GET", "material"), ("GET", "lot-number"), ("GET", "field/spool"),
    ("POST", "field/spool/x"), ("GET", "setting/currency"), ("POST", "setting/currency"),
    ("GET", "export/spools"), ("GET", "export/filaments"), ("GET", "spool/save?save=" + "a" * 64),
    ("GET", "spool/intent?pending=true"), ("GET", "usage"), ("GET", "nfc/04AABBCC"),
]
RUN = "3" * 32                                # the conversion run of the validation test
SIEM_POLICY = {                               # forwarding on, to a collector that is never dialled
    "toggles": {"siem_forwarding": True, "activity_audit": True},
    "siem": {"syslog_host": "203.0.113.20", "syslog_port": 6514, "syslog_tls": True, "format": "json"},
}


# ---------------------------------------------------------------- AT03-2


def test_at03_2_the_writer_role_locks_the_gate_and_cannot_change_it(pg_role_conn):
    conn = pg_role_conn("sw_inventory_w")
    conn.execute("SET TRANSACTION READ WRITE")
    assert conn.execute("SELECT state FROM inventory.write_gate FOR SHARE").fetchone() == ("idle",)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
        conn.execute("UPDATE inventory.write_gate SET state = 'maintenance'")
    conn.rollback()


# ---------------------------------------------------------------- AT03-6


@pytest.mark.parametrize("mode,reason", [
    (None, "inventory_unavailable"), (dm.MIGRATING, "migrating"), (dm.RECOVERY_REQUIRED, "stale_dataset"),
], ids=["database-away", "migrating", "recovery-required"])
def test_at03_6_every_operation_answers_503_and_opens_no_file(moved_pg, tmp_path, monkeypatch, inventory_api,
                                                              mode, reason):
    opened = []     # the SQLite files the service tried to open

    def refuse(*args, **kwargs):
        opened.append(args)
        raise sqlite3.OperationalError("no file may be opened")

    monkeypatch.setattr(sqlite3, "connect", refuse)
    provider = Away() if mode is None else PostgresStoreProvider()
    wrong = []      # the operations that did not answer 503 with the reason
    try:
        app = nis.create_app(tmp_path / "inventory.db", provider=provider)
        with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
            if mode is not None:
                assert client.get(inventory_api + "spool").status_code == 200
                state = dm.ModeState(mode, record=dm.read_mode().record, reason=reason)
                monkeypatch.setattr(dm, "read_mode", lambda path=None: state)
            for method, path in OPERATIONS:
                body = None if method in ("GET", "DELETE") else \
                    ({"use_weight": 1} if path.endswith("/use") else {"name": "a"})
                answer = client.request(method, inventory_api + path, json=body)
                got = answer.json().get("reason") if answer.status_code == 503 else None
                if got != reason:
                    wrong.append((method, path, answer.status_code, answer.text[:90]))
    finally:
        if mode is not None:
            provider.close()
    assert len(OPERATIONS) == 30 and wrong == []
    assert opened == [] and list(tmp_path.glob("*.db*")) == []


# ---------------------------------------------------------------- AT03-9


def test_at03_9_a_revoked_role_makes_the_real_service_and_the_hub_not_ready(moved_pg, pg_role_conn, tmp_path,
                                                                           monkeypatch):
    provider = PostgresStoreProvider()
    listening = socket.socket()
    listening.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(nis.create_app(tmp_path / "inventory.db", provider=provider),
                                           log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listening]}, daemon=True)
    thread.start()
    monkeypatch.setattr(inventory_backends, "NATIVE_URL", f"http://127.0.0.1:{listening.getsockname()[1]}")
    monkeypatch.setattr(readiness, "_probe_database", lambda: {"ready": True, "mode": dm.ENTERPRISE_PG})
    monkeypatch.setattr(readiness, "_listener_pending", lambda: False)
    monkeypatch.setattr(config, "load_files_raw", lambda: {"inventory_backend": "native"})
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        monkeypatch.setattr(readiness, "_cache", None)
        assert readiness.probe() == {"ready": True, "mode": dm.ENTERPRISE_PG}
        owner = pg_role_conn("postgres", autocommit=True)
        owner.execute("REVOKE ALL ON ALL TABLES IN SCHEMA inventory FROM sw_inventory_r, sw_inventory_w")
        owner.execute("REVOKE USAGE ON SCHEMA inventory FROM sw_inventory_r, sw_inventory_w")
        monkeypatch.setattr(readiness, "_cache", None)
        began = time.monotonic()
        body = readiness.probe()
        took = time.monotonic() - began
    finally:
        server.should_exit = True
        thread.join(10)
        listening.close()
        provider.close()
    assert set(body) == {"ready", "mode", "reason", "action"}
    assert (body["ready"], body["reason"]) == (False, "inventory_unavailable")
    assert took < 5


# ---------------------------------------------------------------- AT03-10


def _every_store(found):
    """Records of every inventory store, written as the program writes them."""
    from spoolwarden import inventory_database, inventory_meta
    from spoolwarden.bridge.klipper import usage as klipper_usage

    path = found.inventory / "inventory.db"
    inventory_database.create_empty(path)
    with sqlite3.connect(path) as db:
        inventory_database.import_inventory(
            db, vendors=[{"id": 3, "name": "Acme"}],
            filaments=[{"id": 4, "name": "PLA", "vendor": {"id": 3, "name": "Acme"}}],
            spools=[{"id": 5, "filament": {"id": 4}, "used_weight": 2.5}])
    db.close()
    meta = found.inventory / "inventory-meta.db"
    inventory_meta.create(meta)
    db = inventory_meta.open_meta(meta, write=True)
    inventory_meta.set_currency(db, "EUR")
    db.close()
    db = observations._db()
    repo = SqliteObservations(db)
    with repo.transaction():
        repo.add_tare(("data", 1, "2026-01-01T00:00:00Z", "v", "line", "card", "1", 240.0, 2.0))
        repo.add_rating("data", "product", "z-first", '{"quality": 5}')
    db.close()
    _sql(found.state / "inventory-observations.sqlite3", "INSERT INTO tare_v1 (authority, spool) VALUES ('data', 2)")
    _sql(found.state / "inventory-observations.sqlite3", "DELETE FROM tare_v1 WHERE spool=2")
    (found.state / "inventory-import-report.xml").write_bytes(_report(1).to_xml())
    _bambu(found)
    (found.state / "printers" / "voron").mkdir(parents=True)
    ended = dt.datetime(2026, 4, 2, 12, tzinfo=dt.timezone.utc).timestamp()     # the end of the Klipper print
    klipper_usage._write("voron", [{
        "id": "k-000001", "job": "000001", "file": "cube.gcode", "status": "completed", "source": "moonraker",
        "started": ended - 60, "ended": ended, "filament_mm": 1000.0, "grams": 3.0, "spool_id": 2,
        "outcome": "finished"}])
    epochs = found.state / "inventory-epochs"
    epochs.mkdir(parents=True)
    (epochs / ("b" * 64)).write_text("1" * 64)


def _changed(old):
    """Another value of the same type and shape as `old`, or None when there is none."""
    if isinstance(old, bool):
        return not old
    if isinstance(old, (int, float)):
        return old + 1
    if isinstance(old, dt.datetime):
        return old + dt.timedelta(seconds=1)
    if not isinstance(old, str):
        return None
    if old == "1" * 64:
        return "2" * 64
    if old[:1] not in '{["':
        return old + "x"
    for was, now in (("Acme", "Acmf"), ("PLA", "PLB"), ("2.5", "3.5"), ("EUR", "GBP"), ("USD", "GBP")):
        old = old.replace(was, now)
    return old


def _where(values):
    return sql.SQL(" AND ").join(
        sql.SQL("{}={}").format(sql.Identifier(key), sql.Literal(value)) for key, value in values.items())


def test_at03_10_one_changed_row_in_each_inventory_table_is_found(pg_db, pg_cluster, source):  # noqa: F811
    _every_store(source)
    found, missed = set(), []   # the tables a change was reported for; the changes that were not reported
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), autocommit=True) as conn:
        ci.open_run(conn, RUN, "cut-2", import_rows.ADAPTERS)
        ci.import_all(conn, None, RUN, source, import_rows.ADAPTERS)

        def findings():
            report = cv.validate(conn, RUN, source, import_rows.ADAPTERS, trail=lambda _: True)
            return {(f.table, f.kind, str(f)) for f in report.findings}

        base = findings()       # what the source files themselves get refused for
        assert {name for name, _, _ in base} == {""}     # no table differs between source and imported rows
        for adapter in import_rows.ADAPTERS:
            for row in core.run(adapter, source).rows:
                key = [name for (name,) in conn.execute(
                    "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid "
                    "AND a.attnum = ANY(i.indkey) WHERE i.indisprimary AND i.indrelid = %s::regclass", (row.table,))]
                where = {name: row.values[name] for name in key if name in row.values}
                if not where:       # the database makes the key: the row's natural values
                    where = {name: value for name, value in row.values.items()
                             if isinstance(value, (str, int)) and not isinstance(value, bool)}
                table = sql.Identifier(*row.table.split("."))
                for column, old in row.values.items():
                    new = None if column in key else _changed(old)
                    if new is None or new == old:
                        continue
                    update = sql.SQL("UPDATE {} SET {}={} WHERE {}")
                    try:
                        done = conn.execute(update.format(table, sql.Identifier(column), sql.Literal(new),
                                                          _where(where))).rowcount
                    except psycopg.Error:
                        continue        # a constraint refuses this value: try the next column
                    assert done == 1, (row.table, row.key, column)
                    if any(name == row.table for name, _, _ in findings() - base):
                        found.add(row.table)
                    else:
                        missed.append((row.table, row.key, column))
                    now = {name: new if name == column else value for name, value in where.items()}
                    conn.execute(update.format(table, sql.Identifier(column), sql.Literal(old), _where(now)))
                    assert findings() == base
                    break
                else:
                    missed.append((row.table, row.key, "no column could be changed"))
    tables = {name for adapter in import_rows.ADAPTERS for name in adapter.tables}      # the inventory tables
    assert missed == []
    assert len(tables) == 10 and found == tables


# ---------------------------------------------------------------- AT04-4


def _append_event(stores):
    """One sign-in event, appended as the Hub appends it."""
    with stores["service"].write.task("maintenance") as tx:
        events_repo.append_via_api(
            tx, at=dt.datetime.now(dt.timezone.utc), kind="auth.login", severity="info",
            subject=("hub", "u", "User"), actor=("user", "usr_0000000000000001", "User"),
            data={"method": "local", "surface": "hub", "ip": "192.0.2.10"})


def test_at04_4_no_high_water_file_is_written_in_enterprise_pg(moved_pg):
    events_repo.reset_high_note_throttle()
    _append_event(moved_pg)
    root = events.EventStore().root
    assert not (root / events_repo.DB_HIGH_NOTE).exists()
    assert not root.exists() or list(root.rglob("*")) == []


def test_at04_4_the_siem_cursor_goes_on_after_a_restart(moved_pg, monkeypatch):
    config.save({"modules": {"enterprise": True}})
    monkeypatch.setattr(siem_config, "_is_root", lambda: False)
    monkeypatch.setattr(siem_pump, "_ensure_worker", lambda: None)
    monkeypatch.setattr(policy, "load_policy", lambda: SIEM_POLICY)
    sent = []       # what the collector took
    monkeypatch.setattr(siem_transport, "_deliver_event", lambda event, cfg: sent.append(event))

    def start():
        """The forwarder's memory as a new process has it."""
        for name, value in (("_retry_at", 0.0), ("_last_anchor", 0.0), ("_since_hint", None), ("_mem_cursor", None),
                            ("_cursor_error", "")):
            monkeypatch.setattr(siem_pump, name, value)

    def write(name):
        events.write("enterprise.policy_changed", {"type": "hub", "id": "enterprise"}, event_sink.HUB,
                     {"setting": name, "state": "saved"})

    event_sink.set_sink(event_sink.StoreSink())
    try:
        start()
        for name in ("a", "b"):
            write(name)
        assert siem._pump() is True
        before = [event["id"] for event in sent]
        sent.clear()
        start()
        for name in ("c", "d"):
            write(name)
        assert siem._pump() is True
    finally:
        event_sink.set_sink(None)
    after = [event["id"] for event in sent]
    assert before and after == list(range(before[-1] + 1, before[-1] + 1 + len(after)))
    assert [event["data"]["setting"] for event in sent if event["kind"] == "enterprise.policy_changed"] == ["c", "d"]
    assert siem.dropped_count() == 0


# ---------------------------------------------------------------- AT04-9


def test_at04_9_the_drill_runs_on_a_converted_hub(moved_pg, pg_role_conn, monkeypatch):
    base = Path(tempfile.mkdtemp(prefix="fkdrill-"))      # the drill's throwaway target
    monkeypatch.setenv("FK_DRILL_TMP", str(base))
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    try:
        _seed_basic_state(pg_role_conn("sw_owner"))
        _append_event(moved_pg)     # the drill samples the audit trail
        admin = pg_role_conn("postgres", autocommit=True)

        def epoch():
            return admin.execute("SELECT epoch FROM sw_meta.datastore_singleton").fetchone()[0]

        before = epoch()
        result = drill.run_drill()
        assert result.ok, result.reason
        assert epoch() > before and dm.read_mode().record.epoch == epoch()
        assert admin.execute("SELECT ok FROM ops.drill_result").fetchall() == [(True,)]
        assert list(base.iterdir()) == []
        assert "refused" in restore.steps.destination_refusal()      # a live restore stays refused
    finally:
        shutil.rmtree(base, ignore_errors=True)
