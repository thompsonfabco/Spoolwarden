"""DB-D229A-INFLIGHT: a write that was admitted on a v1 store is refused when the store's version changed before the write
took its lock, and nothing is stored."""
import inspect
import json
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

import pytest
import uvicorn
from starlette.testclient import TestClient

from spoolwarden import inventory_api_clients as clients, labels, moonraker_takeover
from spoolwarden.inventory import admin
from spoolwarden.inventory.sqlite_repository import SqliteRepository
from spoolwarden.inventory_client import InventoryClient, InventoryError
from spoolwarden.inventory_database import NativeInventory, import_inventory
from spoolwarden.native_inventory_service import create_app
from test_native_inventory_service import EDIT

REFUSAL = "expected a migrated inventory database"  # what the refusal of a store with another version says
NEWER = 2147483647  # a version no release uses, standing for a newer inventory format
# Every write operation of NativeInventory, by name.
WRITES = {
    "create_vendor": lambda inventory: inventory.create_vendor({"name": "New"}),
    "create_filament": lambda inventory: inventory.create_filament({"vendor_id": 101, "material": "PETG"}),
    "create_spool": lambda inventory: inventory.create_spool({"filament_id": 102}),
    "save_spool_once": lambda inventory: inventory.save_spool_once({"filament_id": 102}, save="a" * 64, number=0, digest="b" * 64),
    "update_vendor": lambda inventory: inventory.update_vendor(101, {"name": "Changed"}),
    "update_filament": lambda inventory: inventory.update_filament(102, {"material": "ABS"}),
    "update_spool": lambda inventory: inventory.update_spool(1, {"location": "changed"}),
    "delete_vendor": lambda inventory: inventory.delete_vendor(201),
    "delete_filament": lambda inventory: inventory.delete_filament(202),
    "archive_spool": lambda inventory: inventory.archive_spool(1),
    "measure": lambda inventory: inventory.measure(1, 50),
    "record_usage": lambda inventory: inventory.record_usage(1, 8),
}


def _store(path):
    """A v1 store with spool 1 of filament 102 of vendor 101 and an unused vendor and filament."""
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[{"id": 101, "name": "Demo"}, {"id": 201, "name": "Unused"}],
                         filaments=[{"id": 102, "vendor_id": 101, "material": "PLA"}, {"id": 202, "material": "PLA"}],
                         spools=[{"id": 1, "filament_id": 102, "location": "original", "initial_weight": 100}])


def _contents(path):
    """The version and every row, read through a new connection."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return (db.execute("PRAGMA user_version").fetchone()[0],
                {table: db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
                 for table in ("vendor", "filament", "spool")})


def _change_version(path, finish="commit"):
    """Another process starts a format change and commits it or rolls it back."""
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as peer:
        peer.execute("BEGIN IMMEDIATE")
        peer.execute(f"PRAGMA user_version={NEWER}")
        peer.execute(finish)


def _service(tmp_path, path, compat):
    """The service's application and the test client options of a local caller or of a listed client."""
    if not compat:
        return create_app(path), {"base_url": "http://localhost"}
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"bind": "0.0.0.0", "clients": ["192.168.50.18"], "nfc_readers": ["192.168.50.18"],
                                  "armed": True}))
    peers = clients.ClientList("0.0.0.0", (clients.Client("192.168.50.21", "Label tool", "read-write"),))
    return (create_app(path, legacy_policy=policy, api_clients=lambda: peers),
            {"base_url": f"http://print-hub.home.arpa:{moonraker_takeover.PORT}", "client": ("192.168.50.21", 50000)})


