"""Temperatures and heater targets stay current while any status of the printer arrives; the job state keeps its own age."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import elapsed
from spoolwarden.bridge import connection, family
from spoolwarden.bridge.klipper import manager as klipper
from spoolwarden.bridge.klipper.adapters.happyhare import HappyHare
from spoolwarden.enterprise.store.repos.production_gateway_status import Binding
from spoolwarden.plugins.print_management import fleet
from spoolwarden.plugins.print_management.gateway_status import StatusBroker
from test_print_management_fleet import bind, enabled  # noqa: F401

BINDING = Binding("ep", 1, "fixture", 1, "store", ("operator", 1), 1, None)  # the endpoint every frame is read for


START = 86400.0  # seconds: the date at the feed's zero, late enough to be set back by hours (no system has to know a date before 1970)


class Feed:
    """One printer's real report handler, joined to the fleet reader and the gateway broker on one clock."""

    def __init__(self, monkeypatch, source):
        self.now = 100.0
        self.shift = 0.0        # what the Hub's date and time were set forward (or back, below 0) since the start
        clock = SimpleNamespace(time=lambda: START + self.now + self.shift, monotonic=lambda: self.now)
        monkeypatch.setattr(elapsed, "seconds", clock.monotonic)
        monkeypatch.setattr(fleet, "time", clock)
        record = bind(monkeypatch, source)
        if source == "klipper":
            monkeypatch.setattr(klipper, "time", clock)
            self.manager = klipper.KlipperFamily(None, mr_factory=lambda *a, **k: object())
            self.conn = klipper._Conn(self.manager, record)
            self.conn.state = "unknown_model"
            self.conn.sub = SimpleNamespace(connected=True, drops=0)
            monkeypatch.setattr(self.manager, "model", lambda pid: (None, None, HappyHare()))
            self.send = self.conn._on_status
        else:
            monkeypatch.setattr(connection, "time", clock)
            self.manager = connection.Manager()
            self.conn = connection.PrinterConnection(record, None)
            monkeypatch.setattr(self.conn, "request_pushall", lambda: None)
            monkeypatch.setattr(self.conn, "request_version", lambda: None)
            self.connect()
            self.send = lambda delta: self.message({"print": delta})
        self.manager._conns["fixture"] = self.conn
        self.reader = family.Printers(**{source: self.manager}).production_fleet
        self.broker = StatusBroker(now=clock.time)

    def connect(self):
        self.conn._on_connect(SimpleNamespace(subscribe=lambda *a, **k: None), None, None, 0)

    def message(self, payload):
        self.conn._on_message(None, None, SimpleNamespace(payload=json.dumps(payload).encode()))

    def frame(self):
        self.seen = self.reader.observe("fixture", generation=1)
        self.broker.publish("fixture", "store", "collector", 1, self.seen)
        return self.broker.snapshot(BINDING)


# per family: the first report of a print, a later heater-only report, and the targets after each
CASES = {
    "klipper": ({"print_stats": {"state": "printing"}, "extruder": {"temperature": 212, "target": 230},
                 "heater_bed": {"temperature": 61, "target": 65}},
                lambda i: {"extruder": {"temperature": 212 + i % 2}}, {"heater_bed": {"target": 50}}),
    "bambu": ({"gcode_state": "RUNNING", "nozzle_temper": 212, "nozzle_target_temper": 230,
               "bed_temper": 61, "bed_target_temper": 65},
              lambda i: {"nozzle_temper": 212 + i % 2}, {"bed_target_temper": 50}),
}


def readings(frame):
    return frame["temperatures_c"]["nozzle"], frame["temperatures_c"]["bed"]


def targets(frame):
    return frame["temperatures_c"]["nozzle_target"], frame["temperatures_c"]["bed_target"]


@pytest.mark.parametrize("source", sorted(CASES))
def test_heater_reports_keep_targets_current_and_the_job_state_stale(monkeypatch, enabled, source):
    first, warm, change = CASES[source]
    feed = Feed(monkeypatch, source)
    feed.send(first)
    start = feed.frame()
    assert targets(start) == (230, 65) and not start["stale"] and start["printer_state"] == "printing"
    for i in range(1, 13):                  # two minutes with heater reports only
        feed.now = 100.0 + 10 * i
        feed.send(warm(i))
        frame = feed.frame()
        assert targets(frame) == (230, 65), feed.now
        late = feed.now > 115
        # admission and drain read these: a heater report never renews them
        assert frame["stale"] is late and frame["printer_state"] == ("unknown" if late else "printing")
        assert feed.seen.connectivity == ("stale" if late else "online") and feed.seen.reported_at == START + 100
        assert feed.seen.execution == ("unknown" if late else "printing")
        assert frame["observed_at_utc"] == start["observed_at_utc"]
        assert frame["age_ms"] == (feed.now - 100) * 1000
        assert readings(frame) == (212 + i % 2, 61)
        assert not {"temperatures_c.nozzle", "temperatures_c.nozzle_target"} & set(frame["null_reasons"])
        assert frame["null_reasons"]["temperatures_c.chamber"] == "not_reported"
        if late:
            assert frame["null_reasons"]["progress_percent"] == "stale"
    steady = feed.frame()
    feed.send(change)
    changed = feed.frame()
    assert targets(changed) == (230, 50) and changed["sequence"] == steady["sequence"] + 1
    assert feed.frame() == changed          # the same values again are no news


