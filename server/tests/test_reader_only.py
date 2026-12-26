"""A tag reader admitted by its address only looks up (W01-HOME), against the real listener and a policy file written by
the real writers: it changes nothing unless a registered Klipper printer is proven to have its address, its own entry
of the client list says read and write, or the switch `inventory_reader_only` is off."""
from __future__ import annotations

from contextlib import closing
import json
import socket
import sqlite3
import types

import pytest
from starlette.testclient import TestClient

from spoolwarden import apply, config, inventory_api_clients as clients, moonraker_takeover as takeover
from spoolwarden.bridge import registry
from spoolwarden.bridge.registry import Printer
from spoolwarden.inventory_database import NativeInventory, import_inventory
from spoolwarden.native_inventory_service import READER_REFUSAL, create_app

READER = "192.168.50.19"  # the address the policy lists as a tag reader
OTHER = "192.168.50.18"  # a plain Klipper printer beside it
MOVED = "192.168.50.20"  # where the reader's printer moves to
OLD = f"http://print-hub.home.arpa:{takeover.PORT}"  # the address stock Moonraker calls
API = "/api/v1"  # the base of the routes it calls there
TAG = "aa:bb:cc:dd"  # the tag linked to spool 7
SPEC = {"bind": "0.0.0.0", "clients": [OTHER, READER], "nfc_readers": [READER]}  # the settings of a Hub moved by 0.7.x
USE = ("PUT", f"{API}/spool/7/use", {"use_length": 100})  # Moonraker's usage report
WRITES = (USE, ("PATCH", f"{API}/spool/7", {"location": "Elsewhere"}), ("POST", f"{API}/spool", {"filament_id": 2}),
          ("POST", f"{API}/filament", {"diameter": 1.75, "density": 1.24}), ("DELETE", f"{API}/spool/7", None),
          ("PUT", f"{API}/spool/7/measure", {"weight": 500}))  # everything that would change stock


@pytest.fixture
def hub(monkeypatch, tmp_path):
    """A native Hub with a tag reader's address: the policy file is real, the registry and the look-ups are the test's."""
    seen = types.SimpleNamespace(raw={}, printers={}, names={}, policy=tmp_path / "policy.json", db=tmp_path / "inventory.db")
    with closing(sqlite3.connect(seen.db)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 2, "diameter": 1.75, "density": 1.24}],
                         spools=[{"id": 7, "filament": {"id": 2}, "used_weight": 0}])
        NativeInventory(db).update_spool(7, {"extra": {"nfc_id": json.dumps(TAG)}})

    def execute(actions):
        for action in actions:
            if action.kind == "install_file" and action.arg[0] == str(seen.policy):
                seen.policy.write_text(action.arg[1], encoding="utf-8")

    def lookup(host, port, *args, **kw):
        if host not in seen.names:
            raise socket.gaierror("no such host")
        return [(2, 1, 6, "", (ip, port)) for ip in seen.names[host]]

    monkeypatch.setattr(takeover, "POLICY", seen.policy)
    monkeypatch.setattr(apply, "execute", execute)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(registry, "load", lambda: seen.printers)
    monkeypatch.setattr(registry, "peek", lambda: seen.printers)
    monkeypatch.setattr(config, "load", lambda: dict(seen.raw))
    monkeypatch.setattr(config, "load_raw", lambda: dict(seen.raw))
    monkeypatch.setattr(config, "save", lambda cfg: (seen.raw.clear(), seen.raw.update(cfg)))
    monkeypatch.setattr(takeover, "_look", lambda: takeover.PortLook("listener"))
    monkeypatch.setattr(takeover, "_hub_url", lambda ip: f"http://192.168.50.2:{takeover.PORT}")
    monkeypatch.setattr(takeover, "_api_clients", lambda: clients.EMPTY)
    seen.raw.update(inventory_backend="native", web={"lan": ["192.168.50.0/24"]}, native_moonraker=dict(SPEC))
    seen.names.update({"other.test": [OTHER], "shared.test": [READER], "moved.test": [MOVED]})
    seen.printers.update(other=_printer("other", "other.test"))
    return seen


def _printer(pid, host, port=7125):
    return Printer(pid, name=pid, family="klipper", host=host, port=port, configured=True)


