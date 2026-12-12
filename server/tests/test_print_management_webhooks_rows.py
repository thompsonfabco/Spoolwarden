"""Regression tests for the webhook store and API rows of maintenance release 0.8.2 (print management webhooks)."""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import pytest

from spoolwarden import config
from spoolwarden.plugins.print_management import webhooks


@pytest.fixture
def isolated_webhook_state(tmp_path, monkeypatch):
    """Point the webhook store at a private state folder."""
    monkeypatch.setattr(config, "paths", lambda: SimpleNamespace(state=tmp_path))
    webhooks.set_egress_allowlist(["hooks.example.com"])
    return tmp_path


def _new_sub(owner: str = "usr_1", **kw):
    """Create one subscription on the isolated store."""
    return webhooks.create_subscription(
        owner_id=owner, url="https://hooks.example.com/wh", event_kinds=["job.held"], **kw
    )


def test_x0017_corrupt_state_is_kept_and_reported_not_reset(isolated_webhook_state):
    sub = _new_sub()
    store = isolated_webhook_state / "print-management" / "webhooks.json"
    good = store.read_bytes()
    store.write_bytes(good[: len(good) // 2])  # a torn file
    torn = store.read_bytes()
    with pytest.raises(webhooks.WebhookError):
        _new_sub(project_key="p2")
    with pytest.raises(webhooks.WebhookError):
        webhooks.deliver_pending(sender=lambda *_a: 200)
    with pytest.raises(webhooks.WebhookError):
        webhooks.list_subscriptions("usr_1")
    assert store.read_bytes() == torn  # nothing replaced it with an empty store
    store.write_bytes(good)  # recovery by the operator
    assert [s["id"] for s in webhooks.list_subscriptions("usr_1")] == [sub["id"]]


def test_x0017_non_object_state_is_reported(isolated_webhook_state):
    store = isolated_webhook_state / "print-management" / "webhooks.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("[]", encoding="utf-8")
    with pytest.raises(webhooks.WebhookError):
        _new_sub()
    assert store.read_text(encoding="utf-8") == "[]"


def test_x0018_short_writes_are_completed(isolated_webhook_state, monkeypatch):
    real_write = os.write

    def _short(fd, data):
        """Write at most 5 bytes per call, like a nearly full disk."""
        return real_write(fd, bytes(data[:5]))

    with monkeypatch.context() as patched:
        patched.setattr(os, "write", _short)
        sub = _new_sub()
    assert [s["id"] for s in webhooks.list_subscriptions("usr_1")] == [sub["id"]]


def test_x0018_a_stalled_write_fails_and_keeps_the_old_state(isolated_webhook_state, monkeypatch):
    sub = _new_sub()
    store = isolated_webhook_state / "print-management" / "webhooks.json"
    before = store.read_bytes()
    with monkeypatch.context() as patched:
        patched.setattr(os, "write", lambda _fd, _data: 0)
        with pytest.raises(OSError):
            _new_sub(project_key="p2")
    assert store.read_bytes() == before
    assert not [p for p in store.parent.iterdir() if p.name.endswith(".tmp")]
    assert [s["id"] for s in webhooks.list_subscriptions("usr_1")] == [sub["id"]]


def _queue_one(owner: str = "usr_1"):
    """Subscribe, enqueue one event and return (subscription, delivery id)."""
    sub = _new_sub(owner)
    made = webhooks.enqueue_scoped_event(
        {"event_kind": "job.held", "owner_id": owner, "idempotency_key": "evt-1", "payload": {}}
    )
    return sub, made[0]["delivery_id"]


class _SlowSender:
    """Sender that parks inside the send until released, and counts every send."""

    def __init__(self):
        self.calls = 0  # sends started
        self.entered = threading.Event()  # set once the first send is in flight
        self.release = threading.Event()  # lets the parked send finish

    def __call__(self, _url, _headers, _body):
        self.calls += 1
        self.entered.set()
        assert self.release.wait(10)
        return 200


def test_x0019_two_pumps_send_a_due_delivery_once(isolated_webhook_state):
    _queue_one()
    slow = _SlowSender()
    first = {}
    pump = threading.Thread(target=lambda: first.update(webhooks.deliver_pending(sender=slow)))
    pump.start()
    assert slow.entered.wait(10)
    second = webhooks.deliver_pending(sender=slow)  # a second worker while the first send is in flight
    slow.release.set()
    pump.join(10)
    assert slow.calls == 1
    assert second["delivered"] == 0
    assert first["delivered"] == 1


def test_x0019_a_crashed_claim_expires(isolated_webhook_state):
    _queue_one()
    state = webhooks._load_state()
    state["queue"][0]["claim_until"] = time.time() + 5  # a sender that died mid-send
    webhooks._save_state(state)
    seen = []
    assert webhooks.deliver_pending(sender=lambda *_a: seen.append(1) or 200)["delivered"] == 0
    later = time.time() + webhooks.CLAIM_LEASE_S + 60
    assert webhooks.deliver_pending(sender=lambda *_a: seen.append(1) or 200, now=later)["delivered"] == 1
    assert len(seen) == 1


def test_x0144_concurrent_replays_send_once_and_both_see_a_result(isolated_webhook_state):
    sub, delivery_id = _queue_one()
    slow = _SlowSender()
    first = {}
    replay = threading.Thread(
        target=lambda: first.update(webhooks.replay_delivery(sub["id"], delivery_id, "usr_1", sender=slow))
    )
    replay.start()
    assert slow.entered.wait(10)
    second = webhooks.replay_delivery(sub["id"], delivery_id, "usr_1", sender=slow)  # no 404, no second send
    slow.release.set()
    replay.join(10)
    assert slow.calls == 1
    assert first["status"] == "delivered"
    assert second["status"] == "in_flight"
    assert second["idempotency_key"] == "evt-1"


def test_x0144_a_send_that_raises_releases_the_claim(isolated_webhook_state, monkeypatch):
    sub, delivery_id = _queue_one()
    real_validate = webhooks.validate_destination_url

    def _refuse(*_a, **_k):
        raise webhooks.WebhookValidationError("destination refused")

    with monkeypatch.context() as patched:
        patched.setattr(webhooks, "validate_destination_url", _refuse)
        with pytest.raises(webhooks.WebhookValidationError):
            webhooks.replay_delivery(sub["id"], delivery_id, "usr_1", sender=lambda *_a: 200)
    assert webhooks.validate_destination_url is real_validate
    again = webhooks.replay_delivery(sub["id"], delivery_id, "usr_1", sender=lambda *_a: 200)
    assert again["status"] == "delivered"
