"""The Klipper compatibility listener follows the printer registry: a new printer is admitted when the listener is on,
offered the listener when it is off, and a removed printer leaves the policy."""
import json
import os
import socket
import threading
import time
import types
from pathlib import Path

import pytest
from test_setup_page import CODE, env  # noqa: F401

from spoolwarden import apply, config, inventory_api_clients, inventory_migration as mig, helper as setup_helper, moonraker_takeover as takeover
from spoolwarden.bridge import registry
from spoolwarden.bridge.registry import Printer
from spoolwarden.cli import printer_menu
from spoolwarden.enterprise import rbac
from spoolwarden.enterprise.auth import helper_client
from spoolwarden import trusted
from spoolwarden.helper import access as helper_access, dispatch, ops_printers, protocol

ONLY_REGISTERED = "The printer list of the Klipper compatibility listener holds only registered printers and NFC readers."    # a forget that left nothing open
LAN_CFG = {"inventory_backend": "native", "web": {"lan": ["192.168.50.0/24"]}}    # a native Hub whose local network holds the test printers
ON_CFG = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18"]}}    # the same Hub with the listener on for one printer
START_JOB = ops_printers._jobs._start_job       # the real one: the fixture puts a stub in its place
POSIX_QUEUE = pytest.mark.skipif(os.name != "posix", reason="the job reads a queue root wrote: root owner and mode checks are POSIX")    # the tests whose job reads the follow queue
needs_fchown = pytest.mark.skipif(not hasattr(os, "fchown"), reason="needs os.fchown: the fixture plays root, and storage gives the file away")    # a root helper's write


def _klipper(pid, host):
    return Printer(pid, name=pid, family="klipper", host=host, configured=True)


@pytest.fixture
def hub(monkeypatch, tmp_path):
    """A Hub with nothing real behind it: the applied actions, the saved settings, the registry and a root user."""
    seen = types.SimpleNamespace(actions=[], saved=[], raw=dict(ON_CFG), printers={}, names={})
    monkeypatch.setattr(apply, "execute", lambda actions: seen.actions.extend(actions))
    monkeypatch.setattr(config, "load", lambda: dict(seen.raw))
    monkeypatch.setattr(config, "load_raw", lambda: dict(seen.raw))
    monkeypatch.setattr(config, "save", lambda cfg: (seen.saved.append(cfg), seen.raw.clear(), seen.raw.update(cfg)))
    monkeypatch.setattr(registry, "load", lambda: seen.printers)
    monkeypatch.setattr(registry, "peek", lambda: seen.printers)
    monkeypatch.setattr(takeover, "_look", lambda: takeover.PortLook("listener"))
    monkeypatch.setattr(takeover, "_hub_url", lambda ip: f"http://192.168.50.2:{takeover.PORT}")
    monkeypatch.setattr(takeover, "_api_clients", lambda: types.SimpleNamespace(clients=(), bind=None, allow_entries=lambda: ()))
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    seen.started = []       # the job starts the op asked for (the job unit is not run here: `_job` runs its work)
    monkeypatch.setattr(ops_printers._jobs, "_no_systemd", lambda: True)
    monkeypatch.setattr(ops_printers._jobs, "_start_job", lambda name, why="", checked=False, running=False: seen.started.append(name))
    monkeypatch.setattr(ops_printers._jobs, "_kick_later", lambda name, queue: None)
    monkeypatch.setattr(mig, "follow_queue_path", lambda: tmp_path / "queue")       # the helper's queue, as its own user here
    monkeypatch.setattr(mig, "ROOT_UID", os.getuid() if hasattr(os, "getuid") else 0)
    monkeypatch.setattr(mig, "FOLLOW_SETTLE_S", 0)

    def write(path, data, mode=0o600, *, owner_root=False):      # as bio.write_file, without the chown to root (this is no root)
        Path(path).write_bytes(data)
        os.chmod(path, mode)

    monkeypatch.setattr(mig.bio, "write_file", write)
    real = socket.getaddrinfo

    def lookup(host, port, *args, **kw):
        if host not in seen.names:
            return real(host, port, *args, **kw) if host == "127.0.0.1" else (_ for _ in ()).throw(socket.gaierror("no such host"))
        return [(2, 1, 6, "", (ip, port)) for ip in seen.names[host]]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    takeover.take_notes()
    return seen


def _job(capsys=None):
    """What the `klipper_compat` job unit does when the helper has started it: drain the queue, as root with the network."""
    return mig.run_pending()


def _op(req):
    """The op as the helper runs it, and then the job it started."""
    reply = ops_printers._klipper_listener({"op": "klipper_listener", **req})
    _job()
    return reply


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
    assert takeover.RESTART_NOTE in notes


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
            reply = {"ok": True, "status": 200, **ops_printers._klipper_listener(protocol.normalise(req))}
            _job()
            return reply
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


