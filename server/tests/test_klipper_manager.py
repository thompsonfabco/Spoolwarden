"""bridge.klipper.manager.KlipperFamily: connections, states, status shape and commands (against FakeMoonraker)."""
import ipaddress
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from spoolwarden import hostaddr
from spoolwarden.bridge import registry, status as bambu_status
from spoolwarden.bridge.connection import PrinterOffline, UnknownPrinter
from spoolwarden.bridge.klipper import discovery
from spoolwarden.bridge.klipper import hardware as kh
from spoolwarden.bridge.klipper import manager as kmanager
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


class NoSpoolman:
    def get(self, path):
        return []


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    kh._reset_cache()
    yield tmp_path
    kh._reset_cache()


def as_sv08(fake):
    fake.objects = json.loads((DATA / "SV08-MAX" / "objects.json").read_text())["objects"]
    fake.status = json.loads((DATA / "SV08-MAX" / "status.json").read_text())
    fake.hostname = "SV08MAX"


@pytest.fixture
def fam():
    f = KlipperFamily(NoSpoolman(), backoff=(0.1, 0.4))
    yield f
    f.stop()


def add(fake, name="SV08 MAX"):
    return registry.add_klipper(name, fake.host, fake.port).serial


def test_state_connected_and_status_shape(moonraker, fam):
    as_sv08(moonraker)
    pid = add(moonraker)
    fam.start()
    assert fam.wait_settled(pid, 8) == "connected"
    st = fam.status(pid)
    bambu_keys = set(bambu_status.summarize({}, []).keys())
    assert bambu_keys <= set(st)
    assert st["gcode_state"] == "IDLE"
    assert st["ams"][0]["label"] == "T0" and st["ams"][0]["kind"] == "toolhead"
    assert st["ams"][0]["slots"][0]["label"] == "T0"
    assert st["temps"]["nozzle"] and st["temps"]["bed"]["current"] is not None
    assert fam.verified(pid) is True
    assert fam.summary(pid) == {"gcode_state": "IDLE", "percent": 0, "remaining_min": 0, "job": None}
    assert (Path(registry.config.paths().state) / "printers" / pid / "detected.xml").exists()


@pytest.mark.parametrize(("print_state", "gcode_state", "fault"), [
    ("error", "FAILED", True),
    ("cancelled", "FAILED", False),
    ("printing", "RUNNING", False),
])
def test_status_distinguishes_print_faults(moonraker, fam, print_state, gcode_state, fault):
    as_sv08(moonraker)
    moonraker.status["print_stats"] = {"state": print_state, "filename": "part.gcode"}
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: (fam.status(pid) or {}).get("gcode_state") == gcode_state)
    status = fam.status(pid)
    assert status["print_fault"] is fault
    assert status["print_error"] == ""


def test_status_follows_push(moonraker, fam):
    as_sv08(moonraker)
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "connected")
    moonraker.push({"print_stats": {"state": "printing", "filename": "part.gcode", "print_duration": 60.0},
                    "virtual_sdcard": {"progress": 0.25}})
    assert wait_for(lambda: fam.status(pid)["gcode_state"] == "RUNNING")
    st = fam.status(pid)
    assert (st["job"], st["percent"], st["remaining_min"]) == ("part.gcode", 25, 3)


def test_klippy_shutdown_state(moonraker, fam):
    as_sv08(moonraker)
    moonraker.klippy_state, moonraker.state_message = "shutdown", "MCU 'mcu' shutdown: Timer too close"
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "klippy_not_ready")
    assert "Timer too close" in fam.status(pid)["notes"][0]
    moonraker.klippy_state = "ready"
    # "connected" comes before the subscription: an event sent in between is lost, as with the real thing
    assert wait_for(lambda: moonraker.event("notify_klippy_ready") or fam.state(pid) == "connected")


