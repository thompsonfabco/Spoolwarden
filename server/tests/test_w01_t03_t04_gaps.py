"""DB-01 acceptance points that held but had no test: AT03-2, -6, -9, -10 and AT04-4, -9."""
from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import inspect
import json
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import psycopg
import pytest
import sw_leftovers
import sw_pg
import uvicorn
from psycopg import sql
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg  # noqa: F401
from spoolwarden import config, datastore_mode as dm, event_sink, events, inventory_api_clients, inventory_backends
from spoolwarden import readiness
from spoolwarden import moonraker_takeover as takeover
from spoolwarden import native_inventory_service as nis
from spoolwarden.bridge import last_print
from spoolwarden.enterprise import policy, siem
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.siem import config as siem_config, pump as siem_pump, transport as siem_transport
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.enterprise.store import drill, restore
from spoolwarden.enterprise.store.inventory_repo import PostgresStoreProvider
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.enterprise.store.restore.models import write_dump_manifest
from spoolwarden.import_adapters import core
from spoolwarden.inventory import import_rows, observations
from spoolwarden.inventory.sqlite_repository import SqliteObservations
from test_enterprise_pg_drill import _seed_basic_state
from test_w01_t03_5 import Away
from test_w01_t03_9 import _bambu, _report, _sql, source  # noqa: F401

mode_record = pytest.mark.skipif(dm.windows(), reason="the Windows Hub has no mode record")  # its other modes: Linux

# every inventory operation the service's dispatch decides on (test_at03_6_* checks the list against the service)
OPERATIONS = [
    ("GET", "health"), ("GET", "info"), ("GET", "spool"), ("GET", "spool/1"), ("POST", "spool"), ("PATCH", "spool/1"),
    ("DELETE", "spool/1"), ("PUT", "spool/1/use"), ("GET", "filament"), ("GET", "filament/1"), ("POST", "filament"),
    ("PATCH", "filament/1"), ("DELETE", "filament/1"), ("GET", "vendor"), ("POST", "vendor"), ("PATCH", "vendor/1"),
    ("DELETE", "vendor/1"), ("GET", "location"), ("GET", "material"), ("GET", "lot-number"), ("GET", "field/spool"),
    ("POST", "field/spool/x"), ("GET", "setting/currency"), ("POST", "setting/currency"),
    ("POST", "setting/number_reuse"),
    ("GET", "export/spools"), ("GET", "export/filaments"), ("GET", "spool/save?save=" + "a" * 64),
    ("GET", "spool/intent?pending=true"), ("GET", "usage"), ("GET", "nfc/04AABBCC"),
    ("POST", "observations/tare"), ("POST", "observations/ratings"), ("POST", "spool/save"), ("POST", "spool/intent"),
    ("POST", "usage"), ("GET", "usage/marker?printer=a"), ("GET", "usage/printers"), ("GET", "usage/receipt?key=a"),
]
# what a listed client may ask of the printer listener, which chooses its routes on its own
LISTENER_OPERATIONS = [
    ("GET", "health"), ("GET", "info"), ("GET", "location"), ("GET", "material"), ("GET", "lot-number"),
    ("GET", "spool"), ("POST", "spool"), ("GET", "spool/1"), ("PATCH", "spool/1"), ("DELETE", "spool/1"),
    ("PUT", "spool/1/use"), ("PUT", "spool/1/measure"), ("GET", "filament"), ("POST", "filament"),
    ("GET", "filament/1"), ("PATCH", "filament/1"), ("DELETE", "filament/1"), ("GET", "vendor"), ("POST", "vendor"),
    ("GET", "vendor/1"), ("PATCH", "vendor/1"), ("DELETE", "vendor/1"), ("GET", "field/spool"),
    ("POST", "field/spool/x"), ("GET", "setting/currency"), ("POST", "setting/currency"),
]
METHODS = ("GET", "POST", "PATCH", "PUT", "DELETE")     # what the services' catch-all routes take
# the functions of the service that choose a route from the path of a request: of the 7913 app, then of the listener
DISPATCHERS = ("dispatch", "route", "usage_route", "meta_operation", "observation")
LISTENER_DISPATCHERS = ("endpoint", "client_endpoint", "client_route", "client_dispatch", "client_meta")     # the listener's
# what a printer address may ask of the listener, the printer-edits switch on: every other request is refused
PRINTER_OPERATIONS = {
    ("GET", "health"), ("GET", "info"), ("GET", "spool"), ("GET", "filament"), ("GET", "vendor"),
    ("GET", "field/spool"), ("GET", "setting/currency"), ("GET", "spool/1"), ("PUT", "spool/1/use"),
    PRINTER_EDIT := ("PATCH", "spool/1"),
}
BAD_ID = "the id must be a whole number"       # how a word in the place of a record's id is refused (422)
NEW_ROUTE = "add the route to {} with the answer it gives in an outage"    # what a failing route test asks for
PRINTER, WRITER = "192.168.77.10", "192.168.77.20"    # a printer (and tag reader) and a listed client of the listener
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


