"""Paired binary battery reports, per-detector freshness and recoverable warning delivery."""
import time

import pytest

from spoolwarden import alerts, event_kinds, telemetry_ingress
from spoolwarden.plugins.environment_monitoring import battery, observations
from test_environment_observations import sensor  # noqa: F401 - fixture provisions the real scoped enrollment


def test_selected_detector_freshness_and_warning_delivery(sensor, monkeypatch):
    binding, form, sample, _ = sensor
    now = time.time()
    with pytest.raises(telemetry_ingress.IngressDenied):
        battery.ingest("station1", {}, now=now)
    binding = observations.enroll("station1", "workshop", {**form, "revision": 1, "battery_policy": "fixture detector A",
                                  "battery_fresh_s": 60}, {"station1"})
    payload = {k: sample[k] for k in ("epoch", "firmware", "sequence")}
    payload.update(low=1, sample_age_s=0)
    sent = []
    monkeypatch.setattr(battery.events, "read", lambda **kw: {"events": [e for e in sent if kw["subject"] == "hub:" + e["id"]]})
    monkeypatch.setattr(battery.event_sink, "emit_stored", lambda kind, subject, data: sent.append(subject) or subject)
    assert battery.KIND in alerts.contributed_types()
    assert battery.KIND in event_kinds.contributed_kinds()
    assert battery.present(binding)["status"] == "unknown"
    assert battery.ingest("station1", payload, now=now+1) == 1
    assert battery.ingest("station1", payload, now=now+2) == 0
    assert battery.ingest("station1", {**payload, "sequence": 18}, now=now+50) == 1
    assert len(sent) == 1
    assert battery.present(binding, now=now+111) == {"status": "unknown", "reported_at": now+50, "last_low_at": now+50}
    assert battery.ingest("station1", {**payload, "sequence": 19, "low": 0}, now=now+112) == 1
    assert battery.present(binding, now=now+113)["status"] == "no_low_warning"
    assert battery.ingest("station1", {**payload, "sequence": 20}, now=now+114) == 1
    assert len(sent) == 2
    # A checkpoint lost after the store write recovers the same incident without a second warning.
    rows = battery.operational_state.read(battery._path(), {})
    rows["station1"]["pending"] = sent[-1]["id"]
    battery.operational_state.write(battery._path(), rows)
    assert battery.ingest("station1", {**payload, "sequence": 20}, now=now+115) == 0
    assert len(sent) == 2
    for invalid in ({"low": 2}, {"low": True}, {"sample_age_s": 61}, {"firmware": "other"}, {"source": "other"}):
        with pytest.raises(ValueError):
            battery.ingest("station1", {**payload, **invalid}, now=now+116)
