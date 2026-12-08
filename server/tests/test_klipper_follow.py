"""The Klipper compatibility listener follows the printer registry: a new printer is admitted when the listener is on,
offered the listener when it is off, and a removed printer leaves the policy."""
import os
import socket
import types

import pytest

from spoolwarden import apply, config, helper as setup_helper, moonraker_takeover as takeover
from spoolwarden.bridge import registry
from spoolwarden.bridge.registry import Printer
from spoolwarden.enterprise import rbac
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.helper import dispatch, ops_printers, protocol

LAN_CFG = {"inventory_backend": "native", "web": {"lan": ["192.168.50.0/24"]}}    # a native Hub whose local network holds the test printers
ON_CFG = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18"]}}    # the same Hub with the listener on for one printer


def _klipper(pid, host):
    return Printer(pid, name=pid, family="klipper", host=host, configured=True)


@pytest.fixture
def hub(monkeypatch):
    """A Hub with nothing real behind it: the applied actions, the saved settings, the registry and a root user."""
    seen = types.SimpleNamespace(actions=[], saved=[], raw=dict(ON_CFG), printers={}, names={})
    monkeypatch.setattr(apply, "execute", lambda actions: seen.actions.extend(actions))
    monkeypatch.setattr(config, "load", lambda: dict(seen.raw))
    monkeypatch.setattr(config, "load_raw", lambda: dict(seen.raw))
    monkeypatch.setattr(config, "save", lambda cfg: (seen.saved.append(cfg), seen.raw.clear(), seen.raw.update(cfg)))
    monkeypatch.setattr(registry, "load", lambda: seen.printers)
    monkeypatch.setattr(takeover, "_port_holder", lambda: "free")
    monkeypatch.setattr(takeover, "_hub_url", lambda ip: f"http://192.168.50.2:{takeover.PORT}")
    monkeypatch.setattr(takeover, "_api_clients", lambda: types.SimpleNamespace(clients=(), bind=None, allow_entries=lambda: ()))
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    real = socket.getaddrinfo

    def lookup(host, port, *args, **kw):
        if host not in seen.names:
            return real(host, port, *args, **kw) if host == "127.0.0.1" else (_ for _ in ()).throw(socket.gaierror("no such host"))
        return [(2, 1, 6, "", (ip, port)) for ip in seen.names[host]]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    takeover.take_notes()
    return seen


def _admitted(hub):
    """The printer addresses of the last policy the listener was given."""
    return hub.saved[-1]["native_moonraker"]["clients"]


def test_a_new_printer_is_admitted_when_the_listener_is_on(hub):
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    takeover.follow_registration(added=True, printer_id="b")
    assert _admitted(hub) == ["192.168.50.18", "192.168.50.19"]
    kinds = [(a.kind, a.arg) for a in hub.actions]
    dropin = next(a[1] for k, a in kinds if k == "install_file" and a[0] == takeover.DROPIN)
    assert "IPAddressAllow=192.168.50.18/32 192.168.50.19/32" in dropin
    assert ("enable", takeover.UNIT) in kinds
    notes = takeover.take_notes()
    assert any("admits this printer" in n for n in notes) and any("set: [" in n for n in notes)


def test_a_printer_that_does_not_resolve_to_one_private_address_is_named_and_registration_goes_on(hub):
    hub.names = {"a.test": ["192.168.50.18"], "far.test": ["8.8.8.8"], "twice.test": ["192.168.50.20", "192.168.50.21"]}
    hub.printers = {"a": _klipper("a", "a.test"), "far": _klipper("far", "far.test"), "twice": _klipper("twice", "twice.test"),
                    "gone": _klipper("gone", "gone.test")}
    for pid, why in (("far", "private network"), ("twice", "more than one address"), ("gone", "could not be found")):
        takeover.follow_registration(added=True, printer_id=pid)
        notes = " ".join(takeover.take_notes())
        assert f"{pid} is not admitted" in notes and why in notes
    assert hub.saved == [] and hub.actions == []


