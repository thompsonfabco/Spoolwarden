"""Telemetry history and environment monitoring in PostgreSQL: one round trip and one unreachable case per store."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import config, moved_store, telemetry, telemetry_projection_pages
from spoolwarden.plugins.environment_monitoring import battery, manual, observations, policies
from spoolwarden.telemetry_history import TelemetryHistory

METRIC = observations.METRIC  # the humidity metric of a station sensor
SOURCE = "station:station1"  # the sample source of the one test station


def _history():
    return TelemetryHistory(telemetry.build_registry((telemetry.MetricSpec(METRIC, "%", 0, 100),)), capacity=3)


def _observation():
    now = datetime.now(timezone.utc).timestamp()
    return {"receiver": "station1", "binding_revision": 1, "location": "Cabinet", "observed_at_estimate": now,
            "quality": "valid", "humidity_pct": 40.0, "temperature_c": 20.0, "policy_revision": None,
            "policy_authority": None}


def _enroll(monkeypatch):
    monkeypatch.setattr(config, "load", lambda: {"inventory_backend": "native",
                                                 "modules": {"server": True, "environment_monitoring": True}})
    with moved_store.write() as tx:    # a paired station: enroll checks it again inside its write (T05-3)
        tx.cur.execute("INSERT INTO devices.paired_device (device_id, name, token_hash, scope, paired_at, claimed_at)"
                       " VALUES ('station1', 'station', %s, 'station', now(), now()) ON CONFLICT DO NOTHING", ("d" * 64,))
    at = datetime.now(timezone.utc) - timedelta(hours=1)
    form = {"revision": 0, "location": "Cabinet", "firmware": "1.2", "model": "AHT20", "reference": "fixture",
            "calibrated_at": (at - timedelta(days=1)).isoformat(), "min_c": 0, "max_c": 60, "min_rh": 0,
            "max_rh": 100, "battery_policy": "fixture detector", "battery_fresh_s": 60}
    return observations.enroll("station1", "workshop", form, {"station1"}, now=at)


def test_samples_keep_the_capacity_and_the_order(moved_pg):
    history = _history()
    for value in (10, 20, 30, 40):
        assert history.record(METRIC, SOURCE, value) == 1
    history.prune()
    assert [sample.value for sample in history.read(METRIC)] == [20, 30, 40]


def test_an_observation_keeps_its_cursor_day_and_evidence(moved_pg):
    history = _history()
    observation = _observation()
    arguments = (METRIC, SOURCE, 40, observation)
    options = {"epoch": "e" * 36, "sequence": 1, "aggregate_value": 40.0, "retain_projection": True}
    assert history.record_observation(*arguments, **options) == 1
    assert history.record_observation(*arguments, **options) == 0
    assert history.observations(METRIC, SOURCE)[0]["sequence"] == 1
    day = history.daily_observations(METRIC, SOURCE)[0]
    assert (day["samples"], day["valid"], day["minimum"], day["projection_copy"]) == (1, 1, 40.0, 0)
    at = observation["observed_at_estimate"]
    rows = history.projection_evidence(METRIC, {SOURCE}, at - 60, at + 60)
    assert [(row["sequence"], row["humidity_pct"], row["policy_authority"]) for row in rows] == [(1, 40.0, None)]


def test_bindings_and_battery_state(moved_pg, monkeypatch):
    binding = _enroll(monkeypatch)
    assert observations.bindings("workshop") == [binding]
    monkeypatch.setattr(battery.events, "read", lambda **kw: {"events": [kw]})
    report = {"epoch": binding["epoch"], "firmware": "1.2", "sequence": 1, "sample_age_s": 0, "low": 1}
    assert battery.ingest("station1", report) == 1
    assert battery.ingest("station1", report) == 0
    assert battery.present(binding)["status"] == "reported_low"


def test_a_drying_session(moved_pg):
    path = manual.path_for("workshop", "authority")
    sid = "00000000-0000-4000-8000-000000000001"
    definition = manual.properties({"spool_ids": [2, 1], "temperature_kind": "measured", "temperature_c": 45.5})
    started = manual.start(path, sid, definition)
    assert manual.history(path)["sessions"] == [started]
    ended = manual.finish(path, sid, {"state": "completed", "confirmed": True})
    assert manual.records(path) == [ended]
    assert manual.records(manual.path_for("user:other", "authority")) == []


def test_a_policy_document(moved_pg):
    path = policies.path_for("workshop", "authority")
    body = {"revision": 0, "action": "desiccant", "location": "Cabinet", "replaced_on": "2026-01-01",
            "interval_days": 30}
    saved = policies.change(path, body)
    assert policies.status(path) == saved
    with pytest.raises(manual.SessionConflict):
        policies.change(path, body)


@pytest.mark.parametrize("call", [
    lambda: _history().record(METRIC, SOURCE, 10),
    lambda: _history().read(METRIC),
    lambda: _history().record_observation(METRIC, SOURCE, 40, _observation(), epoch="e" * 36, sequence=1,
                                          retain_projection=True),
    lambda: observations.bindings("workshop"),
    lambda: battery.present({"device": "station1"}),
    lambda: manual.records(manual.path_for("workshop", "authority")),
    lambda: policies.status(policies.path_for("workshop", "authority")),
], ids=["sample-write", "sample-read", "evidence", "bindings", "battery", "drying", "policies"])
def test_an_unreachable_database_is_never_empty(moved_unreachable, call):
    with pytest.raises(moved_store.Unreachable):
        call()


def test_rows_outside_the_window_do_not_use_up_the_read_limit(moved_pg, monkeypatch):
    history = _history()
    observation = _observation()
    at = observation["observed_at_estimate"]
    for number, observed in ((1, at - 2 * 86400 + 60), (2, at - 2 * 86400 + 120), (3, at)):
        history.record_observation(METRIC, SOURCE, 40, {**observation, "observed_at_estimate": observed},
                                   epoch="e" * 36, sequence=number, aggregate_value=40.0, retain_projection=True)
    with moved_store.write() as tx:
        tx.cur.execute("DELETE FROM monitoring.sample")       # the raw samples would give the wanted row back
    monkeypatch.setattr(telemetry_projection_pages, "READ_LIMIT", 1)
    rows = history.projection_evidence(METRIC, {SOURCE}, at - 60, at + 60)
    assert [row["sequence"] for row in rows] == [3]
