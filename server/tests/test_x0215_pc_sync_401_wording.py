"""RTA-X0215: a PC Sync route asked without a token answers in words for a PC (pair this PC: the Hub's pairing link,
then `spoolwarden-sync pair`), not "pair this phone". Wording only: the status (401), the `error` value and the
body's keys stay, every other route keeps its words, and a refused service account token keeps its exact answer."""
from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden.api import middleware

PHONE = "pair this phone with the server first (missing or revoked token)"  # the other routes' message
V082_BODY = b'{"error":"unauthorized","message":"invalid or revoked service account token"}'  # v0.8.2's exact body
OTHER = "/api/profiles/status"  # a route that is not a PC Sync route


@pytest.fixture(autouse=True)
def state_dirs(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(middleware, "_pc_multiuser", lambda: False)

    async def endpoint(request):
        return JSONResponse({"ok": True})

    paths = sorted(middleware._PC_SYNC_PATHS) + [OTHER]
    return TestClient(Starlette(routes=[Route(p, middleware._authed(endpoint), methods=["GET", "POST", "PUT"])
                                        for p in paths]))


@pytest.mark.parametrize("path", sorted(middleware._PC_SYNC_PATHS))
def test_pc_sync_route_without_a_token_says_pair_this_pc(client, path):
    r = client.get(path)
    assert r.status_code == 401
    body = r.json()
    assert set(body) == {"error", "message"} and body["error"] == "unauthorized"
    assert "phone" not in body["message"]
    assert "pair this PC" in body["message"] and "spoolwarden-sync pair" in body["message"]


def test_other_routes_keep_their_words(client):
    r = client.get(OTHER)
    assert r.status_code == 401 and r.json() == {"error": "unauthorized", "message": PHONE}


@pytest.mark.parametrize("path", ["/api/sync/state", OTHER])
def test_a_refused_service_account_token_keeps_its_exact_answer(client, monkeypatch, path):
    monkeypatch.setattr(middleware, "_check_service_account_token", lambda tok, ip: (None, None, "rejected"))
    r = client.get(path, headers={"Authorization": "Bearer fka_" + "x" * 40})
    assert r.status_code == 401 and r.content == V082_BODY
