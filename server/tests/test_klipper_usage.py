"""Klipper usage log (Moonraker deducts, the kit only records) and the Spoolman check (spec §6 Usage)."""
import json
import time
from pathlib import Path

import pytest

from spoolwarden.bridge import registry
from spoolwarden.bridge.klipper import hardware as kh
from spoolwarden.bridge.klipper import moonraker as mr
from spoolwarden.bridge.klipper import usage as kusage
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.spoolman import Spoolman

DATA = Path(__file__).parent / "data" / "klipper"


def wait_for(pred, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.03)
    return False


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    kh._reset_cache()
    yield
    kh._reset_cache()


def history_job(**kw):
    """The newest job of the recorded history, ended an hour ago: the log drops jobs older than 13 months."""
    jobs = json.loads((DATA / "SV08-MAX" / "history.json").read_text())["jobs"]
    ended = time.time() - 3600      # the job's end; its length stays as recorded
    return {**jobs[0], "start_time": ended - jobs[0]["total_duration"], "end_time": ended, **kw}


def test_record_and_entries():
    e = kusage.record("sv08-max", history_job(), 10)
    assert e["id"].startswith("k-") and e["source"] == "moonraker"
    assert e["spool_id"] == 7 and e["filament_mm"] == pytest.approx(4321.5, abs=0.01)
    assert e["grams"] == pytest.approx(12.97)
    got = kusage.entries("sv08-max", 36500)
    assert [x["id"] for x in got] == [e["id"]]
    assert got[0]["can_undo"] is False and got[0]["undone"] is False
    assert kusage.entries("sv08-max", 0) == [] or all(x["ended"] for x in kusage.entries("sv08-max", 0))


def test_a_stopped_job_gets_its_share_of_the_weight():
    meta = {"filament_total": 4000.0, "filament_weight_total": 12.0}
    job = history_job(status="cancelled", filament_used=1000.0, job_id="000101", metadata=meta)
    assert kusage.record("p", job, None)["grams"] == pytest.approx(3.0)
    over = history_job(status="error", filament_used=9000.0, job_id="000102", metadata=meta)
    assert kusage.record("p", over, None)["grams"] == pytest.approx(12.0)


def test_a_stopped_job_without_lengths_has_no_grams():
    meta = {"filament_weight_total": 12.0}
    job = history_job(status="cancelled", job_id="000103", metadata=meta)
    assert kusage.record("p", job, None)["grams"] is None
    done = history_job(status="completed", job_id="000104", metadata=meta)
    assert kusage.record("p", done, None)["grams"] == pytest.approx(12.0)


def test_real_timestamps_keep_full_precision():
    # a 6-significant-digit format turned both times of a 23-minute print into the same 10-digit number
    day_ago = int(time.time()) - 86400      # whole seconds, so that the fractions below are the ones written
    started, ended = day_ago + 0.917, day_ago + 1377 + 0.388        # the print's two times
    job = {**history_job(), "job_id": "000099", "start_time": started, "end_time": ended,
           "filament_used": 4321.123456789012}
    kusage.record("p", job, None)
    got = kusage.entries("p", 36500)[0]
    assert got["started"] == started and got["ended"] == ended
    assert got["filament_mm"] == 4321.123456789012


def test_record_same_job_once():
    kusage.record("p", history_job(), 10)
    kusage.record("p", history_job(), 10)
    assert len(kusage.entries("p", 36500)) == 1


def test_cap_2000():
    assert kusage.RETENTION_MONTHS == 13
    old_ts = time.time() - 450 * 86400
    kusage._write("p", [{
        "id": "k-old", "job": "old", "file": "old.gcode", "started": old_ts - 60, "ended": old_ts,
        "status": "completed", "spool_id": 1, "filament_mm": 100.0, "grams": 10.0, "source": "moonraker",
    }])
    kusage.record("p", history_job(job_id="new"), 1)
    ids = [e["job"] for e in kusage.entries("p", 36500)]
    assert "new" in ids and "old" not in ids


