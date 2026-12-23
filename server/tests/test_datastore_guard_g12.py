"""Operational state rejects writes and reads at the affected store, including between attempts."""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import (
    alert_delivery, alerts, config, datastore_mode as dm, demo, modules, operational_state, operations_assurance, printer_care,
    printer_observations, rule_journal, telemetry, telemetry_history, telemetry_pages, telemetry_projection_pages,
    work_admission, workshop_digest,
)
from spoolwarden.core import maintenance
from spoolwarden.enterprise.store.errors import Unreachable
from spoolwarden.plugins.environment_monitoring import battery, manual, observations, policies

# These tests supply their own record and exercise the Linux-only mode and seal checks.
pytestmark = pytest.mark.datastore_record
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows has fixed HOME")  # Seal and transition tests only.


@pytest.fixture
def state(tmp_path, monkeypatch):
    folder = tmp_path / "state"
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(folder))
    assert config.paths().state == folder
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / dm.RECORD_NAME)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(operations_assurance, "_live", lambda: True)
    alerts.reset()
    dm.forget_cache()
    _mode(dm.HOME)
    yield folder
    dm.forget_cache()
    alerts.reset()


def _mode(mode, **fields):
    dm.record_path().write_bytes(dm.render(dm.Record(mode=mode, **fields)))
    dm.forget_cache()


def _seal(path):
    seal = dm.seal_path(path)
    seal.parent.mkdir(parents=True, exist_ok=True)
    seal.write_text("c1", encoding="utf-8")


def _contents(folder):
    return {p.relative_to(folder): p.read_bytes() if p.is_file() else None for p in folder.rglob("*")}


def _command():
    with work_admission.command("p"):
        pytest.fail("command admitted while the barrier was unavailable")


def _observe():
    recorder = printer_observations.Recorder()
    recorder.observe("p", True, "IDLE", 0, 1000)
    recorder.observe("p", True, "IDLE", 60, 1060)


def _stores(state):
    index = state / "telemetry-history.json"
    dry = manual.path_for("shop", "native")
    policy = policies.path_for("shop", "native")
    name = hashlib.sha256(b"p").hexdigest()
    journal = rule_journal.RuleJournal(store=SimpleNamespace(last_id=lambda: 0))
    sensor = {"model": "AHT20", "location": "shop", "firmware": "v1", "reference": "test",
              "min_c": 0, "max_c": 50, "min_rh": 0, "max_rh": 100, "revision": 0,
              "calibrated_at": "2025-01-01T00:00:00+00:00"}
    yield "O06", state / "operational-rules.json", journal.poll
    yield "O07", index, lambda: telemetry_pages.publish(index, [], [], 1000)
    yield "O08", telemetry_pages.page_path(index, 0), lambda: telemetry_pages.publish(
        index, [], [1] * telemetry_pages.PAGE, 1000)
    yield "O09", telemetry_projection_pages._path(index, "2", "s", 0), lambda: telemetry_projection_pages.append(
        index, "2", "s", {}, {"received_at": 1})
    yield "O10", state / "environment/sensors.json", lambda: observations.enroll("s", "shop", sensor, {"s"})
    yield "O11", state / "environment/battery.json", lambda: battery.present({"device": "s"})
    yield "O12", dry, lambda: manual.start(dry, "one", {"spool_ids": [1]})
    yield "O13", policy, lambda: policies.change(policy, {"revision": 0, "action": "threshold", "material": "PLA",
                                                       "source": "shop", "warn_rh": 55, "clear_rh": 45})
    yield "O14", state / "alerts.xml", lambda: alerts.save({})
    yield "O15", state / f"alert-schedule-{name}.json", lambda: alert_delivery.hub_schedule("p", {})
    yield "O23", state / "workshop-digests.json", lambda: workshop_digest.settings("p", {"cadence": "daily"})
    yield "O24", state / maintenance.FILE, lambda: maintenance.MaintenanceLoop()._save({"version": 1, "tasks": {}})
    yield "O25", state / "printer-care" / f"{name}.json", lambda: printer_care.apply(
        "p", "model", "owner", {"id": "a" * 32, "action": "schedule"})
    yield "O26", state / "printer-observations" / f"{name}.json", _observe
    yield "O27", state / "operations-assurance.json", lambda: operations_assurance.activate(True)
    yield "O28", state / "work-admission" / f"command-{name}.json", _command
    yield "O29", state / "printer-maintenance-request.json", lambda: work_admission.refresh(
        {"p": SimpleNamespace(configured=True, family="bambu")})
    yield "O29", state / "printer-maintenance-status.json", lambda: work_admission.publish({}, 1)


