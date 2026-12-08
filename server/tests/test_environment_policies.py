"""Versioned material policies and manual, sensor-independent replacement reminders."""
from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden.plugins.environment_monitoring import policies
from spoolwarden.plugins.environment_monitoring.manual import SessionConflict


def test_material_variants_and_historical_effective_dates(tmp_path):
    path = tmp_path / "policies.json"
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    base = {"action": "threshold", "variant": "", "material": "PLA", "source": "Workshop storage policy",
            "warn_rh": 55, "clear_rh": 45}
    policies.change(path, {**base, "revision": 0}, now=start)
    policies.change(path, {**base, "revision": 1, "material": "Nylon", "warn_rh": 25, "clear_rh": 20}, now=start)
    current = policies.change(path, {**base, "revision": 2, "variant": "CF", "warn_rh": 32, "clear_rh": 29},
                              now=start + timedelta(days=1))
    original = policies.threshold_at(current["thresholds"], "pla", "CF", start.isoformat())
    assert original["revision"] == 1
    changed = policies.threshold_at(current["thresholds"], "PLA", "cf", (start + timedelta(days=2)).isoformat())
    assert changed["warn_rh"] == 32 and changed["revision"] == 3
    assert policies.threshold_at(current["thresholds"], "Nylon", "", start.isoformat())["warn_rh"] == 25
    assert policies.threshold_at(current["thresholds"], "ABS", "", start.isoformat()) is None
    assert policies.threshold_at(current["thresholds"], "PLA", "", "bad-date") is None
    with pytest.raises(ValueError, match="Thresholds"):
        policies.change(path, {**base, "revision": 3, "warn_rh": float("nan")}, now=start)
    with pytest.raises(SessionConflict):
        policies.change(path, {**base, "revision": 0}, now=start)


def test_age_based_inspection_due_then_reset_without_sensor(tmp_path):
    path = tmp_path / "policy.json"
    now = datetime(2026, 1, 10, tzinfo=timezone.utc)
    body = {"action": "desiccant", "location": "Cabinet", "replaced_on": "2026-01-05", "interval_days": 5}
    view = policies.change(path, {**body, "revision": 0}, now=now)
    assert view["desiccant"][0]["inspect"] and view["desiccant"][0]["due_on"] == "2026-01-10"
    reset = policies.change(path, {**body, "revision": 1, "replaced_on": "2026-01-10"}, now=now)
    assert len(reset["desiccant"]) == 1 and not reset["desiccant"][0]["inspect"]
    assert policies.status(path, now=now + timedelta(days=5))["desiccant"][0]["inspect"]


@pytest.mark.parametrize("limits", [(20, None), (None, 20), (30, 20), (20, 20), (True, 40), (-51, 20), (1, float("nan"))])
def test_partial_invalid_or_inverted_temperature_bands_leave_prior_revision_intact(tmp_path, limits):
    path = tmp_path / "policy.json"
    base = {"action": "threshold", "material": "PLA", "source": "vendor storage guidance", "warn_rh": 50, "clear_rh": 40}
    policies.change(path, {**base, "revision": 0})
    with pytest.raises(ValueError, match="Temperature bands"):
        policies.change(path, {**base, "revision": 1, "min_temp_c": limits[0], "max_temp_c": limits[1]})
    assert policies.status(path)["revision"] == 1