def test_shutdown_event_while_connected(moonraker, fam):
    as_sv08(moonraker)
    pid = add(moonraker)
    fam.start()
    assert fam.wait_settled(pid, 8) == "connected"   # "connected" comes before the websocket: an event needs it up
    moonraker.klippy_state = "shutdown"
    # "connected" comes before the subscription: an event sent in between is lost, as with the real thing
    assert wait_for(lambda: moonraker.event("notify_klippy_shutdown") or fam.state(pid) == "klippy_not_ready")


def test_a_shutdown_before_the_subscription_shows_in_its_snapshot(moonraker, fam):
    """The gap between set-up's read and the subscription: the event is lost, the first snapshot still tells."""
    as_sv08(moonraker)
    moonraker.status["webhooks"] = {"state": "shutdown", "state_message": "MCU lost"}
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "klippy_not_ready")


def test_klipper_gone_before_the_subscription_is_not_connected(moonraker, fam):
    """The same gap with Klipper's host gone: no snapshot, and "connected" must not stand until it comes back."""
    as_sv08(moonraker)
    moonraker.subscribe_refused = True
    states = []
    fam.add_listener(lambda pid, event, data: states.append(data["state"]) if event == "klippy" else None)
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: "klippy_not_ready" in states)
    assert states[-1] == "klippy_not_ready" and fam.state(pid) == "klippy_not_ready"     # refused: not connected meanwhile
    moonraker.subscribe_refused = False
    assert wait_for(lambda: moonraker.event("notify_klippy_ready") or fam._conn(pid).sub.connected)
    assert wait_for(lambda: fam.state(pid) == "connected")


def test_unauthorized_state(moonraker, fam):
    moonraker.api_key = "k"
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "unauthorized")
    registry.set_api_key(pid, "k")
    fam.sync()
    assert wait_for(lambda: fam.state(pid) in ("connected", "unknown_model"))


def test_unknown_model_state(moonraker, fam):
    pid = add(moonraker, "Voron")
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "unknown_model")
    assert fam.status(pid)["ams"][0]["slots"][0]["label"] == "T0"   # generic single still works


def test_command_pause_calls_print_pause(moonraker, fam):
    as_sv08(moonraker)
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "connected")
    r = fam.command(pid, "pause")
    assert r["ok"] is True and moonraker.actions == ["pause"]
    fam.command(pid, "stop")
    assert moonraker.actions == ["pause", "cancel"]
    fam.command(pid, "light_on")
    assert moonraker.gcode_log[-1] == "SET_LED LED=chamber_light WHITE=1 SYNC=0"


def test_light_not_supported_on_generic(moonraker, fam):
    pid = add(moonraker, "Voron")
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "unknown_model")
    r = fam.command(pid, "light_on")
    assert r["ok"] is False and r["reply"]["reason"] == "not_supported"


def test_command_unknown_printer(fam):
    with pytest.raises(UnknownPrinter):
        fam.command("nope", "pause")


def test_offline_backoff_no_exception(fam):
    pid = registry.add_klipper("Gone", "127.0.0.1", 9).serial
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "offline")
    assert fam.status(pid)["gcode_state"] == "UNKNOWN"
    with pytest.raises(PrinterOffline):
        fam.command(pid, "pause")


def test_offline_keeps_last_values(moonraker, fam):
    as_sv08(moonraker)
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "connected")
    fam.offline_after = 0.3                     # a short grace: the loss shows within the wait, not after 10 s
    moonraker.subscribe_refused = True          # the reconnect does not get back to "connected" while we look
    moonraker.drop()
    assert wait_for(lambda: fam.state(pid) != "connected")      # the status below is read after the loss, not before
    st = fam.status(pid)
    assert st["state"] != "connected"
    assert st["ams"][0]["label"] == "T0"


def test_sync_removes_deleted_printer(moonraker, fam):
    pid = add(moonraker, "Voron")
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "unknown_model")
    registry.remove(pid)
    fam.sync()
    assert fam.state(pid) == "not_configured"