def _apply(hub):
    """The listener's part of an apply: the closed policy, then the armed one."""
    install, start = takeover.listener_actions(config.load(), clients.EMPTY)
    apply.execute(install)
    apply.execute(start)


def _app(hub, *entries):
    file = hub.db.with_name(clients.FILE_NAME)
    file.write_bytes(clients.dump(clients.ClientList(clients.BIND, entries)))
    return create_app(hub.db, legacy_policy=hub.policy, printer_edits=True, api_clients=file)


def _reader(app):
    return TestClient(app, base_url=OLD, client=(READER, 1234))


def _send(client, method, path, body):
    return client.request(method, path, **({} if body is None else {"json": body}))


def _stored(hub):
    """Stock, links and history as the database holds them."""
    with closing(sqlite3.connect(hub.db)) as db:
        return list(db.iterdump())


def _used(hub):
    with closing(sqlite3.connect(hub.db)) as db:
        return NativeInventory(db).get_spool(7)["used_weight"]


def _refused(hub, client):
    before = _stored(hub)
    for method, path, body in WRITES:
        answer = _send(client, method, path, body)
        assert (answer.status_code, answer.json()) == (403, {"message": READER_REFUSAL}), (method, path)
    assert _stored(hub) == before


def _file(hub):
    return json.loads(hub.policy.read_text(encoding="utf-8"))


@pytest.mark.parametrize("entries", [(), (clients.Client("192.168.50.0/24", "Room", "read-write"),),
                                     (clients.Client(READER, "Reader", "read"),)], ids=["alone", "network", "read-entry"])
def test_a_reader_alone_reads_and_looks_up_and_changes_nothing(hub, entries):
    _apply(hub)
    assert _file(hub)["reader_printers"] == {} and "reader_only" not in _file(hub)
    with _reader(_app(hub, *entries)) as reader:
        assert reader.get(f"{API}/nfc/{TAG}").json() == {"id": 7, "filament": {"id": 2}}
        assert reader.get(f"{API}/spool").status_code == 200 and reader.get(f"{API}/spool/7").status_code == 200
        assert reader.head(f"{API}/spool/7").status_code == 200
        _refused(hub, reader)


def test_its_own_read_write_entry_still_writes(hub):
    _apply(hub)
    with _reader(_app(hub, clients.Client(READER, "Reader", "read-write"))) as reader:
        assert _send(reader, *USE).status_code == 200
        assert reader.patch(f"{API}/spool/7", json={"location": "Shelf"}).status_code == 200
    assert _used(hub) > 0


def test_a_printer_at_the_readers_address_keeps_its_rights_also_while_its_name_is_not_found(hub):
    hub.printers["shared"] = _printer("shared", "shared.test")
    _apply(hub)
    assert list(_file(hub)["reader_printers"]) == [READER]
    with _reader(_app(hub)) as reader:
        assert _send(reader, *USE).status_code == 200
        assert reader.patch(f"{API}/spool/7", json={"location": "Shelf"}).status_code == 200
        del hub.names["shared.test"]
        _apply(hub)
        assert _send(reader, *USE).status_code == 200


def test_a_name_with_a_second_address_proves_nothing(hub):
    hub.printers["shared"] = _printer("shared", "shared.test")
    hub.names["shared.test"] = [READER, MOVED]
    _apply(hub)
    assert _file(hub)["reader_printers"] == {}


@pytest.mark.parametrize("change", ["removed", "moved", "port"])
def test_the_proof_ends_with_the_printers_entry(hub, change):
    hub.printers["shared"] = _printer("shared", "shared.test")
    _apply(hub)
    with _reader(_app(hub)) as reader:
        assert _send(reader, *USE).status_code == 200
        if change == "removed":
            del hub.printers["shared"]
        elif change == "moved":
            hub.printers["shared"] = _printer("shared", "moved.test")
        else:       # another entry under the same id, whose name is not found now: the old proof is not its own
            hub.printers["shared"] = _printer("shared", "shared.test", port=7126)
            del hub.names["shared.test"]
        takeover.follow_printers(config.load(), [("shared", change != "removed")])
        assert READER in config.load()["native_moonraker"]["clients"]
        _refused(hub, reader)
        hub.names["shared.test"] = [READER]
        hub.printers["shared"] = _printer("shared", "shared.test")
        takeover.follow_printers(config.load(), [("shared", True)])
        assert _send(reader, *USE).status_code == 200


