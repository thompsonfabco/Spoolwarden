"""RTA-X0176 (server half) against PostgreSQL: a revoked `fka_` service account token is answered 401 with
`code: token_invalid`; the same account's refusal for a route its role does not allow (403 `forbidden`) carries no
such code."""
from __future__ import annotations

import enterprise_seal
import pytest
from starlette.testclient import TestClient

from spoolwarden import config, pairing, helper as setup_helper
from spoolwarden.api import create_app
from spoolwarden.enterprise import policy, service_accounts
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.inventory_client import InventoryClient


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    yield tmp_path
    helper_client.set_transport(None)


def test_revoked_token_says_token_invalid_and_a_role_refusal_does_not():
    sm = InventoryClient("http://127.0.0.1:9")    # never reached: both answers come before any inventory call
    pol = policy.load_policy()
    pol["toggles"]["rbac"] = True
    policy.save_policy(pol)
    tok, sa = service_accounts.create_service_account("ro-bot", "viewer", expires_in_days=30, created_by="cli")
    c = TestClient(create_app(sm=sm))
    denied = c.patch("/api/spools/1", headers={"Authorization": f"Bearer {tok}"}, json={"remaining_weight": 500})
    assert denied.status_code == 403 and denied.json()["error"] == "forbidden" and "code" not in denied.json()
    service_accounts.revoke_service_account(sa["id"])
    gone = c.get("/api/spools", headers={"Authorization": f"Bearer {tok}"})
    assert gone.status_code == 401
    assert gone.json()["error"] == "unauthorized" and gone.json()["code"] == "token_invalid"
