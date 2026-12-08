"""The compatible API's client list (plan 3.3, D12, N3): the XML file, its join into the listener drop-in, the
clients-only policy file, and apply turning the listener on when either list has entries."""
from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from spoolwarden import apply, config, inventory_api_clients as clients, modules, moonraker_takeover as takeover
from spoolwarden.inventory_backends import NATIVE_UNIT

PRINTER = "192.168.50.18"  # a Klipper printer's address on the listener policy
SPEC = {"bind": "0.0.0.0", "clients": [PRINTER]}  # that printer's `native_moonraker` value
NATIVE = {"inventory_backend": "native", "modules": {"server": True}}  # a native Hub's settings (what the listener reads)
HA = clients.Client("192.168.50.40", "Home Assistant", "read")  # one read-only entry
LAB = clients.Client("192.168.50.0/28", "Label tools", "read-write")  # one read-write network entry


def _list(*entries):
    return clients.ClientList(clients.BIND, tuple(entries))


def test_the_file_round_trips_and_new_clients_start_read_only():
    one = clients.add(clients.EMPTY, "192.168.50.40", "  Home   Assistant ")
    assert one == _list(HA)                      # N3: no role given means read
    both = clients.set_role(clients.add(one, "192.168.50.0/28", "Label tools"), "192.168.50.0/28", "read-write")
    raw = clients.dump(both)
    assert raw.startswith(b"<?xml") and b'<clients bind="0.0.0.0">' in raw
    assert clients.parse(raw) == both
    assert both.as_json() == {"bind": "0.0.0.0", "clients": [
        {"address": "192.168.50.40", "name": "Home Assistant", "role": "read"},
        {"address": "192.168.50.0/28", "name": "Label tools", "role": "read-write"}]}
    assert clients.parse(b'<clients><client address="10.1.2.3" name="x"/></clients>') == clients.ClientList(
        None, (clients.Client("10.1.2.3", "x", "read"),))


@pytest.mark.parametrize("raw", [
    b'<clients bind="0.0.0.0"><client address="8.8.8.8" name="x" role="read"/></clients>',        # not private
    b'<clients bind="0.0.0.0"><client address="0.0.0.0/0" name="x" role="read"/></clients>',      # everything
    b'<clients bind="0.0.0.0"><client address="192.168.1.5/24" name="x" role="read"/></clients>',  # host bits set
    b'<clients bind="0.0.0.0"><client address="192.168.1.5" name="x" role="admin"/></clients>',    # no such role
    b'<clients bind="0.0.0.0"><client address="192.168.1.5" name="" role="read"/></clients>',      # no name
    b'<clients bind="127.0.0.1"><client address="192.168.1.5" name="x" role="read"/></clients>',   # other bind
    b'<clients><client address="192.168.1.5" name="a"/><client address="192.168.1.5" name="b"/></clients>',
    b'<clients><printer address="192.168.1.5" name="a"/></clients>',
    b'<listeners/>',
    b'<!DOCTYPE clients [<!ENTITY a "192.168.1.5">]><clients><client address="&a;" name="x"/></clients>',
    b'<clients',
])
def test_a_file_that_is_not_allowed_is_refused_and_the_listener_reader_admits_nobody(tmp_path, raw):
    with pytest.raises(clients.ClientsError):
        clients.parse(raw)
    file = tmp_path / clients.FILE_NAME
    file.write_bytes(raw)
    assert clients.read(file) == clients.EMPTY
    assert clients.read(tmp_path / "missing.xml") == clients.EMPTY


def test_the_most_specific_entry_decides_and_a_tie_takes_the_narrower_role():
    listed = _list(LAB, HA, clients.Client("192.168.50.0/24", "Whole room", "read"))
    assert listed.role_for("192.168.50.3") == "read-write"     # the /28 beats the /24
    assert listed.role_for("192.168.50.40") == "read"           # the /32 beats both
    assert listed.role_for("192.168.50.200") == "read"
    assert listed.role_for("192.168.51.1") is None
    assert listed.role_for("not-an-address") is None
    tie = clients.ClientList(None, (clients.Client("10.0.0.0/8", "a", "read-write"),
                                    clients.Client("10.0.0.0/8", "b", "read")))
    assert tie.role_for("10.1.1.1") == "read"


