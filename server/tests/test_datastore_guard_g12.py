"""G12 operational state rejects writes and reads at the affected store, including between attempts."""
from __future__ import annotations

import hashlib
import logging
import os
from types import SimpleNamespace

import pytest

from spoolwarden import (
    alert_delivery, alerts, config, datastore_mode as dm, demo, operations_assurance, printer_care,
    printer_observations, rule_journal, telemetry_history, telemetry_pages, telemetry_projection_pages,
    work_admission, workshop_digest,
)
from spoolwarden.core import maintenance
from spoolwarden.plugins.environment_monitoring import battery, manual, observations, policies

# These tests supply their own record and exercise the Linux-only mode and seal checks.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name == "nt", reason="Windows has fixed HOME")]


@pytest.fixture
def state(tmp_path, monkeypatch):
    folder = tmp_path / "state"
    monkeypatch.setenv("FK_STATE", str(folder))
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
    yield "O06", state / "operational-rules.json", journal.overview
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
    yield "O25", state / "printer-care" / f"{name}.json", lambda: printer_care.view("p")
    yield "O26", state / "printer-observations" / f"{name}.json", _observe
    yield "O27", state / "operations-assurance.json", lambda: operations_assurance.activate(True)
    yield "O28", state / "work-admission" / f"command-{name}.json", _command
    yield "O29", state / "printer-maintenance-request.json", work_admission.request_time
    yield "O29", state / "printer-maintenance-status.json", lambda: work_admission.publish({}, 1)


@pytest.mark.parametrize("mode,fields,reason", [
    (dm.ENTERPRISE_PG, {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"}, "sealed_source"),
    (dm.MIGRATING, {"earlier_mode": dm.HOME, "generation": 2}, "migrating"),
    (dm.RECOVERY_REQUIRED, {"reason": "cutover_row", "generation": 2}, "cutover_row"),
])
def test_refusal_precedes_creation_of_store_and_lock(state, mode, fields, reason):
    stores = list(_stores(state))
    _mode(mode, **fields)
    for code, path, call in stores:
        with pytest.raises(dm.DatastoreRefused) as caught:
            call()
        assert caught.value.reason == reason and caught.value.action, (code, path)
        assert not state.exists(), (code, path)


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


def test_folder_seal_also_covers_a_new_member(state):
    for code, path, call in _stores(state):
        if code not in {"O12", "O13", "O25", "O26", "O28"}:
            continue
        _seal(path.parent)
        with pytest.raises(dm.DatastoreRefused) as caught:
            call()
        assert caught.value.reason == "sealed_source" and caught.value.detail.startswith(code)
        assert not path.parent.exists()


def test_alert_cache_does_not_bypass_new_seal(state):
    assert alerts.load()
    _seal(state / "alerts.xml")
    with pytest.raises(dm.DatastoreRefused):
        alerts.load()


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


def test_barrier_checks_again_at_command_exit(state):
    with pytest.raises(dm.DatastoreRefused) as caught:
        with work_admission.command("p"):
            _seal(work_admission._barrier("p"))
    assert caught.value.reason == "sealed_source"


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


def test_storage_snapshot_checks_individually_sealed_telemetry_pages(state):
    index = state / telemetry_history.FILE
    _seal(telemetry_pages.page_path(index, 2))
    with pytest.raises(dm.DatastoreRefused) as caught:
        operations_assurance.storage_snapshot({})
    assert caught.value.reason == "sealed_source" and caught.value.detail.startswith("O08")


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
