"""T06-1: the import adapters of the Hub's state files (O06 to O15, O23 to O29). No database."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pytest

from spoolwarden import alerts, telemetry
from spoolwarden.import_adapters import core, state
from spoolwarden.plugins.environment_monitoring import observations
from spoolwarden.telemetry_history import TelemetryHistory

METRIC = observations.METRIC  # the humidity metric of a station sensor
SOURCE = "station:station1"  # the sample source of the one test station
AUTHORITY = "a" * 64  # the inventory generation the scoped files belong to
PID = "printer-1"  # the one test printer
EPOCH = "e" * 36  # the run of the test sensor
QUIET = {"start": "22:00", "end": "07:00", "zone": "UTC", "enabled": True, "urgent": False,
         "digest": False}  # a stored quiet-hours schedule
EXPECTED = {  # table -> rows of the whole test source
    "ops.rule_cursor": 1, "ops.rule_intent": 1, "monitoring.sample": 301, "monitoring.observation_day": 1,
    "monitoring.observation_cursor": 1, "monitoring.projection_evidence": 1, "monitoring.sensor_binding": 1,
    "monitoring.battery_state": 1, "monitoring.drying_session": 1, "monitoring.environment_policy": 1,
    "monitoring.alert_settings": 1, "monitoring.alert_schedule": 1, "ops.digest_schedule": 1,
    "ops.maintenance_attempt": 1, "printer.care_record": 1, "printer.care_entry": 3,
    "printer.care_meter_reading": 1, "printer.observed_interval": 1, "printer.observed_total": 1,
    "ops.assurance_setting": 1, "ops.assurance_sample": 1, "ops.command_barrier": 1,
    "ops.printer_maintenance_request": 1, "ops.printer_maintenance_publication": 1,
    "ops.printer_maintenance_status": 1}


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _put(folder: Path, name: str, data):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    return path


def _source(tmp_path):
    return core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory")


def _telemetry(folder, monkeypatch):
    """One full page, a tail, a daily bucket, a cursor and one retained evidence row, by the real writer."""
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(folder))
    history = TelemetryHistory(telemetry.build_registry((telemetry.MetricSpec(METRIC, "%", 0, 100),)),
                               capacity=1000)
    assert history.record_many([(METRIC, SOURCE, value % 100) for value in range(300)]) == 300
    observation = {"receiver": "station1", "binding_revision": 1, "location": "Cabinet",
                   "observed_at_estimate": datetime.now(timezone.utc).timestamp(), "quality": "valid",
                   "humidity_pct": 40.0, "temperature_c": 20.0, "policy_revision": None, "policy_authority": None}
    assert history.record_observation(METRIC, SOURCE, 40, observation, epoch=EPOCH, sequence=1,
                                      aggregate_value=40.0, retain_projection=True) == 1


@pytest.fixture
def filled(tmp_path, monkeypatch):
    source = _source(tmp_path)
    folder = source.state
    folder.mkdir()
    _telemetry(folder, monkeypatch)
    _put(folder, "operational-rules.json", {"version": 1, "cursor": 5, "pending": [
        {"rule": "low.stock", "action": "notify.hub", "arguments": [["grams", 100]], "event_id": 4,
         "status": "pending"}]})
    _put(folder, "environment/sensors.json", {"station1": [{
        "device": "station1", "scope": "workshop", "model": "AHT20", "location": "Cabinet", "firmware": "1.2",
        "reference": "fixture", "battery": {"policy": "detector", "fresh_s": 60}, "contact": "",
        "calibration": {"calibrated_at": "2026-01-01T00:00:00+00:00"},
        "effective_at": "2026-01-02T00:00:00+00:00", "revision": 1, "epoch": EPOCH}]})
    _put(folder, "environment/battery.json", {"station1": {
        "sequence": 1, "epoch": EPOCH, "low": False, "reported_at": 100.0, "policy": {"fresh_s": 60},
        "last_low_at": None}})
    _put(folder, "inventory-epochs/" + "b" * 64, AUTHORITY.encode())
    scoped = _hash("workshop:" + AUTHORITY) + ".json"
    _put(folder, "environment/drying/" + scoped, {"s1": {
        "spool_ids": [1, 2], "temperature_kind": "setpoint", "temperature_c": 55, "id": "s1", "source": "manual",
        "state": "in_progress", "started_at": "2026-01-03T00:00:00+00:00", "ended_at": None,
        "duration_seconds": None, "outcome": None}})
    _put(folder, "environment/policies/" + scoped, {"revision": 1, "thresholds": [], "desiccant": []})
    _put(folder, "alerts.xml", alerts.to_xml(alerts.defaults()))
    _put(folder, f"alert-schedule-{_hash('u1')}.json", {"version": 1, "schedule": QUIET})
    _put(folder, "workshop-digests.json", {"version": 1, "users": {_hash("u1"): {
        "cadence": "daily", "quiet": QUIET, "since": 100.0, "period": "2026-01-02", "start": "2026-01-01",
        "inbox": "c" * 64}}})
    _put(folder, "maintenance-schedule.json", {"version": 1, "tasks": {
        "core.backup": {"revision": 1, "attempted_at": 100.0}}})
    _put(folder, f"printer-care/{_hash(PID)}.json", {
        "version": 1, "printer": PID, "schedules": {}, "completions": [{"id": "c1", "at": 10.0}], "downtime": [],
        "failures": {"7": {"at": 11.0, "event": 7}}, "capability": {}, "capability_history": [{"id": "k1", "at": 9.0}],
        "receipts": {}, "meters": {}, "meter_history": {"hours": {
            "version": 1, "printer": PID, "unit": "hours",
            "readings": [{"at": 12.0, "total": 2.5, "source": "klipper"}]}}})
    _put(folder, f"printer-observations/{_hash(PID)}.json",
         {"version": 1, "intervals": [[1.0, 2.0, "busy"]], "busy_seconds": 1.0})
    _put(folder, "operations-assurance.json", {"enabled": True, "samples": [
        {"at": 100.0, "authority": AUTHORITY, "postgres": None, "disk": None, "devices": []}]})
    barrier = "command-" + _hash(PID)
    _put(folder, f"work-admission/{barrier}.json", 100.5)
    _put(folder, f"work-admission/{barrier}.mark.json", {"wall": 100.5, "mark": 7.0})
    _put(folder, "printer-maintenance-request.json", 100.0)
    _put(folder, "printer-maintenance-status.json", {"sampled": 100.0, "sampled_mark": 7.0, "printers": {
        PID: {"family": "klipper", "state": "IDLE", "online": True, "observed": 99.0, "mark": 6.0}}})
    return source


def _run(source):
    return [core.run(adapter, source) for adapter in state.ADAPTERS]


def _files(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _refused(source):
    return {(r.code, r.place, r.reason) for result in _run(source) for r in result.refused}


def test_the_codes_are_registered_once_and_in_order():
    codes = [code for adapter in state.ADAPTERS for code in adapter.codes]
    assert codes == ("O06 O07 O08 O09 O10 O11 O12 O13 O14 O15 O23 O24 O25 O26 O27 O28 O29").split()


def test_every_store_yields_its_rows_and_leaves_the_source(filled):
    before = _files(filled.state)
    first = _run(filled)
    assert [r for result in first for r in result.refused] == []
    rows = [row for result in first for row in result.rows]
    assert Counter(row.table for row in rows) == EXPECTED
    assert [result.digest for result in first] == [result.digest for result in _run(filled)]
    assert _files(filled.state) == before


def test_the_rows_are_what_the_program_would_write(filled):
    rows = {}  # table -> the values of its rows, in yield order
    for result in _run(filled):
        for row in result.rows:
            rows.setdefault(row.table, []).append(row.values)
    assert rows["ops.rule_intent"][0]["definition"] is None
    assert [row["value"] for row in rows["monitoring.sample"][:3]] == [0, 1, 2]
    assert rows["monitoring.sample"][-1]["observation"]["sequence"] == 1
    assert rows["monitoring.observation_day"][0]["projection"]["projection_copy"] == 0
    assert rows["monitoring.projection_evidence"][0]["source"] == SOURCE
    assert rows["monitoring.drying_session"][0]["authority"] == AUTHORITY
    assert rows["ops.digest_schedule"][0]["period"] == "2026-01-02"
    assert rows["ops.command_barrier"][0] == {"printer_ref": _hash(PID), "wall": 100.5, "mark": 7.0}
    assert [row["entry_id"] for row in rows["printer.care_entry"]] == ["c1", "7", "k1"]
    assert "completions" not in rows["printer.care_record"][0]["document"]


def test_a_changed_record_changes_the_digest(filled):
    before = [result.digest for result in _run(filled)]
    _put(filled.state, "maintenance-schedule.json", {"version": 1, "tasks": {
        "core.backup": {"revision": 2, "attempted_at": 100.0}}})
    changed = [adapter.codes[0] for adapter, old, result in zip(state.ADAPTERS, before, _run(filled))
               if old != result.digest]
    assert changed == ["O24"]


def test_what_cannot_be_imported_is_refused(filled):
    folder = filled.state
    _put(folder, "operational-rules.json", {"version": 1, "cursor": 1, "pending": [{"rule": "low.stock"}]})
    _put(folder, "maintenance-schedule.json", b"{")
    _put(folder, "environment/drying/" + "d" * 64 + ".json", {})
    _put(folder, "environment/policies/notes.json", {})
    _put(folder, "printer-maintenance-request.json", "soon")
    _put(folder, f"work-admission/command-{_hash(PID)}.mark.json", {"wall": 1.0, "mark": 7.0})
    _put(folder, "operations-assurance.json", {"samples": [{"at": 100.0, "authority": "x"},
                                                           {"at": 101.0, "authority": "x"}]})
    (folder / "telemetry-history.json.page-00").unlink()
    refused = _refused(filled)
    assert {(code, reason) for code, _place, reason in refused} == {
        ("O06", "not a record of this store"), ("O24", "not valid JSON"),
        ("O12", "the scope and inventory of this file cannot be recovered"),
        ("O13", "not a file name this store writes"),
        ("O29", "a field is missing or holds a value the column cannot take"),
        ("O28", "this mark does not belong to a readable barrier"), ("O27", "a second record with this key"),
        ("O08", "the page the index names is missing")}


def test_a_damaged_index_refuses_its_pages(filled):
    _put(filled.state, "telemetry-history.json", b"[")
    assert {(code, reason) for code, _place, reason in _refused(filled)} == {
        ("O07", "not valid JSON"), ("O08", "no readable index names this page"),
        ("O09", "no readable index names this page")}


def test_an_absent_source_yields_nothing(tmp_path):
    results = _run(_source(tmp_path))
    assert all(not result.rows and not result.refused for result in results)
    assert not (tmp_path / "state").exists()
