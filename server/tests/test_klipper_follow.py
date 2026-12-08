"""The Klipper compatibility listener follows the printer registry: a new printer is admitted when the listener is on,
offered the listener when it is off, and a removed printer leaves the policy."""
import os
import socket
import subprocess
import types

import pytest
from test_setup_page import CODE, env  # noqa: F401

from spoolwarden import apply, config, helper as setup_helper, moonraker_takeover as takeover
from spoolwarden.bridge import registry
from spoolwarden.bridge.registry import Printer
from spoolwarden.enterprise import rbac
from spoolwarden.enterprise.auth import helper_client
from spoolwarden import trusted
from spoolwarden.helper import access as helper_access, dispatch, ops_printers, protocol

LAN_CFG = {"inventory_backend": "native", "web": {"lan": ["192.168.50.0/24"]}}    # a native Hub whose local network holds the test printers
ON_CFG = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18"]}}    # the same Hub with the listener on for one printer


def _klipper(pid, host):
    return Printer(pid, name=pid, family="klipper", host=host, configured=True)


class FakeSystemd:
    """systemd as the listener's restart sees it: a transient timer by name (one at a time) and an immediate restart."""

    def __init__(self):
        self.scheduled = []     # the units whose restart a timer was made for
        self.restarted = 0      # immediate restarts
        self.pending = False    # a timer waits
        self.running = False    # the timer's own restart is running: no timer, no waiting one
        self.after_s = None     # the wait asked for

    def run(self, cmd, **kw):
        out = ""
        if cmd[0] == "systemd-run":
            if self.pending or self.running:
                return subprocess.CompletedProcess(cmd, 1, "", "already exists")
            self.pending = True
            self.scheduled.append(cmd[-1])
            self.after_s = int(next(c for c in cmd if c.startswith("--on-active=")).split("=")[1].rstrip("s"))
        elif cmd[:2] == ["systemctl", "is-active"]:
            out = "active
" if self.pending else "inactive
"
        elif cmd[:2] == ["systemctl", "restart"]:
            self.restarted += 1
        return subprocess.CompletedProcess(cmd, 0, out, "")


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
    seen.systemd = FakeSystemd()
    monkeypatch.setattr(takeover, "subprocess", types.SimpleNamespace(**{**vars(subprocess), "run": seen.systemd.run}))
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
    assert ("install_unit", takeover.UNIT) in kinds and hub.systemd.scheduled == [takeover.UNIT]       # the restart is held, not run here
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
    _one_printer(hub)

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


PROOF = {"code": CODE, "client": "192.168.50.5"}       # what a console route holds: the setup code, from this computer


@pytest.fixture(autouse=True)
def _no_helper_left_behind():
    yield
    helper_client.set_transport(None)


def test_without_root_the_hub_asks_the_helper_for_that_printer_only(hub, monkeypatch):
    sent = _through_the_helper(monkeypatch)
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    with takeover.registering(PROOF):
        takeover.follow_registration(added=True, printer_id="b")
    assert sent == [{"op": "klipper_listener", "id": "b", "change": "add", "code": CODE, "client": "192.168.50.5"}]
    assert _admitted(hub) == ["192.168.50.18", "192.168.50.19"] and any("admits this printer" in n for n in takeover.take_notes())
    hub.printers = {"a": hub.printers["a"]}
    with takeover.registering(PROOF):
        takeover.follow_registration(added=False, printer_id="b")
    assert sent[-1]["change"] == "remove" and sent[-1]["id"] == "b" and _admitted(hub) == ["192.168.50.18"]


def test_with_the_listener_off_the_helper_is_not_asked_and_the_offer_comes_back(hub, monkeypatch):
    sent = _through_the_helper(monkeypatch)
    hub.raw = dict(LAN_CFG)
    hub.printers = {"a": _klipper("a", "a.test")}
    with takeover.registering(PROOF):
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
    with takeover.registering(PROOF):
        takeover.follow_registration(added=True, printer_id="a")
    assert hub.saved == [] and takeover.FOLLOW_COMMAND in " ".join(takeover.take_notes())


def test_the_op_takes_an_id_and_never_an_address(hub):
    for field in ("address", "host", "ip", "clients"):
        with pytest.raises(protocol.Refused) as refused:
            protocol.normalise({"op": "klipper_listener", "id": "a", "change": "add", field: "192.168.50.99"})
        assert refused.value.status == 400 and field in refused.value.message
    assert set(dispatch._SCHEMAS["klipper_listener"]) == {"id", "change"}
    assert "klipper_listener" not in setup_helper.NO_CODE_OPS and "klipper_listener" not in dispatch.BASE_NO_CODE_OPS
    assert "klipper_listener" in setup_helper.LOCKED_OPS and "klipper_listener" in helper_access._ENTERPRISE_OP_PERMS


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
    _one_printer(hub)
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
    monkeypatch.setattr(takeover, "follow_registration", lambda *, added, printer_id=None, moved=False: calls.append((added, printer_id)))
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


