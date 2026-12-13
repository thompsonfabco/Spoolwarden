"""RTA-X0176 (server half): the Orca agent may lock itself to re-enrolment only on an answer that means "this token is
no longer valid", which no Hub answer said apart from a route's own 401 or a 403 for one printer. An `fka_` service
account token the Hub cannot verify (unknown, revoked, expired, or outside its address list) is now answered
401 `{"error": "unauthorized", "code": "token_invalid", ...}`: `error` stays as v0.8.1 sent it, `code` is new. A user
session token, a device token and a missing token keep their answers without that code. With the Enterprise module
off no `fka_` token can be checked, so the answer stays the plain v0.8.2 401 (no code): the token may work again once
Enterprise is back on (review finding 2)."""
from __future__ import annotations

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden.api import middleware

GATEWAY = "/api/production/v1/gateway/endpoints"  # the agent's first call (its endpoint list)


def _client(monkeypatch, *, user=(None, None, None), enterprise=True):
    on = frozenset({"server", "enterprise"} if enterprise else {"server"})
    monkeypatch.setattr(middleware.modules, "enabled", lambda cfg=None: on)
    monkeypatch.setattr(middleware.pairing, "authorize", lambda tok, client=None: None)
    monkeypatch.setattr(middleware, "_verify_service_account_token", lambda tok, ip: (None, None))
    monkeypatch.setattr(middleware, "_verify_enterprise_token", lambda tok: user)

    async def endpoint(request):
        return JSONResponse({"ok": True})

    return TestClient(Starlette(routes=[Route(GATEWAY, middleware._authed(endpoint))]))


def test_an_unverifiable_service_account_token_says_token_invalid(monkeypatch):
    with _client(monkeypatch) as c:
        r = c.get(GATEWAY, headers={"Authorization": "Bearer fka_revoked"})
    assert r.status_code == 401
    assert r.json()["error"] == "unauthorized" and r.json()["code"] == "token_invalid"
    assert r.json()["message"]


def test_other_refusals_carry_no_such_code(monkeypatch):
    with _client(monkeypatch) as c:
        missing = c.get(GATEWAY)
        user = c.get(GATEWAY, headers={"Authorization": "Bearer usr-session-gone"})
    for r in (missing, user):
        assert r.status_code == 401 and r.json()["error"] == "unauthorized" and "code" not in r.json()


def test_with_enterprise_off_a_service_account_token_gets_the_plain_answer(monkeypatch):
    with _client(monkeypatch, enterprise=False) as c:
        r = c.get(GATEWAY, headers={"Authorization": "Bearer fka_maybe_valid"})
    assert r.status_code == 401 and r.json()["error"] == "unauthorized" and "code" not in r.json()
