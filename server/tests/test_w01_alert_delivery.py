"""AX-5: quiet hours defer the first delivery of a condition or its escalation."""
import pytest

pytest.importorskip("mcp")

from spoolwarden.web import push  # noqa: E402
from test_alert_delivery import utc  # noqa: E402
from test_web_push_feed import EventKit, alert, env, make_feed, sub  # noqa: E402,F401


@pytest.fixture
def poll(env, monkeypatch):
    kit = EventKit()
    feed, sent = make_feed(kit)
    feed.last = 0
    feed.store.preferences(sub("0"), {"schedule": {
        "enabled": True, "zone": "UTC", "start": "22:00", "end": "07:00",
        "urgent": False, "digest": False,
    }})

    def run(stamp, severity):
        monkeypatch.setattr(push.time, "time", lambda: utc(stamp))
        clear = severity == "cleared"
        condition = {"key": "storage-low", "state": "cleared" if clear else "raised"}
        kit.events.append(alert(len(kit.events) + 1, kind="storage.low", at=stamp + ":00Z",
                                condition=condition, alert=not clear, severity="info" if clear else severity,
                                title=f"Storage {severity}"))
        feed.tick()
        assert feed.last == len(kit.events)
        return [payload["title"] for payload in sent.payloads]

    return run


def test_new_warning_in_quiet_hours_delivered_once_afterwards(poll):
    assert poll("2026-12-01T23:00", "warn") == []
    assert poll("2026-12-02T07:00", "warn") == ["Storage warn"]
    assert poll("2026-12-02T07:01", "warn") == ["Storage warn"]
    assert poll("2026-12-02T07:02", "cleared") == ["Storage warn"]
    assert poll("2026-12-02T07:03", "warn") == ["Storage warn", "Storage warn"]


def test_new_bad_in_quiet_hours_delivered_once_afterwards(poll):
    assert poll("2026-12-01T23:00", "bad") == []
    assert poll("2026-12-02T07:00", "bad") == ["Storage bad"]
    assert poll("2026-12-02T07:01", "bad") == ["Storage bad"]


def test_quiet_hours_escalation_delivered_once_across_two_repeats(poll):
    assert poll("2026-12-01T21:00", "warn") == ["Storage warn"]
    assert poll("2026-12-01T23:00", "bad") == ["Storage warn"]
    assert poll("2026-12-02T07:00", "bad") == ["Storage warn", "Storage bad"]
    assert poll("2026-12-02T07:01", "bad") == ["Storage warn", "Storage bad"]