def test_edits_refuse_what_they_cannot_do_and_the_last_removal_drops_the_bind():
    one = _list(HA)
    with pytest.raises(clients.ClientsError, match="already listed"):
        clients.add(one, "192.168.50.40", "again")
    with pytest.raises(clients.ClientsError, match="not listed"):
        clients.remove(one, "192.168.50.41")
    with pytest.raises(clients.ClientsError, match="read or read-write"):
        clients.set_role(one, "192.168.50.40", "write")
    assert clients.set_role(one, "192.168.50.40", "read-write").role_for("192.168.50.40") == "read-write"
    assert clients.remove(one, "192.168.50.40") == clients.EMPTY
    full = clients.EMPTY
    for n in range(clients.MAX_CLIENTS):
        full = clients.add(full, f"10.0.{n}.1", f"tool {n}")
    with pytest.raises(clients.ClientsError, match="at most"):
        clients.add(full, "10.1.0.1", "one more")


def test_save_writes_atomically_and_an_empty_list_removes_the_file(tmp_path):
    file = tmp_path / "etc" / clients.FILE_NAME
    clients.save(_list(HA, LAB), file)
    assert clients.load(file) == _list(HA, LAB)
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(file).st_mode) == 0o644
    assert [p.name for p in file.parent.iterdir()] == [clients.FILE_NAME]     # no temporary file left
    clients.save(clients.EMPTY, file)
    assert not file.exists()
    clients.save(clients.EMPTY, file)                                        # twice is fine


def test_change_writes_then_brings_the_listener_in_line_and_a_refusal_writes_nothing(tmp_path, monkeypatch):
    file = tmp_path / clients.FILE_NAME
    seen = []
    monkeypatch.setattr(takeover, "sync_clients", lambda cfg, listed: seen.append(listed))
    after = clients.change("add", "192.168.50.40", name="Home Assistant", file=file)
    assert after == _list(HA) and clients.load(file) == after and seen == [after]
    clients.change("role", "192.168.50.40", role="read-write", file=file)
    assert clients.load(file).role_for("192.168.50.40") == "read-write"
    before = file.read_bytes()
    for op, kw in (("add", {"name": "x"}), ("remove-all", {}), ("role", {"role": "owner"})):
        with pytest.raises(clients.ClientsError):
            clients.change(op, "192.168.50.40", file=file, **kw)
    assert file.read_bytes() == before and len(seen) == 2
    clients.change("remove", "192.168.50.40", file=file)
    assert not file.exists() and seen[-1] == clients.EMPTY


def test_adding_takes_no_role_on_any_path_and_a_new_entry_reads(tmp_path, monkeypatch):
    file = tmp_path / clients.FILE_NAME
    seen = []
    monkeypatch.setattr(takeover, "sync_clients", lambda cfg, listed: seen.append(listed))
    with pytest.raises(clients.ClientsError, match="starts read-only"):
        clients.change("add", "192.168.50.40", name="Tool", role="read-write", file=file)
    with pytest.raises(clients.ClientsError, match="starts read-only"):
        clients.change("add", "192.168.50.40", name="Tool", role="read", file=file)
    assert not file.exists() and seen == []
    assert clients.change("add", "192.168.50.40", name="Tool", file=file).find("192.168.50.40").role == "read"
    with pytest.raises(clients.ClientsError):
        clients.change("add", "192.168.50.41", name="  ", file=file)           # a name is required
    assert len(clients.load(file).clients) == 1


def test_an_entry_must_lie_inside_the_home_network_as_a_printer_must(tmp_path, monkeypatch):
    file = tmp_path / clients.FILE_NAME
    lan = ["192.168.0.0/16", "10.0.0.0/8"]      # the settings' web.lan
    monkeypatch.setattr(config, "load", lambda: {"web": {"lan": lan}})
    monkeypatch.setattr(takeover, "sync_clients", lambda cfg, listed: None)
    for address in ("100.64.0.0/10", "100.64.3.4", "172.16.5.5", "172.16.0.0/12", "192.168.0.0/15"):
        with pytest.raises(clients.ClientsError, match="home network"):
            clients.change("add", address, name="Tool", file=file)
    assert not file.exists()
    for address in ("192.168.7.0/24", "10.9.8.7"):
        clients.change("add", address, name="Tool", file=file)
    lan[:] = []                                  # no home network set: nothing qualifies, as for printers
    with pytest.raises(clients.ClientsError, match="home network"):
        clients.change("add", "192.168.9.9", name="Tool", file=file)
    assert [c.address for c in clients.load(file).clients] == ["192.168.7.0/24", "10.9.8.7"]


