"""Tests for enterprise SCIM 2.0 Bearer auth, user/group provisioning, and route gating."""
from __future__ import annotations

import hashlib

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, pairing, helper as setup_helper, setup_page
from spoolwarden.enterprise import policy, scim, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.scim import ScimError
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import federation as fed_repos


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    yield tmp_path
    helper_client.set_transport(None)


def _set_scim_token(raw: str | None) -> None:
    st = get_store("helper")
    assert st.write is not None
    digest = hashlib.sha256(raw.encode("utf-8")).digest() if raw is not None else None
    with st.write.helper() as tx:
        fed_repos.scim_token_set_hash(tx, digest)


# ---------------------------------------------------------------------------
# 1. Constant-time Bearer token validation
# ---------------------------------------------------------------------------


def test_authenticate_scim_bearer_validation():
    # Unset scim_token -> always False
    assert scim.authenticate_scim("") is False
    assert scim.authenticate_scim("Bearer some-token") is False

    _set_scim_token("scim-secret-xyz")
    assert scim.authenticate_scim("") is False
    assert scim.authenticate_scim("Basic c2NpbTp0b2tlbg==") is False
    assert scim.authenticate_scim("Bearer") is False
    assert scim.authenticate_scim("Bearer wrong-token") is False
    assert scim.authenticate_scim("Bearer scim-secret-xyz") is True
    assert scim.authenticate_scim("bearer scim-secret-xyz") is True


# ---------------------------------------------------------------------------
# 2. User & Group provisioning + PatchOp deactivation session revocation
# ---------------------------------------------------------------------------


def test_scim_user_crud_patchop_revokes_sessions_and_groups():
    # Create
    created = scim.create_user_from_scim(
        {
            "schemas": [scim.SCIM_USER_SCHEMA],
            "externalId": "ext-101",
            "userName": "carol",
            "displayName": "Carol Ops",
            "emails": [{"value": "carol@example.com", "primary": True}],
            "roles": [{"value": "operator"}],
            "active": True,
        }
    )
    uid = created["id"]
    assert uid.startswith("usr_")
    assert created["userName"] == "carol"
    assert created["externalId"] == "ext-101"
    assert created["displayName"] == "Carol Ops"
    assert created["emails"] == [{"value": "carol@example.com", "primary": True}]
    assert created["active"] is True
    assert created["roles"][0]["value"] == "operator"

    with pytest.raises(ScimError, match="userName"):
        scim.create_user_from_scim({"displayName": "No Username"})
    with pytest.raises(ScimError, match="Unknown role"):
        scim.create_user_from_scim({"userName": "badrole", "roles": [{"value": "nonexistent_role"}]})

    # List & Get
    listed = scim.list_users_response(start_index=1, count=10)
    assert listed["schemas"] == [scim.SCIM_LIST_SCHEMA]
    assert listed["totalResults"] == 1
    assert listed["Resources"][0]["id"] == uid

    fetched = scim.get_user_response(uid)
    assert fetched is not None
    assert fetched["userName"] == "carol"
    assert scim.get_user_response("usr_missing") is None

    # Groups reflect RBAC roles and members
    groups = scim.list_groups_response()
    assert groups["schemas"] == [scim.SCIM_LIST_SCHEMA]
    op_group = next(g for g in groups["Resources"] if g["id"] == "operator")
    assert {"value": uid, "display": "carol"} in op_group["members"]

    # Create active user session, then deactivate via SCIM PatchOp -> session revoked immediately
    raw_tok, _ = enterprise_seal.mint_test_session(users.get_user(uid), kind="browser", auth_method="saml")
    assert sessions.validate_session(raw_tok) is not None

    patched = scim.patch_user_from_scim(
        uid,
        {
            "schemas": [scim.SCIM_PATCH_SCHEMA],
            "Operations": [
                {"op": "replace", "path": "active", "value": False},
                {"op": "replace", "path": "displayName", "value": "Carol Inactive"},
            ],
        },
    )
    assert patched is not None
    assert patched["active"] is False
    assert patched["displayName"] == "Carol Inactive"
    assert sessions.validate_session(raw_tok) is None

    # Delete
    assert scim.delete_user_from_scim(uid) is True
    assert scim.delete_user_from_scim(uid) is False
    assert scim.get_user_response(uid) is None


# ---------------------------------------------------------------------------
# 3. HTTP routes gated by scim_enabled toggle
# ---------------------------------------------------------------------------


def test_scim_http_routes_gated_by_scim_enabled_toggle():
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    client = TestClient(
        Starlette(routes=page.routes()),
        client=("127.0.0.1", 1234),
        base_url="https://workshop-hub:8710",
    )

    # Disabled by default -> 404 on all SCIM endpoints
    for method, path in (
        ("GET", "/scim/v2/Users"),
        ("POST", "/scim/v2/Users"),
        ("GET", "/scim/v2/Users/usr_1"),
        ("PATCH", "/scim/v2/Users/usr_1"),
        ("DELETE", "/scim/v2/Users/usr_1"),
        ("GET", "/scim/v2/Groups"),
    ):
        resp = client.request(method, path)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "SCIM is disabled"

    # Enabled, but missing/wrong Bearer token -> 401 Unauthorized
    pol = policy.load_policy()
    pol["toggles"]["scim_enabled"] = True
    policy.save_policy(pol)
    _set_scim_token("valid-scim-token")

    for method, path in (
        ("GET", "/scim/v2/Users"),
        ("GET", "/scim/v2/Users/usr_1"),
        ("GET", "/scim/v2/Groups"),
    ):
        r_no_auth = client.request(method, path)
        assert r_no_auth.status_code == 401
        assert r_no_auth.headers.get("www-authenticate") == "Bearer"

        r_bad_auth = client.request(method, path, headers={"Authorization": "Bearer wrong"})
        assert r_bad_auth.status_code == 401
