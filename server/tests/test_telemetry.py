"""Operational samples have explicit units, bounds and retention."""
import pytest
from spoolwarden import telemetry


def test_capacity_and_source_filter():
    store = telemetry.TelemetryBuffer(telemetry.build_registry((
        telemetry.MetricSpec("environment.rh", "%", 0, 100),)), capacity=2)
    store.record("environment.rh", "a", 10)
    store.record("environment.rh", "b", 20)
    store.record("environment.rh", "a", 30)
    assert [s.value for s in store.read("environment.rh")] == [20, 30]
    assert [s.value for s in store.read("environment.rh", source="a")] == [30]


@pytest.mark.parametrize("value", [True, -1, 101, float("nan"), float("inf")])
def test_invalid_sample(value):
    store = telemetry.TelemetryBuffer(telemetry.build_registry((
        telemetry.MetricSpec("environment.rh", "%", 0, 100),)))
    with pytest.raises(ValueError):
        store.record("environment.rh", "a", value)


def test_expiration(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(telemetry.time, "monotonic", lambda: now[0])
    store = telemetry.TelemetryBuffer(telemetry.build_registry((
        telemetry.MetricSpec("power.watts", "W", 0),)), retention_seconds=10)
    store.record("power.watts", "a", 100)
    now[0] = 10
    assert store.read("power.watts") == ()


def test_unknown_metric():
    store = telemetry.TelemetryBuffer(telemetry.build_registry())
    with pytest.raises(KeyError):
        store.record("unknown", "a", 1)
