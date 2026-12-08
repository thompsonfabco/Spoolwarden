"""Manual drying activity remains conditional on the current account and nested inventory visibility."""
import uuid

import enterprise_seal
import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, helper, setup_page
from spoolwarden.enterprise import policy, rbac, sessions, users
from test_enterprise_users_sessions import enterprise_env  # noqa: F401 -- isolated PostgreSQL role authority
from test_nested_inventory_visibility import selected_workshop, upstream_workshop  # noqa: F401 -- selected transports


@pytest.mark.parametrize("selected_workshop", ["native"], indirect=True)
def test_role_and_current_nested_spool_visibility(enterprise_env, selected_workshop, monkeypatch):
    exercise_drying_visibility(selected_workshop, monkeypatch)


def exercise_drying_visibility(selected_workshop, monkeypatch):
    backend, endpoint = selected_workshop
    cfg = config.load()
    cfg.update(inventory_backend=backend, spoolman_url=endpoint)
    cfg["modules"].update(server=True, environment_monitoring=True)
    monkeypatch.setattr(config, "load", lambda: cfg.copy())
    rule = policy.load_policy()
    rule["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True, setup_code_fallback=False)
    policy.save_policy(rule)
    rbac.create_role("dryer_operator", "Drying operator", sections={"spools": rbac.RW, "analytics": rbac.RO, "system": rbac.RO})
    owner = users.create_user("dryer-owner", "dryer_operator", password="workshop-pass-12345")
    token, _ = enterprise_seal.mint_test_session(owner)
    app = Starlette(routes=setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"}).routes())
    base = "https://workshop-hub:8710"
    path = "/setup/api/environment/drying"
    with TestClient(app, base_url=base, client=("127.0.0.1", 5000)) as hub:
        hub.cookies.set(sessions.SESSION_COOKIE, token)
        hub.headers.update({"Origin": base})
        listing = hub.get(path)
        assert listing.status_code == 200, listing.text
        body = {"id": str(uuid.uuid4()), "authority": listing.json()["authority"], "action": "start",
                "temperature_kind": "unknown", "spool_ids": [1]}
        for hidden in (2, 3):
            assert hub.post(path, json={**body, "spool_ids": [1, hidden]}).status_code == 404
        started = hub.post(path, json=body)
        assert started.status_code == 200, started.text
        assert hub.get(path).json()["sessions"] == [started.json()]
        end = {**body, "action": "end", "state": "completed", "confirmed": True}
        httpx.patch(endpoint + "/api/v1/filament/1", json={"vendor_id": 2}).raise_for_status()
        assert hub.get(path).json()["total"] == 0
        reviewed = hub.get("/setup/api/environment/review", params={"authority": body["authority"], "spool_id": 1})
        assert reviewed.status_code == 404, reviewed.text
        assert hub.post(path, json=end).status_code == 404
        httpx.patch(endpoint + "/api/v1/filament/1", json={"vendor_id": 1}).raise_for_status()
        assert hub.get(path).json()["sessions"][0]["state"] == "in_progress"
        rbac.update_role("dryer_operator", sections={"spools": rbac.NA})
        # Replacing section grants re-inserts nonzero settings/analytics grants. The database ends existing sessions.
        assert sessions.validate_session(token, touch=False, process="service") is None
        assert hub.get(path).status_code == 401
        fresh, _ = enterprise_seal.mint_test_session(owner)
        hub.cookies.set(sessions.SESSION_COOKIE, fresh)
        assert sessions.validate_session(fresh, touch=False, process="service")["user_id"] == owner["id"]
        assert hub.get(path).status_code == 403
        assert hub.post(path, json=end).status_code == 403