def _route_words(dispatchers):
    """What these functions compare a request's path with: (whole paths, single words, the functions found)."""
    paths, words, seen = set(), set(), set()     # "usage/marker" from `operation == [...]`; "tare" from another one
    for function in ast.walk(ast.parse(inspect.getsource(nis))):
        if not (isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and function.name in dispatchers):
            continue
        seen.add(function.name)
        for node in ast.walk(function):
            if isinstance(node, ast.Dict) and function.name == "observation":       # kind -> handler
                words.update(key.value for key in node.keys)
            if not isinstance(node, ast.Compare):
                continue
            if ast.unparse(node.left).startswith("client_route("):    # compares its answer, not the request's path
                continue
            names = {name.id for name in ast.walk(node) if isinstance(name, ast.Name)}
            if not {"operation", "kind", "first"} & names:
                continue
            right = node.comparators[0]
            found = [c.value for c in ast.walk(node) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
            for name in names:      # a tuple of route words held by the module, such as LOOKUP_ROUTES
                held = getattr(nis, name, None)
                if isinstance(held, tuple):
                    words.update(held)
            if isinstance(node.left, ast.Name) and node.left.id == "operation" and isinstance(right, ast.List):
                paths.add("/".join(found))
            else:
                words.update(found)
    return paths, words, seen


def _unlisted(operations, dispatchers, table):
    """Fail when these functions choose a path or a word that the list of operations does not have."""
    listed = {path.split("?")[0] for _, path in operations}     # the listed paths without their query
    paths, words, seen = _route_words(dispatchers)
    assert seen == set(dispatchers), "a dispatcher was renamed or removed: correct DISPATCHERS"
    assert paths - listed == set(), NEW_ROUTE.format(table)
    assert words - {word for path in listed for word in path.split("/")} == set(), NEW_ROUTE.format(table)
    return paths, words


def test_at03_6_the_list_of_operations_covers_the_services_own_routes(tmp_path, inventory_api):
    provider = PostgresStoreProvider()
    try:
        app = nis.create_app(tmp_path / "inventory.db", provider=provider)
    finally:
        provider.close()
    catch_all = inventory_api + "{operation:path}"      # the one route behind which the dispatch chooses
    assert {route.path for route in app.routes} == {inventory_api + "spool", catch_all, "/ready"}, \
        NEW_ROUTE.format("OPERATIONS")
    (methods,) = [route.methods for route in app.routes if route.path == catch_all]
    assert methods - {"HEAD"} == set(METHODS) == {method for method, _ in OPERATIONS}
    paths, words = _unlisted(OPERATIONS, DISPATCHERS, "OPERATIONS")
    assert {"usage/marker", "spool/save"} <= paths and {"tare", "currency"} <= words    # the reading still finds them


def _seed_records(client, inventory_api):
    """One vendor, filament and spool, each with id 1: a route that looks its record up first then finds it, and
    cannot pass for unknown by answering 404 for a missing one."""
    for kind, body in (("vendor", {"name": "v"}),
                       ("filament", {"name": "f", "vendor_id": 1, "material": "PLA", "density": 1.24,
                                     "diameter": 1.75, "weight": 1000}),
                       ("spool", {"filament_id": 1})):
        made = client.post(inventory_api + kind, json=body)
        assert made.status_code == 200 and made.json()["id"] == 1, (kind, made.status_code, made.text[:90])
        assert [row["id"] for row in client.get(inventory_api + kind).json()] == [1], kind


def _refused(answer):
    """Whether the answer is that of a request no route takes."""
    return answer.status_code in (403, 404, 405) or (answer.status_code == 422 and BAD_ID in answer.text)


def _stopped_at_the_gate(method, path, answer):
    """Whether a printer address was turned away before any route saw its request: a read is answered as an unknown
    path (403 for the tag route), a write is not allowed from there. A 405 means the request went past the gate."""
    if method == "GET" and not path.startswith("nfc/"):    # the tag route's 404 is an unknown tag: it was looked up
        return _refused(answer) and answer.status_code != 405
    return answer.status_code == 403


def test_at03_6_no_method_is_served_that_the_list_does_not_have(moved_pg, tmp_path, inventory_api):
    listed = {(method, path.split("?")[0]) for method, path in OPERATIONS}
    asked = {path.split("?")[0]: path for _, path in OPERATIONS}     # each path with the query it is listed with
    provider = PostgresStoreProvider()
    served = []      # the methods on listed paths that were not refused as unknown
    try:
        app = nis.create_app(tmp_path / "inventory.db", provider=provider)
        with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
            # the listed paths name record 1: it exists, so a handler that looks it up first cannot answer "unknown"
            for kind, record in (("vendor", {"name": "V"}),
                                 ("filament", {"vendor_id": 1, "density": 1.24, "diameter": 1.75}),
                                 ("spool", {"filament_id": 1})):
                made = client.post(inventory_api + kind, json=record)
                assert made.status_code == 200 and made.json()["id"] == 1, made.text
            for bare, path in asked.items():
                for method in METHODS:
                    if (method, bare) in listed:
                        continue
                    body = None if method in ("GET", "DELETE") else {}
                    answer = client.request(method, inventory_api + path, json=body)
                    if answer.status_code not in (404, 405):     # a 422 means a handler read the body: served
                        served.append((method, path, answer.status_code, answer.text[:90]))
    finally:
        provider.close()
    assert served == [], NEW_ROUTE.format("OPERATIONS")


def test_at03_6_the_list_covers_the_printer_listeners_routes(tmp_path, inventory_api):
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({"bind": "0.0.0.0", "clients": [PRINTER], "armed": True}), encoding="utf-8")
    provider = PostgresStoreProvider()
    try:
        app = nis.create_app(tmp_path / "inventory.db", provider=provider, legacy_policy=policy_file)
    finally:
        provider.close()
    catch_all = inventory_api + "{operation:path}"
    # "/" is the fixed page for a browser: it reads no store, so an outage changes nothing
    assert {route.path for route in app.routes} == {
        *(inventory_api + name for name in ("spool", "filament", "vendor", "nfc/{uid}")), nis.takeover.READY, catch_all,
        "/"}, \
        NEW_ROUTE.format("LISTENER_OPERATIONS")
    (methods,) = [route.methods for route in app.routes if getattr(route, "path", "") == catch_all]
    assert methods - {"HEAD"} == set(METHODS)
    paths, words = _unlisted(LISTENER_OPERATIONS, LISTENER_DISPATCHERS, "LISTENER_OPERATIONS")
    assert "setting/currency" in paths and {"measure", "location"} <= words    # the reading still finds them
    listed = set(LISTENER_OPERATIONS)
    served = {(method, path) for _, path in listed for method in METHODS
              if nis.client_route(method, path.split("/")) == "ok"}
    assert served == listed, NEW_ROUTE.format("LISTENER_OPERATIONS")


