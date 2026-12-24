"""The console's Printers tab (setup_console/printers_tab.py) and addresses as names (hostaddr): every address field takes an IP
or a name, keeps it as typed and resolves it at use; a Klipper printer is never asked for an Access Code; its API key is
write-only; the scan is bounded; slot mapping runs on the server's own Mapper."""
from __future__ import annotations

import logging
import os
import socket
from pathlib import Path

import pytest

from spoolwarden import cli, hostaddr, klipper_cli, modules, release, setup_page
from spoolwarden import secret_input
from spoolwarden.cli import printer_menu
from spoolwarden.bridge import mapping, registry
from spoolwarden.bridge.connection import PrinterOffline
from spoolwarden.bridge.klipper import discovery
from spoolwarden.bridge.klipper.moonraker import Offline, Unauthorized
from spoolwarden.bridge.slottest import PrinterBusy
from spoolwarden.setup_console import printers_tab
from test_setup_page import (CODE, H, HOSTNAME, SERIAL, STATIC, FakeManager, client, env, helper, make, manager, post)  # noqa: F401

KEY = "abcdef0123456789abcdef0123456789"
NAME = "printer.example.com"
POSIX_QUEUE = pytest.mark.skipif(os.name != "posix", reason="the job reads a queue root wrote: root owner and mode checks are POSIX")    # the console tests whose follow job reads the queue


@pytest.fixture
def names(monkeypatch):
    """What this server can resolve; everything else doesn't."""
    known = {NAME, "h2d.local", "Workshop.Example.COM"}

    def lookup(host, port, *a, **k):
        if host in known:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.77", 0))]
        raise socket.gaierror(-2, "Name or service not known")
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return known


class FakeMapper:
    def __init__(self):
        self.started, self.stopped, self.fail = [], [], None
        self.stop_pending = []

    def start(self, serial):
        if self.fail:
            raise self.fail
        self.started.append(serial)
        return "job-1"

    def view(self, serial):
        return {"state": "running", "step": "testing slot A1", "slots": [], "problems": [], "notes": []}

    def abort(self, serial, pending=True):
        self.stopped.append(serial)
        self.stop_pending.append(pending)

    def report(self, serial):
        if self.fail:
            raise self.fail
        from spoolwarden.bridge import printer_report
        path = printer_report.save(serial, b"<printer-report format='1'/>", "H2D")
        return {"name": path.name, "xml": "<printer-report/>", "path": str(path)}


@pytest.fixture
def both(env, helper, manager, names):
    return make(env, helper, manager, add=frozenset({"klipper"}))


@pytest.fixture
def kl():
    return registry.add_klipper("Workshop", NAME, 7125)


def _bambu(ip="192.0.2.40"):
    p = registry.Printer(SERIAL, "H2D", "H2D", ip, "12345678", True)
    registry.upsert(p)
    return p


# ---------- hostaddr ----------
@pytest.mark.parametrize("text, kept", [
    ("192.0.2.40", "192.0.2.40"), (" 192.0.2.40 ", "192.0.2.40"), ("2001:db8::1", "2001:db8::1"), ("[2001:db8::1]", "2001:db8::1"),
    ("printer.local", "printer.local"), ("Printer.Example.COM", "Printer.Example.COM"), ("printer", "printer")])
def test_good_addresses_are_kept_as_typed(text, kept):
    assert hostaddr.clean(text) == kept and hostaddr.form_error(kept) is None


@pytest.mark.parametrize("bad", ["", "not an address", "http://printer.local", "printer.local:7125", "192.0.2.999", "a/b", "-x.example", "x" * 300, None, 5])
def test_bad_forms_are_refused(bad):
    assert hostaddr.form_error(hostaddr.clean(bad))


def test_a_literal_address_is_never_looked_up():
    def boom(*a, **k):
        raise AssertionError("looked up")
    assert hostaddr.resolve_error("192.0.2.40", lookup=boom) is None and hostaddr.resolve_error("2001:db8::1", lookup=boom) is None
    assert hostaddr.inspect("[fd00::7]", lookup=boom) == ("fd00::7", None, None)


@pytest.mark.parametrize("host, reach", [
    ("192.168.1.40", True), ("10.0.0.7", True), ("172.31.0.9", True), ("127.0.0.1", True), ("fe80::1", True), ("fd00::7", True),
    ("192.0.2.40", False), ("100.64.7.7", False), ("169.254.7.7", False), ("2001:db8::1", False), ("203.0.113.9", False)])
def test_an_address_the_unit_doesnt_reach_is_kept_with_a_note(host, reach):
    """The server's unit allows the home networks only (a test keeps SERVICE_REACH equal to it). A printer
    elsewhere is saved all the same (the owner's choice), with a note saying why it will show offline and what allows it."""
    kept, problem, note = hostaddr.inspect(host)
    assert kept == host and problem is None
    if reach:
        assert note is None
    else:
        assert host in note and "systemctl edit filament-kit" in note and "IPAddressAllow=" in note


def test_a_name_resolving_outside_the_units_reach_gets_the_same_note():
    far = lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.7.7", 0))]  # noqa: E731
    near = lambda *a, **k: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00::7", 0, 0, 0))]  # noqa: E731
    a = hostaddr.inspect("tailnet.example.com", lookup=far)
    assert a.problem is None and "tailnet.example.com (100.64.7.7)" in a.note and "IPAddressAllow=100.64.7.0/24" in a.note
    assert hostaddr.inspect("voron.local", lookup=near) == ("voron.local", None, None)
    assert hostaddr.addresses("voron.local", lookup=near) == {"fd00::7"} and hostaddr.addresses("fd00::7") == {"fd00::7"}
    assert hostaddr.addresses("nope.local", lookup=lambda *a, **k: (_ for _ in ()).throw(socket.gaierror(-2, "no"))) == set()


def test_the_note_travels_with_add_and_change_address(both, names, manager):
    c = client(both)
    r = post(c, "printers/klipper", {"host": "100.64.7.7"})
    assert r.status_code == 200 and "IPAddressAllow=100.64.7.0/24" in r.json()["note"]
    r2 = post(c, "printers/klipper", {"host": "192.168.1.40", "name": "Near"})
    assert r2.status_code == 200 and "note" not in r2.json()
    r3 = post(c, f"printers/{r2.json()['serial']}/address", {"address": "2001:db8::9"})
    assert r3.status_code == 200 and "2001:db8::9" in r3.json()["note"]
    assert post(c, f"printers/{r2.json()['serial']}/address", {"address": "192.168.1.41"}).json() == {"ok": True}