def test_entries_missing_or_broken_file(tmp_path):
    assert kusage.entries("none", 30) == []
    d = registry.config.paths().state / "printers" / "bad"
    d.mkdir(parents=True)
    (d / "usage.xml").write_text("<nope")
    assert kusage.entries("bad", 30) == []


class Recorder:
    def __init__(self, sm):
        self.sm, self.calls = sm, []

    def get(self, path):
        return self.sm.get(path)

    def put(self, path, body):
        self.calls.append(("PUT", path))
        return self.sm.put(path, body)

    def patch(self, path, body):
        self.calls.append(("PATCH", path))
        return self.sm.patch(path, body)

    def post(self, path, body):
        self.calls.append(("POST", path))
        return self.sm.post(path, body)


@pytest.fixture
def printer(moonraker, spoolman_url):
    moonraker.objects = json.loads((DATA / "SV08-MAX" / "objects.json").read_text())["objects"]
    moonraker.status = json.loads((DATA / "SV08-MAX" / "status.json").read_text())
    moonraker.hostname = "SV08MAX"
    moonraker.server_config = {"spoolman": {"server": spoolman_url}}
    sm = Recorder(Spoolman(spoolman_url))
    pid = registry.add_klipper("SV08 MAX", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    fam.start()
    assert fam.wait_settled(pid, 8) == "connected"
    yield fam, pid, moonraker, sm
    fam.stop()


def test_job_end_records_entry(printer):
    fam, pid, fake, sm = printer
    fake.push({"print_stats": {"state": "printing", "filename": "a.gcode"}})
    assert wait_for(lambda: fam.status(pid)["gcode_state"] == "RUNNING")
    fake.history = [history_job(job_id="000200", status="completed")]
    fake.push({"print_stats": {"state": "complete"}})
    assert wait_for(lambda: len(fam.usage(pid, 36500)) == 1)
    e = fam.usage(pid, 36500)[0]
    assert (e["job"], e["status"], e["source"]) == ("000200", "completed", "moonraker")
    assert sm.calls == []                                    # never writes usage to Spoolman (no PUT, PATCH or POST)


def test_job_end_uses_the_history_spools_public_metadata(printer):
    fam, pid, fake, recorder = printer
    vendor = recorder.sm.post("vendor", {"name": "Test Filament"})
    filament = recorder.sm.post("filament", {"name": "Blue PETG", "vendor_id": vendor["id"],
                                            "material": "PETG", "color_hex": "AABBCC"})
    spool = recorder.sm.post("spool", {"filament_id": filament["id"]})
    fake.history = [history_job(job_id="000299", status="interrupted",
                                auxiliary_data=[{"name": "spool_ids", "value": [spool["id"]]}])]
    fam._record_job(pid)
    entry, = fam.usage(pid, 36500)
    assert (entry["spool_id"], entry["vendor"], entry["name"], entry["color_hex"], entry["outcome"]) == (
        spool["id"], "Test Filament", "Blue PETG", "AABBCC", "unknown"
    )


def test_shutdown_mid_job_records_history_only(printer):
    """Review Focus 4: Klipper shuts down mid-print → one entry from Moonraker's history, no Spoolman write."""
    fam, pid, fake, sm = printer
    fake.push({"print_stats": {"state": "printing", "filename": "a.gcode"}})
    assert wait_for(lambda: fam.status(pid)["gcode_state"] == "RUNNING")
    fake.history = [history_job(job_id="000201", status="klippy_shutdown")]
    fake.klippy_state = "shutdown"
    fake.event("notify_klippy_shutdown")
    assert wait_for(lambda: len(fam.usage(pid, 36500)) == 1)
    assert fam.usage(pid, 36500)[0]["status"] == "klippy_shutdown"
    assert fam.state(pid) == "klippy_not_ready"
    assert sm.calls == []


def test_no_entry_without_a_job_end(printer):
    fam, pid, fake, sm = printer
    fake.push({"print_stats": {"state": "standby"}})
    time.sleep(0.5)
    assert fam.usage(pid, 36500) == []


def test_warning_none_when_same(printer):
    fam, pid, fake, sm = printer
    assert fam.status(pid)["spoolman_warning"] is None


def test_warning_other_spoolman(moonraker, spoolman_url):
    moonraker.server_config = {"spoolman": {"server": "http://192.0.2.30:7912"}}
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 8)
        assert fam.status(pid)["spoolman_warning"] == "usage goes to another Spoolman: 192.0.2.30:7912"
    finally:
        fam.stop()