@POSIX_QUEUE
def test_without_root_the_hub_asks_the_helper_for_that_printer_only(hub, monkeypatch, tmp_path):
    sent = _through_the_helper(monkeypatch)
    _served(monkeypatch, tmp_path, hub)
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    with takeover.registering(PROOF):
        takeover.follow_registration(added=True, printer_id="b")
    assert sent == [{"op": "klipper_listener", "id": "b", "change": "add", "code": CODE, "client": "192.168.50.5"}]
    assert _admitted(hub) == ["192.168.50.18", "192.168.50.19"] and takeover.FOLLOWING_NOTE in takeover.take_notes()
    hub.printers = {"a": hub.printers["a"]}
    with takeover.registering(PROOF):
        takeover.follow_registration(added=False, printer_id="b")
    assert takeover.take_notes() == [ONLY_REGISTERED]     # a removal answers when its notes are taken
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


@POSIX_QUEUE
def test_the_op_reads_the_address_from_the_registry_not_from_the_caller(hub):
    _one_printer(hub)
    _op({"id": "a", "change": "add"})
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
    reply = setup_helper.handle({"op": "klipper_listener", "id": "a", "change": "add", "client": "192.168.50.5", **proof})
    if reply["ok"]:
        _job()
    return reply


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


@POSIX_QUEUE
def test_the_op_is_done_for_the_setup_code_and_for_a_trusted_computers_code(env, hub, monkeypatch):  # noqa: F811
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    _one_printer(hub)
    assert _ask(code=CODE)["ok"] is True
    assert _admitted(hub) == ["192.168.50.18"]       # the stale 192.168.50.99 left in the same write
    _one_printer(hub, "192.168.50.19")
    added = trusted.add("bench pc", "192.168.50.5")
    reply = _ask(code=trusted.PREFIX + added[1])
    assert reply["ok"] is True and _admitted(hub) == ["192.168.50.19"]


@POSIX_QUEUE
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


@POSIX_QUEUE
def test_a_burst_of_changes_admits_every_printer_with_one_policy_write_and_one_restart(hub):
    """No refusal: every change is queued, and the job that the first one started drains them together."""
    hub.raw = dict(LAN_CFG, native_moonraker={"bind": "0.0.0.0", "clients": ["192.168.50.99"]})
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    first = ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "add"})
    second = ops_printers._klipper_listener({"op": "klipper_listener", "id": "b", "change": "add"})
    assert first["notes"] == second["notes"] == [takeover.FOLLOWING_NOTE] and hub.saved == []       # the helper only queued
    assert hub.started == ["klipper_compat", "klipper_compat"]
    _job()
    assert len(hub.saved) == 1 and _admitted(hub) == ["192.168.50.18", "192.168.50.19"]
    kinds = [(a.kind, a.arg) for a in hub.actions]
    assert kinds.count(("enable", takeover.UNIT)) == 1       # the one restart of the unit
    dropin = [a.arg[1] for a in hub.actions if a.kind == "install_file" and a.arg[0] == takeover.DROPIN]
    assert len(dropin) == 1 and "IPAddressAllow=192.168.50.18/32 192.168.50.19/32" in dropin[0]
    assert mig.take_follow_queue() == []


@POSIX_QUEUE
def test_a_single_change_is_one_restart_and_a_change_queued_before_the_helper_exits_is_not_lost(hub):
    _one_printer(hub)
    ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "add"})
    # the helper process ends here: the change is on disk for the job, not in this process
    assert (mig.follow_queue_path()).read_text(encoding="utf-8") == "add a\n" and hub.saved == []
    _job()
    assert [(a.kind, a.arg) for a in hub.actions].count(("enable", takeover.UNIT)) == 1 and _admitted(hub) == ["192.168.50.18"]
    assert not mig.follow_queue_path().exists()


@POSIX_QUEUE
def test_a_change_queued_while_the_job_works_is_picked_up_by_its_next_read(hub, monkeypatch):
    _one_printer(hub)
    hub.names["b.test"] = ["192.168.50.19"]
    hub.printers["b"] = _klipper("b", "b.test")
    mig.queue_follow("a", "add")
    real = takeover.follow_printers
    rounds = []     # the changes each pass of the job applied

    def pass_(cfg, changes, **kw):
        rounds.append(list(changes))
        if len(rounds) == 1:
            mig.queue_follow("b", "add")        # the second registration arrives during the first pass
        return real(cfg, changes, **kw)

    monkeypatch.setattr(takeover, "follow_printers", pass_)
    _job()
    assert rounds == [[("a", True)], [("b", True)]] and _admitted(hub) == ["192.168.50.18", "192.168.50.19"]