def test_a_name_that_doesnt_resolve_says_what_to_look_at():
    def no(*a, **k):
        raise socket.gaierror(-2, "no")
    assert "does not resolve" in hostaddr.resolve_error(NAME, lookup=no)
    assert "switched on" in hostaddr.resolve_error("h2d.local", lookup=no)


def test_a_lookup_that_never_answers_doesnt_hang(monkeypatch):
    import threading
    hold = threading.Event()
    assert "does not resolve" in hostaddr.resolve_error(NAME, timeout=0.05, lookup=lambda *a, **k: hold.wait(5))
    hold.set()


def test_url_host_brackets_only_ipv6():
    assert hostaddr.url_host("2001:db8::1") == "[2001:db8::1]" and hostaddr.url_host("printer.local") == "printer.local"


def test_both_ends_of_a_name_can_look_up_a_local_name():
    assert "libnss-mdns" in modules.MODULES["server"].apt and "libnss-mdns" in modules.MODULES["station"].apt
    assert "libnss-mdns" in (Path(__file__).resolve().parents[2] / "THIRD-PARTY.md").read_text(encoding="utf-8")


# ---------- a name stays a name ----------
def test_a_bambu_printer_added_by_name_keeps_it(both, manager, monkeypatch):
    seen = []
    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "setup_serial", lambda ip: seen.append(ip) or SERIAL)
    r = post(client(both), "printers", {"address": "h2d.local", "access_code": "12345678"})
    assert r.status_code == 200 and seen == ["h2d.local"]
    assert registry.load()[SERIAL].ip == "h2d.local"


def test_the_guided_bambu_add_requires_a_tls_reply_even_with_a_serial(both, manager, monkeypatch):
    def no_reply(address):
        raise TimeoutError

    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "setup_serial", no_reply)
    c = client(both)
    body = {"address": "192.0.2.40", "access_code": "12345678", "serial": SERIAL}
    r = post(c, "printers", {**body, "require_certificate": True})
    assert r.status_code == 400 and r.json()["field"] == "address" and "did not answer" in r.json()["error"]
    assert not registry.load() and manager.synced == 0
    assert post(c, "printers", body).status_code == 200
    assert registry.load()[SERIAL].ip == body["address"] and manager.synced == 1


def test_a_name_that_doesnt_resolve_is_refused_and_nothing_is_kept(both, monkeypatch):
    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "setup_serial", lambda ip: pytest.fail("reached out"))
    r = post(client(both), "printers", {"address": "nosuch.local", "access_code": "12345678", "serial": SERIAL})
    assert r.status_code == 400 and "nosuch.local" in r.json()["error"] and not registry.load()


def test_an_announcement_doesnt_replace_a_typed_name_but_still_moves_a_typed_address(env, caplog):
    _bambu("h2d.local")
    caplog.set_level(logging.WARNING)
    assert registry.detected(SERIAL, "192.0.2.41").ip == "h2d.local"
    assert registry.load()[SERIAL].ip == "h2d.local" and "announced" not in caplog.text
    _bambu("192.0.2.40")
    assert registry.detected(SERIAL, "192.0.2.41").ip == "192.0.2.41"


def test_changing_the_address_keeps_the_pin(both, manager):
    _bambu()
    registry.pin(SERIAL, "ab" * 32)
    c = client(both)
    assert post(c, f"printers/{SERIAL}/address", {"address": "h2d.local"}).status_code == 200
    p = registry.load()[SERIAL]
    assert p.ip == "h2d.local" and p.cert_fp == "ab" * 32 and p.access_code == "12345678"
    assert post(c, f"printers/{SERIAL}/address", {"address": "not an address"}).status_code == 400
    assert post(c, f"printers/{SERIAL}/address", {"address": "nosuch.example.com"}).status_code == 400
    assert registry.load()[SERIAL].ip == "h2d.local"


def test_a_new_address_with_the_access_code_saves_both_like_the_api(both, manager, kl):
    """The design, Hub page: the page's Change address dialog sends the Access Code for a Bambu Lab printer; the Hub saves it with the
    address and drops the old pin, as PATCH /api/printers does. A Klipper printer has no Access Code."""
    _bambu()
    registry.pin(SERIAL, "ab" * 32)
    c = client(both)
    r = post(c, f"printers/{SERIAL}/address", {"address": "h2d.local", "access_code": "87654321"})
    assert r.status_code == 200
    p = registry.load()[SERIAL]
    assert p.ip == "h2d.local" and p.access_code == "87654321" and not p.cert_fp
    r = post(c, f"printers/{SERIAL}/address", {"address": "192.0.2.40", "access_code": "not a code!"})
    assert r.status_code == 400 and r.json()["field"] == "access_code"
    assert registry.load()[SERIAL].ip == "h2d.local"                    # nothing written on a bad code
    r = post(c, f"printers/{kl.serial}/address", {"address": NAME, "access_code": "87654321"})
    assert r.status_code == 400 and r.json()["field"] == "access_code"


def test_the_terminal_menu_takes_a_name_too(env, names, monkeypatch, capsys):
    answers = iter(["b", "h2d.local", "H2D", SERIAL, "H2D"])        # Bambu, address, name, serial, model
    monkeypatch.setattr(cli.common, "_ask", lambda q: next(answers))
    monkeypatch.setattr(secret_input, "ask", lambda q: "12345678")
    printer_menu._printer_add(None)
    assert registry.load()[SERIAL].ip == "h2d.local"
    answers = iter(["b", "nosuch.local", "", "0948ZZ0A0000002", ""])
    monkeypatch.setattr(cli.common, "_ask", lambda q: next(answers))
    printer_menu._printer_add(None)
    assert "not added" in capsys.readouterr().err.lower() and "0948ZZ0A0000002" not in registry.load()


# ---------- Klipper: no Access Code, an optional key ----------
@pytest.mark.parametrize("failure", [None, Offline, Unauthorized])
def test_klipper_probe_asks_for_printer_info_without_saving(both, monkeypatch, failure):
    calls = []

    class Client:
        def __init__(self, host, port, key):
            calls.append((host, port, key))

        def info(self):
            if failure:
                raise failure("the key must never be shown")
            return {"state": "ready"}

    monkeypatch.setattr(printers_tab, "Moonraker", Client)
    c = client(both)
    path = "printers/klipper/probe"
    body = {"host": NAME, "port": "7126", "api_key": KEY}
    before = registry.load()
    assert post(c, path, body, code=None).status_code == 403
    for field, value in [("host", "user@printer.example.com"), ("port", "0"), ("api_key", "bad key")]:
        r = post(c, path, {**body, field: value})
        assert r.status_code == 400 and r.json()["field"] == field
    assert calls == []

    r = post(c, path, body)
    if failure is Unauthorized:
        assert r.status_code == 400 and r.json()["field"] == "api_key"
    else:
        assert r.status_code == 200 and r.json() == {"reachable": failure is None}
    assert calls == [(NAME, 7126, KEY)]
    assert KEY not in r.text and "the key must never be shown" not in r.text
    assert registry.load() == before


