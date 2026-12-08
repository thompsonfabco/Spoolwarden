"""Proving tests for PostgreSQL SIEM target state, directory-task secrets, and dual-version verify_chain."""
from __future__ import annotations

import hashlib
import hmac
import json
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden import alerts_api, config, event_sink, events
from spoolwarden.enterprise import policy, secrets_store, siem
from spoolwarden.enterprise.siem import config as siem_config, pump as siem_pump, transport as siem_transport
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.enterprise.store.repos import secrets as secrets_repo
from spoolwarden.enterprise.store.repos import siem as siem_repo


def _utc(year=2026, month=11, day=29, hour=12, minute=0, second=0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def test_siem_target_round_trip_and_context_enforcement(pg_store, pg_role_conn):
    """audit.siem_target round-trips gaps, anchored_at, anchor_event_id, retry_at, stuck_id/n, last_error."""
    svc = pg_store["service"]
    hlp = pg_store["helper"]
    # the cursor never names an id past the newest event: the chain holds 50
    with pg_role_conn("sw_owner") as oconn:
        with oconn.transaction():
            with oconn.cursor() as cur:
                cur.execute("UPDATE audit.chain_head SET last_id = 50")
    anc_at = _utc(hour=13, minute=30)
    ret_at = _utc(hour=13, minute=35)

    with svc.read.task("siem", consistency="fresh") as tx:
        assert siem_repo.get_target(tx, "syslog") is None

    with svc.write.task("siem") as tx:
        siem_repo.update_target(
            tx,
            "syslog",
            last_id=42,
            failures=3,
            gaps=7,
            anchored_at=anc_at,
            anchor_event_id=40,
            retry_at=ret_at,
            stuck_id=43,
            stuck_n=2,
            last_error="connection timed out",
            generation=None,
        )

    for read_ctx in (svc.read.task("siem", consistency="fresh"), hlp.read.helper()):
        with read_ctx as tx:
            rec = siem_repo.get_target(tx, "syslog")
        assert rec is not None
        assert rec.target == "syslog"
        assert rec.last_id == 42
        assert rec.failures == 3
        assert rec.gaps == 7
        assert rec.anchored_at == anc_at
        assert rec.anchor_event_id == 40
        assert rec.retry_at == ret_at
        assert rec.stuck_id == 43
        assert rec.stuck_n == 2
        assert rec.last_error == "connection timed out"

    # Wrong task ('signin') is refused by api.siem_target_update (SQLSTATE 42501)
    with pytest.raises(Exception):
        with svc.write.task("signin") as tx:
            siem_repo.update_target(
                tx,
                "webhook",
                last_id=1,
                failures=0,
                gaps=0,
                anchored_at=None,
                anchor_event_id=None,
                retry_at=None,
                stuck_id=None,
                stuck_n=0,
                last_error="",
            )

    # Naive datetime is refused in Python before hitting DB
    with pytest.raises(ValueError):
        with svc.write.task("siem") as tx:
            siem_repo.update_target(
                tx,
                "webhook",
                last_id=1,
                failures=0,
                gaps=0,
                anchored_at=datetime(2026, 11, 29, 12, 0, 0),
                anchor_event_id=None,
                retry_at=None,
                stuck_id=None,
                stuck_n=0,
                last_error="",
            )


def test_siem_webhook_secret_read_via_directory_task(pg_store, monkeypatch):
    """Plan Review 2 change 3: service reads siem_webhook_secret via store.write.task('directory')."""
    config.save({"modules": {"enterprise": True}})
    hlp = pg_store["helper"]
    monkeypatch.setattr(siem_config, "_is_root", lambda: False)

    enc = secrets_store.encrypt_secret("siem_webhook_secret", "super-secret-signing-key")
    with hlp.write.helper() as tx:
        secrets_repo.set_config_secret(tx, "siem_webhook_secret", enc, "test")

    got = siem_config._get_config_secret("siem_webhook_secret")
    assert got == "super-secret-signing-key"

    # Verify _send_webhook signs payload with X-Spoolwarden-Signature using the directory-task secret
    captured = {}

    class _DummyResp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, n=-1):
            return b"ok"

    def fake_urlopen(req, timeout=None, context=None):
        captured["body"] = req.data
        captured["sig"] = req.get_header("X-spoolwarden-signature")
        return _DummyResp()

    from spoolwarden.enterprise.siem import transport as siem_transport
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    siem_transport._send_webhook(
        {"id": 1, "kind": "auth.login", "data": {}},
        {"webhook_url": "https://siem.example.test/hook"},
    )
    expected_sig = "sha256=" + hmac.new(
        b"super-secret-signing-key", captured["body"], hashlib.sha256
    ).hexdigest()
    assert captured["sig"] == expected_sig