def test_warning_no_spoolman_section(moonraker, spoolman_url):
    moonraker.server_config = {}
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 8)
        assert "no [spoolman] section" in fam.status(pid)["spoolman_warning"]
    finally:
        fam.stop()


# ---------- is Moonraker's Spoolman the kit's? ----------
# The kit is on 192.0.2.10. A loopback address means the machine that holds that config: the printer's, in Moonraker's.

DNS = {"kit.example.com": "192.0.2.10", "kit-alias.example.com": "192.0.2.10", "printer.example.com": "192.0.2.20",
       "other.example.com": "192.0.2.30", "localhost": "127.0.0.1", "127.0.0.1": "127.0.0.1", "::1": "::1",
       "192.0.2.10": "192.0.2.10", "192.0.2.20": "192.0.2.20", "192.0.2.30": "192.0.2.30", "fd00::1": "fd00::1",
       "2001:db8::10": "2001:db8::10",
       "kit-host": "127.0.1.1"}     # stock Ubuntu's /etc/hosts: the machine's own name is a loopback address


@pytest.fixture
def lookups(monkeypatch):
    """A fixed DNS (no real lookups); returns the list of names looked up."""
    asked = []

    def getaddrinfo(host, port, *a, **kw):
        asked.append(host)
        if host == "a..b":
            raise UnicodeError("label empty")
        if host not in DNS:
            raise OSError("no such name")
        return [(0, 0, 0, "", (DNS[host], 0))]
    monkeypatch.setattr(kusage.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(kusage.pairing, "_candidate_ips", lambda: ["192.0.2.10", "2001:db8::10"])
    monkeypatch.setattr(kusage.socket, "gethostname", lambda: "kit-host")
    return asked


KIT_LOCAL = "http://127.0.0.1:7912"     # the kit's default spoolman_url
PRINTER = "printer.example.com"


@pytest.mark.parametrize("server, kit, printer, want", [
    # the printer's own loopback is the printer, however the kit's url is written
    ("http://localhost:7912", KIT_LOCAL, PRINTER, "different"),
    ("http://127.0.0.1:7912", KIT_LOCAL, PRINTER, "different"),
    ("http://127.0.0.1:7912", "http://kit.example.com:7912", PRINTER, "different"),
    ("http://127.0.0.1:7912", "http://192.0.2.10:7912", PRINTER, "different"),
    # the correct all-in-one: the printer has the kit's LAN address, the kit its own loopback
    ("http://kit.example.com:7912", KIT_LOCAL, PRINTER, "same"),
    ("http://192.0.2.10:7912", KIT_LOCAL, PRINTER, "same"),
    # a name that resolves to loopback HERE is this machine, not the printer's own: the setting doesn't say loopback
    ("http://kit-host:7912", KIT_LOCAL, PRINTER, "same"),
    ("http://kit-host:7912", "http://kit.example.com:7912", PRINTER, "same"),
    ("http://kit-host:7912", "http://other.example.com:7912", PRINTER, "different"),
    # the kit's IPv6 LAN address counts as the kit too
    ("http://[2001:db8::10]:7912", KIT_LOCAL, PRINTER, "same"),
    # the printer on the kit's own machine: then loopback on both sides is the same place
    ("http://localhost:7912", KIT_LOCAL, "127.0.0.1", "same"),
    ("http://127.0.0.1:7912", "http://kit.example.com:7912", "kit.example.com", "same"),
    # Spoolman on the printer, the kit using it remotely
    ("http://localhost:7912", f"http://{PRINTER}:7912", PRINTER, "same"),
    # a kit with a remote Spoolman: spoolman_url is the answer, the kit's own addresses don't count
    ("http://other.example.com:7912", "http://other.example.com:7912", PRINTER, "same"),
    ("http://kit.example.com:7912", "http://other.example.com:7912", PRINTER, "different"),
    # plain names
    ("http://kit-alias.example.com:7912/", "http://kit.example.com:7912", PRINTER, "same"),
    ("http://other.example.com:7912", KIT_LOCAL, PRINTER, "different"),
    ("http://[fd00::1]:7912", "http://[fd00::1]:7912", PRINTER, "same"),
    ("http://u:p@kit.example.com:7912", "http://kit.example.com:7912", PRINTER, "same"),
    # the port still has to match
    ("http://kit.example.com:7913", "http://kit.example.com:7912", PRINTER, "different"),
    ("http://localhost:7913", KIT_LOCAL, "127.0.0.1", "different"),
    # cannot tell: a name that doesn't resolve here may well resolve on the printer
    ("http://gone.example.com:7912", KIT_LOCAL, PRINTER, "unknown"),
    ("http://a..b:7912", "http://kit.example.com:7912", PRINTER, "unknown"),
    ("http://kit.example.com:7912", "http://gone.example.com:7912", PRINTER, "unknown"),
    ("http://localhost:7912", KIT_LOCAL, "gone.example.com", "unknown"),
    ("http://kit.example.com:notaport", KIT_LOCAL, PRINTER, "unknown"),
    ("http://kit.example.com:7912", "not a url", PRINTER, "unknown"),
    # the same name, even one that doesn't resolve here, is the same place
    ("http://gone.example.com:7912", "http://gone.example.com:7912", PRINTER, "same"),
    ("http://a..b:7912", "http://a..b:7912", PRINTER, "same"),
])
def test_compare_spoolman(lookups, server, kit, printer, want):
    assert kusage.compare_spoolman(server, kit, printer) == want


def test_each_name_is_looked_up_once_per_call(lookups):
    r = kusage.spoolman_report({"spoolman": {"server": "http://localhost:7912"}}, f"http://{PRINTER}:7912", PRINTER)
    assert r["match"] == "same" and lookups == [PRINTER]     # "localhost" needs no lookup: it says what it means
    lookups.clear()
    r = kusage.spoolman_report({"spoolman": {"server": "http://localhost:7912"}}, KIT_LOCAL, "127.0.0.1")
    assert r["match"] == "same" and lookups.count("127.0.0.1") == 1 and lookups.count("kit-host") == 1
    lookups.clear()
    assert kusage.spoolman_report({"spoolman": {"server": "http://x.example.com:1"}}, KIT_LOCAL, PRINTER)["match"] == "different"
    assert lookups == []     # the ports differ: nothing to look up


def test_the_machines_own_addresses_are_found_once_per_call(lookups, monkeypatch):
    calls = []
    real = kusage.pairing._candidate_ips
    monkeypatch.setattr(kusage.pairing, "_candidate_ips", lambda: calls.append(1) or real())
    assert kusage.compare_spoolman("http://localhost:7912", KIT_LOCAL, "127.0.0.1") == "same"
    assert len(calls) == 1 and lookups.count("kit-host") == 1


def test_a_name_resolving_to_loopback_here_is_shown_as_another_only_when_it_is(lookups):
    r = kusage.spoolman_report({"spoolman": {"server": "http://kit-host:7912"}}, KIT_LOCAL, PRINTER)
    assert r == {"server": "kit-host:7912", "match": "same", "warning": None}
    r = kusage.spoolman_report({"spoolman": {"server": "http://kit-host:7912"}}, "http://other.example.com:7912", PRINTER)
    assert r["warning"] == "usage goes to another Spoolman: kit-host:7912"


def test_an_unreadable_kit_url_is_named_as_the_reason(lookups):
    r = kusage.spoolman_report({"spoolman": {"server": "http://localhost:7912"}}, "http://[bad", PRINTER)
    assert r["match"] == "unknown"
    assert r["warning"] == ("cannot tell whether Moonraker's Spoolman localhost:7912 is this kit's: this kit's "
                            "spoolman_url cannot be read")


class _Status:
    def __init__(self, answer):
        self.answer = answer

    def spoolman_status(self):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.parametrize("answer, previous, want", [
    ({"spoolman_connected": True}, False, True),
    ({"spoolman_connected": False}, True, False),
    # a passing failure says nothing new: what was known stands
    (mr.Offline("gone"), False, False),
    (mr.MoonrakerError("500"), False, False),
    (mr.Offline("gone"), None, None),
    # 404: Moonraker has no [spoolman] now, so it really won't say
    (mr.NotFound("no"), False, None),
    ({"spoolman_connected": "x"}, False, None),
    ([], False, None),
])
def test_spoolman_connected(answer, previous, want):
    assert kusage.spoolman_connected(_Status(answer), previous) is want


def test_a_failed_status_request_on_reconnect_keeps_the_warning(moonraker, spoolman_url):
    moonraker.server_config = {"spoolman": {"server": spoolman_url}}
    moonraker.spoolman["spoolman_connected"] = False
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 8)
        conn = fam._conns[pid]
        assert "cannot reach its Spoolman" in fam.status(pid)["spoolman_warning"]
        real, conn.client.spoolman_status = conn.client.spoolman_status, lambda: (_ for _ in ()).throw(mr.Offline("x"))
        conn._on_connect()
        assert "cannot reach its Spoolman" in fam.status(pid)["spoolman_warning"]
        conn.client.spoolman_status = real
    finally:
        fam.stop()


