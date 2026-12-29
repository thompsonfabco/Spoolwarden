"""PM-102 production observations share the dispatcher's registered provider."""
from dataclasses import asdict
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
import json
import time

import httpx
import pytest

from spoolwarden import demo, elapsed
from spoolwarden.bridge import family, prusalink, registry
from spoolwarden.plugins.print_management import fleet, service


@pytest.fixture
def enabled(monkeypatch):
    flags = {"printers": True, "klipper": True, "print_management": True, "enterprise": True, "server": True}
    monkeypatch.setattr(service, "require_capability", lambda cap, *, during_drain: {"modules": flags})
    monkeypatch.setattr(demo, "is_on", lambda: False)
    return flags


def bind(monkeypatch, family_key, pid="fixture"):
    record = registry.Printer(serial=pid, family=family_key, configured=True)
    monkeypatch.setattr(registry, "load", lambda: {pid: record})
    return record


class Reports:
    def __init__(self):
        self.connected = "connected"
        self.report = {"gcode_state": "IDLE", "updated": time.time(), "job": "sensitive-job",
                       "ams": [{"slots": [{"label": "secret-label", "spool_id": 87, "present": True}]}]}
        self.reads = 0

    def state(self, pid):
        self.reads += 1
        return self.connected

    def status(self, pid):
        return self.report

    def production_status(self, pid):
        return self.status(pid)


@pytest.mark.parametrize("source", ["bambu", "klipper"])
def test_legacy_replay_removal_staleness_and_ordering(monkeypatch, enabled, source):
    record = bind(monkeypatch, source)
    reports = Reports()
    reader = family.Printers(**{source: reports}).production_fleet
    seen = reader.observe("fixture", generation=1)
    assert seen.family == source and seen.connectivity == "online" and seen.execution == "idle"
    assert seen.slot_presence == (True,) and "secret" not in repr(asdict(seen))
    assert not seen.stage and not seen.start and seen.readiness == "unconfirmed"
    assert seen.profile_revision == 8
    reports.report["updated"] -= 31
    with pytest.raises(fleet.SupersededObservation):
        reader.observe("fixture", generation=1)
    stale = reader.observe("fixture", generation=2)
    assert stale.connectivity == "stale" and stale.execution == "unknown"
    with pytest.raises(fleet.SupersededObservation):
        reader.observe("fixture", generation=1)
    reports.connected = "offline"
    assert reader.observe("fixture", generation=2).connectivity == "offline"
    reports.connected = "connected"
    reports.report = {"updated": time.time(), "gcode_state": "NO_SUCH_STATE"}
    assert reader.observe("fixture", generation=2).execution == "unknown"
    reads = reports.reads
    enabled["printers" if source == "bambu" else "klipper"] = False
    assert reader.observe("fixture", generation=2).connectivity == "unsupported"
    assert reports.reads == reads
    record.family = "newfamily"
    assert reader.observe("fixture", generation=3).connectivity == "unsupported"
    with pytest.raises(fleet.SupersededObservation):
        reader.observe("unregistered", generation=3)
    assert reports.reads == reads


def test_superseded_completion_after_reconnect(monkeypatch, enabled):
    bind(monkeypatch, "klipper")
    reports = Reports()
    reader = family.Printers(klipper=reports).production_fleet
    started, release = Event(), Event()
    discarded = []

    def delayed(pid):
        started.set()
        assert release.wait(5)
        return {"updated": time.time(), "gcode_state": "IDLE"}

    monkeypatch.setattr(reports, "status", delayed)

    def old_connection():
        try:
            reader.observe("fixture", generation=1)
        except fleet.SupersededObservation:
            discarded.append(True)

    thread = Thread(target=old_connection)
    thread.start()
    try:
        assert started.wait(5)
        reports.connected = "offline"
        assert reader.observe("fixture", generation=2).connectivity == "offline"
    finally:
        release.set()
        thread.join(5)
    assert discarded == [True]