def test_a_new_printer_gets_the_offer_when_the_listener_is_off(hub):
    hub.raw = dict(LAN_CFG)
    hub.names = {"a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test")}
    takeover.follow_registration(added=True, printer_id="a")
    assert hub.saved == [] and hub.actions == []
    assert takeover.take_notes() == [f"This printer can report its filament use to this Hub. To switch that on, run: {takeover.FOLLOW_COMMAND}"]
    takeover.follow_registration(added=False, printer_id="a")       # a removal with the listener off says nothing
    assert takeover.take_notes() == []


def test_a_removed_printer_leaves_the_policy_and_the_drop_in(hub):
    hub.raw = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18", "192.168.50.19"]}}
    hub.names = {"b.test": ["192.168.50.19"]}
    hub.printers = {"b": _klipper("b", "b.test")}        # "a" was removed from the registry
    takeover.follow_registration(added=False, printer_id="a")
    assert _admitted(hub) == ["192.168.50.19"]
    dropin = next(a.arg[1] for a in hub.actions if a.kind == "install_file" and a.arg[0] == takeover.DROPIN)
    assert "192.168.50.18" not in dropin and "IPAddressAllow=192.168.50.19/32" in dropin


def test_removing_a_printer_that_was_never_admitted_changes_nothing(hub):
    hub.names = {"a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test")}
    takeover.follow_registration(added=False, printer_id="other")
    assert hub.saved == [] and hub.actions == [] and takeover.take_notes() == []


def test_removing_the_last_printer_switches_the_printer_policy_off(hub):
    hub.printers = {}
    takeover.follow_registration(added=False, printer_id="a")
    assert "native_moonraker" not in hub.raw
    assert ("disable", takeover.UNIT) in [(a.kind, a.arg) for a in hub.actions]
    assert takeover.take_notes() == ["The last Klipper printer is gone, so the Klipper compatibility listener keeps no printer."]


def test_a_listener_that_cannot_follow_never_fails_the_registration(hub, monkeypatch):
    hub.names = {"a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test")}

    def broken(actions):
        raise apply.ApplyError("unit did not start")

    monkeypatch.setattr(apply, "execute", broken)
    takeover.follow_registration(added=True, printer_id="a")
    assert takeover.FOLLOW_COMMAND in " ".join(takeover.take_notes())


def _through_the_helper(monkeypatch):
    """The Hub is not root: its registration asks the helper, whose op runs here; returns the requests it was sent."""
    sent = []        # every request the Hub sent the helper

    def transport(req):
        sent.append(req)
        try:
            return {"ok": True, "status": 200, **ops_printers._klipper_listener(protocol.normalise(req))}
        except protocol.Refused as e:
            return {"ok": False, "status": e.status, "error": e.message}

    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    helper_client.set_transport(transport)
    return sent


@pytest.fixture(autouse=True)
def _no_helper_left_behind():
    yield
    helper_client.set_transport(None)


def test_without_root_the_hub_asks_the_helper_for_that_printer_only(hub, monkeypatch):
    sent = _through_the_helper(monkeypatch)
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    takeover.follow_registration(added=True, printer_id="b")
    assert sent == [{"op": "klipper_listener", "id": "b", "change": "add"}]
    assert _admitted(hub) == ["192.168.50.18", "192.168.50.19"] and any("admits this printer" in n for n in takeover.take_notes())
    hub.printers = {"a": hub.printers["a"]}
    takeover.follow_registration(added=False, printer_id="b")
    assert sent[-1] == {"op": "klipper_listener", "id": "b", "change": "remove"} and _admitted(hub) == ["192.168.50.18"]


def test_with_the_listener_off_the_helper_is_not_asked_and_the_offer_comes_back(hub, monkeypatch):
    sent = _through_the_helper(monkeypatch)
    hub.raw = dict(LAN_CFG)
    hub.printers = {"a": _klipper("a", "a.test")}
    takeover.follow_registration(added=True, printer_id="a")
    assert sent == [] and takeover.FOLLOW_COMMAND in " ".join(takeover.take_notes())
    reply = ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "add"})       # the op says the same
    assert reply == {"notes": [f"This printer can report its filament use to this Hub. To switch that on, run: {takeover.FOLLOW_COMMAND}"]}
    assert hub.saved == [] and hub.actions == []