@posix_only
@pytest.mark.parametrize("mode,fields,reason", [
    (dm.ENTERPRISE_PG, {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"}, "sealed_source"),
    (dm.MIGRATING, {"earlier_mode": dm.HOME, "generation": 2}, "migrating"),
    (dm.RECOVERY_REQUIRED, {"reason": "cutover_row", "generation": 2}, "cutover_row"),
])
def test_refusal_precedes_creation_of_store_and_lock(state, mode, fields, reason):
    stores = list(_stores(state))
    _mode(mode, **fields)
    for code, path, call in stores:
        if mode == dm.ENTERPRISE_PG and code not in {"O07", "O08", "O09"}:
            # Operational stores moved to PostgreSQL (telemetry_pages/projection_pages still guard files directly).
            # O28 (work_admission.command) takes state/printer-work.lock before opening the database transaction.
            with pytest.raises(Unreachable):
                call()
            if code in {"O28", "O29"}:
                assert not path.exists(), (code, path)
                assert set(_contents(state)) <= {Path("printer-work.lock")}, (code, path)
            else:
                assert not state.exists(), (code, path)
        else:
            with pytest.raises(dm.DatastoreRefused) as caught:
                call()
            assert caught.value.reason == reason and caught.value.action, (code, path)
            assert not state.exists(), (code, path)


@posix_only
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_each_store_checks_its_own_seal(state, mode):
    _mode(mode)
    for code, path, call in _stores(state):
        _seal(path)
        before = _contents(state)
        with pytest.raises(dm.DatastoreRefused) as caught:
            call()
        assert caught.value.reason == "sealed_source" and caught.value.detail.startswith(code), path
        assert _contents(state) == before
        dm.seal_path(path).unlink()


@posix_only
def test_folder_seal_also_covers_a_new_member(state):
    for code, path, call in _stores(state):
        if code not in {"O12", "O13", "O25", "O26", "O28"}:
            continue
        _seal(path.parent)
        with pytest.raises(dm.DatastoreRefused) as caught:
            call()
        assert caught.value.reason == "sealed_source" and caught.value.detail.startswith(code)
        assert not path.parent.exists()


@posix_only
def test_alert_cache_does_not_bypass_new_seal(state):
    assert alerts.load()
    _seal(state / "alerts.xml")
    with pytest.raises(dm.DatastoreRefused):
        alerts.load()


@posix_only
def test_telemetry_prune_checks_before_lock_and_retirement_checks_each_page(state):
    index = state / "telemetry-history.json"
    telemetry_pages.publish(index, [], [], 1000)
    history = telemetry_history.TelemetryHistory(SimpleNamespace(is_sealed=True), path=index)
    _seal(index)
    before = _contents(state)
    with pytest.raises(dm.DatastoreRefused):
        history.prune()
    assert _contents(state) == before
    dm.seal_path(index).unlink()
    page = telemetry_pages.page_path(index, 2)
    page.write_bytes(b"old")
    _seal(page)
    with pytest.raises(dm.DatastoreRefused):
        telemetry_pages.discard(index, [2])
    assert page.read_bytes() == b"old"


@posix_only
def test_refresh_rechecks_after_wait_before_the_next_read(state, monkeypatch):
    status = state / "printer-maintenance-status.json"
    waits = []

    def wait(seconds):
        waits.append(seconds)
        assert len(waits) == 1
        _seal(status)

    monkeypatch.setattr(work_admission, "time", SimpleNamespace(time=lambda: 10, monotonic=lambda: 1, sleep=wait))
    with pytest.raises(dm.DatastoreRefused) as caught:
        work_admission.refresh({"p": SimpleNamespace(configured=True, family="bambu")})
    assert waits and caught.value.reason == "sealed_source"


@posix_only
def test_barrier_checks_again_at_command_exit(state, caplog, monkeypatch):
    # A seal after dispatch must prevent the second write without inviting a retry of the command.
    barrier = work_admission._barrier("p")
    monkeypatch.setattr(work_admission, "time", SimpleNamespace(time=lambda: 10))
    with work_admission.command("p"):
        _seal(barrier)
        monkeypatch.setattr(work_admission, "time", SimpleNamespace(time=lambda: 20))
    assert operational_state.read(barrier, None) == 10
    assert "sealed_source" in caplog.text


def test_check_and_maintenance_runner_keep_refusal_reason(state, monkeypatch, caplog):
    def refused():
        raise dm.DatastoreRefused("cutover_row")

    check = maintenance.HealthCheck("extra.health", "Storage", "Hub", refused)
    task = maintenance.MaintenanceTask("extra.refresh", 300, refused)
    monkeypatch.setattr(maintenance, "configured_checks", lambda cfg: {check.key: check})
    monkeypatch.setattr(maintenance, "configured_tasks", lambda cfg: {task.key: task})
    row, = maintenance.health_rows({})
    assert row.state == "fail" and dm.REASONS["cutover_row"] in row.text
    assert dm.ACTIONS["cutover_row"] in row.fix
    with caplog.at_level(logging.WARNING, logger=maintenance.__name__):
        assert maintenance.MaintenanceLoop(config_loader=dict).tick() == 0
    assert dm.REASONS["cutover_row"] in caplog.text and dm.ACTIONS["cutover_row"] in caplog.text


@posix_only
def test_sealed_eviction_refuses_before_publishing_replacement_page(state):
    index = state / telemetry_history.FILE
    size = telemetry_pages.PAGE
    telemetry_pages.publish(index, [], [1] * size, size)
    _seal(telemetry_pages.page_path(index, 0))
    before = _contents(state)
    with pytest.raises(dm.DatastoreRefused) as caught:
        telemetry_pages.publish(index, [[0, 0]], [2] * size, size)
    assert caught.value.reason == "sealed_source" and caught.value.detail.startswith("O08")
    assert _contents(state) == before


@posix_only
def test_storage_snapshot_checks_individually_sealed_telemetry_pages(state):
    index = state / telemetry_history.FILE
    _seal(telemetry_pages.page_path(index, 2))
    with pytest.raises(dm.DatastoreRefused) as caught:
        operations_assurance.storage_snapshot({})
    assert caught.value.reason == "sealed_source" and caught.value.detail.startswith("O08")


@posix_only
def test_projection_retirement_refuses_before_prune_replaces_the_index(state):
    index = state / telemetry_history.FILE
    bucket = {}
    telemetry_projection_pages.append(index, "1", "station", bucket, {"received_at": 86400})
    telemetry_pages.publish(index, [], [], 1000, rollups={"1": {"station": bucket}})
    page = telemetry_projection_pages._path(index, "1", "station", bucket["projection_copy"])
    _seal(page)
    original = index.read_bytes(), page.read_bytes()
    history = telemetry_history.TelemetryHistory(SimpleNamespace(is_sealed=True), path=index)
    with pytest.raises(dm.DatastoreRefused) as caught:
        history.prune()
    assert caught.value.reason == "sealed_source" and caught.value.detail.startswith("O09")
    assert (index.read_bytes(), page.read_bytes()) == original


def _history(index):
    registry = telemetry.build_registry((telemetry.MetricSpec("rh", "%", 0, 100),))
    return telemetry_history.TelemetryHistory(registry, path=index)


def test_home_projection_round_trip(state):
    index = state / telemetry_history.FILE
    assert _history(index).record_observation("rh", "sensor", 50, {}, epoch="a" * 36, sequence=1,
                                              retain_projection=True) == 1
    day, = _history(index).daily_observations("rh", "sensor")
    assert day["samples"] == 1
    rows = telemetry_projection_pages.read(index, str(day["utc_day"]), "sensor", day["projection_copy"])
    assert rows[0]["received_at"] == day["first_received"]


@posix_only
@pytest.mark.parametrize("writer", ["batch", "observation", "projection"])
def test_telemetry_writer_refusal_does_not_leave_first_projection(state, writer, monkeypatch):
    index = state / telemetry_history.FILE
    history = _history(index)
    monkeypatch.setattr(telemetry_history, "time", SimpleNamespace(time=lambda: 86401))
    projection = telemetry_projection_pages._path(index, "1", "sensor", 0)
    page = telemetry_pages.page_path(index, 0)
    history.record_many([("rh", "sensor", 40)] * (telemetry_pages.PAGE - 1))
    original = index.read_bytes()
    _seal(projection if writer == "projection" else page)
    with pytest.raises(dm.DatastoreRefused) as caught:
        if writer == "batch":
            history.record_many([("rh", "sensor", 50)])
        else:
            history.record_observation("rh", "sensor", 50, {}, epoch="a" * 36, sequence=1,
                                       retain_projection=True)
    assert caught.value.detail.startswith("O09" if writer == "projection" else "O08")
    assert index.read_bytes() == original and not projection.exists()


@posix_only
@pytest.mark.parametrize("projection", [True, False])
def test_committed_cleanup_skips_sealed_page_and_continues(state, projection, caplog):
    index = state / telemetry_history.FILE
    state.mkdir()
    pages = [telemetry_projection_pages._path(index, "1", "sensor", i) if projection
             else telemetry_pages.page_path(index, i) for i in (0, 1)]
    for page in pages:
        page.write_bytes(b"expired")
    _seal(pages[0])
    if projection:
        old = {"1": {"sensor": {"projection_copy": 0}}}
        telemetry_projection_pages.retire(index, old, {}, committed=True)
    else:
        telemetry_pages.discard(index, [0, 1], committed=True)
    assert pages[0].read_bytes() == b"expired" and not pages[1].exists()
    assert dm.ACTIONS["sealed_source"] in caplog.text


def test_windows_alerts_reload_equal_size_rewrite_with_same_stamp(state, monkeypatch):
    path = state / "alerts.xml"
    alerts.save({"running_low_g": 100})
    stamp = alerts._stamp(path)
    assert stamp is not None
    monkeypatch.setattr(alerts, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(alerts, "_stamp", lambda f: stamp)
    assert alerts.load()["running_low_g"] == 100
    changed = alerts.to_xml({**alerts.defaults(), "running_low_g": 300})
    assert len(changed) == path.stat().st_size
    path.write_bytes(changed)
    assert alerts.load()["running_low_g"] == 300


@posix_only
def test_alert_save_rechecks_after_validation(state, monkeypatch):
    path = state / "alerts.xml"
    check = alerts.check

    def validate(settings):
        result = check(settings)
        _seal(path)
        return result

    monkeypatch.setattr(alerts, "check", validate)
    with pytest.raises(dm.DatastoreRefused):
        alerts.save({})
    assert not path.exists()


@posix_only
def test_battery_seal_after_publish_keeps_pending_checkpoint(state, monkeypatch):
    path = state / "environment/battery.json"
    binding = {"epoch": "e", "firmware": "v1", "effective_at": "2025-01-01T00:00:00+00:00",
               "battery": {"fresh_s": 60}}
    monkeypatch.setattr(config, "load", lambda: {"modules": {"environment_monitoring": True}})
    monkeypatch.setattr(observations, "_bindings", lambda: {"s": [binding]})
    monkeypatch.setattr(battery, "_publish", lambda key: _seal(path))
    with pytest.raises(dm.DatastoreRefused) as caught:
        battery.ingest("s", {"epoch": "e", "firmware": "v1", "sequence": 2, "sample_age_s": 0, "low": 1},
                       now=1800000000)
    assert caught.value.detail.startswith("O11")
    assert operational_state.read(path, {})["s"]["pending"]


@posix_only
def test_journal_seal_during_audit_stops_dispatch_and_reconciliation(state, monkeypatch):
    path = state / "operational-rules.json"
    journal = rule_journal.RuleJournal(store=SimpleNamespace(last_id=lambda: 1))
    entry = {"status": "pending", "rule": "extra.rule", "action": "extra.action", "event_id": 1, "arguments": []}
    operational_state.write(path, {"version": 1, "cursor": 1, "pending": [entry]})
    monkeypatch.setattr(journal, "_still_matches", lambda *args: True)
    with pytest.raises(dm.DatastoreRefused):
        journal.execute_one(authorize=lambda intent: True, execute=lambda intent: pytest.fail("dispatched"),
                            audit=lambda intent, status: _seal(path))
    with pytest.raises(dm.DatastoreRefused):
        journal.reconcile("extra.rule", 1, authorize=lambda intent: True, audit=lambda *args: None)
    assert operational_state.read(path, {})["pending"][0]["status"] == "claimed"


def _print_config():
    return {"modules": {"server": True, "enterprise": True, "print_management": True},
            "print_management": {"profile": "manual_core", "draining": False}}


@pytest.mark.parametrize("sealed", [False, pytest.param(True, marks=posix_only)])
def test_real_plugin_health_and_validation_survive_tracking_refusal(state, monkeypatch, sealed):
    from fakes.hub_settings import native_at
    from spoolwarden.inventory_backends import NATIVE_URL
    from spoolwarden.plugins.print_management import service

    cfg = _print_config()
    cfg.update(native_at(NATIVE_URL))
    cfg.pop("inventory_url")  # Exercise settings saved with only the older address key.
    operations_assurance.activate(False)
    if sealed:
        _seal(operations_assurance.path())
    monkeypatch.setattr(service, "status", lambda: {"state": "ENABLED/DISARMED"})
    modules.validate(cfg)
    rows = {row.key: row for row in maintenance.health_rows(cfg)}
    assert rows["extension.print_management.availability"].state == "ok"
    assert ("extension.maintenance" in rows) == sealed
    if sealed:
        row = rows["extension.maintenance"]
        assert dm.REASONS["sealed_source"] in row.text and dm.ACTIONS["sealed_source"] in row.fix


@posix_only
@pytest.mark.parametrize("schedule", [True, False])
def test_loop_isolates_tracking_and_schedule_refusals(state, monkeypatch, caplog, schedule):
    from spoolwarden.core import plugins

    seen = []
    task = maintenance.MaintenanceTask("extra.tick", 300, lambda: seen.append(1))
    plugin = SimpleNamespace(meta=SimpleNamespace(name="extra"), maintenance_tasks=(task,))
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: (plugin,))
    operations_assurance.activate(False)
    path = state / maintenance.FILE if schedule else operations_assurance.path()
    _seal(path)
    loop = maintenance.MaintenanceLoop(config_loader=lambda: {"modules": {"server": True}})
    with caplog.at_level(logging.INFO, logger=maintenance.__name__):
        assert loop.tick() == (0 if schedule else 1)
        assert loop.tick() == 0
        assert seen == ([] if schedule else [1])
        assert caplog.text.count(dm.ACTIONS["sealed_source"]) == 1
        assert dm.REASONS["sealed_source"] in caplog.text
        assert not any(record.exc_info for record in caplog.records)
        dm.seal_path(path).unlink()
        assert loop.tick() == (1 if schedule else 0)
        assert seen == [1] and "resumed" in caplog.text


@posix_only
def test_a_refusal_after_a_good_read_leaves_no_sensor_binding_written(state, monkeypatch):
    """O10's own check in the writer: the read before it passed, the store was sealed in between, nothing may be written."""
    path = state / "environment/sensors.json"
    read = observations._bindings

    def sealed_after_the_read():
        data = read()       # the read's own guard allows: the seal comes after it
        _seal(path)
        return data

    monkeypatch.setattr(observations, "_bindings", sealed_after_the_read)
    body = {"model": "AHT20", "location": "shop", "firmware": "v1", "reference": "test", "min_c": 0, "max_c": 50,
            "min_rh": 0, "max_rh": 100, "revision": 0, "calibrated_at": "2025-01-01T00:00:00+00:00"}
    with pytest.raises(dm.DatastoreRefused):
        observations.enroll("s", "shop", body, {"s"})
    assert not path.exists()