def test_the_exact_role_ignores_networks_and_the_pending_note_names_the_missing_inventory():
    both = _list(clients.Client("192.168.50.0/24", "Net", "read-write"), clients.Client("192.168.50.40", "One", "read"))
    assert both.exact_role("192.168.50.40") == "read" and both.exact_role("192.168.50.41") is None
    assert both.role_for("192.168.50.41") == "read-write" and both.exact_role("nonsense") is None
    assert clients.pending_note(both, {}) == clients.NOT_SERVED
    assert clients.pending_note(both, NATIVE) is None and clients.pending_note(clients.EMPTY, {}) is None


def test_the_dropin_is_written_from_both_lists_and_hands_the_file_over_while_it_has_entries():
    policy = takeover.Policy.parse({"bind": "0.0.0.0", "clients": [PRINTER, "127.0.0.1"]})
    credential = f"LoadCredential={clients.CREDENTIAL}:{clients.path()}\n"
    text = takeover.dropin_text(policy, _list(HA, LAB, clients.Client(PRINTER, "printer page", "read")))
    assert text == ("[Service]\nIPAddressAllow=localhost\n"
                    f"IPAddressAllow={PRINTER}/32 192.168.50.40/32 192.168.50.0/28\n" + credential)
    assert takeover.dropin_text(None, _list(LAB)) == (
        "[Service]\nIPAddressAllow=localhost\nIPAddressAllow=192.168.50.0/28\n" + credential)
    assert takeover.dropin_text(policy) == f"[Service]\nIPAddressAllow=localhost\nIPAddressAllow={PRINTER}/32\n"
    assert takeover.dropin_text(policy, clients.EMPTY) == takeover.dropin_text(policy)    # no file, no credential
    dropin = next(a for a in policy.install_actions(api_clients=_list(HA)) if a.arg[0] == takeover.DROPIN)
    assert "192.168.50.40/32" in dropin.arg[1]


def test_the_listener_reads_the_handed_over_copy(monkeypatch, tmp_path):
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    assert clients.listener_path() is None
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    assert clients.listener_path() == tmp_path / clients.CREDENTIAL
    clients.save(_list(HA), clients.listener_path())
    assert clients.read(clients.listener_path()).role_for("192.168.50.40") == "read"


def test_the_admission_reader_reads_both_policy_files(tmp_path):
    path = tmp_path / "policy.json"
    path.write_text(clients_policy(True), encoding="utf-8")
    assert takeover.read_admission(path) == (None, True)
    with pytest.raises(ValueError):
        takeover.read_policy(path)                          # Policy.parse is unchanged: it needs a printer
    path.write_text(json.dumps({"armed": False, **SPEC}), encoding="utf-8")
    assert takeover.read_admission(path) == (takeover.Policy.parse(SPEC), False)
    for bad in ({"armed": True, "bind": "127.0.0.1", "clients": []}, {"armed": "yes", "bind": "0.0.0.0", "clients": []},
                {"armed": True, "bind": "0.0.0.0", "clients": [], "extra": 1}):
        path.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError):
            takeover.read_admission(path)


def clients_policy(armed):
    return takeover.clients_policy_action(armed=armed).arg[1]


def test_the_listener_binds_the_network_for_clients_and_the_policy_bind_otherwise():
    local = takeover.Policy.parse({"bind": "127.0.0.1", "clients": ["127.0.0.1"]})
    assert takeover.listener_bind(local, clients.EMPTY) == "127.0.0.1"
    assert takeover.listener_bind(local, _list(HA)) == "0.0.0.0"
    assert takeover.listener_bind(None, _list(HA)) == "0.0.0.0"
    assert takeover.listener_bind(None, clients.EMPTY) is None


def test_listener_actions_for_printers_clients_both_and_neither():
    printers = {**NATIVE, "native_moonraker": SPEC}
    install, start = takeover.listener_actions(printers, _list(HA))
    assert [a.kind for a in install] == ["install_unit", "install_file", "install_file"]
    assert "192.168.50.40/32" in install[1].arg[1] and f"{PRINTER}/32" in install[1].arg[1]
    assert json.loads(install[2].arg[1])["clients"] == [PRINTER]          # the policy keeps the printers only
    assert [a.kind for a in start] == ["enable", "wait_http", "install_file"] and json.loads(start[2].arg[1])["armed"]
    assert printers["native_moonraker"] == SPEC
    install, start = takeover.listener_actions(NATIVE, _list(HA))
    assert install[2].arg[1] == clients_policy(False) and start[2].arg[1] == clients_policy(True)
    assert takeover.listener_actions(NATIVE, clients.EMPTY) == ([], [])
    assert takeover.listener_actions({**NATIVE, "inventory_backend": None}, _list(HA)) == ([], [])


