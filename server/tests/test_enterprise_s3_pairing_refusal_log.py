"""Server wave 3, auth group: the Hub's log names a refused pairing and a refused token (RTA-X0216)."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from spoolwarden import pairing
from spoolwarden.api import middleware, routes_spools

PEER = "192.0.2.7"   # the documentation address the refused caller comes from


def _request(path="/api/pair"):
    return SimpleNamespace(client=SimpleNamespace(host=PEER), method="POST", headers={}, url=SimpleNamespace(path=path),
                           scope={"path": path}, state=SimpleNamespace())


def _refusals(caplog):
    return [r for r in caplog.records if r.name == "spoolwarden.api" and r.levelno >= logging.WARNING
            and PEER in r.getMessage()]


@pytest.mark.parametrize("error", (pairing.PairingError("invalid, expired or locked pairing code"),
                                   pairing.CodeSpent("pairing code expired or already used")))
def test_x0216_a_refused_pairing_code_is_logged_with_the_caller(monkeypatch, caplog, error):
    async def body(_request):
        return {"code": "000000"}

    def refuse(_code):
        raise error

    monkeypatch.setattr(routes_spools, "_json", body)
    monkeypatch.setattr(routes_spools.pairing, "redeem_code", refuse)
    with caplog.at_level(logging.INFO, logger="spoolwarden.api"):
        reply = asyncio.run(routes_spools.pair(_request()))
    assert reply.status_code == 401
    logged = _refusals(caplog)
    assert len(logged) == 1 and "pair" in logged[0].getMessage()
    assert "000000" not in logged[0].getMessage()             # the code itself is never logged


def test_x0216_an_unknown_token_is_logged_with_the_caller_and_never_the_token(monkeypatch, caplog):
    monkeypatch.setattr(middleware, "_verify_enterprise_token", lambda tok: (None, None, None))

    async def never(_request):
        raise AssertionError("the route must not run")

    with caplog.at_level(logging.INFO, logger="spoolwarden.api"):
        reply = asyncio.run(middleware._handle_user_auth(_request("/api/health"), never, "fake-token-1234", "/api/health"))
    assert reply.status_code == 401
    logged = _refusals(caplog)
    assert len(logged) == 1 and "/api/health" in logged[0].getMessage()
    assert "fake-token-1234" not in logged[0].getMessage()