def test_a_klipper_printer_is_added_with_a_name_and_no_access_code(both, manager, caplog):
    caplog.set_level(logging.INFO, logger="spoolwarden")
    c = client(both)
    r = post(c, "printers/klipper", {"host": NAME, "name": "Workshop"})
    assert r.status_code == 200, r.text
    p = registry.load()[r.json()["serial"]]
    assert (p.family, p.host, p.port, p.access_code, p.api_key, p.configured) == ("klipper", NAME, 7125, "", "", True)
    assert manager.synced == 1 and "added from 192.0.2.20" in caplog.text


def test_the_api_key_is_write_only(both, manager, caplog):
    caplog.set_level(logging.INFO, logger="spoolwarden")
    c = client(both)
    r = post(c, "printers/klipper", {"host": NAME, "port": "7130", "name": "Workshop", "api_key": KEY})
    assert r.status_code == 200 and KEY not in r.text
    pid = r.json()["serial"]
    p = registry.load()[pid]
    assert p.api_key == KEY and p.port == 7130
    st = c.get("/setup/api/state", headers={"X-Setup-Code": CODE})
    row = next(x for x in st.json()["printers"]["list"] if x["serial"] == pid)
    assert row["api_key"] is True and KEY not in st.text and KEY not in caplog.text
    assert post(c, f"printers/{pid}/api_key", {"key": "with a space"}).status_code == 400
    assert post(c, f"printers/{pid}/api_key", {"key": "x" * 65}).status_code == 400
    assert registry.load()[pid].api_key == KEY
    assert post(c, f"printers/{pid}/api_key", {"key": ""}).json() == {"ok": True, "set": False}
    assert registry.load()[pid].api_key == ""


@pytest.mark.parametrize("body", [{"host": "not an address"}, {"host": "nosuch.example.com"}, {"host": NAME, "port": 0},
                                  {"host": NAME, "port": "x"}, {"host": NAME, "port": True}, {"host": NAME, "api_key": "a b"}])
def test_a_bad_klipper_add_changes_nothing(both, body):
    assert post(client(both), "printers/klipper", body).status_code == 400 and not registry.load()


def test_the_same_host_and_port_twice_is_refused(both, kl):
    assert post(client(both), "printers/klipper", {"host": NAME}).status_code == 409 and len(registry.load()) == 1


def test_a_name_for_a_printer_added_by_address_is_refused(both, manager, names):
    c = client(both)
    assert post(c, "printers/klipper", {"host": "192.0.2.77", "name": "Voron"}).status_code == 200
    r = post(c, "printers/klipper", {"host": NAME})
    assert r.status_code == 409 and "Voron" in r.text and len(registry.load()) == 1


def test_another_name_for_a_printer_added_by_name_is_refused(both, kl, names):
    r = post(client(both), "printers/klipper", {"host": "Workshop.Example.COM"})
    assert r.status_code == 409 and len(registry.load()) == 1


def test_an_address_a_found_entry_holds_for_a_printer_added_by_name_is_refused(both, kl, names):
    registry.detected_klipper("192.0.2.77", 7125, lookups=False)
    r = post(client(both), "printers/klipper", {"host": "192.0.2.77"})
    assert r.status_code == 409 and sum(p.configured for p in registry.load().values()) == 1


def test_changing_an_address_to_a_name_for_another_printer_is_refused(both, manager, names):
    c = client(both)
    assert post(c, "printers/klipper", {"host": "192.0.2.77", "name": "Voron"}).status_code == 200
    other = post(c, "printers/klipper", {"host": "192.168.50.40", "name": "Other"}).json()["serial"]
    r = post(c, f"printers/{other}/address", {"address": NAME})
    assert r.status_code == 409 and "Voron" in r.text and registry.load()[other].host == "192.168.50.40"


def test_changing_a_printer_to_another_name_for_itself_is_fine(both, kl, names):
    r = post(client(both), f"printers/{kl.serial}/address", {"address": "Workshop.Example.COM"})
    assert r.status_code == 200 and registry.load()[kl.serial].host == "Workshop.Example.COM"


def test_adding_what_a_scan_found_puts_that_entry_into_use(both, manager):
    p = registry.detected_klipper(NAME, 7125)
    assert not p.configured
    r = post(client(both), "printers/klipper", {"host": NAME, "name": "Workshop", "api_key": KEY})
    assert r.json()["serial"] == p.serial and len(registry.load()) == 1
    after = registry.load()[p.serial]
    assert after.configured and after.name == "Workshop" and after.api_key == KEY


def test_a_scan_knows_a_printer_added_by_name(both, kl, manager, scanned):
    """`kl` is at printer.example.com, which resolves to 192.0.2.77 here; a scan finding 192.0.2.77 reports
    that printer, and adds no second entry for it."""
    scanned.found = [("192.0.2.77", 7125)]
    r = post(client(both), "printers/scan", {})
    assert r.status_code == 200 and r.json()["found"] == [{"serial": kl.serial, "host": "192.0.2.77", "port": 7125, "configured": True}]
    assert list(registry.load()) == [kl.serial]
    assert registry.detected_klipper("192.0.2.77", 7125).serial == kl.serial              # the mDNS path is the same call
    assert registry.detected_klipper("192.0.2.77", 7126).serial != kl.serial              # another port is another printer


def test_adding_by_name_what_a_scan_found_by_address_is_one_printer(both, manager):
    found = registry.detected_klipper("192.0.2.77", 7125)
    r = post(client(both), "printers/klipper", {"host": NAME, "name": "Workshop"})
    assert r.status_code == 200 and r.json()["serial"] == found.serial and len(registry.load()) == 1
    after = registry.load()[found.serial]
    assert after.configured and after.name == "Workshop" and after.host == NAME        # the typed name is what's kept
    assert post(client(both), "printers/klipper", {"host": "192.0.2.77"}).status_code == 409


def test_an_address_another_printer_has_is_refused(both, kl, manager):
    other = registry.add_klipper("Other", "192.168.1.9", 7125)
    c = client(both)
    r = post(c, f"printers/{other.serial}/address", {"address": "192.0.2.77"})
    assert r.status_code == 409 and "Workshop" in r.json()["error"]
    assert post(c, f"printers/{other.serial}/address", {"address": NAME}).status_code == 409
    assert post(c, f"printers/{other.serial}/address", {"address": "192.0.2.77", "port": 7126}).status_code == 200