@contextmanager
def _hub_client(path):
    """The Hub's inventory client, connected to the real service on a loopback port."""
    server = uvicorn.Server(uvicorn.Config(create_app(path), host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    try:
        yield InventoryClient(f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}")
    finally:
        server.should_exit = True
        thread.join(20)


@pytest.mark.parametrize("name", WRITES)
def test_every_write_is_refused_after_a_version_change(tmp_path, name):
    path = tmp_path / "inventory.db"
    _store(path)
    _, before = _contents(path)
    with closing(sqlite3.connect(path)) as db:
        inventory = NativeInventory(db)
        _change_version(path)
        with pytest.raises(InventoryError, match=REFUSAL) as refused:
            WRITES[name](inventory)
        assert refused.value.status == 503
        assert not db.in_transaction        # the refused write released its lock
    assert _contents(path) == (NEWER, before)


PG_ONLY_WRITES = {"end_save_intent"}  # PostgreSQL-only write on NativeInventory (SqliteRepository has no end_intent)


def test_the_list_above_holds_every_write():
    writers = {name for name, member in inspect.getmembers(NativeInventory, inspect.isfunction)
               if not name.startswith("_") and ("write" in member.__code__.co_names
                                                or "_delete_unused" in member.__code__.co_names)}
    assert writers == set(WRITES) | PG_ONLY_WRITES


@pytest.mark.parametrize("name", WRITES)
def test_every_write_still_works_after_a_rolled_back_version_change(tmp_path, name):
    path = tmp_path / "inventory.db"
    _store(path)
    _, before = _contents(path)
    with closing(sqlite3.connect(path)) as db:
        inventory = NativeInventory(db)
        _change_version(path, "rollback")
        WRITES[name](inventory)
    version, after = _contents(path)
    assert version == 1 and after != before


def test_import_does_not_lower_the_version_of_a_newer_store_without_tables(tmp_path):
    path = tmp_path / "inventory.db"
    _change_version(path)
    with closing(sqlite3.connect(path)) as db:
        with pytest.raises(ValueError, match="empty"):
            import_inventory(db, vendors=[], filaments=[], spools=[])
        assert db.execute("PRAGMA user_version").fetchone() == (NEWER,)
        assert not db.execute("SELECT name FROM sqlite_schema").fetchall()


@pytest.mark.parametrize("compat", [False, True], ids=["normal", "compatible"])
@pytest.mark.parametrize("finish", ["rollback", "commit"])
def test_http_write_in_flight_during_a_version_change(tmp_path, compat, finish):
    """One PATCH through the real service, stopped between the version check on opening the store and the write lock."""
    path = tmp_path / "inventory.db"
    _store(path)
    _, before = _contents(path)
    app, options = _service(tmp_path, path, compat)
    write = SqliteRepository.write.__wrapped__
    lines, first = inspect.getsourcelines(write)
    begin = first + next(i for i, line in enumerate(lines) if "BEGIN IMMEDIATE" in line)     # the line that takes the lock
    stops = []

    def trace(frame, event, _):
        if frame.f_code is not write.__code__:
            return None
        if event == "line" and frame.f_lineno == begin:
            owner = frame.f_locals["self"]
            caller = frame.f_back       # up to the NativeInventory whose operation opened this transaction
            while caller and not isinstance(caller.f_locals.get("self"), NativeInventory):
                caller = caller.f_back
            reached = caller.f_locals["self"].compat if caller else None    # which API's inventory wrote
            stops.append((reached, owner.db.in_transaction))
            _change_version(path, finish)
        return trace

    previous = threading.gettrace()
    threading.settrace(trace)
    try:
        with TestClient(app, **options) as client:
            response = client.patch(EDIT, json={"location": "changed"})
    finally:
        threading.settrace(previous)
    assert stops == [(compat, False)]
    version, after = _contents(path)
    if finish == "commit":
        assert (response.status_code, response.json()) == (503, {"message": REFUSAL})
        assert (version, after) == (NEWER, before)
    else:
        assert response.status_code == 200 and response.json()["location"] == "changed"
        assert version == 1 and json.loads(after["spool"][0][2])["location"] == "changed"


@pytest.mark.parametrize("compat", [False, True], ids=["normal", "compatible"])
def test_http_requests_to_a_newer_store_answer_503(tmp_path, compat):
    path = tmp_path / "inventory.db"
    _store(path)
    _change_version(path)
    before = _contents(path)
    app, options = _service(tmp_path, path, compat)
    with TestClient(app, **options) as client:
        answers = [client.get(EDIT), client.patch(EDIT, json={"location": "changed"}),
                   client.put(EDIT + "/use", json={"use_weight": 8})]
    assert [(answer.status_code, answer.json()) for answer in answers] == [(503, {"message": REFUSAL})] * 3
    assert _contents(path) == before


def test_tag_lookup_in_a_newer_store_does_not_blame_the_tag(tmp_path):
    path = tmp_path / "inventory.db"
    _store(path)
    _change_version(path)
    app, options = _service(tmp_path, path, True)
    with TestClient(app, **{**options, "client": ("192.168.50.18", 50000)}) as client:
        answer = client.get(EDIT.replace("spool/1", "nfc/AA:BB:CC:DD"))
    assert (answer.status_code, answer.json()) == (503, {"message": REFUSAL})


def test_hub_shows_a_newer_store_as_a_server_fault(tmp_path):
    """Through the Hub's own client: a label is not "no such spool" and a custom field is not "bad field"."""
    path = tmp_path / "inventory.db"
    _store(path)
    _change_version(path)
    with _hub_client(path) as hub:
        with pytest.raises(labels.LabelError) as label:
            labels.fetch(hub, 1)
        assert (label.value.status, label.value.message) == (502, labels.TEXT_INVENTORY_DOWN)
        with pytest.raises(InventoryError) as field:
            admin.set_field(hub, "spool", "shelf", {"name": "Shelf", "field_type": "text"})
        assert field.value.status == 503
