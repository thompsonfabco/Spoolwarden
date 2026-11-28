"""Tests for enterprise SIEM hash chaining, webhook HMAC delivery, RFC 5424 syslog formatting, and event_sink integration."""
from __future__ import annotations

import hashlib
import hmac
import json
import urllib.request

import pytest

from filament_kit import config, event_sink, pairing
from filament_kit.enterprise import policy, siem, users


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    """Isolate config/state/opt dirs and enable the enterprise module."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})


def _verify_chain(chained: list[dict]) -> bool:
    expected_prev = "0" * 64
    for item in chained:
        if item.get("prev_hash") != expected_prev:
            return False
        payload = {k: v for k, v in item.items() if k not in ("prev_hash", "entry_hash")}
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        expected_hash = hashlib.sha256((canonical + expected_prev).encode("utf-8")).hexdigest()
        if item.get("entry_hash") != expected_hash:
            return False
        expected_prev = expected_hash
    return True


def test_hash_chain_events_valid_and_detects_tampering():
    raw_events = [
        {"id": 1, "kind": "auth.login", "ts": "2026-01-01T00:00:00Z", "data": {"user": "alice"}},
        {"id": 2, "kind": "spool.moved", "ts": "2026-01-01T00:01:00Z", "data": {"slot": "1"}},
        {"id": 3, "kind": "enterprise.policy_changed", "ts": "2026-01-01T00:02:00Z", "data": {"key": "rbac"}},
    ]
    chained = siem.hash_chain_events(raw_events)
    assert len(chained) == 3
    assert chained[0]["prev_hash"] == "0" * 64
    assert chained[1]["prev_hash"] == chained[0]["entry_hash"]
    assert chained[2]["prev_hash"] == chained[1]["entry_hash"]
    assert _verify_chain(chained) is True

    # Tampering with an intermediate event invalidates the chain
    tampered = [dict(x) for x in chained]
    tampered[1]["data"] = {"slot": "99"}
    assert _verify_chain(tampered) is False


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

    json_line = siem._format_syslog(ev, "json")
    assert json_line.startswith("<134>1 2026-01-01T12:00:00+00:00 ")
    assert " spoolwarden - auth.login - " in json_line
    _, _, json_payload = json_line.partition(" - auth.login - ")
    assert json.loads(json_payload)["kind"] == "auth.login"

    cef_line = siem._format_syslog(ev, "cef")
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
        with event_sink.capture() as events:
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
    assert [e["kind"] for e in events] == ["auth.login", "enterprise.policy_changed"]
    assert [e["kind"] for e in enqueued] == ["auth.login", "enterprise.policy_changed"]
