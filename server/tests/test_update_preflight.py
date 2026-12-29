"""Positive and fail-closed update admission through the shared printer/native writer locks."""
from contextlib import closing
from types import SimpleNamespace
import io
import sqlite3
import tarfile
import time

import pytest

from spoolwarden import elapsed, release, update_preflight as pre, work_admission as work


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_STATE", str(tmp_path))
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    return tmp_path


def test_genuine_idle_observation_and_matching_family_required(state):
    printer = SimpleNamespace(family="klipper", configured=True)
    now = time.time()
    row = {"family": "klipper", "online": True, "state": "IDLE", "observed": now-1}
    with pytest.raises(work.WorkBusy):
        work.check_idle({"printer": printer}, now=now)
    work.publish({"printer": row}, now)
    work.check_idle({"printer": printer}, now=now)
    with work.command("printer"):
        with pytest.raises(work.WorkBusy):
            with work.lease(work.printer_lock(), exclusive=True):
                pass
    with pytest.raises(work.WorkBusy):
        work.check_idle({"printer": printer}, now=now+1)
    for changed in ({"family": "other"}, {"online": False}, {"state": "RUNNING"}, {"observed": now-180}):
        work.publish({"printer": {**row, **changed}}, now)
        with pytest.raises(work.WorkBusy):
            work.check_idle({"printer": printer}, now=now+1)
    work.publish({"printer": {**row, "observed": now+1}}, now+1)
    work.check_idle({"printer": printer}, now=now+1)
    with pytest.raises(work.WorkBusy):
        work.check_idle({"printer": printer}, now=now+30)


def test_either_native_writer_is_excluded_during_maintenance(state):
    from starlette.testclient import TestClient
    from spoolwarden.inventory_database import import_inventory
    from spoolwarden.native_inventory_service import create_app
    db = state / "inventory.db"
    with closing(sqlite3.connect(db)) as conn:
        import_inventory(conn, vendors=[], filaments=[{"id": 1, "diameter": 1.75, "density": 1.24}],
                         spools=[{"id": 3, "filament_id": 1, "initial_weight": 100}])
    for remote in (False, True):
        with TestClient(create_app(db, moonraker_only=remote), base_url="http://localhost") as client:
            with work.lease(work.inventory_lock(db), exclusive=True):
                res = client.put("/api/v1/spool/3/use", json={"use_length": 1000})
                assert res.status_code == 503
                assert "maintenance" in res.json()["message"]
                assert res.json()["code"] == "inventory_maintenance"
            assert client.put("/api/v1/spool/3/use", json={"use_length": 1000}).status_code == 200


def test_staging_capacity_and_signed_target_layout(state, monkeypatch):
    path = state / "archive.tgz"
    with tarfile.open(path, "w:gz") as tg:
        info = tarfile.TarInfo("spoolwarden-1.0.0/install.sh")
        info.size = 4097
        tg.addfile(info, io.BytesIO(b"x"*4097))
    monkeypatch.setattr(pre.shutil, "disk_usage", lambda p: SimpleNamespace(free=pre.RESERVE+4096))
    with pytest.raises(release.ReleaseError, match="staging space"):
        pre.package_space(path, "1.0.0", state)
    monkeypatch.setattr(pre.shutil, "disk_usage", lambda p: SimpleNamespace(free=pre.RESERVE+8192))
    pre.package_space(path, "1.0.0", state)
    with pytest.raises(release.ReleaseError, match="Unexpected entry"):
        pre.package_space(path, "2.0.0", state)


def test_configured_contributed_printer_downgrade_refused_without_manifest(state, monkeypatch):
    monkeypatch.setattr(pre.registry, "peek", lambda: {"extension": SimpleNamespace(family="extra", configured=False)})
    assert "contributed printer" in pre.site({"inventory_backend": "native", "spoolman_url": "http://127.0.0.1:7913"}, older=True, target="0.7.0")
    assert pre.site({"inventory_backend": "not-installed"})


def test_direct_source_refresh_rejects_merged_field_only_activity(state, monkeypatch):
    import threading
    import time
    printer = SimpleNamespace(family="klipper", configured=True)
    pid = "freshness-fixture"
    work.observe(pid, "klipper", "standby")
    earlier = work.source(pid)["observed"]
    # A later poll can report the transport online but is not a new print_stats.state receipt.
    work.publish({pid: {**work.source(pid), "online": True}}, time.time())
    captured = []
    def reporter():
        deadline = time.monotonic()+4
        while not work.request_time() and time.monotonic() < deadline:
            time.sleep(.02)
        captured.append(work.request_time())
        assert work.source(pid)["observed"] == earlier
        work.observe(pid, "klipper", "standby")
        work.publish({pid: {**work.source(pid), "online": True}}, time.time())
    with work.lease(work.printer_lock(), exclusive=True):
        thread = threading.Thread(target=reporter)
        thread.start()
        work.refresh({pid: printer})
        thread.join(5)
        assert captured and captured[0] > earlier
        work.check_idle({pid: printer})