@pytest.mark.parametrize("source", sorted(CASES))
def test_targets_end_with_the_last_status_and_return_with_the_next(monkeypatch, enabled, source):
    first, warm, _ = CASES[source]
    feed = Feed(monkeypatch, source)
    feed.send(first)
    feed.frame()
    feed.now = 120.0
    feed.send(warm(1))
    held = feed.frame()
    assert targets(held) == (230, 65) and readings(held) == (213, 61)
    feed.now = 135.0
    assert feed.broker.snapshot(BINDING) == {**held, "age_ms": 35000}
    feed.now = 136.0
    for frame in (feed.broker.snapshot(BINDING), feed.frame()):
        assert targets(frame) == readings(frame) == (None, None)
        assert frame["null_reasons"]["temperatures_c.bed_target"] == frame["null_reasons"]["temperatures_c.bed"] == "stale"
    ended = feed.broker.snapshot(BINDING)
    assert ended["sequence"] > held["sequence"] and ended["collector_epoch"] == held["collector_epoch"]
    feed.send(warm(2))
    back = feed.frame()
    assert targets(back) == (230, 65) and readings(back) == (212, 61) and back["stale"]
    assert back["sequence"] > ended["sequence"]


def test_an_unchanged_report_renews_expired_targets_with_one_step(monkeypatch, enabled):
    """The broker alone: same values, a newer status time."""
    feed = Feed(monkeypatch, "klipper")
    feed.send(CASES["klipper"][0])
    feed.now = 120.0
    feed.send({"toolhead": {"print_time": 1}})
    held = feed.frame()
    feed.now = 134.0
    feed.send({"toolhead": {"print_time": 2}})
    feed.now = 136.0                        # a reader asks before the collector passes the new time on
    gone = feed.broker.snapshot(BINDING)
    assert targets(gone) == (None, None) and gone["sequence"] == held["sequence"] + 1
    back = feed.frame()
    assert targets(back) == (230, 65) and back["sequence"] == gone["sequence"] + 1
    feed.now = 160.0
    assert targets(feed.broker.snapshot(BINDING)) == (None, None)
    feed.shift = -20.0                      # a clock correction brings nothing back
    assert targets(feed.broker.snapshot(BINDING)) == (None, None)


@pytest.mark.parametrize("source", sorted(CASES))
def test_a_lost_connection_ends_the_targets_at_once(monkeypatch, enabled, source):
    feed = Feed(monkeypatch, source)
    feed.send(CASES[source][0])
    assert targets(feed.frame()) == (230, 65)
    feed.now = 101.0
    if source == "klipper":
        feed.conn.sub.connected = False
    else:
        feed.conn._on_disconnect(None, None, None, 0)
    lost = feed.frame()
    assert targets(lost) == readings(lost) == (None, None)


def test_a_new_bambu_session_does_not_take_over_old_targets(monkeypatch, enabled):
    feed = Feed(monkeypatch, "bambu")
    feed.send(CASES["bambu"][0])
    assert targets(feed.frame()) == (230, 65)
    feed.now = 101.0
    feed.connect()
    feed.message({"info": {"command": "get_version", "module": []}})
    feed.send({"gcode_state": "RUNNING"})
    reopened = feed.frame()
    assert targets(reopened) == (None, None)
    assert reopened["null_reasons"]["temperatures_c.nozzle_target"] == "not_reported"
    feed.send({"nozzle_target_temper": 0})
    assert targets(feed.frame()) == (0, None)