@POSIX_QUEUE
def test_a_printer_registered_by_a_name_is_admitted_though_the_helper_cannot_look_names_up(hub, monkeypatch):
    """The helper has no network: it never resolves; the job does, from the registry."""
    _one_printer(hub)
    looked = []     # the names looked up while the helper's op ran

    def helper_lookup(host, *a, **k):
        looked.append(host)
        raise socket.gaierror("no network here")

    job_lookup = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", helper_lookup)
    ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "add"})
    assert looked == [] and hub.saved == []
    monkeypatch.setattr(socket, "getaddrinfo", job_lookup)
    _job()
    assert _admitted(hub) == ["192.168.50.18"]


@POSIX_QUEUE
def test_a_legacy_nfc_reader_address_stays_when_a_printer_is_added_removed_or_moved(hub):
    hub.raw = dict(LAN_CFG, native_moonraker={"bind": "0.0.0.0", "clients": ["192.168.50.18", "192.168.50.77"], "nfc_readers": ["192.168.50.77"]})
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    _op({"id": "b", "change": "add"})
    assert _admitted(hub) == ["192.168.50.18", "192.168.50.19", "192.168.50.77"]
    assert hub.saved[-1]["native_moonraker"]["nfc_readers"] == ["192.168.50.77"]
    hub.printers = {"a": hub.printers["a"]}
    _op({"id": "b", "change": "remove"})
    assert _admitted(hub) == ["192.168.50.18", "192.168.50.77"]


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


def test_the_follow_queue_lives_where_the_page_helper_can_write(tmp_path, monkeypatch):
    # the helper's unit may write only the settings folder and the backups folder: a queue in the state folder is refused
    monkeypatch.setattr(config, "paths", lambda: types.SimpleNamespace(backups=tmp_path / "bk", state=tmp_path / "st"))
    assert mig.follow_queue_path() == tmp_path / "bk" / "klipper-follow-queue"


def _kick_argv(monkeypatch, tmp_path, returncode=0, stderr=""):
    """The command `_kick_later` ran, with `systemd-run` answering as given."""
    ran = []        # the argv of every command the helper ran
    monkeypatch.setattr(ops_printers._jobs, "_no_systemd", lambda: False)
    monkeypatch.setattr(ops_printers._jobs.subprocess, "run",
                        lambda argv, **kw: (ran.append(argv), types.SimpleNamespace(returncode=returncode, stderr=stderr))[1])
    ops_printers._jobs._kick_later("klipper_compat", tmp_path / "queue")
    return ran[0]


def test_the_second_start_is_collected_so_a_failed_unit_never_blocks_the_next_kick(monkeypatch, tmp_path):
    monkeypatch.setattr("time.time_ns", lambda: 1234567890)  # both requests can arrive on the same clock tick
    argv = _kick_argv(monkeypatch, tmp_path)
    assert argv[0] == "systemd-run" and "--collect" in argv and f"--on-active={ops_printers._jobs.KICK_AFTER_S}s" in argv
    assert argv[-2:] == [str(tmp_path / "queue"), ops_printers._jobs.job_unit("klipper_compat")]
    again = _kick_argv(monkeypatch, tmp_path)
    unit = next(a for a in argv if a.startswith("--unit=spoolwarden-follow-kick"))
    assert unit != next(a for a in again if a.startswith("--unit="))        # a name of its own: never refused as already loaded


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="needs a POSIX shell")
def test_the_second_start_script_exits_0_when_the_queue_is_gone_and_starts_the_job_while_it_is_there(monkeypatch, tmp_path):
    import subprocess
    run = subprocess.run        # the real one: `_kick_argv` replaces it for the helper's call
    argv = _kick_argv(monkeypatch, tmp_path)
    script = argv[argv.index("-c") + 1]
    fake = tmp_path / "bin"       # a `systemctl` that only says it was called, so no real unit is started
    fake.mkdir()
    (fake / "systemctl").write_text(chr(10).join(["#!/bin/sh", 'echo started "$@" >&2', "exit 7", ""]), encoding="utf-8")
    (fake / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    queue = str(tmp_path / "queue")
    gone = run(["/bin/sh", "-c", script, "sh", queue, "the.service"], capture_output=True, text=True, check=False)
    assert gone.returncode == 0 and gone.stderr == ""
    (tmp_path / "queue").write_text("add a" + chr(10), encoding="utf-8")
    here = run(["/bin/sh", "-c", script, "sh", queue, "the.service"], capture_output=True, text=True, check=False)
    assert here.returncode == 7 and "started start --no-block the.service" in here.stderr


def test_a_refused_second_start_is_logged(monkeypatch, tmp_path, caplog):
    import logging
    with caplog.at_level(logging.WARNING):
        _kick_argv(monkeypatch, tmp_path, returncode=1, stderr="Unit spoolwarden-follow-kick.service was already loaded")
    assert "second start of klipper_compat was refused" in caplog.text and "already loaded" in caplog.text


@POSIX_QUEUE
def test_a_stale_id_in_the_batch_is_skipped_with_a_note_and_the_others_are_admitted(hub):
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    mig.queue_follow("ghost", "add")        # added, then removed again before the job read the queue
    mig.queue_follow("b", "add")
    assert _job() == 0
    assert _admitted(hub) == ["192.168.50.18", "192.168.50.19"]
    assert hub.started == [] and not mig.follow_queue_path().exists()


def test_a_stale_id_is_noted(hub):
    _one_printer(hub)
    notes = takeover.follow_printers(dict(hub.raw), [("ghost", True), ("a", True)])
    assert any("not registered any more" in n for n in notes) and any("admits this printer" in n for n in notes)


@POSIX_QUEUE
def test_a_full_queue_refuses_the_next_change_and_cuts_no_line(hub, monkeypatch):
    _one_printer(hub)
    monkeypatch.setattr(mig, "FOLLOW_QUEUE_LINES", 3)
    for _ in range(3):
        mig.queue_follow("a", "add")
    before = mig.follow_queue_path().read_bytes()
    with pytest.raises(mig.MigrationError, match="many changes waiting"):
        mig.queue_follow("a", "remove")
    assert mig.follow_queue_path().read_bytes() == before and before == (b"add a" + bytes([10])) * 3
    with pytest.raises(protocol.Refused) as refused:
        ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "remove"})
    assert refused.value.status == 409 and "many changes waiting" in refused.value.message