def test_camera_url(moonraker, fam):
    as_sv08(moonraker)
    moonraker.webcams = [{"name": "off", "enabled": False, "stream_url": "/x"},
                         {"name": "Front", "enabled": True, "service": "mjpegstreamer",
                          "stream_url": "/webcam/?action=stream"}]
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "connected")
    assert fam.camera_url(pid) == f"http://{moonraker.host}/webcam/?action=stream"
    assert fam.camera_kind(pid) == "mjpeg"


def test_camera_url_skips_a_webcam_that_is_not_mjpeg(moonraker, fam):
    as_sv08(moonraker)
    moonraker.webcams = [{"name": "Rtc", "enabled": True, "service": "webrtc-camerastreamer",
                          "stream_url": "/webcam/webrtc"},
                         {"name": "Hls", "enabled": True, "service": "hlsstream", "stream_url": "/webcam/hls"}]
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "connected")
    assert fam.camera_url(pid) is None and fam.camera_kind(pid) is None


def test_camera_url_takes_only_mjpeg_services(moonraker, fam):
    as_sv08(moonraker)
    moonraker.webcams = [{"name": "A", "enabled": True, "service": "jmuxer-stream", "stream_url": "/a"},
                         {"name": "B", "enabled": True, "service": "ipstream", "stream_url": "/b"},
                         {"name": "C", "enabled": True, "service": "uv4l-mjpeg", "stream_url": "/c"}]
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "connected")
    assert fam.camera_url(pid) == f"http://{moonraker.host}/c"


def test_the_far_sides_status_text_is_cleaned_and_bounded(moonraker, fam):
    as_sv08(moonraker)
    pid = add(moonraker)
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "connected")
    fam._conn(pid)._set("offline", "<script>alert(1)</script>\x00" + "x" * 60000)
    msg = fam._conn(pid).message
    assert len(msg) <= kmanager.STATUS_TEXT and "<" not in msg and ">" not in msg and "\x00" not in msg


# ---- final review I1 / I2 / M3 -----------------------------------------------------------------------------------

def test_offline_when_the_websocket_stays_down(moonraker):
    as_sv08(moonraker)
    pid = add(moonraker)
    fam = KlipperFamily(NoSpoolman(), backoff=(0.1, 0.4), offline_after=0.5)
    fam.start()
    try:
        assert fam.wait_settled(pid, 8) == "connected"
        moonraker.refuse_ws = True
        moonraker.drop()
        assert wait_for(lambda: fam.state(pid) == "offline", 5)
        assert fam.summary(pid)["gcode_state"] == "UNKNOWN"       # never a stale RUNNING
        moonraker.refuse_ws = False
        assert wait_for(lambda: fam.state(pid) == "connected", 8)
    finally:
        fam.stop()


def test_spool_reread_after_a_reconnect(moonraker):
    """A tap while the websocket was down (no notify reached the kit): the reconnect snapshot re-reads the spool."""
    as_sv08(moonraker)
    pid = add(moonraker)
    fam = KlipperFamily(NoSpoolman(), backoff=(0.1, 0.4))
    fam.start()
    try:
        assert fam.wait_settled(pid, 8) == "connected"
        moonraker.refuse_ws = True
        moonraker.drop()
        time.sleep(0.3)
        moonraker.spool_id = 42                  # changed with nobody listening
        moonraker.refuse_ws = False
        assert wait_for(lambda: fam.slots(pid)[0].slots[0].spool_id == 42, 8)
    finally:
        fam.stop()


def test_webhooks_shutdown_state_with_klippers_message(moonraker, fam):
    as_sv08(moonraker)
    pid = add(moonraker)
    fam.start()
    assert fam.wait_settled(pid, 8) == "connected"
    moonraker.push({"webhooks": {"state": "shutdown", "state_message": "MCU 'mcu' shutdown: Timer too close"}})
    assert wait_for(lambda: fam.state(pid) == "klippy_not_ready")
    assert "Timer too close" in fam.status(pid)["notes"][0]