def test_a_scanned_printer_goes_into_use_from_its_row(both, manager):
    p = registry.detected_klipper(NAME, 7125)
    c = client(both)
    assert post(c, f"printers/{p.serial}/connect", {"api_key": KEY}).status_code == 200
    assert registry.load()[p.serial].configured and registry.load()[p.serial].api_key == KEY


def test_lane_data_and_rename(both, kl, manager):
    c = client(both)
    assert post(c, f"printers/{kl.serial}/lane_data", {"mode": "on"}).status_code == 200
    assert registry.load()[kl.serial].lane_data == "on"
    assert post(c, f"printers/{kl.serial}/lane_data", {"mode": "sometimes"}).status_code == 400
    assert post(c, f"printers/{kl.serial}/rename", {"name": "Bench"}).status_code == 200
    assert registry.load()[kl.serial].name == "Bench"
    assert post(c, f"printers/{kl.serial}/rename", {"name": "  "}).status_code == 400
    assert post(c, f"printers/{kl.serial}/address", {"address": "h2d.local", "port": 7130}).status_code == 200
    assert (registry.load()[kl.serial].host, registry.load()[kl.serial].port) == ("h2d.local", 7130)


def test_setup_rename_reports_the_locked_outcome(both, kl, manager, caplog):
    caplog.set_level(logging.INFO, logger="spoolwarden")
    c = client(both)
    path = f"printers/{kl.serial}/rename"
    assert post(c, path, {"name": "Bench"}, code=None).status_code == 403
    assert registry.load()[kl.serial].name == "Workshop"
    for _ in range(2):
        response = post(c, path, {"name": "Bench"})
        assert response.status_code == 200 and response.json() == {"ok": True}
    assert manager.synced == 2
    assert caplog.text.count(f"printer {kl.serial} renamed from") == 1
    assert caplog.text.count(f"printer {kl.serial} name unchanged from") == 1


def test_setup_collision_repeat_is_unchanged(both, kl, caplog):
    caplog.set_level(logging.INFO, logger="spoolwarden")
    _bambu()
    c = client(both)
    for _ in range(2):
        assert post(c, f"printers/{kl.serial}/rename", {"name": "H2D"}).status_code == 200
    assert registry.load()[kl.serial].name == "H2D 2"
    assert caplog.text.count(f"printer {kl.serial} renamed from") == 1
    assert caplog.text.count(f"printer {kl.serial} name unchanged from") == 1


def test_setup_rename_refusal_never_reports_success(both, kl, manager, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="spoolwarden")

    def blocked(*args, **kwargs):
        raise registry.RenameBlocked("Unfinished rename")

    monkeypatch.setattr(registry, "rename_with_result", blocked)
    response = post(client(both), f"printers/{kl.serial}/rename", {"name": "Bench"})
    assert response.status_code == 409 and response.json()["field"] == "name"
    assert manager.synced == 0 and registry.load()[kl.serial].name == "Workshop"
    assert f"printer {kl.serial} renamed" not in caplog.text
    assert f"printer {kl.serial} name unchanged" not in caplog.text


def test_controls_are_for_their_own_family(both, kl):
    _bambu()
    c = client(both)
    assert post(c, f"printers/{SERIAL}/api_key", {"key": KEY}).status_code == 400
    assert post(c, f"printers/{SERIAL}/lane_data", {"mode": "on"}).status_code == 400
    assert post(c, f"printers/{SERIAL}/detect", {}, code=None).status_code == 400
    assert post(c, f"printers/{kl.serial}/unpin", {"access_code": "12345678"}).status_code == 400
    assert post(c, f"printers/{kl.serial}/map", {}).status_code == 400
    assert post(c, f"printers/{kl.serial}/code", {"access_code": "12345678"}).status_code == 400


@pytest.mark.parametrize("body", [{}, {"access_code": ""}, {"access_code": "bad code!"}])
def test_unpin_needs_the_access_code_in_the_same_request(both, body):
    _bambu()
    registry.pin(SERIAL, "ab" * 32)
    c = client(both)
    assert post(c, f"printers/{SERIAL}/unpin", body).status_code == 400
    assert registry.load()[SERIAL].cert_fp == "ab" * 32       # nothing changed


def test_unpin_with_an_access_code_clears_the_pin_and_saves_the_code(both):
    _bambu()
    registry.pin(SERIAL, "ab" * 32)
    c = client(both)
    assert post(c, f"printers/{SERIAL}/unpin", {"access_code": "87654321"}).status_code == 200
    p = registry.load()[SERIAL]
    assert p.cert_fp == "" and p.access_code == "87654321"


def test_unpin_refuses_a_printer_never_set_up(both):
    registry.upsert(registry.Printer(SERIAL, "Found", "", "192.0.2.41", "", False))
    c = client(both)
    assert post(c, f"printers/{SERIAL}/unpin", {"access_code": "87654321"}).status_code == 409
    p = registry.load()[SERIAL]
    assert not p.configured and p.access_code == ""


def test_a_family_whose_module_is_off_has_no_controls(env, helper, manager, names):
    app = make(env, helper, manager, drop=frozenset({"klipper"}))
    c = client(app)
    assert post(c, "printers/klipper", {"host": NAME}).status_code == 409
    assert post(c, "printers/scan", {}).status_code == 409
    assert post(c, "printers/pack", {}, code=None).status_code == 409


@pytest.mark.parametrize("path, body", [
    ("printers/klipper", {"host": NAME}), ("printers/scan", {}), ("printers/{s}/rename", {"name": "x"}),
    ("printers/{s}/address", {"address": NAME}), ("printers/{s}/unpin", {}), ("printers/{s}/connect", {}),
    ("printers/{s}/api_key", {"key": KEY}), ("printers/{s}/lane_data", {"mode": "on"}), ("printers/{s}/map", {}),
    ("printers/{s}/map/stop", {})])
def test_every_change_needs_the_code(both, kl, path, body):
    c = client(both)
    path = path.format(s=kl.serial)
    assert post(c, path, body, code=None).status_code == 403
    assert post(c, path, body, code="00000000").status_code == 403
    assert post(c, path, body, headers={"Origin": "https://elsewhere.example"}).status_code == 403


# ---------- the scan ----------
@pytest.fixture
def scanned(monkeypatch):
    calls = type("Calls", (list,), {})()        # the subnets asked for; `.found` is what the scan answers

    def scan(net, port=None):
        calls.append(str(net))
        return list(calls.found)
    calls.found = [("192.0.2.50", 7125)]
    monkeypatch.setattr(discovery, "scan", scan)
    monkeypatch.setattr(discovery, "own_subnet", lambda: __import__("ipaddress").ip_network("192.168.1.0/24"))
    return calls


