"""Station telemetry is explicitly provisioned, bounded and source-bound."""
from types import SimpleNamespace

import pytest

from spoolwarden import telemetry_ingress as ingress


def test_station_policy_and_rate_limit(monkeypatch):
    monkeypatch.setattr(ingress.demo, "is_on", lambda: False)
    monkeypatch.setattr(ingress.config, "load", lambda: {})
    policy = ingress.StationPolicy("extra.rh", lambda cfg: ("station1",))
    plugin = SimpleNamespace(meta=SimpleNamespace(name="extra"),
                             telemetry_metrics=(SimpleNamespace(key="extra.rh"),),
                             station_telemetry=(policy,))
    monkeypatch.setattr(ingress, "enabled_trusted_plugins", lambda cfg: (plugin,))
    recorded = []
    history = SimpleNamespace(record_many=lambda rows, **kw: recorded.extend(rows) or len(rows))
    now = [10.0]
    service = ingress.StationIngress(history, clock=lambda: now[0])
    with pytest.raises(ingress.IngressDenied):
        service.record("other", {"measurements": {"extra.rh": 50}})
    with pytest.raises(ingress.IngressDenied):
        service.record("station1", {"measurements": {"other.rh": 50}})
    with pytest.raises(ValueError):
        service.record("station1", {"measurements": {"extra.rh": 50}, "source": "other"})
    assert service.record("station1", {"measurements": {"extra.rh": 50}}) == 1
    assert recorded == [("extra.rh", "station:station1", 50)]
    with pytest.raises(ingress.IngressLimited):
        service.record("station1", {"measurements": {"extra.rh": 51}})
    now[0] += 11
    monkeypatch.setattr(ingress.demo, "is_on", lambda: True)
    with pytest.raises(ingress.IngressDenied):
        service.record("station1", {"measurements": {"extra.rh": 51}})


def test_station_policy_cannot_claim_another_modules_metric(monkeypatch):
    plugin = SimpleNamespace(meta=SimpleNamespace(name="extra"),
                             telemetry_metrics=(SimpleNamespace(key="other.rh"),),
                             station_telemetry=(ingress.StationPolicy("other.rh", lambda cfg: ("station1",)),))
    monkeypatch.setattr(ingress, "enabled_trusted_plugins", lambda cfg: (plugin,))
    with pytest.raises(ValueError):
        ingress.policies({})
