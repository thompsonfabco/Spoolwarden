"""X0187: a gateway command for another caller's attempt gets the answer of one that does not exist, whatever the
endpoint's own state. Two Hubs: departments (test_print_management_scope_matrix.py's fixture, an administrator in each)
and no departments, where the caller may control gateways but not manage all production. Every request goes over HTTP
through the whole app, as the signed-in user or as a service account bound to the endpoint; the controls show that the
same request is accepted for the caller's own attempt."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import config
from spoolwarden.api import create_app
from spoolwarden.enterprise.store.repos import production_gateway_clients
from spoolwarden.plugins.print_management import admission_anchor
from test_enterprise_pg_job_lifecycle import _paused_run
from test_print_management_dispatch import _record_run_observation
from test_print_management_ml_gateway_control import _bind_gateway_endpoint
from test_print_management_scope_matrix import scoped  # noqa: F401  (fixture)

NAMES = ("one", "two")  # the department of the caller, and the other one


def _service_token(db, pg_store, uid, endpoint, role="administrator"):
    """A service account of `uid`, bound to `endpoint` for control, and its raw token."""
    from datetime import datetime, timedelta, timezone

    sa_id, raw = f"sa_x{uuid4().hex[:12]}", "fka_" + uuid4().hex + uuid4().hex[:11]
    stored = hashlib.sha256(hashlib.sha256(raw.encode()).digest()).digest()
    db.execute("INSERT INTO identity.service_account(id, owner_id, name, role_id, token_hash, active, expires_at, created_by) "
               "VALUES(%s, %s, %s, %s, %s, true, %s, %s)",
               (sa_id, uid, sa_id, role, stored, datetime.now(timezone.utc) + timedelta(days=1), uid))
    with pg_store["helper"].write.helper() as tx:
        bound = production_gateway_clients.upsert_binding(
            tx, service_account_id=sa_id, owner_id=uid, client_kind="native_slicer", allowed_endpoints=(endpoint,),
            allowed_projects=(), allowed_operations=("status", "control"), require_mtls=False)
    assert bound["outcome"] == "ok", bound
    return raw


@pytest.fixture
def station(scoped, pg_store, pg_role_conn, monkeypatch):  # noqa: F811
    db, _call, left, _right, left_id, _rows = scoped
    right_id = db.execute("SELECT id FROM identity.app_user WHERE username='dept-two-admin'").fetchone()[0]
    root = pg_role_conn("postgres", autocommit=True)
    config.save({"modules": {"server": True, "enterprise": True, "print_management": True},
                 "print_management": {"profile": "native_manual"}})          # the command route is absent in manual_core
    epoch = uuid4()
    db.execute("UPDATE production.control SET recovery_hold=false,admission_open=true,admission_epoch=%s", (epoch,))
    monkeypatch.setattr(admission_anchor, "read", lambda: str(epoch))
    runs = {}
    for name, uid in zip(NAMES, (left_id, right_id)):
        db.execute("INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) "
                   "VALUES(%s,'',%s,%s,%s)", (uid, "dept-" + name, "site-" + name, "scope-" + name))
        _plate, attempt, printer, _claim, cmd, _op = _paused_run(db, pg_store, uid, initial_phase="running")
        db.execute("DELETE FROM production.command_outbox WHERE command_id=%s", (cmd,))
        db.execute("DELETE FROM production.command_intent WHERE command_id=%s", (cmd,))
        observation = _record_run_observation(db, pg_store, attempt, printer, phase="running")
        revision = db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone()[0]
        runs[name] = SimpleNamespace(attempt=str(attempt), printer=printer, observation=str(observation), revision=revision)
    endpoint = _bind_gateway_endpoint(db, root, left_id, runs["one"].printer)
    tokens = {"user": left, "service": _service_token(db, pg_store, left_id, endpoint)}

    def rows():
        return tuple(db.execute(f"SELECT count(*) FROM production.{t}").fetchone()[0]
                     for t in ("command_intent", "command_outbox"))

    with TestClient(create_app(sm=object(), printers=object()), client=("127.0.0.1", 50000)) as client:
        def pause(kind, attempt, revision, observation):
            before = rows()
            r = client.post(f"/api/production/v1/gateway/endpoints/{endpoint}/commands",
                            headers={"Authorization": "Bearer " + tokens[kind]},
                            json={"action": "pause", "attempt_id": attempt, "attempt_revision": revision,
                                  "operation_key": str(uuid4()), "observation_id": observation})
            return r, before, rows()

        def switch(enabled):
            for table in ("endpoint_binding", "gateway_endpoint"):
                db.execute(f"UPDATE production.{table} SET enabled=%s WHERE endpoint_id=%s", (enabled, endpoint))
        yield SimpleNamespace(runs=runs, pause=pause, switch=switch, tokens=tokens, endpoint=endpoint)


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
@pytest.mark.parametrize("kind", ["user", "service"])
@pytest.mark.parametrize("target", ["absent", "out_of_scope"])
def test_cell(station, target, kind, enabled):
    station.switch(enabled)
    other = station.runs["two"]
    attempt = other.attempt if target == "out_of_scope" else str(uuid4())
    r, before, after = station.pause(kind, attempt, other.revision, other.observation)
    assert after == before
    assert (r.status_code, r.json()) == (404, {"error": "not_found"})


@pytest.mark.parametrize("kind", ["user", "service"])
def test_control_own_attempt_is_accepted(station, kind):
    own = station.runs["one"]
    r, before, after = station.pause(kind, own.attempt, own.revision, own.observation)
    assert r.status_code == 202, r.text
    assert after == (before[0] + 1, before[1] + 1)


# ---------- no departments ----------

@pytest.fixture
def open_station(station, scoped, pg_store):  # noqa: F811
    db, _call, _left, _right, left_id, _rows = scoped
    db.execute("DELETE FROM production.scope_deployment")
    db.execute("INSERT INTO policy.role(id, name, builtin, device) VALUES('shift-lead', 'Shift lead', false, false)")
    db.execute("INSERT INTO policy.role_grant(role_id, scope, name, level) SELECT 'shift-lead', g.scope, g.name, "
               "CASE WHEN f.canonical_key='production.jobs.manage_all' THEN 0 ELSE g.level END FROM policy.role_grant g "
               "LEFT JOIN policy.function f ON f.name=g.name AND g.scope='function' WHERE g.role_id='administrator' "
               "ON CONFLICT (role_id,scope,name) DO UPDATE SET level=EXCLUDED.level")
    # A new role ends the sessions and service accounts made before it, so both are issued again.
    db.execute("UPDATE identity.app_user SET role_id='shift-lead' WHERE id=%s", (left_id,))
    raw = "fks_" + uuid4().hex
    db.execute("INSERT INTO auth.session(token_hash,user_id,kind,client_type,auth_method,amr,aal,phishing_resistant,"
               "auth_time,expires_at,abs_expires_at,idle_s,sliding_s) VALUES (sha256(%s),%s,'browser','web','local',ARRAY['pwd'],1,"
               "false,now(),now()+interval '1 hour',now()+interval '8 hours',1800,0)", (hashlib.sha256(raw.encode()).digest(), left_id))
    station.tokens.update(user=raw, service=_service_token(db, pg_store, left_id, station.endpoint, "shift-lead"))
    return station


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
@pytest.mark.parametrize("kind", ["user", "service"])
@pytest.mark.parametrize("target", ["absent", "other_owner"])
def test_open_cell(open_station, target, kind, enabled):
    open_station.switch(enabled)
    other = open_station.runs["two"]
    attempt = other.attempt if target == "other_owner" else str(uuid4())
    r, before, after = open_station.pause(kind, attempt, other.revision, other.observation)
    assert after == before
    assert (r.status_code, r.json()) == (404, {"error": "not_found"})


@pytest.mark.parametrize("kind", ["user", "service"])
def test_open_control_own_attempt(open_station, kind):
    own = open_station.runs["one"]
    r, before, after = open_station.pause(kind, own.attempt, own.revision, own.observation)
    assert r.status_code == 202, r.text


def test_open_the_other_attempt_is_hidden_from_the_user(open_station, scoped, pg_role_conn):  # noqa: F811
    root = pg_role_conn("postgres", autocommit=True)
    level = root.execute("SELECT g.level FROM policy.role_grant g JOIN policy.function f ON f.name=g.name "
                         "WHERE g.role_id='shift-lead' AND f.canonical_key='production.jobs.manage_all'").fetchone()[0]
    owners = root.execute("SELECT owner_id FROM production.attempt WHERE attempt_id=%s", (open_station.runs["two"].attempt,)).fetchone()
    assert level == 0 and owners[0] != scoped[4]
    assert root.execute("SELECT count(*) FROM production.scope_deployment").fetchone()[0] == 0