@POSIX_QUEUE
def test_a_removal_while_another_printer_cannot_be_found_says_the_address_was_kept_and_names_the_command(hub, capsys):
    """the job keeps the list when it cannot compare every address; it must never report "needed no change"."""
    hub.raw = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18", "192.168.50.19"]}}
    hub.names = {"b.test": ["192.168.50.19"]}       # "c" is switched off with a name that does not resolve now
    hub.printers = {"b": _klipper("b", "b.test"), "c": _klipper("c", "c.local")}       # "a" (192.168.50.18) was removed
    reply = _op({"id": "a", "change": "remove"})
    said = capsys.readouterr().out
    assert hub.saved == []                          # nothing could be dropped safely
    assert "needed no change" not in said
    assert takeover.kept_note(["c"]) in said and takeover.FOLLOW_COMMAND in said
    assert takeover.FOLLOW_COMMAND in reply["notes"][0]     # the helper's first answer does not promise more than the job does


@POSIX_QUEUE
def test_a_removal_with_every_address_known_still_drops_the_address_and_keeps_quiet_about_it(hub, capsys):
    hub.raw = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18", "192.168.50.19"]}}
    hub.names = {"b.test": ["192.168.50.19"]}
    hub.printers = {"b": _klipper("b", "b.test")}
    _op({"id": "a", "change": "remove"})
    assert _admitted(hub) == ["192.168.50.19"] and "could not be reached" not in capsys.readouterr().out


@POSIX_QUEUE
@pytest.mark.parametrize("change, printer", [("add", "a"), ("move", "a"), ("remove", "z")])
def test_every_kind_of_batch_names_the_unreachable_printer_when_the_list_is_kept(hub, capsys, change, printer):
    """add, move (queued as an add of the moved printer) and remove all get the note, naming "c"."""
    hub.raw = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.19", "192.168.50.20"]}}
    hub.names = {"b.test": ["192.168.50.19"], "a.test": ["192.168.50.18"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test"), "c": _klipper("c", "c.local")}     # "c" is switched off
    _op({"id": printer, "change": "remove" if change == "remove" else "add"})
    said = capsys.readouterr().out
    assert takeover.kept_note(["c"]) in said and "c could not be reached" in said and "needed no change" not in said


@POSIX_QUEUE
def test_a_batch_a_failed_job_did_not_apply_stays_for_the_next_job(hub, monkeypatch, capsys):
    """the work file goes only after the change was applied."""
    _one_printer(hub)
    ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "add"})
    real = takeover.follow_printers

    def refused(cfg, changes, **kw):
        raise takeover.TakeoverError("The listener did not start. Check the Hub system log, then try again.")

    monkeypatch.setattr(takeover, "follow_printers", refused)
    assert _job() == 1
    assert hub.saved == [] and mig.follow_work_path().read_text(encoding="utf-8") == "add a\n"      # kept, not lost
    monkeypatch.setattr(takeover, "follow_printers", real)
    assert _job() == 0                                  # the next job (a kick, or the next change) picks it up
    assert _admitted(hub) == ["192.168.50.18"] and not mig.follow_work_path().exists() and not mig.follow_queue_path().exists()