def _ask(**proof):
    """The op as a request to the helper, with whatever proof the caller holds."""
    return setup_helper.handle({"op": "klipper_listener", "id": "a", "change": "add", "client": "192.168.50.5", **proof})


def _one_printer(hub, host="192.168.50.18"):
    """One registered printer at `host` that the listener (on, for a stale address) does not admit yet."""
    hub.names = {"a.test": [host]}
    hub.printers = {"a": _klipper("a", "a.test")}
    hub.raw = dict(LAN_CFG, native_moonraker={"bind": "0.0.0.0", "clients": ["192.168.50.99"]})


@pytest.mark.parametrize("proof", [{}, {"code": "00000000"}, {"enterprise_session": "a-paired-device-token"},
                                   {"code": "00000000", "enterprise_session": "a-paired-device-token"}])
def test_the_op_is_denied_without_the_code_a_trusted_computer_or_an_enterprise_session(env, hub, proof, monkeypatch):  # noqa: F811
    """No proof, a wrong code and a device token (a paired phone has no right here) change nothing."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)       # the helper's own files are written as its test user
    _one_printer(hub)
    reply = _ask(**proof)
    assert reply["ok"] is False and reply["status"] in (401, 403)
    assert hub.saved == [] and hub.actions == []


def test_the_op_is_done_for_the_setup_code_and_for_a_trusted_computers_code(env, hub, monkeypatch):  # noqa: F811
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    _one_printer(hub)
    assert _ask(code=CODE)["ok"] is True
    assert _admitted(hub) == ["192.168.50.18"]       # the stale 192.168.50.99 left in the same write
    _one_printer(hub, "192.168.50.19")
    added = trusted.add("bench pc", "192.168.50.5")
    reply = _ask(code=trusted.PREFIX + added[1])
    assert reply["ok"] is True and _admitted(hub) == ["192.168.50.19"]


def test_the_op_is_done_for_an_enterprise_session_that_may_manage_printers(env, hub, monkeypatch):  # noqa: F811
    """A signed-in session (sealed, with the printers right) stands in for the code; one without the right does not."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    _one_printer(hub)
    row = types.SimpleNamespace(role_id="admin", restrictions=None, sealed=True, session_id="s1", user_id="u1", username="owner")
    allowed = []        # the (function, level) the role was asked for
    monkeypatch.setattr(helper_access, "_is_enterprise_request", lambda: True)
    monkeypatch.setattr(helper_access, "_pg_get_toggles", lambda: {"multiuser_login": True, "rbac": True})
    monkeypatch.setattr(helper_access, "_pg_setup_code_fallback_effective", lambda toggles: False)
    monkeypatch.setattr(helper_access, "_validate_helper_session", lambda tok, renew_seal=False: row if tok == "the-session" else None)
    monkeypatch.setattr(helper_access, "_pg_role_allows", lambda role, key, level: allowed.append((key, level)) or role == "admin")
    for name in ("_own_account_violation", "_manage_floor_violation", "_arm_recheck", "_touch_seal", "_set_caller"):
        monkeypatch.setattr(helper_access, name, lambda *a, **k: None)
    monkeypatch.setattr(helper_access, "_enterprise_requires_admin", lambda *a, **k: False)
    monkeypatch.setattr(helper_access, "_fresh_or_code", lambda *a, **k: True)
    assert _ask(enterprise_session="the-session")["ok"] is True and _admitted(hub) == ["192.168.50.18"]
    assert allowed and allowed[-1] == ("printers.manage", rbac.RW)
    assert _ask(enterprise_session="an-expired-session")["ok"] is False
    row.role_id = "viewer"
    assert _ask(enterprise_session="the-session")["status"] == 403


def test_a_paired_device_registration_hands_over_to_the_console_and_leaves_the_policy_alone(hub, monkeypatch):
    """The base Hub: the app has no proof, so the printer is registered, the listener is not changed, nothing is asked of
    the helper, and the answer names the console's Klipper screen and the command line."""
    from spoolwarden import hub_view

    sent = _through_the_helper(monkeypatch)
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    with takeover.registering(None):
        takeover.follow_registration(added=True, printer_id="b")
    notes = " ".join(takeover.take_notes())
    assert takeover.FOLLOW_COMMAND in notes and "Hub console" in notes
    assert takeover.take_handoff() == hub_view.CONSOLE_SCREENS["klipper"] and takeover.take_handoff() is None
    assert sent == [] and hub.saved == [] and hub.actions == []


