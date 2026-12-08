"""Webhook subscriptions use only local test transports and scoped allowlisted envelopes."""
from contextlib import closing
import hashlib
import hmac
import json
import socket

import pytest

from spoolwarden import event_sink, events, webhook_transport, webhooks


def event(eid=9, kind="backup.finished"):
    return {"id": eid, "kind": kind, "at": "2026-12-04T01:02:03Z", "actor": {"name": "operator"},
            "subject": {"name": "workshop"}, "data": {"file": "private-filename"}}


def configure(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))])
    return webhooks.configure({"url": "https://hooks.example.test/delivery", "kinds": ["backup.finished"]})


def due():
    with closing(webhooks._db()) as db, db:
        db.execute("UPDATE deliveries SET due=0")


def test_disabled_by_default_signing_retry_identity_and_bounded_receipts(monkeypatch):
    ev = event()
    webhooks.enqueue(ev)
    assert not webhooks._path().exists()
    rule = configure(monkeypatch)
    original = dict(ev)
    monkeypatch.setattr(webhooks, "_original", lambda rule, eid: original)
    attempts = []
    def deliver(url, private, body, headers):
        attempts.append((body, headers))
        return False
    monkeypatch.setattr(webhook_transport, "deliver", deliver)
    for row in (ev, ev, event(10, "security.login"), {**ev, "id": 11, "project_id": "private"}):
        webhooks.enqueue(row)
    for _ in range(webhooks.MAX_TRIES):
        due()
        assert webhooks.pump_one()
    due()
    assert not webhooks.pump_one()
    assert len(attempts) == webhooks.MAX_TRIES and all(pair == attempts[0] for pair in attempts)
    body, headers = attempts[0]
    assert set(json.loads(body)) == {"delivery_id", "kind", "event_id", "at"}
    assert json.loads(body)["delivery_id"] == headers["Idempotency-Key"]
    assert headers["X-Spoolwarden-Signature"] == "sha256=" + hmac.new(rule["signing_key"].encode(), body, hashlib.sha256).hexdigest()
    receipts = webhooks.view()
    assert len(receipts["deliveries"]) == 1 and receipts["deliveries"][0]["state"] == "dead"
    assert rule["signing_key"] not in json.dumps(receipts)


def test_changes_missing_events_and_revoked_rules_fail_closed(monkeypatch):
    rule = configure(monkeypatch)
    monkeypatch.setattr(webhook_transport, "deliver", lambda *a: pytest.fail("unexpected delivery"))
    for eid, original in [(1, None), (2, {**event(2), "data": {"file": "other"}}), (3, {**event(3), "scope": "private"})]:
        webhooks.enqueue(event(eid))
        monkeypatch.setattr(webhooks, "_original", lambda *args: original)
        assert webhooks.pump_one()
    webhooks.enqueue(event(4))
    webhooks.configure({"id": rule["id"], "version": 1, "disable": True})
    assert not webhooks.pump_one()
    assert {r["state"] for r in webhooks.view()["deliveries"]} == {"revoked"}


def test_resolve_again_on_delivery_and_validate_every_answer(monkeypatch):
    configure(monkeypatch)
    ev = event()
    webhooks.enqueue(ev)
    monkeypatch.setattr(webhooks, "_original", lambda rule, eid: ev)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, port)) for ip in ("93.184.216.34", "127.0.0.1")])
    assert webhooks.pump_one()
    assert webhooks.view()["deliveries"][0]["state"] == "denied"
    with pytest.raises(ValueError):
        webhook_transport.approve("test", 443, "192.168.1.20")
    with pytest.raises(ValueError):
        webhook_transport.destination("https://user:secret@hooks.example.test/event")


def test_pinned_peer_tls_origin_and_no_redirect_or_body_read(monkeypatch):
    approved = ("93.184.216.34", 443)
    monkeypatch.setattr(webhook_transport, "approve", lambda host, port, exception: (socket.AF_INET, approved))
    calls = []
    class Socket:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def settimeout(self, value): pass
        def connect(self, peer): calls.append(peer)
    class TLS:
        def wrap_socket(self, raw, server_hostname):
            calls.append(server_hostname)
            return raw
    class Connection:
        def __init__(self, host, port, timeout): pass
        def request(self, method, path, body, headers): calls.append((method, path))
        def getresponse(self): return type("Redirect", (), {"status": 302})()
        def close(self): pass
    monkeypatch.setattr(webhook_transport.socket, "socket", lambda *args: Socket())
    monkeypatch.setattr(webhook_transport.ssl, "create_default_context", TLS)
    monkeypatch.setattr(webhook_transport.http.client, "HTTPSConnection", Connection)
    assert not webhook_transport.deliver("https://hooks.example.test/one", None, b"{}", {})
    assert calls == [approved, "hooks.example.test", ("POST", "/one")]


def test_normal_writer_reconciles_against_the_original_event(monkeypatch):
    rule = configure(monkeypatch)
    store = events.store()
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink(store))
    sent = []
    monkeypatch.setattr(webhook_transport, "deliver", lambda *args: sent.append(args) or True)
    ev = event_sink.emit_stored("backup.finished", {"type": "hub", "id": "hub"}, {"file": "never-send"})
    assert ev and webhooks.pump_one() and len(sent) == 1
    assert webhooks.view()["deliveries"][0]["state"] == "delivered"
    assert rule["signing_key"] not in str(sent) and "never-send" not in str(sent)

def test_recover_abandoned_claim_with_same_identity_and_observe_rule_revision(monkeypatch):
    rule = configure(monkeypatch)
    ev = event()
    webhooks.enqueue(ev)
    before = webhooks.view()["deliveries"][0]["id"]
    with closing(webhooks._db()) as db, db:
        db.execute("UPDATE deliveries SET state='sending', attempts=1, due=0")
    monkeypatch.setattr(webhooks, "_original", lambda rule, eid: ev)
    delivered = []
    monkeypatch.setattr(webhook_transport, "deliver", lambda url, addr, body, headers: delivered.append(headers["Idempotency-Key"]) or True)
    assert webhooks.pump_one() and delivered == [before]
    webhooks.enqueue(event(10))
    updated = webhooks.configure({"id": rule["id"], "version": 1, "url": "https://hooks.example.test/new", "kinds": ["hub.started"]})
    assert updated["signing_key"] != rule["signing_key"]
    assert not webhooks.pump_one()
    assert webhooks.view()["deliveries"][0]["state"] == "revoked"
    with pytest.raises(ValueError):
        webhooks.configure({"id": rule["id"], "version": 1, "disable": True})