def test_core_one_l_observation_uses_configured_dispatcher(monkeypatch, enabled):
    pid = "COREONEFIXTURE"
    bind(monkeypatch, "prusa", pid)
    monkeypatch.setenv("SPOOLWARDEN_PRUSA_HOST", "192.168.1.9")
    monkeypatch.setenv("SPOOLWARDEN_PRUSA_PASSWORD", "private-password")
    monkeypatch.delenv("SPOOLWARDEN_PRUSA_PRINTERS", raising=False)
    provider = prusalink.configured(None, {})
    calls = []
    monotonic = 100
    online = True
    monkeypatch.setattr(prusalink, "time", SimpleNamespace(time=time.time, monotonic=lambda: monotonic))

    def device(request):
        calls.append((request.method, request.url.path))
        if not online:
            raise httpx.ConnectError("offline")
        data = {"/api/version": {"printer": "8.1.0"}, "/api/v1/info": {"serial": pid},
                "/api/v1/status": {"printer": {"state": "PRINTING"},
                                   "job": {"progress": 42, "name": "secret-name"}}}
        return httpx.Response(200, json=data[request.url.path])

    provider._transport = httpx.MockTransport(device)
    reader = family.Printers(providers={"prusa": provider}).production_fleet
    seen = reader.observe(pid, generation=1)
    assert seen.family == "prusa" and seen.execution == "printing" and seen.percent == 42
    assert calls.count(("GET", "/api/v1/status")) == 1
    assert all(method == "GET" for method, _ in calls)
    assert "secret-name" not in repr(seen) and "private-password" not in repr(seen)
    assert seen.reported_at is not None
    cached = reader.observe(pid, generation=1)
    assert cached.reported_at == seen.reported_at
    assert calls.count(("GET", "/api/v1/status")) == 1
    monotonic += 3
    online = False
    down = reader.observe(pid, generation=1)
    assert down.connectivity == "offline" and down.execution == "unknown" and down.percent is None
    online = True
    monotonic += 3
    back = reader.observe(pid, generation=2)
    assert back.execution == "printing" and back.percent == 42
    assert calls.count(("GET", "/api/v1/status")) == 2
    assert all(method == "GET" for method, _ in calls)


@pytest.mark.parametrize("timestamp", [None, float("nan"), float("inf"), "cached", True, 2**50])
def test_extension_without_valid_observation_time_cannot_report_idle(monkeypatch, enabled, timestamp):
    bind(monkeypatch, "prusa")
    reports = Reports()
    if timestamp is None:
        del reports.report["updated"]
    else:
        reports.report["updated"] = timestamp
    result = family.Printers(providers={"prusa": reports}).production_fleet.observe("fixture", generation=1)
    assert result.reported_at is None
    assert result.connectivity == "unknown" and result.execution == "unknown"


@pytest.mark.parametrize("disabled", [False, "false", 1])
def test_loaded_contribution_requires_true_owner_flag(monkeypatch, enabled, disabled):
    bind(monkeypatch, "prusa")
    reports = Reports()
    reader = family.Printers(providers={"prusa": reports}).production_fleet
    enabled["printers"] = disabled
    result = reader.observe("fixture", generation=1)
    assert result.connectivity == "unsupported" and reports.reads == 0


def test_bambu_mqtt_reconnect_waits_for_new_job_state(monkeypatch, enabled):
    from spoolwarden.bridge import connection

    record = bind(monkeypatch, "bambu")
    manager = connection.Manager()
    conn = connection.PrinterConnection(record, None)
    manager._conns["fixture"] = conn
    reader = family.Printers(bambu=manager).production_fleet
    client = SimpleNamespace(subscribe=lambda *args, **kwargs: None)
    monkeypatch.setattr(conn, "request_pushall", lambda: None)
    monkeypatch.setattr(conn, "request_version", lambda: None)

    def send(delta):
        message = SimpleNamespace(payload=json.dumps({"print": delta}).encode())
        conn._on_message(client, None, message)

    conn._on_connect(client, None, None, 0)
    capture = json.loads((Path(__file__).parent / "data/h2d_pushall.json").read_text())
    send({**capture["print"], "gcode_state": "FINISH", "mc_percent": 100})
    initial = reader.observe("fixture", generation=1)
    assert initial.execution == "finished" and initial.percent == 100 and initial.slot_presence
    send({"nozzle_temper": 25})
    assert reader.observe("fixture", generation=1).reported_at == initial.reported_at
    conn._on_connect(client, None, None, 0)
    send({"nozzle_temper": 26})
    reopened = reader.observe("fixture", generation=2)
    assert reopened.execution == "unknown" and reopened.reported_at is None
    send({"gcode_state": "RUNNING"})
    running = reader.observe("fixture", generation=2)
    assert running.execution == "printing" and running.percent is None and running.slot_presence == ()
    send({"mc_percent": 5, "ams": capture["print"]["ams"]})
    updated = reader.observe("fixture", generation=2)
    assert updated.percent == 5 and updated.slot_presence


