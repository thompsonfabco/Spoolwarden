"""Quiet hours and condition state are isolated to a single delivery recipient."""
from datetime import datetime

import pytest

from spoolwarden import alert_delivery as delivery


def utc(stamp):
    return datetime.fromisoformat(stamp + "+00:00").timestamp()


def raised(sequence, severity="warn"):
    return {"alert": True, "condition": {"key": "storage-low", "state": "raised"},
            "id": sequence, "severity": severity}


@pytest.mark.parametrize(("time", "expected"), [
    ("2026-11-01T04:30", True), ("2026-11-01T05:30", True),
    ("2026-11-01T06:30", True), ("2026-11-01T07:00", False),
    ("2026-03-08T06:59", True), ("2026-03-08T07:00", False),
    ("2026-05-04T01:59", False), ("2026-05-04T02:00", True),
])
def test_quiet_wall_clock_across_midnight_fold_and_gap(time, expected):
    policy = delivery.schedule({"enabled": True, "zone": "America/New_York", "start": "22:00", "end": "02:00"})
    assert delivery.quiet(policy, utc(time)) is expected


@pytest.mark.parametrize("invalid", [{"zone": "../UTC"}, {"urgent": 1}, {"start": "7:30"},
                                     {"end": "22:00"}, {"zone": "Imaginary/Place"}])
def test_invalid_schedule_refused(invalid):
    with pytest.raises(ValueError):
        delivery.schedule(invalid)


def test_urgent_policy_digest_and_repeated_state():
    now = utc("2026-12-01T23:00")
    state = {"schedule": delivery.schedule({"enabled": True, "urgent": True, "digest": True})}
    assert not delivery.eligible(state, raised(1), now)
    assert not delivery.eligible(state, raised(2), now)
    assert state["pending"] == 1
    assert delivery.eligible(state, raised(3, "bad"), now)
    assert state["pending"] == 1
    delivery.change(state, {"schedule": {"enabled": True}}, now)
    assert "pending" not in state
    assert not delivery.eligible(state, {**raised(4, "bad"), "condition": None}, now)
    assert delivery.eligible({}, raised(1), now)


def test_ack_escalation_clear_and_replayed_events():
    state = {}
    assert delivery.eligible(state, raised(1), 0)
    delivery.change(state, {"action": "ack", "fingerprint": "c:storage-low"}, 1)
    assert not delivery.eligible(state, raised(2), 2)
    assert delivery.eligible(state, raised(3, "bad"), 3)
    clear = {"condition": {"key": "storage-low", "state": "cleared"}, "id": 4, "alert": False}
    assert delivery.eligible(state, clear, 4)
    assert not delivery.eligible(state, clear, 5)
    assert not delivery.eligible(state, raised(3, "bad"), 6)
    assert delivery.eligible(state, raised(5), 7)


def test_snooze_expires_by_utc_time_across_fall_back():
    now = utc("2026-11-01T05:45")
    state = {}
    assert delivery.eligible(state, raised(1), now)
    delivery.change(state, {"action": "snooze", "fingerprint": "c:storage-low"}, now)
    assert not delivery.eligible(state, raised(2), now + 3599)
    assert delivery.eligible(state, raised(3), now + 3600)


def test_one_shots_deduplicate_without_collapsing_distinct_events():
    state = {}
    one = {"id": 1, "alert": True, "kind": "print.failed", "severity": "bad"}
    assert delivery.eligible(state, one, 1)
    assert not delivery.eligible(state, one, 2)
    assert delivery.eligible(state, {**one, "id": 2}, 3)



def test_account_preferences_are_isolated_and_only_feed_readers_can_use_the_self_route(tmp_path, monkeypatch):
    from spoolwarden.enterprise import rbac
    monkeypatch.setenv("FK_STATE", str(tmp_path))
    delivery.hub_schedule("first", {"enabled": True, "zone": "America/New_York"})
    assert delivery.hub_schedule("first")["enabled"] is True
    assert delivery.hub_schedule("second")["enabled"] is False
    assert rbac.route_permission("POST", "/setup/api/alerts/delivery") == rbac.route_permission("GET", "/setup/api/events")