@POSIX_QUEUE
def test_a_killed_job_leaves_its_batch_and_a_later_change_is_applied_with_it(hub, monkeypatch):
    _one_printer(hub)
    hub.names["b.test"] = ["192.168.50.19"]
    hub.printers["b"] = _klipper("b", "b.test")
    mig.queue_follow("a", "add")
    real = takeover.follow_printers

    def killed(cfg, changes, **kw):
        raise KeyboardInterrupt        # SIGTERM or a cut: nothing after the apply call runs

    monkeypatch.setattr(takeover, "follow_printers", killed)
    with pytest.raises(KeyboardInterrupt):
        _job()
    monkeypatch.setattr(takeover, "follow_printers", real)
    mig.queue_follow("b", "add")        # queued after the job died
    assert _job() == 0
    assert _admitted(hub) == ["192.168.50.18", "192.168.50.19"]
    assert not mig.follow_work_path().exists() and not mig.follow_queue_path().exists()


@POSIX_QUEUE
def test_a_console_klipper_job_that_is_running_drains_a_change_queued_while_it_ran(hub, monkeypatch, tmp_path):
    """the queue op's start of `klipper_compat` is a no-op while that unit runs; the running job drains the queue."""
    _one_printer(hub)
    request = tmp_path / "request"
    request.write_text("x", encoding="utf-8")
    monkeypatch.setattr(mig, "request_path", lambda: request)
    monkeypatch.setattr(mig, "read_request", lambda: request.unlink() or {"job": "klipper_compat"})

    def console_job(req):
        ops_printers._klipper_listener({"op": "klipper_listener", "id": "a", "change": "add"})      # arrives while the job runs
        return 0

    monkeypatch.setattr(mig, "_run_klipper", console_job)
    assert mig.run_pending() == 0
    assert _admitted(hub) == ["192.168.50.18"] and not mig.follow_queue_path().exists()


def test_the_second_start_also_looks_for_the_batch_a_failed_job_left(monkeypatch, tmp_path):
    argv = _kick_argv(monkeypatch, tmp_path)
    assert '"$1.work"' in argv[argv.index("-c") + 1]


@POSIX_QUEUE
@pytest.mark.parametrize("seen", ["list-units", "list-jobs"])
def test_a_printer_change_while_the_job_starts_leaves_the_jobs_run_its_id(env, hub, monkeypatch, seen):  # noqa: F811
    """The Inventory's Klipper job was started and its runner has not read its id yet: the start for the printer change is nothing
    to systemd, so it must not take that id's place. Without a job the change names its own run."""
    started = []      # the units systemd was asked to start
    running = {"on": False}

    def run(cmd, **kw):
        if cmd[1] == "start":
            started.append(cmd[-1])
        out = f"{setup_helper.job_unit('klipper_compat')} loaded activating start x\n" if running["on"] and cmd[1] == seen else ""
        return types.SimpleNamespace(returncode=0, stdout="inactive\n" if cmd[1] == "show" else out, stderr="")

    _one_printer(hub)
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)       # the helper's own files are written as its test user
    monkeypatch.setattr(ops_printers._jobs, "_no_systemd", lambda: False)
    monkeypatch.setattr(ops_printers._jobs, "_start_job", START_JOB)
    monkeypatch.setattr(ops_printers._jobs.subprocess, "run", run)
    first = _ask_only(code=CODE)
    assert len(first["job_run"]["run"]) == 32
    running["on"] = True
    second = _ask_only(code=CODE)
    assert second["ok"] and "job_run" not in second and len(started) == 2
    assert ops_printers._jobs._take_run("klipper_compat") == first["job_run"]["run"]


def _ask_only(**proof):
    """A printer change sent to the helper, without the job's own work."""
    return setup_helper.handle({"op": "klipper_listener", "id": "a", "change": "add", "client": "192.168.50.5", **proof})


def _served(monkeypatch, tmp_path, hub):
    """The listener's policy file, written from the settings the Hub saves (the applied actions are not run here)."""
    policy = tmp_path / "policy.json"
    monkeypatch.setattr(takeover, "POLICY", policy)

    def write():
        clients = (hub.raw.get("native_moonraker") or {}).get("clients")
        if clients:
            policy.write_text(json.dumps({"armed": True, "bind": "0.0.0.0", "clients": clients}), encoding="utf-8")
        else:
            policy.unlink(missing_ok=True)

    monkeypatch.setattr(apply, "execute", lambda actions: write())
    write()