def test_temperatures_of_a_source_without_a_session_keep_the_job_age(monkeypatch, enabled):
    """Contributed families give one time and no session: readings show with the job state and end with it."""
    now = [100.0]
    monkeypatch.setattr(fleet, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(elapsed, "seconds", lambda: now[0])
    bind(monkeypatch, "prusa")
    report = {"updated": 100.0, "gcode_state": "RUNNING", "temps": {"nozzle": [{"current": 210, "target": 215}]}}
    source = SimpleNamespace(state=lambda pid: "connected", status=lambda pid: report)
    reader = family.Printers(providers={"prusa": source}).production_fleet
    broker = StatusBroker(now=lambda: now[0])
    broker.publish("fixture", "store", "collector", 1, reader.observe("fixture", generation=1))
    live = broker.snapshot(BINDING)
    assert readings(live) == (210, None) and targets(live) == (None, None)
    now[0] = 116.0
    ended = broker.snapshot(BINDING)
    assert readings(ended) == (None, None) and ended["null_reasons"]["temperatures_c.nozzle"] == "stale"


def test_bambu_targets_of_a_captured_full_report(monkeypatch, enabled):
    feed = Feed(monkeypatch, "bambu")
    capture = json.loads((Path(__file__).parent / "data/h2d_pushall.json").read_text(encoding="utf-8"))
    feed.send(capture["print"])
    frame = feed.frame()
    from spoolwarden.bridge import status
    heat = status._temps(capture["print"])
    assert targets(frame) == (heat["nozzle"][0]["target"], heat["bed"]["target"])
    assert frame["temperatures_c"]["bed"] == heat["bed"]["current"]
    packed = {"device": {"extruder": {"info": [{"id": 0, "temp": (215 << 16) | 190}]},
                         "bed": {"info": {"temp": (70 << 16) | 64}}}}
    feed.send(packed)
    frame = feed.frame()
    assert targets(frame) == (215, 70) and frame["temperatures_c"]["nozzle"] == 190


# ---------- the Hub's date and time are set while printers report ----------

HOURS = 3600.0  # seconds


@pytest.mark.parametrize("source", sorted(CASES))
@pytest.mark.parametrize("shift", [-10.0, -20 * HOURS, 20 * HOURS], ids=["back-10s", "back-20h", "forward-20h"])
def test_a_set_clock_changes_no_age(monkeypatch, enabled, source, shift):
    """A report of 12 s ago is current, one of 16 s ago is not, whatever the clock was set to in between."""
    first, warm, _ = CASES[source]
    feed = Feed(monkeypatch, source)
    feed.send(first)
    feed.frame()
    feed.now, feed.shift = 112.0, shift
    for frame in (feed.broker.snapshot(BINDING), feed.frame()):
        assert frame["connection_state"] == "connected" and frame["printer_state"] == "printing"
        assert frame["age_ms"] == 12000 and targets(frame) == (230, 65) and readings(frame) == (212, 61)
    assert feed.seen.reported_at == START + 100 + shift             # the same moment on the clock of now
    feed.now = 116.0
    for frame in (feed.broker.snapshot(BINDING), feed.frame()):
        assert frame["stale"] and frame["printer_state"] == "unknown"
        assert targets(frame) == readings(frame) == (None, None)


@pytest.mark.parametrize("source", sorted(CASES))
def test_reports_after_the_clock_was_set_back_count_at_once(monkeypatch, enabled, source):
    first, warm, change = CASES[source]
    feed = Feed(monkeypatch, source)
    feed.shift = 20 * HOURS
    feed.send(first)
    feed.frame()
    feed.now, feed.shift = 120.0, 0.0
    feed.send(warm(1))
    held = feed.frame()
    assert held["stale"] and targets(held) == (230, 65) and readings(held) == (213, 61)
    feed.send({**first, **change})
    live = feed.frame()
    assert live["connection_state"] == "connected" and live["printer_state"] == "printing" and live["age_ms"] == 0
    feed.now = 140.0
    assert feed.frame()["stale"]


def test_a_source_with_wall_times_alone_keeps_its_age_when_the_clock_is_set_back(monkeypatch, enabled):
    now, shift = [100.0], [0.0]
    monkeypatch.setattr(fleet, "time", SimpleNamespace(time=lambda: now[0] + shift[0]))
    monkeypatch.setattr(elapsed, "seconds", lambda: now[0])
    bind(monkeypatch, "prusa")
    report = {"updated": 100.0, "gcode_state": "RUNNING"}
    source = SimpleNamespace(state=lambda pid: "connected", status=lambda pid: report)
    reader = family.Printers(providers={"prusa": source}).production_fleet
    assert reader.observe("fixture", generation=1).connectivity == "online"
    now[0], shift[0] = 112.0, -10.0
    assert reader.observe("fixture", generation=1).connectivity == "online"
    now[0] = 116.0
    assert reader.observe("fixture", generation=1).connectivity == "stale"
    report["updated"] = now[0] + shift[0]                   # its next report, on the clock that was set
    assert reader.observe("fixture", generation=1).connectivity == "online"
    report["updated"] = now[0] + shift[0] + 50              # a time ahead of the clock is no time
    assert reader.observe("fixture", generation=1).connectivity == "unknown"


def test_a_tag_report_from_before_the_clock_was_set_back_does_not_pass_for_a_new_one(monkeypatch, enabled):
    feed = Feed(monkeypatch, "bambu")
    feed.conn.model = "X1C"
    tray = {"id": "0", "tag_uid": "AABBCCDD", "tray_type": "PLA"}
    feed.send({"ams": {"tray_exist_bits": "1", "ams": [{"id": "0", "tray": [tray]}]}})
    asked = []
    monkeypatch.setattr(feed.conn._changed, "wait_for", lambda test, timeout: asked.append(timeout) or test(), raising=False)
    assert len(feed.manager.readiness_slots("fixture", "")) == 1
    feed.now, feed.shift = 200.0, -20 * HOURS
    assert feed.manager.readiness_slots("fixture", "") is None
    assert asked == [3, 3]


@pytest.mark.skipif(not hasattr(elapsed.time, "CLOCK_BOOTTIME"), reason="the boot clock is Linux only")
def test_ages_run_on_while_the_computer_sleeps():
    assert abs(elapsed.seconds() - elapsed.time.clock_gettime(elapsed.time.CLOCK_BOOTTIME)) < 5