def test_scan_finds_and_lists_for_picking(both, scanned, caplog):
    caplog.set_level(logging.INFO, logger="spoolwarden")
    c = client(both)
    r = post(c, "printers/scan", {})
    assert r.status_code == 200 and scanned == ["192.168.1.0/24"]
    row = r.json()["found"][0]
    assert (row["host"], row["port"], row["configured"]) == ("192.0.2.50", 7125, False)
    assert any(x["host"] == "192.0.2.50" and x["configured"] is False
               for x in c.get("/setup/api/state", headers={"X-Setup-Code": CODE}).json()["printers"]["list"])
    assert "1 found" in caplog.text


def test_scans_are_spaced_server_wide(both, scanned):
    c = client(both)
    assert post(c, "printers/scan", {}).status_code == 200
    r = post(client(both, who=("192.0.2.21", 50000)), "printers/scan", {"subnet": "10.0.0.0/24"})
    assert r.status_code == 429 and scanned == ["192.168.1.0/24"]


@pytest.mark.parametrize("subnet", ["8.8.8.0/24", "127.0.0.0/24", "169.254.1.0/24", "224.0.0.0/24", "10.0.0.0/16", "2001:db8::/120", "nope"])
def test_a_scan_stays_on_a_private_small_network(both, scanned, subnet):
    assert post(client(both), "printers/scan", {"subnet": subnet}).status_code == 400 and scanned == []


# ---------- the printer pack, Detect ----------
def test_pack_shows_the_commands(both, monkeypatch):
    monkeypatch.setattr(klipper_cli, "pack_info", lambda v, cfg: {"version": "0.4.3", "sha256": "ab", "url": "u", "lines": ["curl x", "sha256sum y"]})
    r = post(client(both), "printers/pack", {}, code=None)
    assert r.status_code == 200 and r.json() == {"version": "0.4.3", "lines": ["curl x", "sha256sum y"]}


def test_a_pack_it_can_not_check_gives_no_command(both, monkeypatch):
    def bad(v, cfg):
        raise release.ReleaseError("a bad signature")
    monkeypatch.setattr(klipper_cli, "pack_info", bad)
    r = post(client(both), "printers/pack", {}, code=None)
    assert r.status_code == 409 and "bad signature" in r.json()["error"] and "lines" not in r.json()


def test_detect_never_returns_the_key(both, kl, monkeypatch):
    registry.set_api_key(kl.serial, KEY)
    monkeypatch.setattr(klipper_cli, "detect", lambda p: {"ok": True, "problem": None, "message": "", "model": "Voron", "verified": True, "slots": ["T0"], "spoolman": None})
    r = post(client(both), f"printers/{kl.serial}/detect", {}, code=None)
    assert r.status_code == 200 and r.json()["model"] == "Voron" and KEY not in r.text


# ---------- slot mapping on the server's own Mapper ----------
@pytest.fixture
def mapped(env, helper, manager, names, monkeypatch):
    fake = FakeMapper()
    import spoolwarden.api as api
    from spoolwarden.inventory_client import InventoryClient
    on = modules.enabled(__import__("spoolwarden.config", fromlist=["load"]).load()) | {"klipper"}
    app = api.create_app(InventoryClient("http://127.0.0.1:9"), printers=manager, camera_hub=object(), mapper=fake, enabled_modules=on,
                         setup={"helper": helper, "hosts": lambda: {HOSTNAME}})
    return app, fake


def test_map_starts_follows_and_stops(mapped):
    app, fake = mapped
    _bambu()
    c = client(app)
    r = post(c, f"printers/{SERIAL}/map", {})
    assert r.status_code == 200 and r.json()["job_id"] == "job-1" and fake.started == [SERIAL]
    v = c.get(f"/setup/api/printers/{SERIAL}/map")
    assert v.status_code == 200 and v.json()["step"] == "testing slot A1"
    assert post(c, f"printers/{SERIAL}/map/stop", {}).status_code == 200 and fake.stopped == [SERIAL]
    assert fake.stop_pending == [False]      # a Stop with no job must not leave a pending abort for the next map


@pytest.mark.parametrize("error, words", [
    (mapping.AlreadyRunning(SERIAL), ""), (mapping.CertChanged(SERIAL), "certificate"), (PrinterBusy("printing"), "busy"),
    (PrinterOffline(SERIAL), "offline")])
def test_a_map_that_cant_start_says_why(mapped, error, words):
    app, fake = mapped
    _bambu()
    fake.fail = error
    r = post(client(app), f"printers/{SERIAL}/map", {})
    assert r.status_code == 409 and words in r.json()["error"]


def test_no_mapper_no_map(env, helper, manager, names):
    app = make(env, helper, manager, drop=frozenset({"printers"}), add=frozenset({"klipper"}))
    _bambu()
    assert post(client(app), f"printers/{SERIAL}/map", {}).status_code == 409


