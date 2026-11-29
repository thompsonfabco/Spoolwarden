"""Tests for enterprise service accounts (`fka_` tokens), CIDR/expiry/revocation, setup routes, and API RBAC."""
from __future__ import annotations

import datetime as dt
import hashlib

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from filament_kit import config, pairing, setup_page
from filament_kit.api import create_app
from filament_kit.enterprise import policy, rbac, service_accounts, sessions, users
from filament_kit.spoolman import Spoolman


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    """Isolate config/state/opt dirs, speed up scrypt, and enable the enterprise module."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})


@pytest.fixture
def sm(spoolman_url):
    s = Spoolman(spoolman_url)
    s.ensure_fields()
    return s


# ---------------------------------------------------------------------------
# 1. Service account storage, hashing, expiry, revocation, CIDR allowlist
# ---------------------------------------------------------------------------


def test_create_list_verify_expiry_revoke_and_cidr(monkeypatch):
    raw_tok, pub = service_accounts.create_service_account(
        "ci-runner",
        "operator",
        expires_in_days=30,
        allowed_cidrs=["10.20.0.0/16"],
        created_by="admin",
    )
    assert raw_tok.startswith("fka_")
    assert pub["id"].startswith("sa_")
    assert pub["name"] == "ci-runner"
    assert pub["role"] == "operator"
    assert "token_hash" not in pub

    # XML stores SHA-256 hash, never raw token
    xml_text = service_accounts._accounts_path().read_text(encoding="utf-8")
    expected_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
    assert raw_tok not in xml_text
    assert expected_hash in xml_text

    # list_service_accounts omits token_hash
    listed = service_accounts.list_service_accounts()
    assert len(listed) == 1
    assert listed[0]["id"] == pub["id"]
    assert "token_hash" not in listed[0]

    # CIDR allowlist: allowed IP succeeds and updates last_used_at
    ident = service_accounts.verify_token(raw_tok, client_ip="10.20.5.42")
    assert ident == {
        "id": pub["id"],
        "name": "ci-runner",
        "role": "operator",
        "type": "service",
    }
    assert service_accounts.list_service_accounts()[0]["last_used_at"] != ""

    # CIDR allowlist: disallowed IP or missing IP rejected
    assert service_accounts.verify_token(raw_tok, client_ip="192.168.1.50") is None
    assert service_accounts.verify_token(raw_tok, client_ip="") is None

    # Expired token rejected
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=31)
    with monkeypatch.context() as mp:
        mp.setattr(service_accounts, "_now_utc", lambda: future)
        assert service_accounts.verify_token(raw_tok, client_ip="10.20.5.42") is None

    # Revoke -> rejected
    assert service_accounts.revoke_service_account(pub["id"]) is True
    assert service_accounts.verify_token(raw_tok, client_ip="10.20.5.42") is None


# ---------------------------------------------------------------------------
# 2. Setup routes (/enterprise/service-accounts) & privilege-escalation block
# ---------------------------------------------------------------------------


def test_setup_service_accounts_routes_and_privilege_escalation_block():
    assert rbac.is_subset_of("viewer", "operator") is True
    assert rbac.is_subset_of("administrator", "operator") is False

    admin = users.create_user("sa_admin", "administrator", password="admin-password-123")
    rbac.create_role("sa_manager", "SA Manager", sections={"enterprise": rbac.RW}, functions={"enterprise.users": rbac.RW})
    mgr = users.create_user("sa_mgr", "sa_manager", password="manager-password-123")

    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = True
    pol["toggles"]["rbac"] = True
    policy.save_policy(pol)

    class _FakeHelper:
        def __call__(self, req: dict) -> dict:
            op_name = req.get("op")
            if op_name == "enterprise_auth_me":
                sess = sessions.validate_session(req["token"])
                if sess is None:
                    return {"authenticated": False, "user": None}
                return {"authenticated": True, "user": {"id": sess["user_id"], "username": sess["username"], "role": sess["role"]}}
            if op_name == "enterprise_service_account_op":
                action = req.get("action")
                if action == "list":
                    return {"ok": True, "service_accounts": service_accounts.list_service_accounts()}
                if action == "create":
                    days = int(req.get("expires_days") or 90)
                    tok, acc = service_accounts.create_service_account(
                        req["name"],
                        req["role"],
                        expires_in_days=days,
                    )
                    return {"ok": True, "token": tok, "service_account": acc}
                if action == "revoke":
                    service_accounts.revoke_service_account(req["sa_id"])
                    return {"ok": True}
            return {"ok": True}

    page = setup_page.SetupPage(helper=_FakeHelper(), hosts=lambda: {"workshop-hub"})
    c = TestClient(
        Starlette(routes=page.routes()),
        client=("127.0.0.1", 1234),
        base_url="https://workshop-hub:8710",
    )
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    # Custom role with enterprise.users cannot escalate to administrator
    mgr_tok, _ = sessions.create_session(mgr, kind="browser", auth_method="local")
    c.cookies.set("__Host-fk_session", mgr_tok)
    esc = c.post(
        "/setup/api/enterprise/service-accounts",
        headers=origin_hdr,
        json={"name": "escalated", "role": "administrator", "expires_days": 30},
    )
    assert esc.status_code == 403
    assert "higher permissions" in esc.json()["error"]

    # Administrator can create, list, and revoke
    admin_tok, _ = sessions.create_session(admin, kind="browser", auth_method="local")
    c.cookies.set("__Host-fk_session", admin_tok)

    created = c.post(
        "/setup/api/enterprise/service-accounts",
        headers=origin_hdr,
        json={"name": "grafana-ro", "role": "viewer", "expires_days": 60},
    )
    assert created.status_code == 200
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

    viewer_tok, _ = service_accounts.create_service_account("ro-bot", "viewer", expires_in_days=30)
    op_tok, op_sa = service_accounts.create_service_account("op-bot", "operator", expires_in_days=30)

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