@pytest.mark.parametrize("server, match, address, warning", [
    ("http://kit.example.com:7912", "same", "kit.example.com:7912", None),
    ("http://other.example.com:7912", "different", "other.example.com:7912",
     "usage goes to another Spoolman: other.example.com:7912"),
    ("http://127.0.0.1:7912", "different", "127.0.0.1:7912",
     "usage goes to the printer's own 127.0.0.1:7912, not this kit's Spoolman"),
    ("http://localhost:7912", "different", "localhost:7912",
     "usage goes to the printer's own localhost:7912, not this kit's Spoolman"),
    ("http://gone.example.com:7912", "unknown", "gone.example.com:7912",
     "cannot tell whether Moonraker's Spoolman gone.example.com:7912 is this kit's: a name does not resolve here"),
    ("http://u:hunter@kit.example.com:notaport", "unknown", None,
     "Moonraker's [spoolman] server address cannot be read; usage may not reach this Spoolman"),
])
def test_report_sentences(lookups, server, match, address, warning):
    r = kusage.spoolman_report({"spoolman": {"server": server}}, KIT_LOCAL, PRINTER)
    assert r == {"server": address, "match": match, "warning": warning}


def test_report_no_section_or_no_kit_url(lookups):
    assert kusage.spoolman_report({}, KIT_LOCAL, PRINTER) == {
        "server": None, "match": None,
        "warning": "Moonraker does not report usage to Spoolman (no [spoolman] section)"}
    assert kusage.spoolman_report({"spoolman": {"server": "http://other.example.com:7912"}}, None, PRINTER) == {
        "server": "other.example.com:7912", "match": None, "warning": None}
    assert kusage.spoolman_warning(None, KIT_LOCAL, PRINTER) is None