# ---------- the page ----------
def test_the_tab_has_its_own_script_under_the_same_csp(both):
    c = client(both)
    page = c.get("/setup").text
    assert "/setup/setup_printers.js" in page
    r = c.get("/setup/setup_printers.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]


def test_the_script_keeps_the_page_rules():
    text = (STATIC / "setup_printers.js").read_text(encoding="utf-8")
    assert "innerHTML" not in text and "eval(" not in text and "http" not in text


def test_the_add_form_asks_a_klipper_printer_for_no_access_code():
    add_text = (STATIC / "setup_printers_add.js").read_text(encoding="utf-8")
    text = (STATIC / "setup_printers.js").read_text(encoding="utf-8")
    klipper = add_text.split('family === "klipper" ? ["printers/klipper", {')[1].split("}]")[0]
    assert "access_code" not in klipper and "api_key" in klipper
    assert "klipperOnly = [f.host, f.port, f.api_key]" in add_text and "access_code" not in add_text.split("klipperOnly = [")[1].split("]")[0]
    acts = text.split("function actionsOf(p, box)")[1].split("\n}\n")[0]
    klipper_acts = acts.split("else if (klip) {")[1].split("} else {")[0]
    assert "accessCode" not in klipper_acts and "access_code" not in klipper_acts


def test_a_running_mapping_is_followed_again_after_a_reload(mapped):
    """The row says when this server's Mapper runs a job for the printer, and the page follows it (progress
    and Stop) as it draws, not only from the Map slots click; a refused start also joins a job that is running."""
    app, fake = mapped
    fake.running_for = set()
    fake.running = lambda serial: serial in fake.running_for
    _bambu()
    c = client(app)
    rows = c.get("/setup/api/state", headers={"X-Setup-Code": CODE}).json()["printers"]["list"]
    assert [r["mapping"] for r in rows if r["serial"] == SERIAL] == [False]
    fake.running_for.add(SERIAL)
    rows = c.get("/setup/api/state", headers={"X-Setup-Code": CODE}).json()["printers"]["list"]
    assert [r["mapping"] for r in rows if r["serial"] == SERIAL] == [True]
    text = (STATIC / "setup_printers.js").read_text(encoding="utf-8")
    actions_text = (STATIC / "setup_printers_actions.js").read_text(encoding="utf-8")
    assert "if (p.mapping) followMap(p, box);" in text
    start = actions_text.split("export async function startMap(p, box)")[1].split("\n}\n")[0]
    assert 'state === "running") followMap(p, box)' in start


def test_a_family_with_its_module_off_is_not_rendered():
    add_text = (STATIC / "setup_printers_add.js").read_text(encoding="utf-8")
    text = (STATIC / "setup_printers.js").read_text(encoding="utf-8")
    assert "const type = P.bambu && P.klipper ? SW.segmented(" in add_text      # the type choice only with both on
    assert "S.printers.klipper ? E(\"div\", \"printers-tools\", scanBlock(), addonBlock()) : null" in add_text
    assert "[printersList, toolCards, familyNote]" in text


def test_map_by_loading_filament_on_a_klipper_printer(env, helper, manager, kl):
    """The page's routes reach the Klipper family's session (bridge/klipper/manual.py), not the Bambu mapper."""
    from spoolwarden.bridge import family
    from spoolwarden.bridge.klipper import manual as kmanual
    from test_klipper_manual_map import StubFamily
    k = type("K", (), {"manual": kmanual.KlipperManualMaps(StubFamily(labels=("T0",))), "sync": lambda self: None})()
    c = client(make(env, helper, family.Printers(bambu=manager, klipper=k), add=frozenset({"klipper"})))
    r = post(c, f"printers/{kl.serial}/manual-map/start")
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["step"]["position"]["label"] == "T0"
    r = post(c, f"printers/{kl.serial}/manual-map/stop", {"session": s["session"]})
    assert r.status_code == 200 and r.json()["open"] is False


def test_map_by_loading_filament_on_klipper_without_its_family_is_refused(both, kl):
    r = post(client(both), f"printers/{kl.serial}/manual-map/start")
    assert r.status_code == 409


def test_the_printers_tab_uses_the_hubs_live_view_and_the_page_menu():
    text = (STATIC / "setup_printers.js").read_text(encoding="utf-8")
    assert "globalThis.printerLive(p)" in text
    assert "printers_live_view" not in text and "hubWebMenuItem()" in text


# ---------- printer reports on the setup page (the user, 2026-11-10: "available on the computer setup page as well") ----------
def test_collect_list_and_download_a_report(mapped):
    app, fake = mapped
    _bambu()
    c = client(app)
    assert post(c, f"printers/{SERIAL}/report", {}, code=None).status_code in (401, 403)       # the code, as every write
    r = post(c, f"printers/{SERIAL}/report", {})
    assert r.status_code == 200 and r.json()["name"].startswith("printer-report-")
    v = post(c, f"printers/{SERIAL}/reports", {}).json()
    assert [x["name"] for x in v["reports"]] == [r.json()["name"]] and "never holds" in v["never"]
    d = post(c, f"printers/{SERIAL}/reports/{r.json()['name']}", {})
    assert d.status_code == 200 and d.content == b"<printer-report format='1'/>"
    assert f'filename="{r.json()["name"]}"' in d.headers["content-disposition"]


@pytest.mark.parametrize("name", ["..%2Fprinters.xml", "printers.xml", "printer-report-H2D-20261110-120000.xml.bak",
                                  "printer-report-H2D-20261110-120000.xml"])
def test_only_a_kept_report_downloads(mapped, name):
    app, _ = mapped
    _bambu()
    assert post(client(app), f"printers/{SERIAL}/reports/{name}", {}).status_code == 404


@pytest.mark.parametrize("name", ["printers.xml", "printers.xml.bak", "notes.txt", "..%2Fdecoy.txt", "%2E%2E%2Fdecoy.txt",
                                  "printer-report-H2D-20261110-120000.xml.bak", "printer-report-H2D-20261110-120000.XML"])
def test_a_file_that_exists_but_is_not_a_report_name_is_refused(mapped, name):
    """The 404s above could come from a file that is simply not there; here every name has a real file behind it."""
    app, _ = mapped
    _bambu()
    from spoolwarden import config
    d = config.paths().state / "printers" / SERIAL
    d.mkdir(parents=True, exist_ok=True)
    for decoy in (d / "printers.xml", d / "printers.xml.bak", d / "notes.txt", d.parent / "decoy.txt",
                  d / "printer-report-H2D-20261110-120000.xml.bak", d / "printer-report-H2D-20261110-120000.XML"):
        decoy.write_text("<secret/>")
    good = d / "printer-report-H2D-20261110-120000.xml"
    good.write_text("<printer-report format='1'/>")
    c = client(app)
    assert post(c, f"printers/{SERIAL}/reports/{name}", {}).status_code == 404
    assert post(c, f"printers/{SERIAL}/reports/{good.name}", {}).status_code == 200        # the folder is the right one


@pytest.mark.parametrize("name", ["", None, "printers.xml", "../printers.xml", "printer-report-H2D-20261110-120000.xml.bak",
                                  "printer-report-H2D-20261110-120000.xml/", "x/printer-report-H2D-20261110-120000.xml",
                                  "printer-report-H2D-20261110-120000.xml\n"])
def test_read_saved_takes_only_a_report_name(mapped, name):
    from spoolwarden import config
    from spoolwarden.bridge import printer_report
    d = config.paths().state / "printers" / SERIAL
    d.mkdir(parents=True, exist_ok=True)
    (d / "printers.xml").write_text("<secret/>")
    (d.parent / "printers.xml").write_text("<secret/>")
    (d / "printer-report-H2D-20261110-120000.xml").write_bytes(b"ok")
    assert printer_report.read_saved(SERIAL, "printer-report-H2D-20261110-120000.xml") == b"ok"
    with pytest.raises(FileNotFoundError):
        printer_report.read_saved(SERIAL, name)


@pytest.mark.skipif(__import__("sys").platform == "win32", reason="POSIX links")
def test_a_planted_link_is_not_followed(mapped, tmp_path):
    app, _ = mapped
    _bambu()
    from spoolwarden import config
    d = config.paths().state / "printers" / SERIAL
    d.mkdir(parents=True, exist_ok=True)
    secret = tmp_path / "secret"
    secret.write_text("not a report")
    (d / "printer-report-H2D-20261110-120000.xml").symlink_to(secret)
    c = client(app)
    assert post(c, f"printers/{SERIAL}/reports", {}).json()["reports"] == []
    assert post(c, f"printers/{SERIAL}/reports/printer-report-H2D-20261110-120000.xml", {}).status_code == 404


def test_an_offline_printer_says_so(mapped):
    app, fake = mapped
    _bambu()
    fake.fail = PrinterOffline(SERIAL)
    r = post(client(app), f"printers/{SERIAL}/report", {})
    assert r.status_code == 409 and "saved nothing" in r.json()["error"]


def test_the_row_says_when_a_report_would_help(mapped):
    app, _ = mapped
    _bambu()
    from spoolwarden import config
    import json
    d = config.paths().state / "printers" / SERIAL
    d.mkdir(parents=True, exist_ok=True)
    (d / mapping.STATUS_FILE).write_text(json.dumps({"job_id": "x", "state": "done", "step": "", "problems": [],
                                                     "report_wanted": "no_scheme"}), encoding="utf-8")
    row = next(p for p in client(app).get("/setup/api/state", headers={"X-Setup-Code": CODE}).json()["printers"]["list"]
               if p["serial"] == SERIAL)
    assert row["report_why"]
    js = (STATIC / "setup_printers.js").read_text(encoding="utf-8") + (STATIC / "setup_printers_actions.js").read_text(encoding="utf-8")
    assert "printers_collect_report" in js and "printers_saved_reports" in js and "function openReports(" in js and "report_why" in js


def test_the_states_read_says_which_bambu_printers_hold_a_slot_map(both, kl):
    """The design, Hub page: the Connection column says "Slots mapped" for a printer whose map the Hub holds. The read stays light (a file
    check, no connection) and a Klipper printer has no such field."""
    from spoolwarden.bridge import ams
    _bambu()
    c = client(both)
    locked = c.get("/setup/api/printers/states").json()
    assert locked["printers_redacted"] is True
    assert [r["serial"] for r in locked["printers"]] == ["locked-1", "locked-2"]
    rows = {r["serial"]: r for r in c.get("/setup/api/printers/states", headers={"X-Setup-Code": CODE}).json()["printers"]}
    assert rows[SERIAL]["mapped"] is False and "mapped" not in rows[kl.serial]
    ams.save_map(SERIAL, ams.SlotMap(slots={"A1": {"ams_id": 0, "tray_id": 0, "global_id": 0}}))
    rows = {r["serial"]: r for r in c.get("/setup/api/printers/states", headers={"X-Setup-Code": CODE}).json()["printers"]}
    assert rows[SERIAL]["mapped"] is True


def test_every_action_of_a_printer_row_is_still_in_the_script():
    """kept every action of the old cards: each one is reachable from the expansion and the row's menu."""
    text = (STATIC / "setup_printers.js").read_text(encoding="utf-8")
    acts = text.split("function actionsOf(p, box)")[1].split("\n}\n")[0]
    for key in ("common_connect", "printers_detect", "printers_map_loading", "printers_map_slots", "common_rename", "printers_change_address",
                "printers_set_key", "printers_clear_key", "printers_replace_access_code", "printers_collect_report", "printers_saved_reports",
                "printers_forget_cert", "printers_forget"):
        assert f'SW.t("{key}")' in acts or f'"{key}"' in acts, key
    assert 'api(printerPath(p, "lane_data")' in text and "printersTab" in text and "usePrinter" in text and "forgetPrinter(p, box, \"dismiss\")" in text



def test_every_action_of_the_add_scan_and_add_on_cards_is_still_in_the_script():
    """kept what the old cards did: add (Bambu Lab and Klipper), scan with its subnet, Use this printer, the
    commands with Copy, the unavailable text, and the old cards are gone."""
    text = (STATIC / "setup_printers.js").read_text(encoding="utf-8") + (STATIC / "setup_printers_add.js").read_text(encoding="utf-8")
    for call in ('api(path, { ...body, code: theCode() })', 'api("printers/scan", { subnet: typed, code: theCode() })', 'api("printers/pack", {})',
                 '"printers/klipper"', 'usePrinter(p, boxFor("printer:" + p.serial))', 'action: "copy"', "printers_result_addon_unavailable",
                 "printers_result_scan_soon", "printers_result_scan_running", "printers_result_scan_refused", "printers_add_error_itself",
                 "printers_add_error_serial", "openAddDrawer", "#printers/add"):
        assert call in text, call
    for gone in ("function addCard", "function scanCard", "function packCard", 'h("input"', 'h("select"', "secret("):
        assert gone not in text, gone


def test_the_scan_refusals_name_the_subnet_field(both, scanned):
    c = client(both)
    for subnet in ("8.8.8.0/24", "10.0.0.0/16", "nope"):
        r = post(c, "printers/scan", {"subnet": subnet})
        assert r.status_code == 400 and r.json()["field"] == "subnet", subnet


def test_the_add_on_refusal_carries_its_reason_and_the_page_reads_that_not_the_text(both, monkeypatch):
    """The page shows the add-on text and Try again from the reply's `reason`, so a rewording cannot break it."""
    from spoolwarden import klipper_cli, release

    def bad(v, cfg):
        raise release.ReleaseError("a bad signature")
    monkeypatch.setattr(klipper_cli, "pack_info", bad)
    r = post(client(both), "printers/pack", {}, code=None)
    assert r.status_code == 409 and r.json()["reason"] == "a bad signature"
    js = (STATIC / "setup_printers_add.js").read_text(encoding="utf-8")
    assert "e.data.reason" in js and "pack command" not in js and "add-on command" not in js


def test_extension_setup_routes_keep_discovery_and_onboarding_guarded(env, helper, manager, monkeypatch):
    from spoolwarden.bridge import family, onboarding
    from types import SimpleNamespace
    from spoolwarden.setup_page import SetupPage

    provider = SimpleNamespace(discover=lambda: [onboarding.Candidate("candidate1", "Test")])
    printers = family.Printers(providers={"extra": provider})
    page = SetupPage(printers, families={"extra"}, helper=helper)
    assert page.families == frozenset({"extra"})
    monkeypatch.setattr(family.demo, "is_on", lambda: False)
    assert printers.extension_catalogue() == [{"family": "extra", "operations": ["discover"]}]
    assert onboarding.discover(printers, "extra") == [{"id": "candidate1", "name": "Test", "model": "", "family": "extra"}]


def _listener_on(monkeypatch, addresses):
    """A native Hub whose Klipper listener is on, a helper whose op runs here, and `addresses` (host -> its one address)."""
    import ipaddress
    import os
    import types

    from spoolwarden import apply, config, moonraker_takeover as takeover
    from spoolwarden.enterprise.auth import helper_client
    from spoolwarden.helper import ops_printers, protocol

    applied = []        # what the root side applied
    monkeypatch.setattr(apply, "execute", lambda actions: applied.extend(actions))
    monkeypatch.setattr(takeover, "_look", lambda: takeover.PortLook("listener"))
    monkeypatch.setattr(takeover, "_hub_url", lambda ip: f"http://192.168.50.2:{takeover.PORT}")
    monkeypatch.setattr(takeover, "_api_clients", lambda: types.SimpleNamespace(clients=(), bind=None, allow_entries=lambda: ()))
    monkeypatch.setattr(takeover, "_addresses", lambda p: {ipaddress.IPv4Address(addresses[p.host])} if p.host in addresses else set())
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    from spoolwarden import inventory_migration as mig
    monkeypatch.setattr(mig, "ROOT_UID", os.getuid() if hasattr(os, "getuid") else 0)       # the queue is the test user's here
    monkeypatch.setattr(mig, "FOLLOW_SETTLE_S", 0)
    monkeypatch.setattr(mig, "follow_queue_path", lambda: config.paths().state / "klipper-follow-queue")      # not the system backups folder

    def helper(req):        # the op answers, then the job unit it started runs
        reply = {"ok": True, "status": 200, **ops_printers._klipper_listener(protocol.normalise(req))}
        mig.run_pending()
        return reply

    helper_client.set_transport(helper)
    config.save({**config.load_raw(), "inventory_backend": "native", "web": {"lan": ["0.0.0.0/0", "::/0"]},
                 "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.40"]}})
    return applied