def test_shutdown_event_shows_klippers_message(moonraker, fam):
    as_sv08(moonraker)
    pid = add(moonraker)
    fam.start()
    assert fam.wait_settled(pid, 8) == "connected"
    moonraker.klippy_state, moonraker.state_message = "shutdown", "Lost communication with MCU 'mcu'"
    moonraker.event("notify_klippy_shutdown")
    assert wait_for(lambda: "Lost communication" in (fam.status(pid)["notes"] or [""])[0])


def test_periodic_sync_picks_up_a_cli_add(moonraker):
    fam = KlipperFamily(NoSpoolman(), backoff=(0.1, 0.4), sync_every=0.3)
    fam.start()
    try:
        pid = add(moonraker, "Voron")                # e.g. `spoolwarden klipper add` in another process
        assert wait_for(lambda: fam.state(pid) == "unknown_model", 8)
    finally:
        fam.stop()


def test_own_lane_data_does_not_change_detection(moonraker, fam):
    """Final review I6: lane_data the kit itself published is not a lane_data printer."""
    moonraker.db = {"lane_data": {"lane0": {"lane": "0", "spool_id": 3, "source": "filament-kit"}}}
    pid = add(moonraker, "Voron")
    fam.start()
    assert fam.wait_settled(pid, 8) == "unknown_model"
    assert fam.model(pid)[1].key == "single"


def test_foreign_lane_data_is_detected(moonraker, fam):
    moonraker.db = {"lane_data": {"lane0": {"lane": "0", "spool_id": 3}}}       # written by AFC or another tool
    pid = add(moonraker, "Voron")
    fam.start()
    assert fam.wait_settled(pid, 8) == "unknown_model"
    assert fam.model(pid)[1].key == "lane-data"


# ---- final review M2 / M4 ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("url,ok", [
    ("/webcam/?action=stream", True),
    ("http://{host}:8080/stream", True),
    ("file:///etc/passwd", False),
    ("http://evil.example.com/stream", False),
    ("ftp://{host}/x", False),
])
def test_camera_url_only_http_on_the_printer(moonraker, fam, url, ok):
    as_sv08(moonraker)
    moonraker.webcams = [{"name": "c", "enabled": True, "stream_url": url.replace("{host}", moonraker.host)}]
    pid = add(moonraker)
    fam.start()
    assert fam.wait_settled(pid, 8) == "connected"
    assert (fam.camera_url(pid) is not None) is ok


def test_job_record_never_blocks_follow_moves(moonraker, spoolman_url, monkeypatch, caplog):
    """Final review M4: waiting for Moonraker's history runs beside follow mode, and an entry still in progress
    after the wait is not recorded."""
    from spoolwarden.bridge.klipper import manager as mgr_mod
    from spoolwarden.spoolman import Spoolman
    monkeypatch.setattr(mgr_mod, "HISTORY_WAIT", 1.0)
    as_sv08(moonraker)
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    v = sm.post("vendor", {"name": "V"})
    f = sm.post("filament", {"name": "F", "vendor_id": v["id"], "material": "PLA"})
    s = sm.post("spool", {"filament_id": f["id"], "location": "Shelf"})
    pid = add(moonraker)
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    fam.start()
    try:
        assert fam.wait_settled(pid, 8) == "connected"
        moonraker.history = [{"job_id": "9", "status": "in_progress", "filename": "x.gcode"}]
        moonraker.push({"print_stats": {"state": "printing"}})
        moonraker.push({"print_stats": {"state": "complete"}})
        def gave_up():
            return "still shows job" in caplog.text
        moonraker.set_spool(s["id"])
        assert wait_for(lambda: sm.get(f"spool/{s['id']}")["location"] == "SV08 MAX – T0", 5)
        assert not gave_up()                                # moved while the record was still waiting on the history
        assert wait_for(gave_up, 8)                         # the wait ended without the entry closing
        assert fam.usage(pid, 36500) == []                  # still in progress after the wait: not recorded
    finally:
        fam.stop()