def test_with_connection():
    assert kusage.with_connection(None, True) is None
    assert kusage.with_connection(None, None) is None
    assert kusage.with_connection("usage goes to x", None) == "usage goes to x"
    assert kusage.with_connection(None, False) == "Moonraker cannot reach its Spoolman: usage is not getting there"
    assert kusage.with_connection("usage goes to x", False) == (
        "usage goes to x; Moonraker cannot reach its Spoolman: usage is not getting there")


def test_connection_warning_at_set_up_and_as_it_changes(moonraker, spoolman_url):
    moonraker.server_config = {"spoolman": {"server": spoolman_url}}
    moonraker.spoolman["spoolman_connected"] = False
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 8)
        assert "cannot reach its Spoolman" in fam.status(pid)["spoolman_warning"]
        moonraker._notify("notify_spoolman_status_changed", [{"spoolman_connected": True}])
        for _ in range(100):
            if fam.status(pid)["spoolman_warning"] is None:
                break
            time.sleep(0.05)
        assert fam.status(pid)["spoolman_warning"] is None
        moonraker._notify("notify_spoolman_status_changed", [{"spoolman_connected": False}])
        for _ in range(100):
            if fam.status(pid)["spoolman_warning"]:
                break
            time.sleep(0.05)
        assert "cannot reach its Spoolman" in fam.status(pid)["spoolman_warning"]
    finally:
        fam.stop()


