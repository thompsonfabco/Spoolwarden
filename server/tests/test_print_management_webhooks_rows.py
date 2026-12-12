"""Regression tests for the webhook store and API rows of maintenance release 0.8.2 (print management webhooks)."""
from __future__ import annotations

import os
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
