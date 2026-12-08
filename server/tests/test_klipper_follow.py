"""The Klipper compatibility listener follows the printer registry: a new printer is admitted when the listener is on,
offered the listener when it is off, and a removed printer leaves the policy."""
import os
import socket
import types

import pytest

from spoolwarden import apply, config, moonraker_takeover as takeover
from spoolwarden.bridge import registry
from spoolwarden.bridge.registry import Printer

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
    takeover.follow_registration(added=True)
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
    takeover.follow_registration(added=True)
    assert _admitted(hub) == ["192.168.50.18"]
    notes = " ".join(takeover.take_notes())
    for name, why in (("far", "private network"), ("twice", "more than one address"), ("gone", "could not be found")):
        assert f"{name} is not admitted" in notes and why in notes


def test_a_new_printer_gets_the_offer_when_the_listener_is_off(hub):
    hub.raw = dict(LAN_CFG)
    hub.names = {"a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test")}
    takeover.follow_registration(added=True)
    assert hub.saved == [] and hub.actions == []
    assert takeover.take_notes() == [f"This printer can report its filament use to this Hub. To switch that on, run: {takeover.FOLLOW_COMMAND}"]
    takeover.follow_registration(added=False)       # a removal with the listener off says nothing
    assert takeover.take_notes() == []


def test_a_removed_printer_leaves_the_policy_and_the_drop_in(hub):
    hub.raw = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18", "192.168.50.19"]}}
    hub.names = {"b.test": ["192.168.50.19"]}
    hub.printers = {"b": _klipper("b", "b.test")}        # "a" was removed from the registry
    takeover.follow_registration(added=False)
    assert _admitted(hub) == ["192.168.50.19"]
    dropin = next(a.arg[1] for a in hub.actions if a.kind == "install_file" and a.arg[0] == takeover.DROPIN)
    assert "192.168.50.18" not in dropin and "IPAddressAllow=192.168.50.19/32" in dropin


def test_removing_the_last_printer_switches_the_printer_policy_off(hub):
    hub.printers = {}
    takeover.follow_registration(added=False)
    assert "native_moonraker" not in hub.raw
    assert ("disable", takeover.UNIT) in [(a.kind, a.arg) for a in hub.actions]
    assert takeover.take_notes() == ["The last Klipper printer is gone, so the Klipper compatibility listener keeps no printer."]


def test_without_root_the_note_names_the_command_and_nothing_is_changed(hub, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    hub.names = {"a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test")}
    takeover.follow_registration(added=True)
    assert hub.saved == [] and hub.actions == []
    assert takeover.FOLLOW_COMMAND in " ".join(takeover.take_notes())


def test_a_listener_that_cannot_follow_never_fails_the_registration(hub, monkeypatch):
    hub.names = {"a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test")}

    def broken(actions):
        raise apply.ApplyError("unit did not start")

    monkeypatch.setattr(apply, "execute", broken)
    takeover.follow_registration(added=True)
    assert takeover.FOLLOW_COMMAND in " ".join(takeover.take_notes())


def test_registering_and_forgetting_a_klipper_printer_tells_the_listener(monkeypatch):
    calls = []        # what the registry told the listener: added or removed
    monkeypatch.setattr(takeover, "follow_registration", lambda *, added: calls.append(added))
    printer = registry.add_klipper("Voron follow", "voron-follow.example.com", 7125)
    registry.remove(printer.serial)
    assert calls == [True, False]


def test_the_follow_command_admits_every_registered_printer_that_qualifies(hub, monkeypatch, capsys):
    from spoolwarden.cli import cmd_inventory, context

    monkeypatch.setattr(context, "_require_root", lambda: True)
    hub.names = {"a.test": ["192.168.50.18"], "far.test": ["8.8.8.8"]}
    hub.printers = {"a": _klipper("a", "a.test"), "far": _klipper("far", "far.test")}
    rc = cmd_inventory.cmd_klipper_compat(types.SimpleNamespace(follow=True, pending=False, yes=True))
    out = capsys.readouterr()
    assert rc == 0 and _admitted(hub) == ["192.168.50.18"]
    assert "far is not admitted" in out.out + out.err