def test_set_up_runs_again_on_a_reconnect_not_the_first_connect(moonraker, spoolman_url, monkeypatch):
    """Moonraker restarted: a fix to its [spoolman] must show, so the warning can't be left from before the restart."""
    calls = []
    real = kusage.spoolman_warning
    monkeypatch.setattr(kusage, "spoolman_warning", lambda *a: calls.append(1) or real(*a))
    moonraker.server_config = {"spoolman": {"server": "http://192.0.2.30:7912"}}
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 8)
        assert wait_for(lambda: fam._conns[pid].sub.connected)
        time.sleep(0.5)      # time for a set-up the first connect must NOT have asked for
        assert len(calls) == 1
        assert "another Spoolman" in fam.status(pid)["spoolman_warning"]
        moonraker.server_config = {"spoolman": {"server": spoolman_url}}
        moonraker.drop()
        assert wait_for(lambda: fam.status(pid)["spoolman_warning"] is None)
        assert wait_for(lambda: fam._conns[pid].sub.connected)
        time.sleep(0.5)
        assert len(calls) == 2      # one for the reconnect, and it doesn't feed itself
        moonraker.push({"print_stats": {"state": "printing"}})
        assert wait_for(lambda: fam.status(pid)["gcode_state"] == "RUNNING")
    finally:
        fam.stop()


@pytest.mark.parametrize("event", ["notification", "reconnect read"])
def test_a_spool_change_during_set_up_is_not_overwritten(moonraker, spoolman_url, monkeypatch, event):
    """Set-up reads the spool early and stores it late: a tap in between must win, or follow mode moves spools back."""
    moonraker.server_config = {"spoolman": {"server": spoolman_url}}
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 8)
        conn = fam._conns[pid]
        assert wait_for(lambda: conn.sub.connected)
        real = kusage.spoolman_warning      # called after set-up has read the spool, before it stores it
        tapped = []

        def tap_during_set_up(*a):
            if not tapped:
                tapped.append(1)
                if event == "notification":
                    conn._on_event("notify_active_spool_set", [{"spool_id": 2}])
                else:
                    moonraker.spool_id = 2
                    conn._on_connect()
            return real(*a)
        monkeypatch.setattr(kusage, "spoolman_warning", tap_during_set_up)
        assert conn.spool_id is None
        conn._setup()
        assert tapped and conn.spool_id == 2
    finally:
        fam.stop()


