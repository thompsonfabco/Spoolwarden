"""Webhook rules (O20) and deliveries (O21): the file store in HOME and LEGACY_SPLIT, PostgreSQL in ENTERPRISE_PG."""
from __future__ import annotations

from contextlib import closing
import socket
import threading

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import datastore_mode, moved_store, webhook_transport, webhooks
from spoolwarden.enterprise.store.repos import webhook_outbox


class Crash(BaseException):
    """The process dies after the receiver answered, before the result is recorded."""


def event(eid=9, kind="backup.finished"):
    return {"id": eid, "kind": kind, "at": "2026-12-04T01:02:03Z", "actor": {"name": "operator"},
            "subject": {"name": "workshop"}, "data": {"file": "private-filename"}}


def public_dns(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))])


def configure(monkeypatch, url="https://hooks.example.test/delivery"):
    public_dns(monkeypatch)
    return webhooks.configure({"url": url, "kinds": ["backup.finished"]})


def lapse():
    """Make every queued delivery due now, as if its wait or lease ran out."""
    with moved_store.write() as tx:
        tx.cur.execute("UPDATE delivery.webhook_delivery SET due = now() - interval '1 second'")


def deliveries():
    with moved_store.read() as tx:
        tx.cur.execute("SELECT id, state, attempts FROM delivery.webhook_delivery ORDER BY seq")
        return [tuple(row) for row in tx.cur.fetchall()]


@pytest.mark.parametrize("mode", [datastore_mode.HOME, datastore_mode.LEGACY_SPLIT])
def test_the_file_modes_keep_the_sqlite_store(monkeypatch, mode):
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode.ModeState(mode))

    def no_database(*args, **kwargs):
        raise AssertionError("the file modes never open the database")

    monkeypatch.setattr(moved_store, "read", no_database)
    monkeypatch.setattr(moved_store, "write", no_database)
    ev = event()
    webhooks.enqueue(ev)
    assert not webhooks._path().exists()
    rule = configure(monkeypatch)
    with closing(webhooks._db("O20")) as db:
        assert db.execute("SELECT signing_key FROM rules WHERE id=?", (rule["id"],)).fetchone()[0] == rule["signing_key"]
    webhooks.enqueue(ev)
    monkeypatch.setattr(webhooks, "_original", lambda rule, eid: ev)
    monkeypatch.setattr(webhook_transport, "deliver", lambda *args: True)
    assert webhooks.pump_one()
    view = webhooks.view()
    assert view["rules"][0] == {"id": rule["id"], "version": 1, "url": "https://hooks.example.test/delivery",
                                "private_ip": None, "kinds": ["backup.finished"], "enabled": 1}
    assert [(d["state"], d["attempts"]) for d in view["deliveries"]] == [("delivered", 1)]


def test_pg_rules_live_in_the_database_and_the_key_is_sealed(moved_pg, monkeypatch):
    rule = configure(monkeypatch)
    assert not webhooks._path().exists()
    with moved_store.read() as tx:
        assert webhook_outbox.signing_key(tx, rule["id"]) == rule["signing_key"]
        stored = webhook_outbox.KEYS.records.get(tx, rule["id"])["value_enc"]
        assert rule["signing_key"] not in stored and "signing_key" not in webhook_outbox.rule(tx, rule["id"])
    view = webhooks.view()
    assert view["rules"] == [{"id": rule["id"], "version": 1, "url": "https://hooks.example.test/delivery",
                              "private_ip": None, "kinds": ["backup.finished"], "enabled": 1}]
    assert view["deliveries"] == [] and rule["signing_key"] not in str(view)
    with pytest.raises(webhook_transport.Refusal):
        webhooks.configure({"id": rule["id"], "version": 7, "url": "https://hooks.example.test/x", "kinds": ["hub.started"]})


def test_pg_a_crash_after_receiver_success_resends_the_same_delivery_once(moved_pg, monkeypatch):
    configure(monkeypatch)
    ev = event()
    webhooks.enqueue(ev)
    webhooks.enqueue(ev)                     # a second enqueue of the same event adds nothing
    monkeypatch.setattr(webhooks, "_original", lambda rule, eid: ev)
    sent = []

    def received_then_crash(url, private, body, headers):
        sent.append(headers["Idempotency-Key"])
        raise Crash()

    monkeypatch.setattr(webhook_transport, "deliver", received_then_crash)
    with pytest.raises(Crash):
        webhooks.pump_one()
    [(did, state, attempts)] = deliveries()
    assert (state, attempts) == ("sending", 1) and sent == [did]
    assert not webhooks.pump_one()           # the lease still holds
    lapse()
    monkeypatch.setattr(webhook_transport, "deliver", lambda url, private, body, headers: sent.append(
        headers["Idempotency-Key"]) or True)
    assert webhooks.pump_one()
    assert sent == [did, did] and deliveries() == [(did, "delivered", 2)]


