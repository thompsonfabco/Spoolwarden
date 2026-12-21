"""T04-5 O42: the print-management webhook store in PostgreSQL (ENTERPRISE_PG), and the file it keeps elsewhere."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import config, datastore_mode, moved_store
from spoolwarden.enterprise.store.repos import pm_webhooks as pg
from spoolwarden.plugins.print_management import webhooks

HOST = "hooks.example.com"  # the allowlisted receiver host of these tests


class _Crash(BaseException):
    """The process dies: not an error the sender path turns into a retry."""


def _event(owner: str, key: str) -> dict:
    return {"event_kind": "job.held", "owner_id": owner, "idempotency_key": key}


def _subscribe(owner: str = "usr_1") -> dict:
    return webhooks.create_subscription(owner_id=owner, url=f"https://{HOST}/wh", event_kinds=["job.held"])


def _deliveries(delivery_id: str | None = None) -> int:
    with moved_store.read() as tx:
        if delivery_id is None:
            tx.cur.execute("SELECT count(*) FROM delivery.pm_webhook_delivery")
        else:
            tx.cur.execute("SELECT count(*) FROM delivery.pm_webhook_delivery WHERE delivery_id = %s", (delivery_id,))
        return int(tx.cur.fetchone()[0])


def test_the_file_modes_keep_webhooks_json(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "paths", lambda: SimpleNamespace(state=tmp_path, etc=tmp_path / "etc", web=tmp_path / "web", backups=tmp_path / "backups"))
    for mode in (datastore_mode.HOME, datastore_mode.LEGACY_SPLIT):
        monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None, mode=mode: datastore_mode.ModeState(mode))
        assert moved_store.in_database("O42") is False
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode.ModeState(datastore_mode.HOME))
    webhooks.set_egress_allowlist([HOST])
    sub = _subscribe()
    assert len(webhooks.enqueue_scoped_event(_event("usr_1", "evt-1"))) == 1
    state = json.loads((tmp_path / "print-management" / "webhooks.json").read_text(encoding="utf-8"))
    assert sorted(state) == ["dead_letter_queue", "dropped_by_owner", "egress_allowlist", "queue",
                             "seen_idempotency_by_owner", "subscriptions", "version"]
    assert state["subscriptions"][sub["id"]]["secret_sealed"] and state["egress_allowlist"] == [HOST]
    assert state["seen_idempotency_by_owner"] == {"usr_1": [f"{sub['id']}:evt-1"]}


def test_an_unreachable_database_is_never_an_empty_store(moved_unreachable):
    for call in (lambda: webhooks.list_subscriptions("usr_1"), webhooks.get_egress_allowlist,
                 lambda: webhooks.get_dead_letter_queue("usr_1")):
        with pytest.raises(moved_store.Unreachable):
            call()


def test_pg_a_retry_after_a_crash_past_the_receiver_keeps_the_delivery_id_and_one_record(moved_pg):
    webhooks.set_egress_allowlist([HOST])
    assert webhooks.get_egress_allowlist() == [HOST]
    sub = _subscribe()
    [queued] = webhooks.enqueue_scoped_event(_event("usr_1", "evt-1"))
    sent: list[str] = []

    def _received_then_crash(_url, headers, _body):
        sent.append(headers["X-Spoolwarden-Delivery-Id"])
        raise _Crash()

    t = time.time() + 1.0
    with pytest.raises(_Crash):
        webhooks.deliver_pending(sender=_received_then_crash, now=t)
    assert _deliveries(queued["delivery_id"]) == 1
    # still leased: neither a second sender nor a replay takes it
    assert webhooks.deliver_pending(sender=lambda *_a: pytest.fail("sent under a lease"), now=t + 1) == {
        "delivered": 0, "retried": 0, "dead_lettered": 0, "purged": 0}
    assert webhooks.replay_delivery(sub["id"], queued["delivery_id"], "usr_1", sender=lambda *_a: 200,
                                    now=t + 1)["status"] == "in_flight"

    def _received(_url, headers, _body):
        sent.append(headers["X-Spoolwarden-Delivery-Id"])
        return 200

    later = t + webhooks.CLAIM_LEASE_S + 1
    assert webhooks.deliver_pending(sender=_received, now=later)["delivered"] == 1
    assert sent == [queued["delivery_id"]] * 2
    assert _deliveries() == 0


def test_pg_a_leased_delivery_is_claimed_by_one_transaction_only(moved_pg):
    webhooks.set_egress_allowlist([HOST])
    _subscribe()
    webhooks.enqueue_scoped_event(_event("usr_1", "evt-1"))
    t = time.time() + 1.0
    with moved_store.write() as first:
        taken = pg.claim_due(first, now=t, lease_until=t + 300, limit=None)
        with moved_store.write() as second:
            assert pg.claim_due(second, now=t, lease_until=t + 300, limit=None) == []
    assert len(taken) == 1
    with moved_store.write() as again:
        assert pg.claim_due(again, now=t + 1, lease_until=t + 301, limit=None) == []


def test_pg_owner_caps_and_dropped_counts(moved_pg, monkeypatch):
    webhooks.set_egress_allowlist([HOST])
    monkeypatch.setattr(webhooks, "MAX_SUBSCRIPTIONS_PER_OWNER", 1)
    monkeypatch.setattr(webhooks, "MAX_QUEUE_PER_OWNER", 3)
    monkeypatch.setattr(webhooks, "MAX_DLQ_PER_OWNER", 2)
    monkeypatch.setattr(webhooks, "MAX_RETRY_ATTEMPTS", 1)
    sub = _subscribe()
    with pytest.raises(webhooks.WebhookLimitError):
        _subscribe()
    other = _subscribe("usr_2")

    for idx in range(5):
        webhooks.enqueue_scoped_event(_event("usr_1", f"evt-{idx}"))
    webhooks.enqueue_scoped_event(_event("usr_2", "evt-0"))
    assert webhooks.get_subscription(sub["id"], "usr_1")["queued_count"] == 3
    assert webhooks.get_dead_letter_queue("usr_1")["dropped_count"] == 2
    assert webhooks.enqueue_scoped_event(_event("usr_1", "evt-0")) == []  # seen, though evicted

    res = webhooks.deliver_pending(sender=lambda *_a: (500, "err"), now=time.time() + 1.0)
    assert res["dead_lettered"] == 4 and res["retried"] == 0
    dlq = webhooks.get_dead_letter_queue("usr_1", sub["id"])
    assert [item["idempotency_key"] for item in dlq["items"]] == ["evt-3", "evt-4"]
    assert dlq["dropped_count"] == 3 and all(item["failed_at"] is not None for item in dlq["items"])
    assert webhooks.get_dead_letter_queue("usr_2", other["id"])["dropped_count"] == 0


def test_pg_revoke_purges_the_queue_drops_the_secret_and_blocks_replay(moved_pg):
    webhooks.set_egress_allowlist([HOST])
    sub = _subscribe()
    with moved_store.read() as tx:
        tx.cur.execute("SELECT value_enc FROM ops.sealed_secret WHERE store = 'O42' AND key = %s", (sub["id"],))
        assert sub["signing_secret"] not in tx.cur.fetchone()[0]
    [queued] = webhooks.enqueue_scoped_event(_event("usr_1", "evt-1"))
    revoked = webhooks.revoke_subscription(sub["id"], "usr_1")
    assert revoked["revoked_at"] is not None and revoked["id"] == sub["id"]
    assert webhooks.revoke_subscription(sub["id"], "usr_2") is None
    assert _deliveries() == 0
    with moved_store.read() as tx:
        tx.cur.execute("SELECT count(*) FROM ops.sealed_secret WHERE store = 'O42'")
        assert tx.cur.fetchone()[0] == 0
    assert webhooks.deliver_pending(sender=lambda *_a: pytest.fail("sent after revoke"))["delivered"] == 0
    with pytest.raises(webhooks.WebhookRevokedError):
        webhooks.replay_delivery(sub["id"], queued["delivery_id"], "usr_1", sender=lambda *_a: 200)
    assert webhooks.enqueue_scoped_event(_event("usr_1", "evt-2")) == []
    assert [s["revoked_at"] for s in webhooks.list_subscriptions("usr_1")] == [revoked["revoked_at"]]


def test_pg_a_dead_letter_replays_signed_with_the_same_ids(moved_pg, monkeypatch):
    monkeypatch.setattr(webhooks, "MAX_RETRY_ATTEMPTS", 1)
    webhooks.set_egress_allowlist([HOST])
    sub = _subscribe()
    [queued] = webhooks.enqueue_scoped_event(_event("usr_1", "evt-1"))
    webhooks.deliver_pending(sender=lambda *_a: 503, now=time.time() + 1.0)
    [dead] = webhooks.get_subscription(sub["id"], "usr_1")["dead_letters"]
    assert dead["delivery_id"] == queued["delivery_id"] and dead["status"] == "dead_letter"
    seen: list[dict] = []

    def _check(_url, headers, body):
        seen.append(headers)
        return 200

    assert webhooks.replay_delivery(sub["id"], dead["delivery_id"], "usr_1", sender=_check, now=5000.0) == {
        "status": "delivered", "subscription_id": sub["id"], "delivery_id": dead["delivery_id"],
        "idempotency_key": "evt-1", "timestamp": 5000}
    headers = seen[0]
    assert headers["X-Spoolwarden-Delivery-Id"] == dead["delivery_id"]
    assert webhooks.verify_signature(sub["signing_secret"], headers["X-Spoolwarden-Timestamp"], dead["delivery_id"],
                                     json.dumps({"api_version": "1", "event_kind": "job.held", "idempotency_key": "evt-1",
                                                 "owner_id": "usr_1", "payload": {}, "pool_id": "default",
                                                 "project_key": "default"}, sort_keys=True,
                                                separators=(",", ":")).encode("utf-8"),
                                     headers["X-Spoolwarden-Signature-256"])
    assert _deliveries() == 0
