"""A tag reader admitted by its address only looks up (W01-HOME), against the real listener and a policy file written by
the real writers: it changes nothing unless a registered Klipper printer is proven to have its address, its own entry
of the client list says read and write, or the switch `inventory_reader_only` is off."""
from __future__ import annotations

from contextlib import closing
import json
import socket
import sqlite3
import threading
import time
import types

import pytest
from starlette.testclient import TestClient

from spoolwarden import apply, config, hub_view, inventory_api_clients as clients, moonraker_takeover as takeover, status
from spoolwarden.api import routes_inventory
from spoolwarden.bridge import registry
from spoolwarden.bridge.registry import Printer
from spoolwarden.inventory_database import NativeInventory, import_inventory
from spoolwarden.native_inventory_service import READER_REFUSAL, create_app
from spoolwarden.setup_console import inventory_state
from test_port_owner import _function, _node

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


# ---------- what Checks and the web app say (D369.3) ----------

ALONE = f"Tag readers at {READER} can look up tags and change nothing"  # the note of a reader that shares nothing
LISTED = f"{READER} may change spools, because it is listed as a read-and-write client"  # its own client entry
REFUSED = "Usage reports of shared are refused: the Hub has not confirmed its address"  # a printer without a proof


@pytest.fixture
def checks(hub, monkeypatch):
    """`hub` with the listener on and nothing else to say; returns the tag reader rows of Checks by key."""
    hub.api = clients.EMPTY     # the client list Checks reads
    on = types.SimpleNamespace(on=True, armed=True, port_holder="listener", port_reason="", printer_edits=False,
                               clients=(OTHER, READER), api_clients=0)
    monkeypatch.setattr(takeover, "state", lambda cfg: on)
    monkeypatch.setattr(clients, "load", lambda *a, **k: hub.api)
    monkeypatch.setattr(status, "configured_client", lambda *a, **k: types.SimpleNamespace(ping=lambda: "1"))
    for name in ("printers_pending", "old_data", "failed_usage"):
        monkeypatch.setattr(inventory_state, name, lambda *a: [])
    monkeypatch.setattr(inventory_state, "fail_closed", lambda cfg: None)
    monkeypatch.setattr(status, "not_sent_rows", lambda: iter(()))
    monkeypatch.setattr(status, "station_save_rows", lambda: iter(()))

    def rows(every=False):
        got = status.inventory_rows(config.load(), frozenset({"server"}))
        return {r.key: r for r in got if every or r.key.startswith("printers.tag-readers")}

    return rows


def _said(rows):
    return {key: (row.state, row.text) for key, row in rows.items()}


def test_checks_names_a_reader_alone(hub, checks):
    _apply(hub)
    assert _said(checks()) == {"printers.tag-readers": (status.INFO, ALONE)}


@pytest.mark.parametrize("edits", [True, False])
def test_checks_names_the_printer_that_shares_the_readers_address(hub, checks, edits):
    hub.printers["shared"] = _printer("shared", "shared.test")
    hub.raw["inventory_printer_edits"] = edits
    _apply(hub)
    what = "report usage and edit spools" if edits else "report usage"
    assert _said(checks()) == {"printers.tag-readers-shared": (status.INFO, (
        f"The tag reader at {READER} shares it with shared, so it can {what} like the printer; "
        "the certificate setup in docs/klipper.md separates them"))}


def test_checks_says_when_the_switch_is_off(hub, checks):
    hub.raw["inventory_reader_only"] = False
    hub.printers["shared"] = _printer("shared", "shared.test")
    _apply(hub)
    assert _said(checks()) == {"printers.tag-readers": (
        status.INFO, f"Tag readers at {READER} may change spools: Tag readers only look up tags is off")}


def test_checks_names_a_reader_with_its_own_read_write_entry(hub, checks):
    hub.api = clients.ClientList(clients.BIND, (clients.Client(READER, "Reader", "read-write"),))
    _apply(hub)
    hub.printers["shared"] = _printer("shared", "shared.test")     # not proven, but its entry lets the address write
    assert _said(checks()) == {"printers.tag-readers": (status.INFO, LISTED)}


def test_a_network_entry_is_not_the_readers_own(hub, checks):
    hub.api = clients.ClientList(clients.BIND, (clients.Client("192.168.50.0/24", "Room", "read-write"),))
    _apply(hub)
    assert _said(checks()) == {"printers.tag-readers": (status.INFO, ALONE)}


