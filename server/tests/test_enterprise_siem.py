"""Tests for enterprise SIEM in-DB hash chaining, webhook HMAC delivery, RFC 5424 syslog formatting, and event_sink integration."""
from __future__ import annotations

import hashlib
import hmac
import json
import urllib.request

import pytest

from spoolwarden import config, event_kinds, event_sink, events, pairing
from spoolwarden.enterprise import policy, siem, users
from spoolwarden.enterprise.siem import pump as siem_pump


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    """Isolate config/state/opt dirs, attach throwaway PostgreSQL store, and enable enterprise."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(siem_pump, "_ensure_worker", lambda: None)
    event_sink.set_sink(event_sink.StoreSink())
    yield tmp_path
    event_sink.set_sink(None)


def test_in_db_hash_chain_valid_and_detects_tampering(pg_role_conn, monkeypatch):
    # the command-line actor is written only by root's helper role (api.event_append refuses it from the service):
    # this test's events are written the way the root command line writes them
    from spoolwarden.enterprise import store as ent_store
    monkeypatch.setattr(events.PgEventStore, "_open_write", staticmethod(lambda st: ent_store.get("helper").write.helper()))
    ev1 = events.write("auth.login", {"type": "hub", "id": "u1"}, {"type": "user", "id": "u1", "name": "alice"}, {"method": "local"})
    # value names from the catalogue (event_kinds.py): the store refuses any other
    ev2 = events.write("spool.moved", {"type": "spool", "id": "1"}, {"type": "hub"}, {"spool": "1", "after_slot": "1"})
    ev3 = events.write("enterprise.policy_changed", {"type": "hub", "id": "policy"}, {"type": "cli"},
                       {"setting": "rbac", "state": "saved"})
    assert [ev1["id"], ev2["id"], ev3["id"]] == [1, 2, 3]

    from spoolwarden import audit_read

    def chained():
        """The security events read back (the chain covers those; spool.moved is outside it by kind)."""
        evs = events.read(since=0, limit=100, audit=audit_read.decide({"role": "administrator"}))["events"]
        return [e for e in evs if event_kinds.is_security(e["kind"])]

    rows = chained()
    assert [r["id"] for r in rows] == [ev1["id"], ev3["id"]]
    assert siem.verify_chain(rows) is True

    # Tampering with a stored security event row in PostgreSQL invalidates the hash chain
    with pg_role_conn("sw_owner") as conn:
        conn.execute("ALTER TABLE audit.event DISABLE TRIGGER USER")
        conn.execute("UPDATE audit.event SET subject_id = 'tampered' WHERE id = %s", (ev3["id"],))
        conn.execute("ALTER TABLE audit.event ENABLE TRIGGER USER")
        conn.commit()

    rows_after = chained()
    assert siem.verify_chain(rows_after) is False


def test_test_siem_webhook_delivery_and_hmac_signature(monkeypatch):
    users.set_secret("siem_webhook_secret", "webhook-secret-xyz")
    captured: list[dict] = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"ok"

    def _fake_urlopen(req, timeout=None, context=None):
        captured.append(
            {
                "url": req.full_url,
                "data": req.data,
                "headers": {k.lower(): v for k, v in req.header_items()},
            }
        )
        return _FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    res = siem.test_siem({"webhook_url": "https://siem.example.test/ingest"})
    assert res == {"ok": True, "targets": ["webhook"]}
    assert len(captured) == 1

    req_info = captured[0]
    assert req_info["url"] == "https://siem.example.test/ingest"
    payload = json.loads(req_info["data"].decode("utf-8"))
    assert payload["kind"] == "siem.test"

    expected_sig = hmac.new(b"webhook-secret-xyz", req_info["data"], hashlib.sha256).hexdigest()
    assert req_info["headers"]["x-spoolwarden-signature"] == f"sha256={expected_sig}"


def test_rfc5424_syslog_formatting_json_and_cef():
    ev = {
        "kind": "auth.login",
        "ts": "2026-01-01T12:00:00+00:00",
        "actor": {"type": "user", "name": "alice"},
        "subject": {"type": "hub", "id": "usr_1"},
        "data": {"method": "local"},
    }

    from spoolwarden.enterprise.siem import formatters as siem_formatters
    json_line = siem_formatters._format_syslog(ev, "json")
    assert json_line.startswith("<134>1 2026-01-01T12:00:00+00:00 ")
    assert " spoolwarden - auth.login - " in json_line
    _, _, json_payload = json_line.partition(" - auth.login - ")
    assert json.loads(json_payload)["kind"] == "auth.login"

    cef_line = siem_formatters._format_syslog(ev, "cef")
    assert cef_line.startswith("<134>1 2026-01-01T12:00:00+00:00 ")
    _, _, cef_payload = cef_line.partition(" - auth.login - ")
    assert cef_payload.startswith("CEF:0|ThompsonFab|Spoolwarden|1.0|auth.login|auth.login|5|")
    assert "suser=alice" in cef_payload
    assert "cs1=usr_1" in cef_payload


def test_event_sink_activity_audit_toggle_and_siem_dispatch(monkeypatch):
    pol = policy.load_policy()
    pol["toggles"]["activity_audit"] = False
    pol["toggles"]["siem_forwarding"] = True
    policy.save_policy(pol)

    class _FakeSink:
        def write(self, kind, subject, actor, data, **kw):
            return {"kind": kind, "subject": subject, "actor": actor, "data": data or {}}

    enqueued: list[dict] = []
    monkeypatch.setattr(siem, "enqueue", lambda ev: enqueued.append(ev))

    prev_sink = event_sink.sink()
    event_sink.set_sink(_FakeSink())
    try:
        with event_sink.capture() as evs:
            # Routine event suppressed when activity_audit=False
            routine = event_sink.emit("spool.moved", {"type": "spool", "id": "1"}, {"slot": "2"})
            # Security/policy events are always preserved
            auth_ev = event_sink.emit("auth.login", {"type": "hub", "id": "u1"}, {"username": "alice"})
            pol_ev = event_sink.emit("enterprise.policy_changed", {"type": "hub", "id": "policy"}, {"key": "rbac"})
    finally:
        event_sink.set_sink(prev_sink)

    assert routine is None
    assert auth_ev is not None
    assert pol_ev is not None
    assert [e["kind"] for e in evs] == ["auth.login", "enterprise.policy_changed"]
    assert [e["kind"] for e in enqueued] == ["auth.login", "enterprise.policy_changed"]