@POSIX_QUEUE
def test_registering_a_klipper_printer_in_the_console_admits_it_when_the_listener_is_on(both, names, monkeypatch):
    from spoolwarden import config
    from spoolwarden import moonraker_takeover as takeover
    from spoolwarden.enterprise.auth import helper_client
    c = client(both)
    applied = _listener_on(monkeypatch, {NAME: "192.168.50.18"})
    asked, inner = [], helper_client._TRANSPORT       # what the console's route sent the helper
    helper_client.set_transport(lambda req: asked.append(req) or inner(req))
    try:
        r = post(c, "printers/klipper", {"host": NAME, "name": "Near"})
    finally:
        helper_client.set_transport(None)
    assert len(asked) == 1 and asked[0]["op"] == "klipper_listener" and asked[0]["code"] == CODE        # the console holds the code: the helper is asked with it
    assert r.status_code == 200 and r.json()["listener"] == takeover.FOLLOWING_NOTE
    assert config.load()["native_moonraker"]["clients"] == ["192.168.50.18"]       # the written policy
    assert any(a.kind == "install_file" and "IPAddressAllow=192.168.50.18/32" in str(a.arg) for a in applied)


@POSIX_QUEUE
def test_forgetting_a_klipper_printer_in_the_console_removes_it_from_the_listener(both, names, monkeypatch, tmp_path):
    from spoolwarden import config
    from spoolwarden import moonraker_takeover as takeover
    from spoolwarden.enterprise.auth import helper_client
    c = client(both)
    near, far = registry.add_klipper("Near", "near.example", 7125), registry.add_klipper("Far", "far.example", 7125)
    _listener_on(monkeypatch, {"near.example": "192.168.50.18", "far.example": "192.168.50.19"})
    config.save({**config.load_raw(), "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18", "192.168.50.19"]}})
    policy = tmp_path / "policy.json"     # the listener's policy as the job leaves it (the applied actions are not run here)
    policy.write_text('{"armed": true, "bind": "0.0.0.0", "clients": ["192.168.50.18"]}', encoding="utf-8")
    monkeypatch.setattr(takeover, "POLICY", policy)
    try:
        r = post(c, f"printers/{far.serial}/forget", {})
    finally:
        helper_client.set_transport(None)
    assert r.status_code == 200 and r.json()["listener"] == ("The printer list of the Klipper compatibility listener holds only "
                                                             "registered printers and NFC readers.")
    assert config.load()["native_moonraker"]["clients"] == ["192.168.50.18"]
    assert near.serial in registry.load()