def test_set_up_that_outlives_stop_leaves_no_subscriber_running(env, moonraker, spoolman_url):
    from spoolwarden.bridge.klipper.manager import _Conn
    pid = registry.add_klipper("P", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(Spoolman(spoolman_url), backoff=(0.1, 0.4))
    conn = _Conn(fam, registry.load()[pid])
    conn._stop.set()                        # the printer was removed while the set-up ran
    conn._setup()
    assert conn.sub is not None and conn.sub._stop.is_set() and not conn.sub.connected


def test_a_failed_spoolman_read_is_not_retried_at_once(env, spoolman_url):
    calls = []

    class Down:
        def get(self, path):
            calls.append(path)
            raise OSError("down")
    fam = KlipperFamily(Down(), backoff=(0.1, 0.4))
    assert fam._spool_list() == [] and fam._spool_list() == []
    assert calls == ["spool"]
    fam.forget_spools()                     # a load or unload asks again
    fam._spool_list()
    assert calls == ["spool", "spool"]


# --- the Scan a client can ask for ------------------------------------------------------------------------------------
OWN = ipaddress.ip_network("10.9.8.0/24")


@pytest.fixture
def scanning(monkeypatch):
    calls = []
    monkeypatch.setattr(discovery, "own_subnet", lambda: OWN)
    monkeypatch.setattr(discovery, "scan", lambda net, **kw: calls.append(str(net)) or [])
    return calls


@pytest.mark.parametrize("subnet", ["192.168.50.0/24", "10.1.2.0/24", "172.16.0.0/24", "172.31.255.0/24", "192.168.50.7"])
def test_scan_allows_what_the_server_can_reach(fam, scanning, subnet):
    assert fam.scan(subnet) == []
    assert len(scanning) == 1


def test_scan_defaults_to_this_machines_network(fam, scanning):
    fam.scan()
    assert scanning == ["10.9.8.0/24"]


@pytest.mark.parametrize("subnet", ["1.1.1.0/24", "100.64.0.0/24", "100.100.100.0/24", "172.32.0.0/24", "2606:4700::/120",
                                    "fd00::/120", "fe80::/120", "::1/128", "127.0.0.0/24", "169.254.169.0/24", "0.0.0.0/24",
                                    "240.0.0.0/24", "192.0.2.0/24", "198.18.0.0/24"])
def test_scan_refuses_what_the_server_cannot_reach(fam, scanning, subnet):
    """The unit would block each of these, and the scan would read as "no printers"."""
    with pytest.raises(ValueError, match="private"):
        fam.scan(subnet)
    assert scanning == []


def test_a_machine_on_a_public_network_is_told_rather_than_finding_nothing(fam, scanning, monkeypatch):
    monkeypatch.setattr(discovery, "own_subnet", lambda: ipaddress.ip_network("8.8.8.0/24"))
    with pytest.raises(ValueError, match="private"):
        fam.scan()
    assert scanning == []


def test_the_scan_rule_is_the_units_allow_list():
    unit = Path(__file__).parents[2] / "install" / "systemd" / "filament-kit.service"
    allow = next(ln for ln in unit.read_text().splitlines() if ln.startswith("IPAddressAllow=")).split("=", 1)[1].split()
    lan = {ipaddress.ip_network(n) for n in allow if n not in ("localhost", "160.79.104.0/21", "2607:6bc0::/48")}
    assert lan == set(discovery.REACHABLE)


def test_scan_refuses_too_many_addresses_even_when_private(fam, scanning):
    with pytest.raises(ValueError, match="256"):
        fam.scan("10.0.0.0/16")
    assert scanning == []


def test_scan_with_no_own_network_still_takes_a_private_range(fam, scanning, monkeypatch):
    monkeypatch.setattr(discovery, "own_subnet", lambda: None)
    fam.scan("10.1.2.0/24")
    with pytest.raises(ValueError, match="private"):
        fam.scan("8.8.8.0/24")
    assert scanning == ["10.1.2.0/24"]


def test_a_second_scan_waits_for_the_gap(fam, scanning, monkeypatch):
    fam.scan("10.1.2.0/24")
    with pytest.raises(ValueError, match=r"try again in \d+ s"):
        fam.scan("10.1.3.0/24")
    assert scanning == ["10.1.2.0/24"]
    monkeypatch.setattr(kmanager, "SCAN_GAP", 0.0)
    fam.scan("10.1.3.0/24")
    assert scanning == ["10.1.2.0/24", "10.1.3.0/24"]


def test_a_refused_range_does_not_use_up_the_gap(fam, scanning):
    with pytest.raises(ValueError):
        fam.scan("1.1.1.0/24")
    fam.scan("10.1.2.0/24")
    assert scanning == ["10.1.2.0/24"]


def test_a_failed_scan_still_starts_the_gap(fam, monkeypatch):
    monkeypatch.setattr(discovery, "own_subnet", lambda: OWN)

    def boom(net, **kw):
        raise OSError("out of sockets")
    monkeypatch.setattr(discovery, "scan", boom)
    with pytest.raises(OSError):
        fam.scan("10.1.2.0/24")
    with pytest.raises(ValueError, match="try again"):
        fam.scan("10.1.2.0/24")


def test_only_one_scan_runs_at_a_time(fam, monkeypatch):
    monkeypatch.setattr(discovery, "own_subnet", lambda: OWN)
    monkeypatch.setattr(kmanager, "SCAN_GAP", 0.0)
    started, release = threading.Event(), threading.Event()

    def slow(net, **kw):
        started.set()
        assert release.wait(8)
        return []
    monkeypatch.setattr(discovery, "scan", slow)
    t = threading.Thread(target=fam.scan, args=("10.1.2.0/24",))
    t.start()
    try:
        assert started.wait(8)
        with pytest.raises(ValueError, match="already running"):
            fam.scan("10.1.3.0/24")
    finally:
        release.set()
        t.join(8)
    monkeypatch.setattr(discovery, "scan", lambda net, **kw: [])
    assert fam.scan("10.1.3.0/24") == []       # and the lock is free again


# --- the generic entry's note -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("system,words", [("single", "a single-extruder printer"), ("tool-macros", "a toolchanger"),
                                          ("afc", "an AFC printer"), ("happy-hare", "a Happy Hare printer"),
                                          ("lane-data", "lane_data"), ("a-new-one", "a a-new-one printer")])