def test_klipper_subscription_epoch_and_temperature_delta(monkeypatch, enabled):
    from spoolwarden.bridge import provider_status
    from spoolwarden.bridge.klipper import manager as klipper
    from spoolwarden.bridge.klipper.manager import KlipperFamily, _Conn

    clock = SimpleNamespace(now=1000.0)
    clock.time = lambda: clock.now
    monkeypatch.setattr(klipper, "time", clock)
    monkeypatch.setattr(fleet, "time", clock)
    monkeypatch.setattr(elapsed, "seconds", clock.time)

    record = bind(monkeypatch, "klipper")
    manager = KlipperFamily(None, mr_factory=lambda *args, **kwargs: object())
    conn = _Conn(manager, record)
    manager._conns["fixture"] = conn
    conn.state = "unknown_model"
    conn.sub = SimpleNamespace(connected=True, drops=0)
    from spoolwarden.bridge.klipper.adapters.happyhare import HappyHare
    monkeypatch.setattr(manager, "model", lambda pid: (None, None, HappyHare()))
    reader = family.Printers(klipper=manager).production_fleet
    conn._on_status({"print_stats": {"state": "complete"}, "virtual_sdcard": {"progress": 1.0},
                     "mmu": {"gate_status": [1, 0]}})
    initial = reader.observe("fixture", generation=1)
    assert initial.execution == "finished" and initial.percent == 100 and initial.slot_presence == (True, False)
    assert not initial.stage and not initial.start

    def temperatures():
        return provider_status.normalize(manager.production_status("fixture"))["temps"]

    assert temperatures() == {"nozzle": [], "bed": None, "chamber": None}
    clock.now += 2
    conn._on_status({"extruder": {"temperature": 0, "target": 215},
                     "heater_bed": {"temperature": 28, "target": 0}})
    assert temperatures() == {"nozzle": [{"current": 0, "target": 215}],
                              "bed": {"current": 28, "target": 0}, "chamber": None}
    assert reader.observe("fixture", generation=1).temperatures == (0, 28, None)
    conn._on_status({"extruder": {"temperature": None}, "heater_bed": {"target": None}})
    assert temperatures()["nozzle"] == [{"current": None, "target": 215}]
    assert temperatures()["bed"] == {"current": 28, "target": None}
    clock.now += 14
    conn._on_status({"extruder": {"target": 0}, "heater_bed": {"temperature": 0}})
    assert temperatures()["nozzle"] == [{"current": None, "target": 0}]
    assert temperatures()["bed"] == {"current": 0, "target": None}
    assert reader.observe("fixture", generation=1).connectivity == "stale"
    assert reader.observe("fixture", generation=1).reported_at == initial.reported_at
    conn.sub.drops += 1
    conn._on_status({"heater_bed": {"target": 0}})
    assert manager.production_status("fixture") is None
    reopened = reader.observe("fixture", generation=2)
    assert reopened.execution == "unknown" and reopened.reported_at is None
    conn._on_status({"print_stats": {"state": "printing"}})
    assert temperatures() == {"nozzle": [], "bed": {"current": None, "target": 0}, "chamber": None}
    running = reader.observe("fixture", generation=2)
    assert running.execution == "printing" and running.percent is None and running.slot_presence == ()
    conn._on_status({"virtual_sdcard": {"progress": 0.05}, "mmu": {"gate_status": [0, 1]}})
    updated = reader.observe("fixture", generation=2)
    assert updated.percent == 5 and updated.slot_presence == (False, True)