@POSIX_QUEUE
def test_putting_a_scanned_klipper_printer_into_use_in_the_console_admits_it_when_the_listener_is_on(both, names, monkeypatch):
    """`connect` goes through the same registration as `add` and `address`: the helper is asked with the code."""
    from spoolwarden import config
    from spoolwarden import moonraker_takeover as takeover
    from spoolwarden.enterprise.auth import helper_client
    c = client(both)
    found = registry.detected_klipper(NAME, 7125, "Near")       # a scan found it; it is not in use yet
    applied = _listener_on(monkeypatch, {NAME: "192.168.50.18"})
    asked, inner = [], helper_client._TRANSPORT       # what the console's route sent the helper
    helper_client.set_transport(lambda req: asked.append(req) or inner(req))
    try:
        r = post(c, f"printers/{found.serial}/connect", {})
    finally:
        helper_client.set_transport(None)
    assert len(asked) == 1 and asked[0]["op"] == "klipper_listener" and asked[0]["code"] == CODE and asked[0]["change"] == "add"
    assert r.status_code == 200 and r.json()["listener"] == takeover.FOLLOWING_NOTE
    assert config.load()["native_moonraker"]["clients"] == ["192.168.50.18"]       # the written policy
    assert any(a.kind == "install_file" and "IPAddressAllow=192.168.50.18/32" in str(a.arg) for a in applied)


def test_putting_a_scanned_klipper_printer_into_use_with_the_listener_off_offers_the_switch(both, names):
    from spoolwarden import config
    config.save({**config.load_raw(), "inventory_backend": "native"})
    found = registry.detected_klipper(NAME, 7125, "Near")
    r = post(client(both), f"printers/{found.serial}/connect", {})
    assert r.status_code == 200 and "klipper-compat --follow" in r.json()["listener"]


def test_a_listener_that_is_off_offers_itself_on_the_console_add(both, names):
    from spoolwarden import config
    config.save({**config.load_raw(), "inventory_backend": "native"})
    r = post(client(both), "printers/klipper", {"host": "printer.example.com"})
    assert r.status_code == 200 and "klipper-compat --follow" in r.json()["listener"]