def test_moving_a_printer_with_the_listener_off_offers_nothing_but_adding_one_does(hub):
    hub.raw = dict(LAN_CFG)
    hub.names = {"a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test")}
    with takeover.registering(None):
        takeover.follow_registration(added=True, printer_id="a", moved=True)
    assert takeover.take_notes() == [] and takeover.take_handoff() is None
    takeover.follow_registration(added=True, printer_id="a")
    assert takeover.FOLLOW_COMMAND in " ".join(takeover.take_notes())


def test_a_burst_of_changes_admits_every_printer_and_schedules_one_restart(hub):
    """The policy is written every time; only the restart is coalesced: the second change finds the first one's timer."""
    hub.raw = dict(LAN_CFG, native_moonraker={"bind": "0.0.0.0", "clients": ["192.168.50.99"]})
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    first = ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "add"})
    second = ops_printers._klipper_listener({"op": "klipper_listener", "id": "b", "change": "add"})
    assert first["notes"] and second["notes"] and len(hub.saved) == 2       # no refusal: both are written
    assert _admitted(hub) == ["192.168.50.18", "192.168.50.19"]
    dropin = [a.arg[1] for a in hub.actions if a.kind == "install_file" and a.arg[0] == takeover.DROPIN]
    assert "IPAddressAllow=192.168.50.18/32 192.168.50.19/32" in dropin[-1]
    assert hub.systemd.scheduled == [takeover.UNIT] and hub.systemd.restarted == 0       # one restart, held by systemd, 3 s out
    assert hub.systemd.after_s == takeover.RESTART_DELAY_S == 3
    assert not [n for n in first["notes"] + second["notes"] if "did not follow" in n or "try again" in n]


def test_a_single_change_schedules_one_restart_and_a_pending_restart_outlives_the_helper(hub):
    _one_printer(hub)
    ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "add"})
    # the helper process ends here: the timer is systemd's, not the helper's
    assert hub.systemd.scheduled == [takeover.UNIT] and hub.systemd.pending and hub.systemd.restarted == 0
    assert any(a.kind == "install_file" and a.arg[0] == str(takeover.POLICY) and '"armed": true' in a.arg[1] for a in hub.actions)


def test_a_change_while_the_restart_is_running_restarts_again_at_once(hub):
    """The timer is gone and its restart may have read the older policy: this change restarts the listener itself."""
    _one_printer(hub)
    hub.systemd.running = True
    ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "add"})
    assert hub.systemd.scheduled == [] and hub.systemd.restarted == 1


def test_changing_a_printers_address_swaps_the_old_address_for_the_new_one_in_one_write(hub):
    hub.raw = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18", "192.168.50.30"]}}
    hub.names = {"a.test": ["192.168.50.19"], "c.test": ["192.168.50.30"]}
    hub.printers = {"a": _klipper("a", "a.test"), "c": _klipper("c", "c.test")}       # "a" was at 192.168.50.18
    takeover.follow_registration(added=True, printer_id="a")
    assert len(hub.saved) == 1 and _admitted(hub) == ["192.168.50.19", "192.168.50.30"]
    dropin = [a.arg[1] for a in hub.actions if a.kind == "install_file" and a.arg[0] == takeover.DROPIN]
    assert len(dropin) == 1 and "192.168.50.18" not in dropin[0] and "192.168.50.19/32" in dropin[0]


def test_registry_changes_tell_the_listener_once_per_registration(monkeypatch):
    """A scan-found printer going into use (configure_klipper), a moved printer (set_address) and a forgotten one each
    follow; a registration that does several changes follows once, at the end."""
    calls = []      # (added, printer id) of every follow
    real = takeover.follow_registration
    monkeypatch.setattr(takeover, "follow_registration", lambda *, added, printer_id=None, moved=False: calls.append((added, printer_id)))
    found = registry.detected_klipper("scan-follow.example.com", 7125, "Found")
    assert calls == []      # only found: not in use, nothing to follow
    registry.configure_klipper(found.serial, "Found")
    assert calls == [(True, found.serial)]
    registry.set_address(found.serial, "moved-follow.example.com", 7125)
    assert calls[-1] == (True, found.serial) and len(calls) == 2
    other = registry.detected_klipper("scan2-follow.example.com", 7125, "Other")
    registry.set_address(other.serial, "moved2-follow.example.com", 7125)       # not in use: nothing follows
    assert len(calls) == 2
    monkeypatch.setattr(takeover, "follow_registration", real)
    seen = []       # what reached the follow at the end of one registration: (printer id, added)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(config, "load", lambda: dict(ON_CFG))
    monkeypatch.setattr(takeover, "follow_printer", lambda cfg, pid, *, added, offer=True: seen.append((pid, added)) or [])
    with takeover.registering(PROOF):
        registry.configure_klipper(other.serial, "Other")
        registry.set_address(other.serial, "third-follow.example.com", 7125)
    assert seen == [(other.serial, True)]