def test_the_set_up_and_detect_compare_with_the_printers_own_host(moonraker, spoolman_url, monkeypatch):
    from spoolwarden import klipper_cli
    hosts = []
    real = kusage.compare_spoolman

    def spy(server, kit, printer_host):
        hosts.append(printer_host)
        return real(server, kit, printer_host)
    monkeypatch.setattr(kusage, "compare_spoolman", spy)
    moonraker.server_config = {"spoolman": {"server": spoolman_url}}
    p = registry.add_klipper("P", moonraker.host, moonraker.port)
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(p.serial, 8)
    finally:
        fam.stop()
    klipper_cli.detect(p, kit_spoolman=spoolman_url)
    assert set(hosts) == {moonraker.host} and len(hosts) == 2


def test_warning_never_shows_a_password():
    kit = "http://other.example.com:7912"
    for server in ("http://u:hunter/w@spoolman.example.com:7912", "http://u:hunter@spoolman.example.com:notaport",
                   "u:hunter@spoolman.example.com:7912"):
        assert "hunter" not in kusage.spoolman_warning({"spoolman": {"server": server}}, kit, "printer.invalid")


def test_host_port_with_a_plain_path_or_credentials():
    assert kusage._host_port("http://spoolman.example.com:7912/spoolman/") == ("spoolman.example.com", 7912)
    assert kusage._host_port("https://spoolman.example.com/x?y=1#z") == ("spoolman.example.com", 443)
    assert kusage._host_port("http://u:p@spoolman.example.com:7912/x") == ("spoolman.example.com", 7912)
    assert kusage._host_port("http://spoolman.example.com:7912/x@y") is None


def test_warning_odd_spoolman_section():
    assert "no [spoolman] section" in kusage.spoolman_warning({"spoolman": "x"}, "http://other.example.com:7912",
                                                              "printer.invalid")


def test_short_print_seen_only_as_complete(printer):
    """A print can start and end between two Moonraker updates: standby -> complete still ends a job."""
    fam, pid, fake, sm = printer
    fake.history = [history_job(job_id="000300", status="completed")]
    fake.push({"print_stats": {"state": "complete", "filename": "short.gcode"}})
    assert wait_for(lambda: len(fam.usage(pid, 36500)) == 1)
    assert fam.usage(pid, 36500)[0]["job"] == "000300"


def test_connecting_to_a_finished_printer_records_nothing(moonraker, spoolman_url):
    moonraker.status["print_stats"]["state"] = "complete"
    moonraker.history = [history_job(job_id="000301", status="completed")]
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 8)
        time.sleep(0.5)
        assert fam.usage(pid, 36500) == []
    finally:
        fam.stop()


def test_a_new_entry_with_a_weight_writes_usage_recorded_once(tmp_path):
    from spoolwarden import event_sink
    from spoolwarden.events import EventStore
    registry.upsert(registry.Printer("sv08-max", "SV08 MAX", family="klipper", configured=True))
    store = EventStore(tmp_path / "state" / "events")
    event_sink.set_sink(event_sink.StoreSink(store))
    try:
        event_sink.runs.begin("sv08-max", "part.gcode")
        job = history_job(filename="part.gcode")
        kusage.record("sv08-max", job, 10)
        kusage.record("sv08-max", job, 10)                          # the same job again: no second event
        (e,) = store.read()["events"]
        assert e["kind"] == "usage.recorded" and e["subject"]["id"] == "sv08-max"
        assert e["data"]["grams"] == "12.97" and e["data"]["spool"] == "7" and e["data"]["job"] == "part.gcode"
        assert e["data"]["printer_job"] == str(job["job_id"]) and e["data"]["run"].startswith("r-")
        kusage.record("sv08-max", history_job(job_id="9", metadata={}), 10)     # no weight known: no event
        assert len(store.read()["events"]) == 1
    finally:
        event_sink.set_sink(None)