@pytest.mark.parametrize("entries,call", [((), USE), ((), ("PATCH", f"{API}/spool/7", {"location": "Elsewhere"})),
                                          ((clients.Client(OTHER, "Tool", "read-write"),), USE)],
                         ids=["use", "edit", "as-client"])
def test_a_right_taken_away_while_the_body_arrives_writes_nothing(hub, entries, call):
    hub.printers["shared"] = _printer("shared", "shared.test")
    _apply(hub)
    method, path, body = call
    peer = OTHER if entries else READER
    sent = []

    def slow():
        if entries:     # a listed client writes by its own entry; what stops it meanwhile is a policy no longer armed
            hub.policy.write_text(json.dumps({**_file(hub), "armed": False}), encoding="utf-8")
        else:
            del hub.printers["shared"]
            takeover.follow_printers(config.load(), [("shared", False)])
        sent.append(True)
        yield json.dumps(body).encode()

    app = _app(hub, *entries)
    before = _stored(hub)
    with TestClient(app, base_url=OLD, client=(peer, 1234)) as client:
        answer = client.request(method, path, content=slow(), headers={"content-type": "application/json"})
    assert sent and answer.status_code == (503 if entries else 403) and _stored(hub) == before


@pytest.mark.parametrize("extra,status", [
    ({}, 403),      # the file as 0.8.2 writes it
    ({"reader_printers": [READER]}, 503), ({"reader_printers": {READER: True}}, 503),
    ({"reader_printers": {READER: ""}}, 503), ({"reader_only": 0}, 503), ({"reader_only": "false"}, 503),
])
def test_a_file_without_a_sound_proof_never_gives_more_than_the_limit(hub, extra, status):
    hub.policy.write_text(json.dumps({"armed": True, **extra, **SPEC}), encoding="utf-8")
    before = _stored(hub)
    with _reader(_app(hub)) as reader:
        assert _send(reader, *USE).status_code == status
    assert _stored(hub) == before


@pytest.mark.parametrize("stored", ["off", 0, None, True])
def test_a_switch_that_is_not_the_bool_false_is_on(hub, stored):
    hub.raw["inventory_reader_only"] = stored
    _apply(hub)
    assert "reader_only" not in _file(hub)
    with _reader(_app(hub)) as reader:
        assert _send(reader, *USE).status_code == 403


def test_switched_off_the_reader_has_a_printers_rights(hub):
    hub.raw["inventory_reader_only"] = False
    _apply(hub)
    assert _file(hub)["reader_only"] is False
    with _reader(_app(hub)) as reader:
        assert _send(reader, *USE).status_code == 200
        assert reader.patch(f"{API}/spool/7", json={"location": "Shelf"}).status_code == 200
        hub.raw["inventory_reader_only"] = True
        assert takeover.reader_switch_differs(config.load())
        apply.execute([takeover.printer_edits_action(config.load())])
        assert not takeover.reader_switch_differs(config.load())
        _refused(hub, reader)


def test_without_a_reader_the_policy_file_is_as_before_and_nothing_is_looked_up(hub, monkeypatch):
    hub.raw["native_moonraker"] = {"bind": "0.0.0.0", "clients": [OTHER]}
    hub.raw["inventory_reader_only"] = False
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("looked a name up"))
    _apply(hub)
    assert hub.policy.read_text(encoding="utf-8") == (
        f'{{"armed": true, "bind": "0.0.0.0", "clients": ["{OTHER}"], "printer_edits": true}}\n')
    assert not takeover.reader_switch_differs(config.load())


def test_the_settings_keep_the_shape_the_release_before_reads(hub):
    hub.printers["shared"] = _printer("shared", "shared.test")
    takeover.follow_printers(config.load(), [("shared", True)])
    takeover.enable(config.load(), ["shared", "other"], write_printer_config=False)
    saved = config.load()["native_moonraker"]
    assert set(saved) == {"bind", "clients", "nfc_readers"} and takeover.Policy.parse(saved).config() == saved
    assert list(_file(hub)["reader_printers"]) == [READER]
