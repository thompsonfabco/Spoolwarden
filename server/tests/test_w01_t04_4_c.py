"""Alerts, alert schedules, printer care and printer observations in PostgreSQL."""
from __future__ import annotations

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import alert_delivery, alerts, moved_store, printer_care, printer_observations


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


def test_pg_observations_round_trip(moved_pg):
    recorder = printer_observations.Recorder()
    for step in range(3):
        recorder.observe("printer-a", True, "RUNNING", 60.0 * step, 1000.0 + 60 * step)
    assert printer_observations.intervals("printer-a") == [[1000.0, 1120.0, "busy"]]
    assert printer_observations.totals("printer-a") == {"busy_seconds": 120.0}
    assert printer_observations.intervals("printer-b") == [] and printer_observations.totals("printer-b") == {}


def test_unreachable_observations_are_not_empty(moved_unreachable):
    for call in (printer_observations.intervals, printer_observations.totals):
        with pytest.raises(moved_store.Unreachable):
            call("printer-a")
    recorder = printer_observations.Recorder()
    recorder.observe("printer-a", True, "RUNNING", 0.0, 1000.0)
    with pytest.raises(moved_store.Unreachable):
        recorder.observe("printer-a", True, "RUNNING", 60.0, 1060.0)


def test_pg_printer_care_round_trip(moved_pg):
    now = 1_700_000_000.0
    task, done, gap, grams, again = (f"00000000-0000-4000-8000-00000000000{n}" for n in range(1, 6))
    assert not printer_care.recorded("printer-a")
    printer_care.apply("printer-a", "model", "me", {"id": task, "action": "schedule", "unit": "grams",
                                                    "task": "grease", "every": 500, "guidance": "rods"}, now=now)
    printer_care.apply("printer-a", "model", "me", {"id": grams, "action": "meter", "unit": "grams",
                                                    "reading": 100.5, "source": "scale"}, now=now + 1)
    printer_care.apply("printer-a", "model", "me", {"id": done, "action": "complete", "schedule": task},
                       now=now + 2)
    view = printer_care.apply("printer-a", "model", "me", {"id": gap, "action": "downtime", "start": now - 100,
                                                           "end": now - 50, "reason": "service"}, now=now + 3)
    assert printer_care.recorded("printer-a") and view == printer_care.view("printer-a", now + 3)
    assert [row["id"] for row in view["completions"]] == [done]
    assert [row["id"] for row in view["downtime"]] == [gap]
    assert view["meters"]["grams"]["total"] == 100.5 and view["schedules"][0]["completion"] == done
    later = printer_care.apply("printer-a", "model", "me", {"id": again, "action": "meter", "unit": "grams",
                                                            "reading": 130, "source": "scale"}, now=now + 4)
    assert later["meters"]["grams"]["total"] == 130 and later["completions"] == view["completions"]


def test_unreachable_printer_care_is_not_an_empty_record(moved_unreachable):
    for call in (printer_care.view, printer_care.recorded):
        with pytest.raises(moved_store.Unreachable):
            call("printer-a")
    with pytest.raises(moved_store.Unreachable):
        printer_care.apply("printer-a", "model", "me", {"id": "00000000-0000-4000-8000-000000000001",
                                                        "action": "capability", "source": "label"}, now=1.0)