LISTENER_OFF, LISTENER_ON = "http://127.0.0.1:7913", "http://127.0.0.1:7912"   # what stock Moonraker reaches
OTHER = "usage goes to another Spoolman: 192.0.2.10:7912"    # the warning for a Spoolman on the Hub's own machine
OWN_LOOPBACK = "usage goes to the printer's own 127.0.0.1:7912, not this kit's Spoolman"  # the warning for usage kept on the printer itself


@pytest.mark.parametrize("server, off, on", [
    ("http://192.0.2.10:7912", OTHER, None),            # this machine: the Hub's only while its listener is on
    ("http://192.0.2.30:7912", "usage goes to another Spoolman: 192.0.2.30:7912",
     "usage goes to another Spoolman: 192.0.2.30:7912"),
    ("http://127.0.0.1:7912", OWN_LOOPBACK, OWN_LOOPBACK),
])
def test_port_7912_of_this_machine_is_the_hubs_only_with_its_listener_on(monkeypatch, server, off, on):
    monkeypatch.setattr(kusage, "_local_addrs", lambda: {"127.0.0.1", "::1", "192.0.2.10"})
    monkeypatch.setattr(kusage, "_resolve", lambda host: {host})
    for kit_url, warning in ((LISTENER_OFF, off), (LISTENER_ON, on)):
        assert kusage.spoolman_warning({"spoolman": {"server": server}}, kit_url, "192.0.2.50") == warning


def test_another_spoolman_on_the_hubs_machine_follows_the_listener_off_on_off(moonraker, spoolman_url, monkeypatch):
    from spoolwarden import inventory_backends, inventory_identity

    monkeypatch.setattr(inventory_backends, "NATIVE_URL", LISTENER_OFF)    # the built-in inventory, not the stand-in

    monkeypatch.setattr(kusage, "_local_addrs", lambda: {"127.0.0.1", "::1", "192.0.2.10"})
    monkeypatch.setattr(kusage, "_resolve", lambda host: {host})
    monkeypatch.setattr(inventory_identity, "observation", lambda spool: {"origin": "this Hub"} if spool else {})
    moonraker.server_config = {"spoolman": {"server": "http://192.0.2.10:7912"}}
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    at = [LISTENER_OFF]                                   # the listener's state, as the Hub's address for Moonraker
    monkeypatch.setattr(fam, "reporting_url", lambda url=None: at[0])
    monkeypatch.setattr(fam, "_spool_list", lambda: [{"id": 7}])
    fam.start()
    try:
        fam.wait_settled(pid, 8)
        for url, warning, origin in ((LISTENER_OFF, OTHER, {}), (LISTENER_ON, None, {"origin": "this Hub"}),
                                     (LISTENER_OFF, OTHER, {})):
            at[0] = url
            assert fam.status(pid)["spoolman_warning"] == warning
            report = kusage.spoolman_report(moonraker.server_config, url, "192.0.2.50")
            assert (report["match"] == "same") is (warning is None)           # `printer detect`'s same_as_kit
            assert fam._job_spool(fam._conn(pid))(7)[1] == origin             # the spool of a job, and its price
    finally:
        fam.stop()


def test_status_keeps_the_last_warning_when_the_settings_cannot_be_read(moonraker, spoolman_url, monkeypatch):
    moonraker.server_config = {"spoolman": {"server": "http://192.0.2.30:7912"}}
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 8)
        before = fam.status(pid)["spoolman_warning"]
        assert "another Spoolman" in before

        def unreadable(url=None):
            raise OSError("the settings cannot be read")

        monkeypatch.setattr(fam, "reporting_url", unreadable)
        assert fam.status(pid)["spoolman_warning"] == before
    finally:
        fam.stop()


def test_the_warning_follows_a_switched_listener_without_a_reconnect(moonraker, spoolman_url, monkeypatch):
    moonraker.server_config = {"spoolman": {"server": "http://192.0.2.30:7912"}}
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 8)
        assert "another Spoolman" in fam.status(pid)["spoolman_warning"]
        monkeypatch.setattr(fam, "reporting_url", lambda url=None: "http://192.0.2.30:7912")    # switched on
        assert fam.status(pid)["spoolman_warning"] is None
    finally:
        fam.stop()
