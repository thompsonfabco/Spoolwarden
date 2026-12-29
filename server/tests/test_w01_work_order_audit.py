"""Work-order mutations and their chained success audit share a PostgreSQL transaction."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, event_sink, events, helper, setup_page
from spoolwarden.api import create_app
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store.tx import Tx
from spoolwarden.plugins.print_management import service
from test_enterprise_pg_ctx_catalog_grants import _seed_role
from test_print_management_ownership import _login
from test_print_management_queue_api import _call


@pytest.fixture(params=["api", "setup"])
def site(request, pg_store, pg_role_conn, monkeypatch):
    with pg_store["helper"].write.helper() as tx:
        pol = policy.load_policy(tx=tx, apply_break_glass=False)
        pol["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True, setup_code_fallback=False)
        policy.save_policy(pol, tx=tx)
    db = pg_role_conn("sw_owner", autocommit=True)
    with db.transaction(), db.cursor() as cur:
        uid, token = _login(cur, "order-owner", "operator")
        _, other = _login(cur, "order-other", "operator")
        viewer_id, viewer = _login(cur, "order-viewer", "viewer")
        _seed_role(cur, "order-manager", {"production.jobs__manage": 2, "production.jobs__manage_all": 2,
                                         "production.jobs__view": 1})
        manager_id, manager = _login(cur, "order-supervisor", "order-manager")
    cfg = {"modules": {"server": True, "enterprise": True, "print_management": True},
           "print_management": {"profile": "manual_assignment_analytics"}}
    config.save(cfg)
    (config.paths().etc / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(cfg))
    browser = request.param == "setup"
    if browser:
        page = setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"})
        app = Starlette(routes=page.routes())
    else:
        app = create_app(sm=object(), printers=object())
    with TestClient(app, client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710") as client:
        monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink(events.PgEventStore()))

        def call(body, order=None, who=token):
            path = "work-orders" if order is None else "work-orders/" + order
            method = "POST" if order is None else "PATCH"
            if browser:
                return _call(client, who, method, path, json=body)
            return client.request(method, "/api/production/v1/" + path, json=body,
                                  headers={"Authorization": "Bearer " + who})

        yield SimpleNamespace(db=db, call=call, browser=browser, uid=uid, token=token, other=other,
                              viewer=viewer, viewer_id=viewer_id, manager=manager, manager_id=manager_id,
                              body={"title": "private-title", "customer_ref": "private-ref", "requested_quantity": 3})


def _head(db):
    return db.execute("SELECT last_id, chain_hash FROM audit.chain_head WHERE singleton").fetchone()


def _create(site):
    response = site.call(site.body)
    assert response.status_code == 200, response.text
    assert response.json()["revision"] == 1
    return response.json()["work_order_id"]


def _assert_event(site, before, order, revision, fields, actor=None):
    rows = site.db.execute(
        "SELECT id, kind, security, subject_type, actor_type, actor_id, value_names, value_values, "
        "prev_hash, hash, subject_name, actor_name, subject_id FROM audit.event "
        "WHERE id>%s AND (subject_id=%s OR kind='settings.changed') ORDER BY id",
        (before[0], order),
    ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row[-1] == order
    assert row[1:6] == ("settings.changed", True, "hub", "user", actor or site.uid)
    data = dict(zip(row[6], row[7], strict=True))
    assert data["group"] == "production.work_order." + ("create" if revision == 1 else "update")
    assert data["changes"] == f"revision={revision}"
    assert fields <= set(data["names"].split(","))
    for private in ("private-title", "private-ref", "private-renamed", site.token, site.manager):
        assert private not in str(row)
    assert row[8] == before[1] and row[9] != before[1]
    assert _head(site.db) == (row[0], row[9])


def test_work_order_success_chain(site):
    before = _head(site.db)
    order = _create(site)
    _assert_event(site, before, order, 1, {"title", "requested_quantity"})
    for revision, patch in enumerate((
        {"priority": 79},
        {"title": "private-renamed", "state": "held", "requested_quantity": 4,
         "routing_policy": "recommend", "due_at": "2030-01-01T12:00:00Z"},
    ), start=1):
        before = _head(site.db)
        response = site.call({"revision": revision, **patch}, order)
        assert response.status_code == 200, response.text
        assert response.json()["revision"] == revision + 1
        _assert_event(site, before, order, revision + 1, set(patch))


def test_failed_requests_preserve_order_and_denial_audit(site):
    order = _create(site)
    before = _head(site.db)[0]
    assert site.call({"revision": 9, "priority": 90}, order).status_code == 409
    assert site.call({"revision": 1, "priority": -1}, order).status_code == 422
    assert site.call({**site.body, "title": ""}).status_code == 422
    assert site.call({"revision": 1, "priority": 90}, order, site.other).status_code == 404
    assert site.call({"revision": 1, "priority": 90}, order, site.viewer).status_code == 403
    assert site.db.execute("SELECT revision, priority FROM production.work_order").fetchall() == [(1, 50)]
    assert not site.db.execute("SELECT id FROM audit.event WHERE id>%s AND kind='settings.changed'", (before,)).fetchall()
    if not site.browser:
        denied = site.db.execute("SELECT actor_type, actor_id FROM audit.event WHERE id>%s AND kind='auth.denied'",
                                 (before,)).fetchall()
        assert denied == [("user", site.viewer_id)]


def test_project_membership_and_acting_manager(site):
    site.body["project_id"] = "project-a"
    order = _create(site)
    site.db.execute("INSERT INTO production.scope_domain VALUES('dept','site','scope-a')")
    site.db.execute("INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) "
                    "VALUES(%s,'project-a','dept','site','scope-a')", (site.uid,))
    site.db.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")
    before = _head(site.db)
    patch = {"revision": 1, "priority": 77}
    assert site.call(site.body).status_code == 403
    assert site.call(patch, order, site.manager).status_code == 404
    assert site.db.execute("SELECT revision, priority FROM production.work_order").fetchall() == [(1, 50)]
    assert _head(site.db) == before
    site.db.execute("INSERT INTO production.scope_membership(user_id,department_key,site_key,project_scope,pool_scope) "
                    "VALUES(%s,'dept','site','scope-a','')", (site.manager_id,))
    response = site.call(patch, order, site.manager)
    assert response.status_code == 200, response.text
    _assert_event(site, before, order, 2, {"priority"}, site.manager_id)


def test_concurrent_updates_only_audit_the_winner(site):
    order = _create(site)
    before = _head(site.db)
    ready = Barrier(2, timeout=10)

    def update(priority):
        ready.wait()
        return site.call({"revision": 1, "priority": priority}, order).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(update, (12, 83))) == [200, 409]
    _assert_event(site, before, order, 2, {"priority"})


@pytest.mark.parametrize("after_append", [False, True])
def test_audit_failure_rolls_back_create_and_update(site, monkeypatch, after_append):
    original = Tx._append_event_sql
    attempts = []

    def refuse(tx, event):
        if event.kind != "settings.changed":
            return original(tx, event)
        attempts.append(event.kind)
        assert event.has_state_change
        if after_append:
            assert original(tx, event) is not None
        raise OSError("simulated audit write failure")

    for order in (None, "existing"):
        if order:
            order = _create(site)
        before = _head(site.db)
        with monkeypatch.context() as patch:
            patch.setattr(Tx, "_append_event_sql", refuse)
            response = site.call({"revision": 1, "priority": 99}, order) if order else site.call(site.body)
        assert response.status_code == 503, response.text
        assert attempts == ["settings.changed"]
        attempts.clear()
        assert _head(site.db) == before
        rows = site.db.execute("SELECT revision, priority FROM production.work_order").fetchall()
        assert rows == ([(1, 50)] if order else [])
