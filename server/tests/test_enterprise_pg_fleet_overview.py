"""Exercise the mounted fleet reader, its underlying barriers and enrollment-generation changes."""
from time import time

from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, helper, setup_page
from spoolwarden.api import create_app
from spoolwarden.enterprise import policy, sessions
from spoolwarden.enterprise.store.repos import production_gateway_status, production_runs
from spoolwarden.plugins.print_management.fleet import Observation
from test_enterprise_pg_ctx_catalog_grants import _seed_role
from test_print_management_ownership import _login


def test_scoped_fleet_paging_status_and_runs(pg_store, pg_role_conn):
    with pg_store["helper"].write.helper() as tx:
        pol = policy.load_policy(tx=tx, apply_break_glass=False)
        pol["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True, setup_code_fallback=False)
        policy.save_policy(pol, tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_role(cur, "fleet-only", {"production.fleet__view": 1})
        _seed_role(cur, "old-printer", {"printers.manage": 2})
        uid, raw = _login(cur, "fleet-owner", "viewer")
        other_id, other = _login(cur, "second-fleet", "fleet-only")
        _, denied = _login(cur, "legacy-fleet", "old-printer")
    start = int(time()) - 5
    for pid, who in (("alpha", uid), ("beta", uid), ("hidden", other_id)):
        owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision) "
                      "VALUES (%s,%s,1,1)", (pid, who))
    # All three printers were already enrolled when the first historical fixture report arrived.
    owner.execute("UPDATE production.endpoint_target_revision SET changed_at=now()-interval '1 hour' WHERE kind='physical'")
    with pg_store["service"].write.task("production_ingest") as tx:
        targets = production_runs.targets(tx, "")
        original = production_gateway_status.enrollments(tx, [pid for pid, _, _ in targets])
        for pid, gen, epoch in targets:
            for i, state in enumerate(("idle", "printing")):
                connectivity = "unsupported" if pid == "beta" else "online"
                sample = Observation("klipper", gen, i, start+i, start+i, connectivity, state, None, (), session="live")
                production_runs.record(tx, pid, epoch, "collector", sample, [], original[pid][0])
    config.save({"modules": {"server": True, "enterprise": True, "print_management": True}})
    with TestClient(create_app(sm=object(), printers=object())) as client:
        url = "/api/production/v1/fleet"
        def get(token, suffix=""):
            return client.get(url+suffix, headers={"Authorization": "Bearer "+token})

        assert get(denied).status_code == 403
        assert get(raw, "/hidden").status_code == get(raw, "/absent").status_code == 404
        page = get(raw, "?limit=1")
        assert page.status_code == 200, page.text
        assert "no-store" in page.headers["Cache-Control"]
        first = page.json()
        assert [p["id"] for p in first["printers"]] == ["alpha"] and first["more"]
        assert get(raw, "?limit=1&offset=1").json()["printers"][0]["id"] == "beta"
        assert [p["id"] for p in get(raw, "?status=unsupported").json()["printers"]] == ["beta"]
        assert get(raw, "?limit=101").status_code == 422
        detail = get(raw, "/alpha").json()
        assert detail["execution"] == "printing" and detail["readiness"] == "unconfirmed"
        assert len(detail["runs"]) == 1 and detail["runs"][0]["state"] == "printing"
        assert "runs" not in get(other, "/hidden").json()
        owner.execute("UPDATE production.observation_checkpoint SET last_report=now()-interval '4 minutes' "
                      "WHERE printer_id='alpha'")
        assert get(raw, "?status=stale").json()["printers"][0]["execution"] == "unknown"
        # An owner reassignment can keep the registry generation unchanged. Even a
        # newly sampled adapter cache from the previous owner cannot enter the checkpoint.
        owner.execute("UPDATE production.printer_profile SET owner_id=%s WHERE printer_id='alpha'", (other_id,))
        sampled = owner.execute("SELECT extract(epoch FROM clock_timestamp())::float8").fetchone()[0]
        cached = Observation("klipper", 1, 3, sampled, start+1, "online", "printing", 30, (), session="live")
        with pg_store["service"].write.task("production_ingest") as tx:
            current, _ = production_gateway_status.enrollments(tx, ["alpha"])["alpha"]
            production_runs.record(tx, "alpha", epoch, "collector", cached,
                                   [{"id": "foreign-meter", "at": start+1, "run": "secret"}], current)
        reassigned = get(other, "/alpha").json()
        assert reassigned["connectivity"] == "unknown" and reassigned["reported_at"] is None
        assert owner.execute("SELECT 1 FROM production.usage_receipt WHERE source_id='foreign-meter'").fetchone() is None
        owner.execute("UPDATE production.printer_profile SET owner_id=%s WHERE printer_id='alpha'", (uid,))
        returned = get(raw, "/alpha").json()
        assert returned["runs"] == [] and returned["sampled_at"] is None
        fresh = owner.execute("SELECT extract(epoch FROM clock_timestamp())::float8").fetchone()[0]
        with pg_store["service"].write.task("production_ingest") as tx:
            sample = Observation("klipper", 1, 4, fresh, fresh, "online", "idle", None, (), session="live")
            production_runs.record(tx, "alpha", epoch, "collector", sample, [], original["alpha"][0])
        assert get(raw, "/alpha").json()["sampled_at"] is None
        with pg_store["service"].write.task("production_ingest") as tx:
            current, _ = production_gateway_status.enrollments(tx, ["alpha"])["alpha"]
            production_runs.record(tx, "alpha", epoch, "collector", sample, [], current)
        assert get(raw, "/alpha").json()["execution"] == "idle"
        owner.execute("UPDATE production.printer_profile SET registry_generation=2 WHERE printer_id='alpha'")
        changed = get(raw, "/alpha").json()
        assert changed["runs"] == [] and changed["connectivity"] == "unknown"
        owner.execute("UPDATE production.control SET recovery_hold=true")
        assert get(raw, "/beta").json()["connectivity"] == "unknown"
        assert get(raw, "/alpha/profile").status_code in (403, 404, 405)
    app = Starlette(routes=setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"}).routes())
    with TestClient(app, client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710") as browser:
        path = "/setup/api/production/fleet"
        assert browser.get(path).status_code in (401, 403)
        browser.cookies.set(sessions.SESSION_COOKIE, raw)
        page = browser.get(path)
        assert page.status_code == 200, page.text
        assert {p["id"] for p in page.json()["printers"]} == {"alpha", "beta"}
        assert browser.get(path+"/hidden").status_code == 404
        browser.cookies.set(sessions.SESSION_COOKIE, denied)
        assert browser.get(path).status_code == 403


def test_rbac_off_setup_state_exposes_authenticated_role_fleet_access(pg_store, pg_role_conn):
    with pg_store["helper"].write.helper() as tx:
        pol = policy.load_policy(tx=tx, apply_break_glass=False)
        pol["toggles"].update(multiuser_login=True, local_accounts=True, rbac=False, setup_code_fallback=False)
        policy.save_policy(pol, tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _, admin = _login(cur, "fleet-admin", "administrator")
        _, operator = _login(cur, "fleet-operator", "operator")
    config.save({"modules": {"server": True, "enterprise": True, "print_management": True}})
    page = setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"})
    with TestClient(Starlette(routes=page.routes()), client=("127.0.0.1",1234),
                    base_url="https://workshop-hub:8710") as browser:
        path = "/setup/api/production/fleet"
        assert browser.get(path).status_code == 401
        assert browser.get("/setup/api/state").json()["enterprise"]["user"] is None
        browser.cookies.set(sessions.SESSION_COOKIE, admin)
        state = browser.get("/setup/api/state").json()["enterprise"]
        assert state["rbac"] is False and state["permissions"]["production.fleet.view"] >= 1
        assert state["user"]["role"] == "administrator" and state["user"]["permissions"]["production.fleet.view"] >= 1
        assert browser.get(path).status_code == 200
        browser.cookies.set(sessions.SESSION_COOKIE, operator)
        state = browser.get("/setup/api/state").json()["enterprise"]
        assert state["rbac"] is False and state["user"]["role"] == "operator"
        assert state["permissions"]["production.fleet.view"] >= 1
        assert browser.get(path).status_code == 200