def test_the_generic_note_names_the_system_it_found(system, words):
    note = kmanager.generic_note(system)
    assert words in note and "generic" in note and "Klipper guide" in note


def test_an_unknown_printer_gets_the_note_in_its_status(moonraker, fam):
    pid = add(moonraker, "Voron")
    fam.start()
    assert wait_for(lambda: fam.state(pid) == "unknown_model")
    assert fam.status(pid)["notes"] == [kmanager.generic_note("single")]


# --- one printer, one entry ---------------------------------------------------------------------------------------
def _resolves(monkeypatch, table):
    monkeypatch.setattr(discovery, "addresses", lambda host, port: table.get(host, set()))


def test_a_twin_found_by_address_goes_at_the_next_sync(fam, monkeypatch):
    """Discovery reports addresses, and the owner may have added the printer by name."""
    _resolves(monkeypatch, {"voron.local": {"192.0.2.20"}})
    mine = registry.add_klipper("Voron", "voron.local")
    twin = registry.detected_klipper("192.0.2.20", 7125, "mainsailos", lookups=False)
    other = registry.detected_klipper("192.0.2.21", 7125, "other", lookups=False)
    fam._forget_twins()
    assert set(registry.load()) == {mine.serial, other.serial} and twin.serial not in registry.load()


def test_no_lookup_while_there_is_nothing_to_forget(fam, monkeypatch):
    monkeypatch.setattr(discovery, "addresses", lambda host, port: pytest.fail("a lookup with nothing to compare"))
    registry.add_klipper("Voron", "voron.local")
    fam._forget_twins()


def test_a_name_that_does_not_resolve_forgets_nothing(fam, monkeypatch):
    _resolves(monkeypatch, {})
    registry.add_klipper("Voron", "voron.local")
    found = registry.detected_klipper("192.0.2.20", 7125, lookups=False)
    fam._forget_twins()
    assert found.serial in registry.load()


def test_a_scan_shows_a_printer_added_by_name_as_that_printer(fam, monkeypatch):
    _resolves(monkeypatch, {"voron.local": {"192.0.2.20"}})
    monkeypatch.setattr(discovery, "own_subnet", lambda: None)
    monkeypatch.setattr(discovery, "scan", lambda net, **kw: [("192.0.2.20", 7125), ("192.0.2.21", 7125)])
    mine = registry.add_klipper("Voron", "voron.local")
    out = fam.scan("10.1.2.0/24")
    assert out[0] == {"id": mine.serial, "host": "192.0.2.20", "port": 7125, "name": "Voron", "configured": True}
    assert out[1]["configured"] is False
    assert len(registry.load()) == 2