def _two_printers_one_forgotten(hub, b="b.test"):
    """"a" (192.168.50.18) was removed from the registry; "b" stays; the listener still admits both."""
    hub.raw = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18", "192.168.50.19"]}}
    hub.names = {"b.test": ["192.168.50.19"]}
    hub.printers = {"b": _klipper("b", b)}


@POSIX_QUEUE
def test_a_removal_without_a_proof_takes_the_address_off_through_the_helper(env, hub, monkeypatch, tmp_path):  # noqa: F811
    """A forget by the CLI, the web page or the app holds no proof: the real helper takes the removal all the same."""
    sent = []

    def transport(req):
        sent.append(req)
        reply = setup_helper.handle(dict(req))
        _job()
        return reply

    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    helper_client.set_transport(transport)
    _two_printers_one_forgotten(hub)
    _served(monkeypatch, tmp_path, hub)
    takeover.follow_registration(added=False, printer_id="a")
    assert sent == [{"op": "klipper_listener", "id": "a", "change": "remove"}]
    assert takeover.take_notes() == [ONLY_REGISTERED] and _admitted(hub) == ["192.168.50.19"]
    assert takeover.take_handoff() is None


@pytest.mark.parametrize("why", ["the helper refuses", "a printer cannot be found"])
def test_a_removal_that_was_not_followed_names_the_address_and_the_command(hub, monkeypatch, tmp_path, why):
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(takeover, "FORGET_WAIT_S", 0)
    _two_printers_one_forgotten(hub)
    _served(monkeypatch, tmp_path, hub)

    def transport(req):
        if why == "the helper refuses":
            return {"ok": False, "status": 409, "error": "another job is running"}
        return {"ok": True, "status": 200, "notes": [takeover.UNFOLLOWING_NOTE]}     # queued; the job drops nothing

    helper_client.set_transport(transport)
    takeover.follow_registration(added=False, printer_id="a")
    said = " ".join(takeover.take_notes())
    if why == "the helper refuses":
        assert said.startswith(f"Still with access to the spools on port {takeover.PORT}: 192.168.50.18 (the Klipper compatibility "
                               "listener did not follow: another job is running)")
    else:
        assert said.startswith("The Klipper compatibility listener is still being changed: 192.168.50.18 can reach the spools")
    assert said.endswith(takeover.FORGET_STEP) and takeover.UNFOLLOWING_NOTE not in said


def test_the_printer_menus_forget_says_what_still_has_access(monkeypatch, capsys):
    monkeypatch.setattr(printer_menu.context, "_confirm", lambda *a, **k: None)
    monkeypatch.setattr(printer_menu.registry, "remove", lambda serial: None)
    monkeypatch.setattr(takeover, "take_notes", lambda: ["still with access"])
    assert printer_menu._printer_do_auth_or_remove(_klipper("a", "a.test"), "f") is True
    said = capsys.readouterr()
    assert "still with access" in said.out + said.err


def _as_the_hub(monkeypatch, tmp_path, hub):
    """A forget by a user that is not root, against the real helper op and then the job it started."""
    def transport(req):
        reply = setup_helper.handle(dict(req))
        _job()
        return reply

    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    _served(monkeypatch, tmp_path, hub)
    helper_client.set_transport(transport)


def _listening(hub, clients, names, printers):
    """The listener on for `clients`, the names that resolve and the registered printers (each at "<id>.test")."""
    hub.raw = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": list(clients)}}
    hub.names, hub.printers = names, {pid: _klipper(pid, f"{pid}.test") for pid in printers}


def _listed(hub):
    return (hub.raw.get("native_moonraker") or {}).get("clients")


@pytest.mark.parametrize("pid", ["x\nadd a", "x\radd a", "x\x0badd a", "x\x1cadd a", "x\x85add a", "x\u2028add a", "a b", "../a"])
def test_a_removal_whose_id_is_no_printer_id_is_refused_and_nothing_is_queued(env, hub, pid):  # noqa: F811
    _listening(hub, ["192.168.50.18"], {"a.test": ["192.168.50.19"], "b.test": ["192.168.50.18"]}, ["a", "b"])
    reply = setup_helper.handle({"op": "klipper_listener", "id": pid, "change": "remove"})
    assert reply["status"] == 400 and not mig.follow_queue_path().exists() and hub.started == []


