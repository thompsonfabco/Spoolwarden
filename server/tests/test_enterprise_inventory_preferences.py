"""Prove personal preferences cannot reserve or replay a grant after role/session changes."""
import enterprise_seal
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, helper, setup_page
from spoolwarden.enterprise import policy, rbac, sessions, users
from test_enterprise_users_sessions import enterprise_env, sm  # noqa: F401 -- uses the real isolated PostgreSQL role/session authority


def test_personal_preferences_recheck_live_grants(enterprise_env, sm, spoolman_url):  # noqa: F811
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=spoolman_url)   # the fake answers as the built-in inventory (conftest.spoolman_url)
    cfg["modules"].update(server=True)
    config.save(cfg)
    rule = policy.load_policy()
    rule["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True, setup_code_fallback=False)
    policy.save_policy(rule)
    rbac.create_role("favorites_user", "Favorites operator", sections={"spools": rbac.RW})
    a = users.create_user("prefsone", "favorites_user", password="prefs-one-password-123")
    b = users.create_user("prefstwo", "operator", password="prefs-two-password-123")
    token_a, _ = enterprise_seal.mint_test_session(a)
    token_b, session_b = enterprise_seal.mint_test_session(b)
    vendor = sm.post("vendor", {"name": "Preferences test"})
    filament = sm.post("filament", {"vendor_id": vendor["id"], "name": "Test PLA", "material": "PLA", "weight": 1000,
                                    "diameter": 1.75, "density": 1.24})
    fid = filament["id"]
    sm.post("spool", {"filament_id": fid, "remaining_weight": 500})
    app = Starlette(routes=setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"}).routes())
    base = "https://workshop-hub:8710"
    url = "/setup/api/spools/preferences"
    headers = {"Origin": base}

    def client(token):
        hub = TestClient(app, client=("127.0.0.1", 1234), base_url=base)
        hub.cookies.set(sessions.SESSION_COOKIE, token)
        return hub

    with client(token_a) as one, client(token_b) as two:
        first = one.get(url)
        assert first.status_code == 200, first.text
        data = first.json()
        for change in ({"action": "favorite", "filament_id": fid},
                       {"action": "save_search", "name": "Mine", "query": {"filament_id": fid, "sort": "id_desc"}}):
            response = one.post(url, json={"authority": data["authority"], "revision": data["revision"], **change}, headers=headers)
            assert response.status_code == 200, response.text
            data = response.json()
        assert data["favorites"] == [fid] and "Mine" in data["searches"]
        assert two.get(url).json()["favorites"] == [] and two.get(url).json()["searches"] == {}
        query = {"authority": data["authority"], "filament_id": fid, "sort": "id_desc"}
        assert one.get("/setup/api/spools", params=query).status_code == 200
        rbac.update_role("favorites_user", sections={"spools": rbac.NA})
        assert one.get(url).status_code == 403 and one.get("/setup/api/spools", params=query).status_code == 403
        assert sessions.revoke_session(session_b["id"])
        assert two.get(url).status_code in (401, 403)
        assert two.get("/setup/api/spools", params=query).status_code in (401, 403)


def test_postgresql_growth_uses_the_real_database_and_remote_free_space_is_unknown(enterprise_env, monkeypatch):
    from spoolwarden.enterprise.store.repos import capacity
    monkeypatch.setattr(capacity.probes, "_read_database_xml", lambda: {"mode": "remote", "server": {"host": "private-host"}})
    evidence = capacity.snapshot()
    assert evidence["pg_bytes"] > 0 and evidence["pg_free"] is None
    assert len(evidence["source"]) == 64 and "private-host" not in str(evidence)