def test_discovery_addresses_answers_empty_for_a_name_it_cannot_resolve(monkeypatch):
    def nope(*a, **kw):
        raise socket.gaierror("no such host")
    monkeypatch.setattr(socket, "getaddrinfo", nope)
    assert discovery.addresses("voron.local", 7125) == set()


def test_discovery_addresses_of_an_address_is_that_address():
    assert discovery.addresses("127.0.0.1", 7125) == {"127.0.0.1"}


def test_the_same_entries_are_not_looked_up_every_round(fam, monkeypatch):
    """A name that won't resolve can hold the sync thread for seconds, and an unadded printer on the LAN is normal."""
    asked = []
    monkeypatch.setattr(discovery, "addresses", lambda host, port: asked.append(host) or set())
    registry.add_klipper("Voron", "voron.local")
    registry.detected_klipper("192.0.2.21", 7125, lookups=False)
    fam._forget_twins()
    fam._forget_twins()
    assert asked == ["voron.local"]


def test_a_new_entry_or_a_moved_printer_is_looked_up_again(fam, monkeypatch):
    table = {"voron.local": {"192.0.2.20"}}
    _resolves(monkeypatch, table)
    mine = registry.add_klipper("Voron", "voron.local")
    registry.detected_klipper("192.0.2.21", 7125, lookups=False)
    fam._forget_twins()
    table["voron.local"] = {"192.0.2.22"}                 # it moved: discovery finds it at a new address, a new entry
    twin = registry.detected_klipper("192.0.2.22", 7125, lookups=False)
    fam._forget_twins()
    assert twin.serial not in registry.load() and mine.serial in registry.load()


def test_an_announcement_looks_nothing_up(fam, monkeypatch):
    """mDNS callbacks run on the browser's thread, and a name that won't answer can take seconds. The sync's round finds
    a twin instead."""
    monkeypatch.setattr(hostaddr, "addresses", lambda host, **kw: pytest.fail("a lookup on the browser's thread"))
    mine = registry.add_klipper("Voron", "voron.local")
    fam._mdns_found("192.0.2.20", 7125, "mainsailos")
    assert len(registry.load()) == 2
    monkeypatch.setattr(hostaddr, "addresses", lambda host, **kw: {"192.0.2.20"})
    fam._forget_twins()
    assert set(registry.load()) == {mine.serial}


def test_a_scan_looks_each_name_up_once(fam, monkeypatch):
    asked = []
    monkeypatch.setattr(hostaddr, "addresses", lambda host, **kw: asked.append(host) or set())
    monkeypatch.setattr(discovery, "scan", lambda net, **kw: [("192.0.2.20", 7125), ("192.0.2.21", 7125)])
    registry.add_klipper("Voron", "voron.local")
    fam.scan("10.1.2.0/24")
    assert asked == ["voron.local"]


def test_discovery_addresses_takes_a_name_too_long_to_encode():
    assert discovery.addresses("a" * 70 + ".local", 7125) == set()


def test_discovery_addresses_takes_a_stored_address_in_brackets():
    assert discovery.addresses("[fd00::7]", 7125) == {"fd00::7"}


def test_a_sensor_gone_from_the_config_no_longer_empties_the_slot(moonraker, fam):
    as_sv08(moonraker)
    sensor = "filament_switch_sensor spare"
    moonraker.objects = [o for o in moonraker.objects if "_sensor " not in o or o.startswith("temperature")] + [sensor]
    moonraker.status = {k: v for k, v in moonraker.status.items() if not k.startswith("filament_")}
    moonraker.status[sensor] = {"filament_detected": False, "enabled": True}
    pid = add(moonraker)
    fam.start()
    present = lambda: fam.status(pid)["ams"][0]["slots"][0]["present"]
    assert wait_for(lambda: fam.state(pid) == "connected" and present() is False)
    moonraker.objects = [o for o in moonraker.objects if o != sensor]     # taken out of printer.cfg
    del moonraker.status[sensor]
    fam._conns[pid]._again.set()                                          # set up again
    assert wait_for(lambda: present() is None)
