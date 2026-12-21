"""Alerts, alert schedules, printer care and printer observations in PostgreSQL."""
from __future__ import annotations

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import alert_delivery, alerts, moved_store


@pytest.fixture(autouse=True)
def _own_state(monkeypatch, tmp_path):
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    alerts.reset()
    yield
    alerts.reset()


def test_pg_alert_settings_round_trip(moved_pg):
    assert alerts.load() == alerts.defaults()
    saved = alerts.save({"running_low_g": 200, "types": {"finished": True}})
    alerts.reset()
    assert alerts.load() == saved
    assert saved["running_low_g"] == 200 and saved["types"]["finished"] is True and saved["types"]["runout"] is True
    assert alerts.save({"humidity_high_pct": 60})["running_low_g"] == 200
    assert alerts.problem() is None


def test_unreachable_alert_settings_are_not_the_defaults(moved_unreachable):
    with pytest.raises(moved_store.Unreachable):
        alerts.load()
    with pytest.raises(moved_store.Unreachable):
        alerts.save({"running_low_g": 200})
    assert alerts.problem()[0] == "unreadable"


def test_pg_alert_schedule_round_trip(moved_pg):
    assert alert_delivery.hub_schedule("user-a") == alert_delivery.schedule({})
    saved = alert_delivery.hub_schedule("user-a", {"start": "21:00", "end": "06:00", "enabled": True})
    assert alert_delivery.hub_schedule("user-a") == saved
    assert alert_delivery.hub_schedule("user-b") == alert_delivery.schedule({})


def test_unreachable_alert_schedule_is_not_the_default(moved_unreachable):
    with pytest.raises(moved_store.Unreachable):
        alert_delivery.hub_schedule("user-a")
    with pytest.raises(moved_store.Unreachable):
        alert_delivery.hub_schedule("user-a", {})