def test_siem_pump_on_pg_preserves_f073_f078_f079(pg_store, monkeypatch):
    """SIEM forwarder on PG persists cursor in audit.siem_target and preserves F-073, F-078, F-079."""
    config.save({"modules": {"enterprise": True}})
    svc = pg_store["service"]

    monkeypatch.setattr(siem_config, "_is_root", lambda: False)
    monkeypatch.setattr(siem_pump, "_ensure_worker", lambda: None)
    monkeypatch.setattr(siem_pump, "_retry_at", 0.0)
    monkeypatch.setattr(siem_pump, "_last_anchor", 0.0)
    monkeypatch.setattr(siem_pump, "_mem_cursor", None)
    monkeypatch.setattr(siem_pump, "_cursor_error", "")
    monkeypatch.setattr(
        policy,
        "load_policy",
        lambda: {
            "toggles": {"siem_forwarding": True, "activity_audit": True},
            "siem": {"syslog_host": "203.0.113.20", "syslog_port": 6514, "syslog_tls": True, "format": "json"},
        },
    )
    event_sink.set_sink(event_sink.StoreSink())
    try:
        # Write 3 events to PG
        for i in range(3):
            events.write(
                "enterprise.policy_changed",
                {"type": "hub", "id": "enterprise"},
                event_sink.HUB,
                {"setting": f"k{i}", "state": "saved"},
            )

        # F-078: missing cursor row -> starts at oldest (1), reports cursor_lost gap (dropped=False)
        sent: list[dict] = []
        monkeypatch.setattr(siem_transport, "_deliver_event", lambda ev, cfg: sent.append(ev))
        assert siem._pump() is True
        assert [e["id"] for e in sent[:3]] == [1, 2, 3]
        assert any(e["kind"] == "siem.gap" and e["data"]["reason"] == "cursor_lost" for e in sent)
        assert siem.dropped_count() == 0

        with svc.read.task("siem", consistency="fresh") as tx:
            trow = siem_repo.get_target(tx, "syslog")
        assert trow is not None and trow.last_id >= 4 and trow.gaps == 0

        # F-079: heartbeat anchor emits siem.anchor and persists anchored_at + anchor_event_id
        siem_pump._maybe_anchor()
        with svc.read.task("siem", consistency="fresh") as tx:
            trow2 = siem_repo.get_target(tx, "syslog")
        assert trow2 is not None and trow2.anchored_at is not None and (trow2.anchor_event_id or 0) > 0

        # F-073: backlog skips only non-security events, never security events
        monkeypatch.setattr(siem_pump, "_BACKLOG_MAX", 5)
        down = [True]
        sent2: list[dict] = []

        def flaky(ev, cfg):
            if down[0]:
                raise OSError("collector down")
            sent2.append(ev)

        monkeypatch.setattr(siem_transport, "_deliver_event", flaky)
        events.write("auth.login", {"type": "hub", "id": "boss"}, event_sink.HUB, {"method": "local"})
        assert siem._pump() is False
        for i in range(7):
            events.write("spool.moved", {"type": "spool", "id": str(i)}, event_sink.HUB, {"spool": str(i)})
        down[0] = False
        assert siem._pump() is True
        assert "auth.login" in [e["kind"] for e in sent2]
        assert any(e["kind"] == "siem.gap" and e["data"]["reason"] == "backlog" for e in sent2)
    finally:
        event_sink.set_sink(None)


def test_verify_chain_v1_v2_and_hash_chain_events_removed():
    """Bug B-06: broken hash_chain_events is deleted; verify_chain handles v1, v2, and mixed export rows."""
    assert not hasattr(siem, "hash_chain_events")

    # Build a v1 row followed by a v2 row (cross-version chain)
    ev1 = {
        "id": 1,
        "at": "2026-11-29T12:00:00Z",
        "kind": "auth.login",
        "severity": "info",
        "subject": {"type": "hub", "id": "alice", "name": "Alice"},
        "actor": {"type": "user", "id": "usr_0000000000000001", "name": "Alice"},
        "data": {"method": "local"},
        "condition": None,
    }
    pay1 = events.chain_payload(ev1)
    h1 = events.chain_hash(events.ZERO_HASH, pay1)
    row1 = {**siem.export_cells(ev1), "prev_hash": events.ZERO_HASH, "entry_hash": h1, "payload": pay1, "chain_version": 1}

    ev2 = {
        "id": 2,
        "at": "2026-11-29T12:01:00Z",
        "kind": "auth.logout",
        "severity": "info",
        "subject": {"type": "hub", "id": "alice", "name": "Alice"},
        "actor": {"type": "user", "id": "usr_0000000000000001", "name": "Alice"},
        "data": {"surface": "hub"},
        "condition": None,
    }
    pay2 = siem.payload_v2(ev2)
    h2 = siem.chain_hash_v2(h1, pay2)
    row2 = {**siem.export_cells(ev2), "prev_hash": h1, "entry_hash": h2, "payload": pay2.decode("utf-8"), "chain_version": 2}

    assert siem.verify_chain([row1, row2], anchors=[{"head_id": 2, "head_hash": h2}])
    # Tampered shown column fails
    assert not siem.verify_chain([row1, {**row2, "details": "edited"}])
    # Extra uncovered column fails
    assert not siem.verify_chain([row1, {**row2, "extra": "x"}])
    # Missing anchor target fails
    assert not siem.verify_chain([row1], anchors=[{"head_id": 2, "head_hash": h2}])


def test_alerts_api_check_siem_cursor_fix_and_f065_classification():
    """CONTRACT.md §8.3 (with the `{command}` token) and F-065 field classification."""
    assert (
        alerts_api.MESSAGES["check_siem_cursor_fix"]
        == "Check the Enterprise database connection and permissions: sudo {command} enterprise db status"
    )
    assert (
        alerts_api.say("check_siem_cursor_fix")
        == "Check the Enterprise database connection and permissions: sudo spoolwarden enterprise db status"
    )

    named = (
        set(siem.DELIVERY_POLICY_FIELDS)
        | set(siem.AUDIT_SWITCH_FIELDS)
        | set(siem.NON_DELIVERY_POLICY_FIELDS)
    )
    assert len(named) == (
        len(siem.DELIVERY_POLICY_FIELDS)
        + len(siem.AUDIT_SWITCH_FIELDS)
        + len(siem.NON_DELIVERY_POLICY_FIELDS)
    )
    assert "toggles.admins_local_only" in siem.NON_DELIVERY_POLICY_FIELDS
    assert "network.egress_proxy" in siem.DELIVERY_POLICY_FIELDS
