"""Guarded Hub history readers paginate real PostgreSQL facts under a captured head and current user grants."""
import csv
import datetime as dt
import hashlib
import io

import enterprise_seal
import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, events, helper, setup_page
from spoolwarden.enterprise import policy, rbac, sessions, store, users
from spoolwarden.enterprise.store.repos.events import append_via_api
from spoolwarden.events import sink
from spoolwarden.inventory_identity import authority_id
import test_nested_inventory_visibility as inventory_fixture
from test_enterprise_users_sessions import enterprise_env  # noqa: F401
from test_nested_inventory_visibility import selected_workshop  # noqa: F401


@pytest.fixture(autouse=True)
def dated_stock(monkeypatch):
    records = inventory_fixture._records

    def with_birth():
        vendors, filaments, spools = records()
        for spool in spools:
            spool["registered"] = "2020-01-01T00:00:00Z"
        return vendors, filaments, spools

    monkeypatch.setattr(inventory_fixture, "_records", with_birth)


@pytest.mark.parametrize("selected_workshop", ["native"], indirect=True)
@pytest.mark.parametrize("surface", ["stock", "passport", "monthly", "passport_actor"])
def test_history_pages_follow_captured_head_and_fresh_grants(enterprise_env, selected_workshop, monkeypatch, surface):
    name, endpoint = selected_workshop
    cfg = config.load()
    cfg.update(inventory_backend=name, spoolman_url=endpoint)
    cfg["modules"].update(server=True)
    monkeypatch.setattr(config, "load", lambda: cfg.copy())
    monkeypatch.setattr(events, "_is_root", lambda: False)
    monkeypatch.setattr(sink, "_is_root", lambda: False)
    rules = policy.load_policy()
    rules["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True, setup_code_fallback=False)
    policy.save_policy(rules)
    grants = {"spools": rbac.RO, "analytics": rbac.RO}
    rbac.create_role("pagination_reader", "Scoped reader", sections=grants,
                     functions={"enterprise.audit": rbac.RO} if surface == "passport_actor" else None)
    owner = users.create_user("pagereader", "pagination_reader", password="temporary-fixture-password-123")
    token, _ = enterprise_seal.mint_test_session(owner)
    generation = authority_id(cfg)
    birth = httpx.get(endpoint + "/api/v1/spool/1").raise_for_status().json()["registered"]
    occurred = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=3)
    facts = {"spool": "1", "inventory_authority": generation, "spool_registered": birth, "printer": "P"}
    visible = {**facts, "entry": "eligible", "run": "eligible-run", "ended": occurred.isoformat(), "grams": "31"}
    db = store.get("service")
    with db.write.user(hashlib.sha256(token.encode()).digest()) as (tx, _):
        append_via_api(tx, at=occurred - dt.timedelta(seconds=1), kind="spool.loaded", severity="info",
                       subject=("spool", "1", "Selected stock"), actor=("user", "", ""), data=facts)
    with db.write.task("maintenance") as tx:
        # One journal page visible to the operational feed, wholly invisible to this reader's workshop projection.
        tx.cur.execute(
            "SELECT api.event_append(%s, 'usage.recorded', 'info', ARRAY['printer','P','Printer'], "
            "ARRAY['service','',''], NULL, NULL, ARRAY['spool','inventory_authority','spool_registered','printer','entry','ended','grams'], "
            "ARRAY['99',%s,%s,'P','private-'||i::text,%s,'111'], NULL) FROM generate_series(1,1000) i",
            (occurred, generation, birth, occurred.isoformat()))
        assert len(tx.cur.fetchall()) == 1000
        append_via_api(tx, at=occurred, kind="usage.recorded", severity="info", subject=("printer", "P", "Printer"),
                       actor=("service", "", ""), data=visible)
    base = "https://workshop-hub:8710"
    app = Starlette(routes=setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"}).routes())
    with TestClient(app, base_url=base, client=("127.0.0.1", 5000), raise_server_exceptions=False) as hub:
        hub.headers.update({"Origin": base})

        def login(proof):
            hub.cookies.clear()
            hub.cookies.set(sessions.SESSION_COOKIE, proof)

        def fetch():
            if surface == "stock":
                return hub.post("/setup/api/spools/advice/history", json={"authority": generation})
            if surface in ("passport", "passport_actor"):
                return hub.get("/setup/api/spools/1/passport", params={"authority": generation})
            return hub.get("/setup/api/analytics/report", params={"month": occurred.strftime("%Y-%m"),
                                                                  "format": "csv", "zone": "UTC", "printer": "P"})

        def count_visible(reply):
            assert reply.status_code == 200, reply.text
            assert "private-" not in reply.text
            if surface == "stock":
                return len(reply.json()["recent"])
            if surface in ("passport", "passport_actor"):
                return sum(row["kind"] == "usage.recorded" and not row["undone"] for row in reply.json()["events"])
            return sum("eligible-run" in row for row in csv.reader(io.StringIO(reply.text)))

        def reverse():
            with db.write.task("maintenance") as tx:
                append_via_api(tx, at=dt.datetime.now(dt.timezone.utc), kind="usage.undone", severity="info",
                               subject=("printer", "P", "Printer"), actor=("service", "", ""), data=visible)

        def during_page(action, *, last_visible=False):
            pages = []
            project = events.PgEventStore.workshop_rows

            def after_page(self, rows, audit, high, **scope):
                visible_rows = project(self, rows, audit, high, **scope)
                if rows and rows[0]["kind"] == "usage.recorded":
                    pages.append((len(rows), len(visible_rows), high))
                    if len(pages) == 1:
                        assert len(rows) == 1000 and not visible_rows
                        if not last_visible:
                            action()
                    elif last_visible and visible_rows:
                        action()
                return visible_rows

            with monkeypatch.context() as patch:
                patch.setattr(events.PgEventStore, "workshop_rows", after_page)
                reply = fetch()
            assert pages, surface
            return reply, pages

        login(token)
        if surface == "passport_actor":
            def checkout_actors(reply):
                assert count_visible(reply) == 1
                return [row["actor"] for row in reply.json()["events"] if row["kind"] == "spool.loaded"]

            def audit_level(level):
                rbac.update_role("pagination_reader", functions={"enterprise.audit": level})

            assert checkout_actors(fetch()) == [owner["id"]]
            denied, applied = during_page(lambda: audit_level(rbac.NA), last_visible=True)
            assert applied[-1][1] > 0 and denied.status_code == 403, denied.text
            assert owner["id"] not in denied.text
            assert sessions.validate_session(token, touch=False, process="service") is not None
            redacted = fetch()
            assert checkout_actors(redacted) == [None]
            assert all(row["actor"] is None for row in redacted.json()["events"])
            audit_level(rbac.RO)
            assert sessions.validate_session(token, touch=False, process="service") is None
            assert fetch().status_code == 401
            login(enterprise_seal.mint_test_session(owner)[0])
            assert checkout_actors(fetch()) == [owner["id"]]
            return

        before, pages = during_page(reverse)
        assert count_visible(before) == 1
        assert len(pages) == 2 and pages[1][1] == 1 and pages[0][2] == pages[1][2]
        assert count_visible(fetch()) == 0
        with db.write.task("maintenance") as tx:
            append_via_api(tx, at=dt.datetime.now(dt.timezone.utc), kind="usage.recorded", severity="info",
                           subject=("printer", "P", "Printer"), actor=("service", "", ""),
                           data={**visible, "entry": "eligible-again"})
        assert count_visible(fetch()) == 1
        expired, applied = during_page(lambda: sessions.revoke_user_sessions(owner["id"]), last_visible=True)
        assert applied[-1][1] > 0  # The final page already held authorized data when the session ended.
        assert expired.status_code in (401, 403), (surface, expired.status_code, expired.text)
        assert "eligible" not in expired.text and "private-" not in expired.text
        assert sessions.validate_session(token, touch=False, process="service") is None
        assert fetch().status_code == 401
        fresh, _ = enterprise_seal.mint_test_session(owner)
        login(fresh)
        assert count_visible(fetch()) == 1
        denied, _ = during_page(lambda: rbac.update_role("pagination_reader",
                                                          sections={"spools": rbac.NA, "analytics": rbac.NA}))
        assert denied.status_code == 403, (surface, denied.status_code, denied.text)
        assert "eligible" not in denied.text and "private-" not in denied.text
        # Removing both positive grants is a pure demotion; it does not trigger a grant rise.
        assert sessions.validate_session(fresh, touch=False, process="service") is not None
        assert fetch().status_code == 403
        login(enterprise_seal.mint_test_session(owner)[0])
        assert fetch().status_code == 403
