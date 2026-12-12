"""Server wave 3, auth group: switching MFA off takes the proofs the helper takes; the code is optional, as in the
page's dialog (RTA-X0313)."""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from test_enterprise_surfaces_api_hub import _build_app, _fake_store, _make_pub_policy, _make_session_dict

from spoolwarden import setup_page
from spoolwarden.enterprise.auth import signin


@pytest.fixture
def disable(monkeypatch):
    app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(_make_pub_policy()))
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: _make_session_dict())
    monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy",
                        lambda *a, **kw: {"toggles": {"multiuser_login": True, "rbac": True}, "network": {}})
    monkeypatch.setattr(signin, "step_up_requirement", lambda *a, **kw: None)
    monkeypatch.setattr("spoolwarden.enterprise.users.list_credentials",
                        lambda uid, **kw: [{"id": "cr_1111222233334444"}])
    revoked = []   # (user id, credential id, proof) of each revocation the route asked for
    monkeypatch.setattr(signin, "revoke_credential", lambda p, uid, cid, proof, ctx: revoked.append((uid, cid, proof)))
    client = TestClient(app)
    client.cookies.set(setup_page.sessions.SESSION_COOKIE, "fks_admin")

    def post(body):
        return client.post("/auth/mfa/disable", json=body), revoked
    yield post
    client.close()


def test_x0313_the_password_alone_reaches_the_helper(disable):
    r, revoked = disable({"password": "pw"})
    assert r.status_code == 200, r.text
    proof = revoked[-1][2]
    assert proof.get("password") == "pw" and "code" not in proof


def test_x0313_no_proof_leaves_the_decision_to_the_helper(disable):
    r, revoked = disable({})
    assert r.status_code == 200, r.text
    assert set(revoked[-1][2]) == {"enterprise_session"}


def test_x0313_a_code_is_still_passed_on(disable):
    r, revoked = disable({"code": "123456", "password": "pw"})
    assert r.status_code == 200, r.text
    assert revoked[-1][2]["code"] == "123456"