@POSIX_QUEUE
def test_a_removal_never_switches_the_listener_off_while_a_klipper_printer_is_registered(env, hub, capsys):  # noqa: F811
    _listening(hub, ["192.168.50.18"], {"a.test": ["192.168.50.30"]}, ["a"])     # "a" got a new address
    assert setup_helper.handle({"op": "klipper_listener", "id": "nobody", "change": "remove"})["ok"]
    _job()
    said = capsys.readouterr().out
    assert hub.saved == [] and hub.actions == [] and _listed(hub) == ["192.168.50.18"]
    assert "left as it is" in said and takeover.FORGET_STEP in said and "printer is gone" not in said


@POSIX_QUEUE
def test_removals_do_not_fill_the_queue_against_a_proven_add(env, hub, monkeypatch):  # noqa: F811
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    _listening(hub, ["192.168.50.18"], {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}, ["a", "b"])
    replies = [setup_helper.handle({"op": "klipper_listener", "id": f"x{i}", "change": "remove"}) for i in range(210)]
    assert all(reply["ok"] for reply in replies) and mig.follow_queue_path().read_bytes() == b"remove x0\n"
    assert setup_helper.handle({"op": "klipper_listener", "id": "b", "change": "add", "code": CODE})["ok"]
    _job()
    assert _listed(hub) == ["192.168.50.18", "192.168.50.19"]


@pytest.mark.parametrize("root", [False, pytest.param(True, id="root")])
@pytest.mark.parametrize("admitted", [["192.168.50.18", "192.168.50.19"], ["192.168.50.19"]], ids=["admitted", "never-admitted"])
def test_a_forget_beside_a_printer_that_is_off_names_no_address_and_cuts_none_off(env, hub, monkeypatch, tmp_path, root, admitted):  # noqa: F811
    if not root and os.name != "posix":
        pytest.skip("the job reads a queue root wrote")
    _listening(hub, admitted, {}, ["b"])      # "b" is registered and switched off: its name does not resolve
    if root:
        _served(monkeypatch, tmp_path, hub)
    else:
        _as_the_hub(monkeypatch, tmp_path, hub)
    takeover.follow_registration(added=False, printer_id="a")
    assert takeover.take_notes() == [
        "b could not be found at one address just now, so the Klipper compatibility listener keeps every address it had; one "
        f"that only the forgotten printer used may still have access to the spools on port {takeover.PORT}. To end that, when every "
        "registered Klipper printer can be found at one address, run: sudo spoolwarden klipper-compat --follow"]
    assert _listed(hub) == admitted


@POSIX_QUEUE
def test_a_printer_added_while_a_forget_waits_is_not_named(env, hub, monkeypatch, tmp_path):  # noqa: F811
    _listening(hub, ["192.168.50.18", "192.168.50.19"], {"b.test": ["192.168.50.19"], "n.test": ["192.168.50.55"]}, ["b"])
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    _served(monkeypatch, tmp_path, hub)

    def transport(req):
        reply = setup_helper.handle(dict(req))

        def late():        # after the first look: "n" is registered and one job takes both changes
            time.sleep(1)
            hub.printers = {**hub.printers, "n": _klipper("n", "n.test")}
            mig.queue_follow("n", "add")
            _job()
        threading.Thread(target=late).start()
        return reply

    helper_client.set_transport(transport)
    takeover.follow_registration(added=False, printer_id="a")
    assert takeover.take_notes() == [ONLY_REGISTERED] and _listed(hub) == ["192.168.50.19", "192.168.50.55"]


@pytest.mark.parametrize("slow", ["helper", "lookup"])
def test_a_forget_returns_at_once_and_its_answer_comes_within_four_seconds(hub, monkeypatch, tmp_path, slow):
    _two_printers_one_forgotten(hub)
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    _served(monkeypatch, tmp_path, hub)
    release = threading.Event()      # holds the slow part until the test has its answer
    if slow == "helper":
        helper_client.set_transport(lambda req: release.wait(30) and {"ok": True, "status": 200, "notes": []})
    else:
        helper_client.set_transport(lambda req: {"ok": True, "status": 200, "notes": []})
        monkeypatch.setattr(takeover, "_resolved", lambda known: release.wait(30) and {})
    start = time.monotonic()
    takeover.follow_registration(added=False, printer_id="a")
    left_at = time.monotonic() - start      # when the Hub goes on to leave the printer
    said = takeover.take_notes()
    took = time.monotonic() - start
    release.set()
    assert left_at < 1 and took < 4 and said == [takeover.FORGET_UNSEEN]


