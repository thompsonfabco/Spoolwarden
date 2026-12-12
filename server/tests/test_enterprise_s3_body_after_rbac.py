"""Server wave 3, auth group: a signed-in caller's role is checked before the page reads a request body, so the large
SAML metadata body is read only for a caller who may send it (review note on RTA-X0165)."""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from test_enterprise_surfaces_api_hub import _build_app, _fake_store, _make_pub_policy, _make_session_dict

from spoolwarden import setup_page
from spoolwarden.enterprise.auth import signin

METADATA = "/setup/api/enterprise/saml/idp-metadata"   # the route with the 640 KiB body cap


@pytest.fixture
def post_as(monkeypatch):
    reads = []   # the paths whose body the page read

    real_body = setup_page.SetupPage._body

    async def spy(self, request, *, limit=None):
        reads.append(request.scope["path"])
        return await real_body(self, request, limit=limit)

    app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
    monkeypatch.setattr(setup_page.SetupPage, "_body", spy)
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(_make_pub_policy()))
    monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy",
                        lambda *a, **kw: {"toggles": {"multiuser_login": True, "rbac": True}, "network": {}})
    monkeypatch.setattr(signin, "step_up_requirement", lambda *a, **kw: None)
    client = TestClient(app)
    client.cookies.set(setup_page.sessions.SESSION_COOKIE, "fks_x")

    def post(role, path, body):
        admin = role == "administrator"
        sess = _make_session_dict(role=role, role_admin_class=admin)
        monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: sess)
        reads.clear()
        r = client.post(path, json=body)
        return r, list(reads)
    yield post
    client.close()


def test_a_viewer_is_refused_before_the_metadata_body_is_read(post_as):
    r, reads = post_as("viewer", METADATA, {"xml": "<x/>" * 1000})
    assert r.status_code == 403
    assert reads == []


def test_a_caller_with_the_right_still_has_the_body_read(post_as):
    r, reads = post_as("administrator", METADATA, {"xml": "<x/>"})
    assert reads == [METADATA]
