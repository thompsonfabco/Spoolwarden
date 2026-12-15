"""Late datastore refusals during Enterprise approval and browser consent."""

from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import datastore_mode as dm
from spoolwarden.api import routes_enterprise
from spoolwarden.enterprise import sessions
from spoolwarden.enterprise.auth import helper_client


@pytest.fixture
def refusal():
    return dm.DatastoreRefused("migrating", "private-diagnostic", mode=dm.MIGRATING)


def _assert_paused(response, refusal):
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["error"] == body["code"] == dm.REFUSAL_CODE
    assert "private-diagnostic" not in response.text
    for key in ("reason", "mode", "action"):
        assert body[key] == dm.refusal_fields(refusal)[key]


@pytest.mark.parametrize("recheck", [False, True])
def test_approval_refused_during_revocation_check(monkeypatch, refusal, recheck):
    def revoked(uid):
        assert uid == "admin"
        raise refusal

    monkeypatch.setattr(routes_enterprise, "_device_kind", lambda *args: "web")
    monkeypatch.setattr(routes_enterprise, "_auth_on", lambda request: True)
    monkeypatch.setattr(helper_client, "_TRANSPORT", lambda req: {"ok": True, "approver": True})
    monkeypatch.setattr(sessions, "sessions_revoked_at", revoked)

    async def endpoint(request):
        request.state.device = "web"
        return await routes_enterprise.auth_approver(request)

    path = "/api/auth/approver"
    client = TestClient(Starlette(routes=[Route(path, endpoint, methods=["POST"])]))
    proof = {"recheck": True, "approval": "previous"} if recheck else {"token": "session"}
    response = client.post(path, json={"user_id": "admin", "approved_at": 1, **proof})
    _assert_paused(response, refusal)
    assert "approver" not in response.json()


def test_local_consent_keeps_helper_refusal(monkeypatch, refusal):
    from spoolwarden.setup_console.enterprise import routes_auth
    from spoolwarden.setup_page.auth_gate import _store_error_json

    record = {"user": {"source": "local"}, "source_token": "session", "code_challenge": "challenge",
              "redirect_uri": "http://localhost/callback", "client_type": "client"}
    monkeypatch.setattr(routes_auth.demo, "stop", lambda: None)
    monkeypatch.setattr(routes_auth, "_consent_record", lambda *args, **kw: record)
    monkeypatch.setattr(helper_client, "_TRANSPORT", lambda req: {
        "ok": False, "status": 503, "error": "private-diagnostic", **dm.refusal_fields(refusal)})
    ctx = SimpleNamespace(page=SimpleNamespace(_client_key=lambda req: "127.0.0.1"))

    async def endpoint(request):
        try:
            return await routes_auth.consent_post(ctx, request)
        except helper_client.HelperRefused as exc:
            return _store_error_json(exc)

    path = "/auth/client-login/consent"
    client = TestClient(Starlette(routes=[Route(path, endpoint, methods=["POST"])]))
    response = client.post(path, data={"id": "pending"}, follow_redirects=False)
    _assert_paused(response, refusal)
    assert "location" not in response.headers
