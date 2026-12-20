"""The Hub status route says unknown, never false, for what the database did not tell it."""
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, helper, setup_page
from spoolwarden.enterprise import policy, sessions
from spoolwarden.plugins.print_management import hub_api
from test_enterprise_pg_ctx_catalog_grants import _seed_role
from test_print_management_ownership import _login

_DRAINING = {  # A minimal drain status for the route, so the test needs no installed policy.
    "state": "DRAINING", "profile": "manual_core", "capabilities": ["core"], "family_modules": [],
}


def test_user_without_queue_or_fleet_rights_gets_unknown_admission(pg_store, pg_role_conn, monkeypatch):
    with pg_store["helper"].write.helper() as tx:
        pol = policy.load_policy(tx=tx, apply_break_glass=False)
        pol["toggles"].update(multiuser_login=True, local_accounts=True, rbac=False, setup_code_fallback=False)
        policy.save_policy(pol, tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_role(cur, "analytics-only", {"production.analytics__view": 1})
        _seed_role(cur, "queue-reader", {"production.jobs__view": 1})
        _, analytics = _login(cur, "analytics-user", "analytics-only")
        _, queue = _login(cur, "queue-user", "queue-reader")
    owner.execute("UPDATE production.control SET admission_open=false, recovery_hold=false")
    config.save({"modules": {"server": True, "enterprise": True, "print_management": True}})
    monkeypatch.setattr(hub_api.service, "status", lambda: dict(_DRAINING))
    page = setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"})
    with TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234),
                    base_url="https://workshop-hub:8710") as browser:
        path = "/setup/api/production/status"
        browser.cookies.set(sessions.SESSION_COOKIE, queue)
        seen = browser.get(path)
        assert seen.status_code == 200, seen.text
        assert seen.json()["admission_open"] is False and seen.json()["recovery_hold"] is False
        # An analytics-only user is refused by the route itself, so the page shows "unavailable", not a closure.
        browser.cookies.set(sessions.SESSION_COOKIE, analytics)
        assert browser.get(path).status_code == 403
        # When the database function returns NULL for a session (it does for any caller without queue or fleet rights),
        # the route must say unknown rather than fill in false.
        monkeypatch.setattr(hub_api.production_jobs, "drain_summary", lambda tx: None)
        browser.cookies.set(sessions.SESSION_COOKIE, queue)
        blind = browser.get(path)
        assert blind.status_code == 200, blind.text
        assert blind.json()["draining"] is True
        assert blind.json()["admission_open"] is None and blind.json()["recovery_hold"] is None
