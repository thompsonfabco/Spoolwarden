"""RTA-X0176, owner decision 3A (reading A, 2026-12-13): a refused `fka_` service account token gets exactly the
v0.8.2 public answer, whatever the cause and whether Enterprise is on or off: 401 with the body below and no `code`.
The cause goes only into the Hub's log line and an `auth.login_failed` audit event, as an internal reason code:
`enterprise_off` (no token is checked while the module is off), `verifier_unavailable` (the service account code could
not be loaded), `rejected_no_address` (refused while the caller's address could not be read) and `rejected` (the store
refused it; the causes merged there are in the lane report). A user session
token and a missing token keep their answers and make no such event."""
from __future__ import annotations

import logging

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden.api import middleware

GATEWAY = "/api/production/v1/gateway/endpoints"  # the Orca agent's first call (its endpoint list)
V082_BODY = b'{"error":"unauthorized","message":"invalid or revoked service account token"}'  # v0.8.2's exact body
REASONS = ("enterprise_off", "verifier_unavailable", "rejected_no_address", "rejected")  # a refusal's internal codes


def _client(monkeypatch, reason, events):
    monkeypatch.setattr(middleware.pairing, "authorize", lambda tok, client=None: None)
    monkeypatch.setattr(middleware, "_check_service_account_token", lambda tok, ip: (None, None, reason))
    monkeypatch.setattr(middleware, "_verify_enterprise_token", lambda tok: (None, None, None))
    monkeypatch.setattr(middleware.event_sink, "emit", lambda kind, *a, **kw: events.append((kind, a, kw)))

    async def endpoint(request):
        return JSONResponse({"ok": True})

    return TestClient(Starlette(routes=[Route(GATEWAY, middleware._authed(endpoint))]))


def _answer(monkeypatch, reason, events, token="fka_refused"):
    with _client(monkeypatch, reason, events) as c:
        r = c.get(GATEWAY, headers={"Authorization": f"Bearer {token}"})
    return r.status_code, r.content, {k: v for k, v in r.headers.items() if k.lower() != "date"}


def test_every_cause_gets_the_same_v082_answer(monkeypatch):
    answers = {reason: _answer(monkeypatch, reason, []) for reason in REASONS}
    first = answers[REASONS[0]]
    assert first[0] == 401 and first[1] == V082_BODY
    assert all(a == first for a in answers.values()), answers


@pytest.mark.parametrize("reason", REASONS)
def test_the_cause_goes_to_the_log_and_the_audit_event_only(monkeypatch, caplog, reason):
    caplog.set_level(logging.WARNING)
    events: list = []
    status, body, _ = _answer(monkeypatch, reason, events)
    assert status == 401 and reason.encode() not in body
    assert any(f"(reason: {reason})" in r.getMessage() for r in caplog.records)
    kinds = [(kind, a[1]) for kind, a, _kw in events]
    assert len(kinds) == 1 and kinds[0][0] == "auth.login_failed"
    assert kinds[0][1]["method"] == "service_account" and kinds[0][1]["reason"] == reason
    assert "fka_refused" not in repr(events) and "fka_refused" not in caplog.text


def test_other_refusals_are_unchanged_and_make_no_event(monkeypatch):
    events: list = []
    with _client(monkeypatch, "rejected", events) as c:
        missing = c.get(GATEWAY)
        user = c.get(GATEWAY, headers={"Authorization": "Bearer usr-session-gone"})
    for r in (missing, user):
        assert r.status_code == 401 and r.json()["error"] == "unauthorized" and "code" not in r.json()
    assert events == []


def test_the_check_names_enterprise_off(monkeypatch):
    monkeypatch.setattr(middleware.modules, "enabled", lambda cfg=None: frozenset({"server"}))
    assert middleware._check_service_account_token("fka_any", "192.0.2.7") == (None, None, "enterprise_off")
    assert middleware._verify_service_account_token("fka_any", "192.0.2.7") == (None, None)


def test_the_check_tells_an_unreadable_caller_address_apart(monkeypatch):
    from spoolwarden.enterprise import service_accounts

    seen: list = []
    monkeypatch.setattr(middleware.modules, "enabled", lambda cfg=None: frozenset({"server", "enterprise"}))
    monkeypatch.setattr(service_accounts, "verify_token", lambda tok, client_ip="": seen.append(client_ip))
    assert middleware._check_service_account_token("fka_any", "192.0.2.7") == (None, None, "rejected")
    assert middleware._check_service_account_token("fka_any", "not-an-address") == (None, None, "rejected_no_address")
    assert middleware._check_service_account_token("fka_any", "") == (None, None, "rejected_no_address")
    assert seen == ["192.0.2.7", "", ""]   # the store is still asked: an account without an address list may pass