@needs_fchown
def test_the_apps_forget_leaves_the_printer_before_it_waits(env, hub, monkeypatch, tmp_path):  # noqa: F811
    import test_api_printer_edit as edit
    from spoolwarden import pairing
    from spoolwarden.api import routes_printers

    pairing.make_cert("fkhost", [], config.paths().etc)
    hub.raw = {**config.DEFAULTS, **hub.raw}
    client, printers, _ = edit._client()
    _two_printers_one_forgotten(hub)
    hub.raw = {**config.DEFAULTS, **hub.raw}
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    _served(monkeypatch, tmp_path, hub)
    order, left = [], threading.Event()     # what happened in turn; set once the Hub has left the printer

    def remove(serial, **kw):
        takeover.follow_registration(added=False, printer_id=serial)
        return True

    def sync():
        order.append("left")
        left.set()

    def transport(req):
        order.append("answered" if left.wait(10) else "held")
        return {"ok": True, "status": 200, "notes": []}

    monkeypatch.setattr(routes_printers, "_editable", lambda printers, serial: None)
    monkeypatch.setattr(registry, "remove", remove)
    monkeypatch.setattr(printers, "sync", sync)
    helper_client.set_transport(transport)
    reply = client.delete("/api/printers/a")
    assert reply.status_code == 200 and order == ["left", "answered"]
    assert "192.168.50.18" in reply.json()["listener"]


@pytest.mark.parametrize("first", ["the forget's job", "--follow"])
def test_of_two_changes_at_once_the_later_one_sees_the_earlier(hub, monkeypatch, first):
    """One run is held between the list it worked out and its write while a printer is registered and a second run starts:
    the second waits, so the printer keeps its access whichever of the job and `--follow` came first."""
    hub.raw = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18", "192.168.50.19"]}}
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.30"]}
    hub.printers = {"a": _klipper("a", "a.test")}       # the printer at .19 was forgotten
    job = lambda change: lambda: takeover.follow_printers(config.load(), [change])
    command = lambda: takeover.follow_now(config.load())
    real = takeover._apply_policy
    held, release = threading.Event(), threading.Event()

    def apply_policy(cfg, policy):
        if not held.is_set():       # the first run only
            held.set()
            assert release.wait(10)
        return real(cfg, policy)

    monkeypatch.setattr(takeover, "_apply_policy", apply_policy)
    one = threading.Thread(target=job(("gone", False)) if first == "the forget's job" else command)
    one.start()
    assert held.wait(10)
    hub.printers = {**hub.printers, "b": _klipper("b", "b.test")}
    two = threading.Thread(target=command if first == "the forget's job" else job(("b", True)))
    two.start()
    two.join(1)     # time for a run that does not wait to get through
    release.set()
    one.join(10)
    two.join(10)
    assert not one.is_alive() and not two.is_alive()
    assert _admitted(hub) == ["192.168.50.18", "192.168.50.30"]


@pytest.mark.parametrize("first", ["the printer change", "the client change"])
def test_a_printer_change_and_a_client_change_at_once_keep_both(hub, monkeypatch, tmp_path, first):
    """One run is held in front of its write while the other starts: in either order the last drop-in the listener is
    given admits the new printer and the new client."""
    file = tmp_path / inventory_api_clients.FILE_NAME
    monkeypatch.setattr(takeover, "_api_clients", lambda: inventory_api_clients.load(file))
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.30"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    printer = lambda: takeover.follow_printers(config.load(), [("b", True)])
    client = lambda: inventory_api_clients.change("add", "192.168.50.40", name="Home Assistant", file=file)
    held, release = threading.Event(), threading.Event()

    def execute(actions):
        if not held.is_set():       # the first run's first write
            held.set()
            assert release.wait(10)
        hub.actions.extend(actions)

    monkeypatch.setattr(apply, "execute", execute)
    one = threading.Thread(target=printer if first == "the printer change" else client)
    one.start()
    assert held.wait(10)
    two = threading.Thread(target=client if first == "the printer change" else printer)
    two.start()
    two.join(1)     # time for a run that does not wait to get through
    release.set()
    one.join(10)
    two.join(10)
    assert not one.is_alive() and not two.is_alive()
    allowed = [a.arg[1] for a in hub.actions if a.kind == "install_file" and a.arg[0] == takeover.DROPIN][-1]
    assert "192.168.50.30" in allowed and "192.168.50.40" in allowed, allowed


def test_the_names_are_looked_up_before_the_lock_is_taken(hub, monkeypatch):
    hub.names = {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]}
    hub.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    look, free = socket.getaddrinfo, []

    def lookup(host, port, *args, **kw):
        def another():      # another run: can it have the lock now?
            lock = config.listener_change()
            free.append(lock.acquire(blocking=False))
            if free[-1]:
                lock.release()

        if host in hub.names:
            thread = threading.Thread(target=another)
            thread.start()
            thread.join(10)
        return look(host, port, *args, **kw)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    takeover.follow_printers(config.load(), [("b", True)])
    assert free == [True, True] and _admitted(hub) == ["192.168.50.18", "192.168.50.19"]