@pytest.mark.parametrize("edits", [True, False], ids=["printer-edits-on", "printer-edits-off"])
def test_at03_6_the_listener_answers_no_request_outside_its_lists(moved_pg, tmp_path, inventory_api, edits):
    """Asked over HTTP, so that what `printer_allows` opens and what is answered before `client_route` show too."""
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({"bind": "0.0.0.0", "clients": [PRINTER], "armed": True}), encoding="utf-8")
    clients = inventory_api_clients.ClientList(
        "0.0.0.0", (inventory_api_clients.Client(WRITER, "Label tool", "read-write"),))
    asked = {path.split("?")[0]: path for _, path in OPERATIONS + LISTENER_OPERATIONS}    # each path, with its query
    listed = set(LISTENER_OPERATIONS)     # what the listed client may ask
    provider = PostgresStoreProvider()
    extra = []      # what the listed client was answered outside its list
    served = set()      # what the printer address got past the gate with
    try:
        app = nis.create_app(tmp_path / "inventory.db", provider=provider, legacy_policy=policy_file,
                             api_clients=lambda: clients, printer_edits=lambda: edits)
        writer, printer = (TestClient(app, base_url="http://192.168.1.1", client=(peer, 4000),
                                      raise_server_exceptions=False) for peer in (WRITER, PRINTER))
        _seed_records(writer, inventory_api)
        for bare, path in asked.items():     # the client first: no request of its refused ones changes a record
            for method in METHODS:
                if (method, bare) in listed:
                    continue
                body = None if method in ("GET", "DELETE") else {}
                answer = writer.request(method, inventory_api + path, json=body)
                if not _refused(answer):
                    extra.append((method, path, answer.status_code, answer.text[:90]))
        for bare, path in asked.items():
            for method in METHODS:
                body = None if method in ("GET", "DELETE") else {}
                if not _stopped_at_the_gate(method, bare, printer.request(method, inventory_api + path, json=body)):
                    served.add((method, bare))
    finally:
        provider.close()
    assert extra == [], NEW_ROUTE.format("LISTENER_OPERATIONS")
    assert served == (PRINTER_OPERATIONS if edits else PRINTER_OPERATIONS - {PRINTER_EDIT}), \
        NEW_ROUTE.format("PRINTER_OPERATIONS")


