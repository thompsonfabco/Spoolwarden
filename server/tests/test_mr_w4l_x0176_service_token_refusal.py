"""RTA-X0176, owner decision 3A (reading A, 2026-12-13): a refused `fka_` service account token gets exactly the
v0.8.2 public answer, whatever the cause and whether Enterprise is on or off: 401 with the body below and no `code`.
The cause goes only into the Hub's log line and an `auth.login_failed` audit event, as an internal reason code:
`enterprise_off` (no token is checked while the module is off), `verifier_unavailable` (the service account code could
not be loaded), `rejected_no_address` (refused while the caller's address could not be read) and `rejected` (the store
refused it; the causes merged there are in the lane report). A user session
token and a missing token keep their answers and make no such event.
Review rework: the event comes from unauthenticated input, so it is throttled: at most one per caller address and
reason every `REFUSAL_EVENT_GAP` seconds, the ones held back counted (`suppressed`) into the next, in a table of at
most `REFUSAL_EVENT_KEYS` entries; the log line follows the same throttle (debug level otherwise). These tests write
to the real event store through `StoreSink`."""
from __future__ import annotations

import logging

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import audit_read, event_sink, events
from spoolwarden.api import middleware

GATEWAY = "/api/production/v1/gateway/endpoints"  # the Orca agent's first call (its endpoint list)
V082_BODY = b'{"error":"unauthorized","message":"invalid or revoked service account token"}'  # v0.8.2's exact body
REASONS = ("enterprise_off", "verifier_unavailable", "rejected_no_address", "rejected")  # a refusal's internal codes


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    getattr(middleware, "_refusal_seen", {}).clear()
    s = events.EventStore()
    event_sink.set_sink(event_sink.StoreSink(s))
    yield s
    event_sink.set_sink(None)
    getattr(middleware, "_refusal_seen", {}).clear()


def _refusal_events(store) -> list[dict]:
    return [e["data"] for e in _all(store) if e["kind"] == "auth.login_failed"]


def _all(store) -> list[dict]:
    return store.read(0, limit=1000, audit=audit_read.token("cli"))["events"]   # security events need an audit reader


def _app(monkeypatch, reason):
    monkeypatch.setattr(middleware.pairing, "authorize", lambda tok, client=None: None)
    monkeypatch.setattr(middleware, "_check_service_account_token", lambda tok, ip: (None, None, reason))
    monkeypatch.setattr(middleware, "_verify_enterprise_token", lambda tok: (None, None, None))

    async def endpoint(request):
        return JSONResponse({"ok": True})

    return Starlette(routes=[Route(GATEWAY, middleware._authed(endpoint))])


def _ask(app, ip="192.0.2.10", token="fka_refused"):
    with TestClient(app, client=(ip, 50000)) as c:
        r = c.get(GATEWAY, headers={"Authorization": f"Bearer {token}"})
    return r.status_code, r.content, {k: v for k, v in r.headers.items() if k.lower() != "date"}


def test_every_cause_gets_the_same_v082_answer(monkeypatch):
    answers = {reason: _ask(_app(monkeypatch, reason)) for reason in REASONS}
    first = answers[REASONS[0]]
    assert first[0] == 401 and first[1] == V082_BODY
    assert all(a == first for a in answers.values()), answers


def test_the_answer_does_not_wait_for_the_event(monkeypatch):
    app = _app(monkeypatch, "rejected")
    seen: list = []
    monkeypatch.setattr(middleware.JSONResponse, "__call__",
                        lambda self, scope, receive, send: seen.append(self.background) or _sent(self, scope, receive, send))
    _ask(app)
    _ask(app)
    assert seen[0] is not None and seen[1] is None   # the one event is written after the answer went out


_sent = JSONResponse.__call__  # the real send, kept before the test above replaces it


@pytest.mark.parametrize("reason", REASONS)
def test_the_cause_goes_to_the_log_and_the_audit_event_only(monkeypatch, caplog, store, reason):
    caplog.set_level(logging.WARNING)
    status, body, _ = _ask(_app(monkeypatch, reason))
    assert status == 401 and reason.encode() not in body
    assert any(f"(reason: {reason})" in r.getMessage() for r in caplog.records)
    got = _refusal_events(store)
    assert len(got) == 1 and got[0]["method"] == "service_account" and got[0]["reason"] == reason
    assert got[0]["ip"] == "192.0.2.10"
    assert "fka_refused" not in repr(_all(store)) and "fka_refused" not in caplog.text


def test_one_event_per_address_and_reason_per_period(monkeypatch, caplog, store):
    caplog.set_level(logging.WARNING)
    app = _app(monkeypatch, "rejected")
    answers = [_ask(app, "192.0.2.10") for _ in range(40)]
    assert [e["ip"] for e in _refusal_events(store)] == ["192.0.2.10"]
    answers += [_ask(app, "192.0.2.11") for _ in range(3)]
    assert [e["ip"] for e in _refusal_events(store)] == ["192.0.2.10", "192.0.2.11"]
    monkeypatch.setattr(middleware, "REFUSAL_EVENT_GAP", 0.0)       # the period is over
    answers.append(_ask(app, "192.0.2.10"))
    got = _refusal_events(store)
    assert [e["ip"] for e in got] == ["192.0.2.10", "192.0.2.11", "192.0.2.10"]
    assert int(got[2]["suppressed"]) == 39                                # the ones held back in the period before
    assert all(a[0] == 401 and a[1] == V082_BODY for a in answers)
    assert len({(a[0], a[1], tuple(sorted(a[2].items()))) for a in answers}) == 1
    assert sum("refused an unknown or revoked service account token" in r.getMessage() for r in caplog.records) == 3


def test_the_throttle_table_stays_bounded(monkeypatch, store):
    monkeypatch.setattr(middleware, "REFUSAL_EVENT_KEYS", 3)
    app = _app(monkeypatch, "rejected")
    for n in range(10):
        _ask(app, f"192.0.2.{20 + n}")
    assert len(middleware._refusal_seen) <= 3
    assert len(_refusal_events(store)) == 3                          # no event for new addresses while it is full
    monkeypatch.setattr(middleware, "REFUSAL_EVENT_GAP", 0.0)
    _ask(app, "192.0.2.99")
    got = _refusal_events(store)
    assert len(got) == 4 and int(got[3]["suppressed"]) == 7               # those held back while the table was full
    assert len(middleware._refusal_seen) <= 3


def test_other_refusals_are_unchanged_and_make_no_event(monkeypatch, store):
    app = _app(monkeypatch, "rejected")
    with TestClient(app) as c:
        missing = c.get(GATEWAY)
        user = c.get(GATEWAY, headers={"Authorization": "Bearer usr-session-gone"})
    for r in (missing, user):
        assert r.status_code == 401 and r.json()["error"] == "unauthorized" and "code" not in r.json()
    assert _refusal_events(store) == []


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