class Clock:
    """The Hub's date and time and the clock that no setting moves, for `work_admission`."""

    def __init__(self, monkeypatch):
        self.now, self.shift = 1000.0, 0.0      # seconds passed, and what the date and time were set forward (below 0: back)
        monkeypatch.setattr(work, "time", SimpleNamespace(time=self.time, monotonic=lambda: self.now, sleep=self.sleep))
        monkeypatch.setattr(elapsed, "seconds", lambda: self.now)
        monkeypatch.setattr(work, "_SOURCE", {})

    def time(self):
        return self.now + self.shift

    def sleep(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("age,shift,fresh", [
    (100, 0, True), (130, 0, False),
    (130, -60, False),          # on the Hub's date and time alone the state would look 70 s old
    (60, -50, True), (30, -100, True),
    (5, 3600, False),           # set forward: nobody knows whether a command came after the state
])
def test_a_set_clock_never_makes_a_printer_state_look_younger(state, monkeypatch, age, shift, fresh):
    printer, clock = SimpleNamespace(family="bambu", configured=True), Clock(monkeypatch)
    work.observe("p", "bambu", "IDLE")
    clock.now += age
    clock.shift = shift
    work.publish({"p": {**work.source("p"), "online": True}}, clock.time())
    if fresh:
        work.check_idle({"p": printer})
    else:
        with pytest.raises(work.WorkBusy):
            work.check_idle({"p": printer})


def test_a_state_from_before_the_clock_was_set_back_does_not_confirm_a_later_request(state, monkeypatch):
    printer, clock = SimpleNamespace(family="bambu", configured=True), Clock(monkeypatch)
    work.observe("p", "bambu", "IDLE")
    clock.now, clock.shift = clock.now + 10, -600.0
    asked = []

    def watcher(seconds):       # what the Hub's watcher does while the request waits; the printer answers when it is asked
        clock.now += seconds
        if work.request_time() > work.source("p")["observed"]:
            asked.append(clock.now)
            work.observe("p", "bambu", "IDLE")
        work.publish({"p": {**work.source("p"), "online": True}}, clock.time())
    work.time.sleep = watcher
    work.refresh({"p": printer})
    assert len(asked) == 1
    work.check_idle({"p": printer})


def test_the_receipt_that_gives_way_is_the_oldest_whatever_the_clock_says(monkeypatch):
    clock = Clock(monkeypatch)
    for i in range(256):
        clock.now += 1
        clock.shift = -5000.0 if i > 100 else 0.0
        work.observe(f"p{i}", "bambu", "IDLE")
    work.observe("new", "bambu", "IDLE")
    assert work.source("p0") == {} and work.source("p101") and set(work.source("new")) == {"family", "observed", "state"}


def test_native_rollback_guard_does_not_require_any_telemetry(state):
    from spoolwarden.inventory_backends import NATIVE_URL
    cfg = {"inventory_backend": "native", "spoolman_url": NATIVE_URL}
    assert not (state / "telemetry-history.json").exists()
    assert "native inventory" in pre.site(cfg, older=True, target="0.7.4")


def test_migrated_moonraker_rollback_floor_only_applies_to_configured_listener(state):
    from spoolwarden.inventory_backends import NATIVE_URL

    native = {"inventory_backend": "native", "spoolman_url": NATIVE_URL}
    migrated = {**native, "native_moonraker": {"bind": "127.0.0.1", "clients": ["127.0.0.1"]}}
    assert "Moonraker compatibility listener" in pre.site(migrated, older=True, target="0.7.6")
    assert pre.site(native, older=True, target="0.7.6") is None
    assert pre.site(migrated, older=True, target="0.7.7") is None


def test_going_back_keeps_sensor_observations_from_0_8_2_on(state):
    from spoolwarden import telemetry
    from spoolwarden.telemetry_history import TelemetryHistory

    registry = telemetry.build_registry((telemetry.MetricSpec("environment.humidity", "%", 0, 100),))
    TelemetryHistory(registry).record_observation("environment.humidity", "station:s1", 50, {"quality": "valid"},
                                                  epoch="0" * 36, sequence=1)
    for target in ("0.8.2", "0.8.3"):
        assert pre.site({}, older=True, target=target) is None
    for target in ("0.8.1", "0.7.7", None):
        assert "sensor observations" in pre.site({}, older=True, target=target)