def test_checks_says_that_a_printers_reports_are_refused(hub, checks):
    _apply(hub)
    hub.printers["shared"] = _printer("shared", "shared.test")     # registered, the policy file not written again
    rows = checks()
    assert _said(rows) == {"printers.tag-readers": (status.INFO, ALONE), "printers.tag-readers-refused": (status.FAIL, REFUSED)}
    assert rows["printers.tag-readers-refused"].fix == "sudo spoolwarden features apply"
    _apply(hub)      # the fix
    assert list(checks()) == ["printers.tag-readers-shared"]


@pytest.mark.parametrize("answer", ["none", "hangs"])
def test_a_name_that_is_not_answered_is_no_row_and_costs_the_wait_at_most(hub, checks, monkeypatch, answer):
    assert takeover.READER_LOOKUP_WAIT == 4.0
    _apply(hub)
    hub.printers.update(silent=_printer("silent", "silent.test"), shared=_printer("shared", "shared.test"))
    held = threading.Event()
    found = socket.getaddrinfo

    def lookup(host, port, *args, **kw):
        if host == "silent.test" and answer == "hangs":
            held.wait(30)
        return found(host, port, *args, **kw)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(takeover, "READER_LOOKUP_WAIT", 0.5)
    start = time.monotonic()
    rows = checks()
    held.set()
    assert time.monotonic() - start < 5
    assert rows["printers.tag-readers-refused"].text == REFUSED      # the printer that answered is still named


def test_without_a_reader_checks_says_nothing_and_looks_nothing_up(hub, checks, monkeypatch):
    hub.raw["native_moonraker"] = {"bind": "0.0.0.0", "clients": [OTHER]}
    _apply(hub)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("looked a name up"))
    monkeypatch.setattr(clients, "load", lambda *a, **k: pytest.fail("read the client list"))
    monkeypatch.setattr(takeover, "_read_policy_file", lambda *a: pytest.fail("read the policy file"))
    rows = checks(every=True)
    assert "printers.klipper-port" in rows and not any("tag-reader" in key for key in rows)
    assert "reader_only" not in routes_inventory._listener(config.load())


def test_a_part_that_cannot_be_read_is_no_row(hub, checks, monkeypatch):
    _apply(hub)

    def broken(*a, **k):
        raise clients.ClientsError("broken")

    monkeypatch.setattr(clients, "load", broken)
    assert list(checks(every=True)) == ["hub.inventory", "printers.klipper-port"]


def test_the_hub_view_carries_the_rows_as_note_and_look(hub, checks, monkeypatch):
    _apply(hub)
    hub.printers["shared"] = Printer("shared", name="Voron", family="klipper", host="shared.test", port=7125, configured=True)
    rows = list(checks().values())
    monkeypatch.setattr(status, "collect", lambda *a, **k: rows)
    got = hub_view.checks(config.load())
    assert [(r["group"], r["state"]) for r in got] == [("Printers", "note"), ("Printers", "look")]
    assert got[0]["text"] == ALONE.replace(READER, "<hidden>")      # the app views hide every address
    assert got[1]["text"] == REFUSED.replace("shared", "Voron")
    assert got[1]["fix"] == "sudo spoolwarden features apply"


@pytest.mark.parametrize("on", [True, False])
def test_the_web_apps_listener_state_has_the_switch(hub, checks, on):
    hub.raw["inventory_reader_only"] = on
    assert routes_inventory._listener(config.load())["reader_only"] is on


def test_the_web_app_says_the_switch_only_with_a_reader(tmp_path):
    out = _node(tmp_path, """
const ft = (key) => key, handoff = () => "", note = (kind, text) => kind + ":" + text;
const h = (tag, props, ...kids) => kids.join(""), group = (title, ...kids) => kids.join("|");
""" + _function("web/static/app-inventory.js", "klipperBlock") + """
const show = (extra) => klipperBlock({ listener: { on: true, port_holder: "listener", ...extra } });
console.log(JSON.stringify([show({ reader_only: true }), show({ reader_only: false }), show({})]));
""")
    assert "inv_klipper_readers_only" in out[0] and "inv_klipper_readers_open" in out[1]
    assert "inv_klipper_readers" not in out[2]
