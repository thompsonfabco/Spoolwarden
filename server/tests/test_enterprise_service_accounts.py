"""Tests for enterprise service accounts (`fka_` tokens), CIDR/expiry/revocation, setup routes, and API RBAC."""
from __future__ import annotations

import hashlib

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, pairing, helper as setup_helper, setup_page
from spoolwarden.api import create_app
from spoolwarden.enterprise import policy, rbac, service_accounts, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.inventory_client import InventoryClient


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    """Isolate config/state/opt dirs, attach PG store, speed up scrypt, and enable enterprise."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    yield tmp_path
    helper_client.set_transport(None)


@pytest.fixture
def sm(spoolman_url):
    s = InventoryClient(spoolman_url)
    s.ensure_fields()
    return s


# ---------------------------------------------------------------------------
# 1. Service account storage, hashing, expiry, revocation, CIDR allowlist
# ---------------------------------------------------------------------------


def test_create_list_verify_expiry_revoke_and_cidr(enterprise_env, pg_role_conn):
    raw_tok, pub = service_accounts.create_service_account(
        "ci-runner",
        "operator",
        expires_in_days=30,
        allowed_cidrs=["10.20.0.0/16"],
        created_by="cli",
    )
    assert raw_tok.startswith("fka_")
    assert pub["id"].startswith("sa_")
    assert pub["name"] == "ci-runner"
    assert pub["role"] == "operator"
    assert "token_hash" not in pub

    # PostgreSQL stores sha256 of the presented SHA-256 digest (never the raw token, nor the digest the kit
    # presents), and zero XML file exists
    expected_digest = hashlib.sha256(hashlib.sha256(raw_tok.encode("utf-8")).digest()).digest()
    with pg_role_conn("sw_owner") as conn:
        row = conn.execute(
            "SELECT token_hash FROM identity.service_account WHERE id = %s",
            (pub["id"],),
        ).fetchone()
    assert row is not None and bytes(row[0]) == expected_digest
    assert not (enterprise_env / "etc" / "enterprise" / "service_accounts.xml").exists()

    # list_service_accounts omits token_hash
    listed = service_accounts.list_service_accounts()
    assert len(listed) == 1
    assert listed[0]["id"] == pub["id"]
    assert "token_hash" not in listed[0]

    # CIDR allowlist: allowed IP succeeds and updates last_used_at
    ident = service_accounts.verify_token(raw_tok, client_ip="10.20.5.42")
    assert ident == {          # ctx.begin_service_account hands back only the id and the role: the id is the name
        "id": pub["id"],
        "name": pub["id"],
        "role": "operator",
        "type": "service",
    }
    assert service_accounts.list_service_accounts()[0]["last_used_at"] != ""

    # CIDR allowlist: disallowed IP or missing IP rejected
    assert service_accounts.verify_token(raw_tok, client_ip="192.168.1.50") is None
    assert service_accounts.verify_token(raw_tok, client_ip="") is None

    # Expired token rejected by PostgreSQL ctx.begin_service_account
    with pg_role_conn("sw_owner") as conn:
        conn.execute(
            "UPDATE identity.service_account SET expires_at = now() - interval '1 hour' WHERE id = %s",
            (pub["id"],),
        )
        conn.commit()
    assert service_accounts.verify_token(raw_tok, client_ip="10.20.5.42") is None

    # Restore future expiry, then revoke -> rejected
    with pg_role_conn("sw_owner") as conn:
        conn.execute(
            "UPDATE identity.service_account SET expires_at = now() + interval '30 days' WHERE id = %s",
            (pub["id"],),
        )
        conn.commit()
    assert service_accounts.revoke_service_account(pub["id"]) is True
    assert service_accounts.verify_token(raw_tok, client_ip="10.20.5.42") is None


# ---------------------------------------------------------------------------
# 2. Setup routes (/enterprise/service-accounts) & privilege-escalation block
# ---------------------------------------------------------------------------


def test_setup_service_accounts_routes_and_privilege_escalation_block():
    assert rbac.is_subset_of("viewer", "operator") is True
    assert rbac.is_subset_of("administrator", "operator") is False

    users.create_user("sa_admin", "administrator", password="admin-password-123")
    rbac.create_role("sa_manager", "SA Manager", sections={"spools": rbac.RO}, functions={"enterprise.users": rbac.RW})
    users.create_user("sa_mgr", "sa_manager", password="manager-password-123")

    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = True
    pol["toggles"]["rbac"] = True
    pol["toggles"]["local_accounts"] = True
    policy.save_policy(pol)

    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    c = TestClient(
        Starlette(routes=page.routes()),
        client=("127.0.0.1", 1234),
        base_url="https://workshop-hub:8710",
    )
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    # Custom role with enterprise.users cannot escalate to administrator
    mgr_tok, _ = enterprise_seal.seal_local_browser_session("sa_mgr", "manager-password-123")
    c.cookies.set("__Host-fk_session", mgr_tok)
    esc = c.post(
        "/setup/api/enterprise/service-accounts",
        headers=origin_hdr,
        json={"name": "escalated", "role": "administrator", "expires_days": 30},
    )
    assert esc.status_code == 403
    assert "higher permissions" in esc.json()["error"] or "forbidden" in esc.json()["error"]

    # Administrator with sealed session can create, list, and revoke
    admin_tok, _ = enterprise_seal.seal_local_browser_session("sa_admin", "admin-password-123")
    c.cookies.set("__Host-fk_session", admin_tok)

    created = c.post(
        "/setup/api/enterprise/service-accounts",
        headers=origin_hdr,
        json={"name": "grafana-ro", "role": "viewer", "expires_days": 60},
    )
    assert created.status_code == 200, created.text
    c_body = created.json()
    assert c_body["ok"] is True
    assert c_body["token"].startswith("fka_")
    sa_id = c_body["service_account"]["id"]

    listed = c.get("/setup/api/enterprise/service-accounts")
    assert listed.status_code == 200
    assert any(a["id"] == sa_id for a in listed.json()["service_accounts"])

    revoked = c.post(f"/setup/api/enterprise/service-accounts/{sa_id}/revoke", headers=origin_hdr, json={})
    assert revoked.status_code == 200
    assert revoked.json()["ok"] is True
    assert service_accounts.list_service_accounts()[0]["active"] is False


# ---------------------------------------------------------------------------
# 3. api.py _authed() accepts fka_ token and enforces RBAC
# ---------------------------------------------------------------------------


def test_api_authed_accepts_fka_token_and_enforces_rbac(sm):
    pol = policy.load_policy()
    pol["toggles"]["rbac"] = True
    policy.save_policy(pol)

    viewer_tok, _ = service_accounts.create_service_account("ro-bot", "viewer", expires_in_days=30, created_by="cli")
    op_tok, op_sa = service_accounts.create_service_account("op-bot", "operator", expires_in_days=30, created_by="cli")

    c = TestClient(create_app(sm=sm))

    # Viewer fka_ token can GET /api/spools (200)
    r_get = c.get("/api/spools", headers={"Authorization": f"Bearer {viewer_tok}"})
    assert r_get.status_code == 200

    # Viewer fka_ token is denied PATCH /api/spools/1 (403)
    r_patch_denied = c.patch(
        "/api/spools/1",
        headers={"Authorization": f"Bearer {viewer_tok}"},
        json={"remaining_weight": 500},
    )
    assert r_patch_denied.status_code == 403
    assert r_patch_denied.json()["error"] == "forbidden"

    # Operator fka_ token is allowed past RBAC on PATCH /api/spools/1 (not 401/403)
    r_patch_op = c.patch(
        "/api/spools/1",
        headers={"Authorization": f"Bearer {op_tok}"},
        json={"remaining_weight": 500},
    )
    assert r_patch_op.status_code not in (401, 403)

    # Revoked fka_ token returns 401
    service_accounts.revoke_service_account(op_sa["id"])
    r_revoked = c.get("/api/spools", headers={"Authorization": f"Bearer {op_tok}"})
    assert r_revoked.status_code == 401