@pytest.mark.parametrize("mode,reason", [
    (None, "inventory_unavailable"), pytest.param(dm.MIGRATING, "migrating", marks=mode_record),
    pytest.param(dm.RECOVERY_REQUIRED, "stale_dataset", marks=mode_record),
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
    policy_file = tmp_path / "policy.json"     # the listener's: one printer, which is also a tag reader
    policy_file.write_text(json.dumps(
        {"bind": "0.0.0.0", "clients": [PRINTER], "nfc_readers": [PRINTER], "armed": True,
         "reader_printers": {PRINTER: "0" * takeover.MARK_LEN}}), encoding="utf-8")    # proven a printer, so it writes
    listener_asks = [(WRITER, method, path) for method, path in LISTENER_OPERATIONS] + [
        (PRINTER, "GET", "nfc/04AABBCC"), (PRINTER, "GET", "spool/1"), (PRINTER, "PUT", "spool/1/use")]
    try:
        app = nis.create_app(tmp_path / "inventory.db", provider=provider)
        with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
            if mode is not None:
                assert client.get(inventory_api + "spool").status_code == 200
                state = dm.ModeState(mode, record=dm.read_mode().record, reason=reason)
                monkeypatch.setattr(dm, "read_mode", lambda path=None: state)
            for method, path in OPERATIONS:
                body = None if method in ("GET", "DELETE") else \
                    ({"use_weight": 1} if path.endswith("/use") else
                     {"authority": "data", "record": {}, "body": {}} if path.startswith("observations/") else
                     {"name": "a"})
                answer = client.request(method, inventory_api + path, json=body)
                got = answer.json().get("reason") if answer.status_code == 503 else None
                if got != reason:
                    wrong.append((method, path, answer.status_code, answer.text[:90]))
        clients = inventory_api_clients.ClientList(
            "0.0.0.0", (inventory_api_clients.Client(WRITER, "Label tool", "read-write"),))
        listener = nis.create_app(tmp_path / "inventory.db", provider=provider, legacy_policy=policy_file,
                                  api_clients=lambda: clients)
        for peer, method, path in listener_asks:
            body = None if method in ("GET", "DELETE") else \
                ({"use_weight": 1} if path.endswith("/use") else
                 '"EUR"' if path == "setting/currency" else {"name": "a"})
            client = TestClient(listener, base_url="http://192.168.1.1", client=(peer, 4000),
                                raise_server_exceptions=False)
            answer = client.request(method, inventory_api + path, json=body)
            got = answer.json().get("reason") if answer.status_code == 503 else None
            if got != reason:
                wrong.append((peer, method, path, answer.status_code, answer.text[:90]))
    finally:
        if mode is not None:
            provider.close()
    assert len(OPERATIONS) == 39 and wrong == []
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
    log = next((found.state / "printers").glob("*/usage"))      # the Bambu printer's
    (log / last_print.FILE).write_text(json.dumps({
        "job": "PLA cube", "plate": "1", **dict.fromkeys(last_print.IDS, "4711"), "settled": True, "print_id": "9" * 32,
        "earlier": [], "unsure": False, "idle": False}), encoding="utf-8")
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
    assert len(tables) == 11 and found == tables


# ---------------------------------------------------------------- AT04-4


def _append_event(stores):
    """One sign-in event, appended as the Hub appends it."""
    with stores["service"].write.task("maintenance") as tx:
        events_repo.append_via_api(
            tx, at=dt.datetime.now(dt.timezone.utc), kind="auth.login", severity="info",
            subject=("hub", "u", "User"), actor=("user", "usr_0000000000000001", "User"),
            data={"method": "local", "surface": "hub", "ip": "192.0.2.10"})


@mode_record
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

    def deliver(event, cfg):
        if event["data"].get("setting") == "refused":       # one event the collector never takes: a counted gap
            raise OSError("refused")
        if event["kind"] != "siem.probe":       # the check after a refusal is no stored event
            sent.append(event)

    monkeypatch.setattr(siem_transport, "_deliver_event", deliver)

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
        for name in ("a", "refused", "b"):
            write(name)
        assert siem._pump() is True
        assert siem.dropped_count() == 1
        before = [event["id"] for event in sent]
        sent.clear()
        start()
        assert siem.dropped_count() == 1        # the count of lost events is read back
        for name in ("c", "d"):
            write(name)
        assert siem._pump() is True
    finally:
        event_sink.set_sink(None)
    after = [event["id"] for event in sent]
    assert before and after == list(range(before[-1] + 1, before[-1] + 1 + len(after)))
    assert [event["data"]["setting"] for event in sent if event["kind"] == "enterprise.policy_changed"] == ["c", "d"]
    assert siem.dropped_count() == 1


# ---------------------------------------------------------------- AT04-9


@mode_record
def test_at04_9_the_drill_runs_on_a_converted_hub(moved_pg, pg_role_conn, tmp_path, monkeypatch):
    top = sw_leftovers.own(tempfile.mkdtemp(prefix="fkdrill-"))   # holds the owner mark; the target must stay empty
    base = top / "t"                                              # the drill's throwaway target
    base.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_DRILL_TMP", str(base))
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

        # the drill must fail on an archive that is not what its manifest records
        dump = tmp_path / "kept.dump"
        manifest = restore.dump_to_file(dump)
        sidecar = restore.manifest_sidecar_path(dump)
        assert drill.run_drill(dump_path=dump).ok       # unaltered, the same archive passes
        passed = epoch()
        whole = dump.read_bytes()
        dump.write_bytes(whole[:-1] + bytes([whole[-1] ^ 1]))       # one damaged byte
        damaged = drill.run_drill(dump_path=dump)
        assert not damaged.ok and "not the one its manifest records" in damaged.reason, damaged.reason
        dump.write_bytes(whole)
        counts = dict(manifest.row_counts)      # the manifest's row count of each table
        counts["identity.app_user"] += 1
        write_dump_manifest(sidecar, dataclasses.replace(manifest, row_counts=counts))
        miscounted = drill.run_drill(dump_path=dump)
        assert not miscounted.ok and "identity.app_user" in miscounted.reason, miscounted.reason
        assert epoch() == passed and list(base.iterdir()) == []
    finally:
        shutil.rmtree(top, ignore_errors=True)


def test_at04_9_the_drill_refuses_a_damaged_archive_on_an_unconverted_hub(pg_db, pg_role_conn, tmp_path, monkeypatch):
    # the part of AT04-9 that a Windows Hub has: its drill restores an archive of its own database
    short = tempfile.mkdtemp(prefix="fkdrill-") if not dm.windows() else sw_pg.pg_data_root("drill", tmp_path)
    top = sw_leftovers.own(short)   # holds the owner mark (none on Windows), so the drill's folder can stay empty
    base = top if dm.windows() else top / "t"
    base.mkdir(exist_ok=True)
    # initdb cannot enter pytest's folders on Windows; a socket path has to be short on Linux
    monkeypatch.setenv("SPOOLWARDEN_DRILL_TMP", str(base))
    try:
        _seed_basic_state(pg_role_conn("sw_owner"))
        dump = tmp_path / "kept.dump"
        with pg_role_conn("sw_backup") as conn:
            restore.dump_to_file(dump, conn=conn)
        assert drill.run_drill(dump_path=dump).ok       # unaltered, the archive passes
        whole = dump.read_bytes()
        dump.write_bytes(whole[:-1] + bytes([whole[-1] ^ 1]))       # one damaged byte
        damaged = drill.run_drill(dump_path=dump)
        assert not damaged.ok and "does not match its manifest" in damaged.reason, damaged.reason
        assert damaged.failures_in_a_row == 1 and list(base.iterdir()) == []
    finally:
        shutil.rmtree(top, ignore_errors=True)