def test_a_hub_with_only_clients_gets_the_listener_from_apply(monkeypatch):
    import importlib

    plan_module = importlib.import_module("spoolwarden.apply.plan")     # the module: `apply.plan` is its function

    cfg = config._merge(config.DEFAULTS, NATIVE)
    modules.native_settings(cfg)
    assert ("disable", takeover.UNIT) in [(a.kind, a.arg) for a in apply.plan(cfg)]
    monkeypatch.setattr(plan_module, "_api_clients", lambda: _list(HA))
    acts = [(a.kind, a.arg) for a in apply.plan(cfg)]
    assert ("disable", takeover.UNIT) not in acts
    native_up = acts.index(("enable", NATIVE_UNIT))
    assert native_up < acts.index(("enable", takeover.UNIT))
    policy_files = [json.loads(arg[1]) for kind, arg in acts if kind == "install_file" and arg[0] == str(takeover.POLICY)]
    assert [p["armed"] for p in policy_files] == [False, True] and all(p["clients"] == [] for p in policy_files)
    assert "native_moonraker" not in cfg


def test_after_going_back_0_7_7_still_parses_the_policy_of_a_hub_with_a_client(tmp_path):
    from test_moonraker_takeover import _policy_077

    policy_077 = _policy_077()
    with_printer = {**NATIVE, "native_moonraker": SPEC}
    install, start = takeover.listener_actions(with_printer, _list(HA, LAB))
    for action in (install[2], start[2]):
        written = json.loads(action.arg[1])
        written.pop("armed")
        written.pop("printer_edits", None)       # the D7 switch rides in the policy file, which 0.7.7's apply never parses
        assert policy_077.parse(written).clients == (PRINTER,)       # D12 entries never reach the policy
    assert policy_077.parse(with_printer["native_moonraker"]).clients == (PRINTER,)


def test_sync_switches_the_listener_off_only_when_no_printer_needs_it(monkeypatch):
    ran = []
    monkeypatch.setattr(apply, "execute", lambda actions: ran.append([(a.kind, a.arg) for a in actions]))
    monkeypatch.setattr(takeover, "_port_holder", lambda: "free")
    takeover.sync_clients(NATIVE, clients.EMPTY)
    assert ran[-1][0] == ("disable", takeover.UNIT)
    takeover.sync_clients({**NATIVE, "native_moonraker": SPEC}, clients.EMPTY)
    assert ("disable", takeover.UNIT) not in ran[-1] and ("enable", takeover.UNIT) in ran[-1]
    takeover.sync_clients(NATIVE, _list(HA))
    assert ("enable", takeover.UNIT) in ran[-1] and ("daemon_reload", "") in ran[-1]
    monkeypatch.setattr(takeover, "_port_holder", lambda: "other")
    count = len(ran)
    with pytest.raises(takeover.TakeoverError, match="Another program"):
        takeover.sync_clients(NATIVE, _list(HA))
    assert len(ran) == count


def test_switching_the_printer_listener_off_keeps_it_for_the_clients(monkeypatch, tmp_path):
    raw = {**NATIVE, "native_moonraker": SPEC}
    saved, synced, ran = [], [], []
    monkeypatch.setattr(takeover, "read_policy", lambda path: (takeover.Policy.parse(SPEC), True))
    monkeypatch.setattr(apply, "execute", lambda actions: ran.append([a.kind for a in actions]))
    monkeypatch.setattr(config, "load_raw", lambda: dict(raw))
    monkeypatch.setattr(config, "load", lambda: dict(saved[-1] if saved else raw))
    monkeypatch.setattr(config, "save", lambda cfg: saved.append(cfg))
    monkeypatch.setattr(takeover, "sync_clients", lambda cfg, listed: synced.append((cfg, listed)))
    monkeypatch.setattr(takeover, "_api_clients", lambda: _list(HA))
    takeover.disable(raw)
    assert "native_moonraker" not in saved[-1]
    assert synced and "native_moonraker" not in synced[-1][0] and synced[-1][1] == _list(HA)
    assert ["disable", "remove_file", "remove_file", "daemon_reload"] not in ran