def test_a_helper_that_is_not_there_leaves_the_command_in_the_note(hub, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    helper_client.set_transport(lambda req: (_ for _ in ()).throw(OSError("no socket")))
    hub.names = {"a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test")}
    takeover.follow_registration(added=True, printer_id="a")
    assert hub.saved == [] and takeover.FOLLOW_COMMAND in " ".join(takeover.take_notes())


def test_the_op_takes_an_id_and_never_an_address(hub):
    for field in ("address", "host", "ip", "clients"):
        with pytest.raises(protocol.Refused) as refused:
            protocol.normalise({"op": "klipper_listener", "id": "a", "change": "add", field: "192.168.50.99"})
        assert refused.value.status == 400 and field in refused.value.message
    assert set(dispatch._SCHEMAS["klipper_listener"]) == {"id", "change"}
    assert "klipper_listener" in setup_helper.NO_CODE_OPS and "klipper_listener" in setup_helper.LOCKED_OPS


def test_the_op_refuses_an_unknown_id_a_printer_that_is_not_klipper_and_a_bad_change(hub):
    hub.names = {"a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test"), "bambu": Printer("bambu", ip="192.168.50.99", configured=True)}
    for pid in ("nobody", "bambu"):
        with pytest.raises(protocol.Refused) as refused:
            ops_printers._klipper_listener({"op": "klipper_listener", "id": pid, "change": "add"})
        assert refused.value.status == 404
    for req in ({"change": "add"}, {"id": "a"}, {"id": "a", "change": "toggle"}):
        with pytest.raises(protocol.Refused) as refused:
            ops_printers._klipper_listener({"op": "klipper_listener", **req})
        assert refused.value.status == 400
    assert hub.saved == [] and hub.actions == []


def test_the_op_reads_the_address_from_the_registry_not_from_the_caller(hub):
    hub.names = {"a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test")}
    ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "add"})
    assert _admitted(hub) == ["192.168.50.18"]


def test_the_registration_roles_are_the_ones_that_may_change_the_listener(monkeypatch):
    needed = rbac.route_permission("POST", "/api/printers")      # what registering a printer needs, checked before any helper call
    assert needed == ("printers.manage", rbac.RW) == rbac.route_permission("DELETE", "/api/printers/near")
    assert dispatch._ACCESS_RULES["klipper_listener"].min_role == needed[0]
    viewer = rbac._role_perms(rbac.DEVICE_ROLES["device-ha"])      # a role that reads printers but may not register one
    paired = rbac._role_perms(rbac.DEVICE_ROLES["device"])
    assert viewer["printers.manage"] < needed[1] <= paired["printers.manage"]


def test_registering_and_forgetting_a_klipper_printer_tells_the_listener(monkeypatch):
    calls = []        # what the registry told the listener: added or removed, and which printer
    monkeypatch.setattr(takeover, "follow_registration", lambda *, added, printer_id=None: calls.append((added, printer_id)))
    printer = registry.add_klipper("Voron follow", "voron-follow.example.com", 7125)
    registry.remove(printer.serial)
    assert calls == [(True, printer.serial), (False, printer.serial)]


def test_the_follow_command_admits_every_registered_printer_that_qualifies(hub, monkeypatch, capsys):
    from spoolwarden.cli import cmd_inventory, context

    monkeypatch.setattr(context, "_require_root", lambda: True)
    hub.names = {"a.test": ["192.168.50.18"], "far.test": ["8.8.8.8"]}
    hub.printers = {"a": _klipper("a", "a.test"), "far": _klipper("far", "far.test")}
    rc = cmd_inventory.cmd_klipper_compat(types.SimpleNamespace(follow=True, pending=False, yes=True))
    out = capsys.readouterr()
    assert rc == 0 and _admitted(hub) == ["192.168.50.18"]
    assert "far is not admitted" in out.out + out.err