def test_pg_a_due_delivery_is_claimed_by_one_worker(moved_pg, monkeypatch):
    configure(monkeypatch)
    webhooks.enqueue(event())
    with moved_store.write("helper") as first:
        taken = webhook_outbox.take_due(first)
        assert taken is not None
        with moved_store.write("service") as second:
            assert webhook_outbox.take_due(second) is None
        monkeypatch.setattr(webhook_transport, "deliver", lambda *args: pytest.fail("claimed twice"))
        assert webhooks.pump_one() is False


def test_pg_a_revoke_after_the_claim_stops_the_send(moved_pg, monkeypatch):
    rule = configure(monkeypatch)
    ev = event()
    webhooks.enqueue(ev)

    def revoked_meanwhile(rule_row, eid):
        webhooks.configure({"id": rule["id"], "version": 1, "disable": True})
        return ev

    monkeypatch.setattr(webhooks, "_original", revoked_meanwhile)
    monkeypatch.setattr(webhook_transport, "deliver", lambda *args: pytest.fail("sent after revoke"))
    assert webhooks.pump_one()
    assert [state for _, state, _ in deliveries()] == ["revoked"]


def test_pg_a_result_for_a_revoked_delivery_does_not_revive_it(moved_pg, monkeypatch):
    rule = configure(monkeypatch)
    ev = event()
    webhooks.enqueue(ev)
    monkeypatch.setattr(webhooks, "_original", lambda rule_row, eid: ev)

    def revoked_during_send(url, private, body, headers):
        webhooks.configure({"id": rule["id"], "version": 1, "disable": True})
        return True

    monkeypatch.setattr(webhook_transport, "deliver", revoked_during_send)
    assert webhooks.pump_one()
    assert [state for _, state, _ in deliveries()] == ["revoked"]
    lapse()
    assert webhooks.pump_one() is False


def test_pg_failed_attempts_end_dead_with_one_identity(moved_pg, monkeypatch):
    configure(monkeypatch)
    ev = event()
    webhooks.enqueue(ev)
    monkeypatch.setattr(webhooks, "_original", lambda rule, eid: ev)
    keys = []
    monkeypatch.setattr(webhook_transport, "deliver", lambda url, private, body, headers: keys.append(
        headers["Idempotency-Key"]) or False)
    for _ in range(webhooks.MAX_TRIES):
        lapse()
        assert webhooks.pump_one()
    lapse()
    assert not webhooks.pump_one()
    [(did, state, attempts)] = deliveries()
    assert (state, attempts) == ("dead", webhooks.MAX_TRIES) and keys == [did] * webhooks.MAX_TRIES


def test_pg_the_enabled_rule_cap_holds_under_concurrent_edits(moved_pg, monkeypatch):
    public_dns(monkeypatch)
    made = [configure(monkeypatch, f"https://hooks.example.test/{n}") for n in range(webhook_outbox.RULE_LIMIT - 1)]
    results = []

    def add(n):
        try:
            results.append(webhooks.configure({"url": f"https://hooks.example.test/race{n}", "kinds": ["hub.started"]}))
        except webhook_transport.Refusal as exc:
            results.append(exc)

    racers = [threading.Thread(target=add, args=(n,)) for n in range(2)]
    for racer in racers:
        racer.start()
    for racer in racers:
        racer.join()
    assert sum(isinstance(r, dict) for r in results) == 1
    assert [str(r) for r in results if not isinstance(r, dict)] == ["The active subscription limit is 32."]
    with moved_store.read() as tx:
        assert webhook_outbox.enabled_count(tx) == webhook_outbox.RULE_LIMIT
    webhooks.configure({"id": made[0]["id"], "version": 1, "disable": True})
    assert "signing_key" in configure(monkeypatch, "https://hooks.example.test/again")


def test_pg_an_unreachable_database_is_never_an_empty_store(moved_unreachable, monkeypatch):
    with pytest.raises(moved_store.Unreachable):
        webhooks.view()
    with pytest.raises(moved_store.Unreachable):
        webhooks.enqueue(event())
    with pytest.raises(moved_store.Unreachable):
        webhooks.pump_one()
    public_dns(monkeypatch)
    with pytest.raises(moved_store.Unreachable):
        webhooks.configure({"url": "https://hooks.example.test/delivery", "kinds": ["backup.finished"]})
    assert webhooks.check_delivery("backup.finished", {"type": "hub"}) is True
