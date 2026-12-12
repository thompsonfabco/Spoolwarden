"""MR-AT-X0038 controls through the mounted API, with scoped PostgreSQL actors."""
import hashlib
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from spoolwarden.enterprise.store.repos import production_runs
from spoolwarden.plugins.print_management.fleet import Observation, PhysicalSnapshot
from test_enterprise_pg_ctx_catalog_grants import _seed_role, _seed_user
from test_print_management_readiness import station  # noqa: F401 - the existing mounted staged-printer fixture
from test_print_management_uploads import uploads  # noqa: F401 - station's underlying HTTP/PG fixture


_ROLE = "x0038-scoped-workshop"  # Fixture-only role with no manage-all or printer configuration grants.
_LEVELS = {  # Canonical production privileges needed for the four API calls and their scoped fleet control.
    "production.fleet.view": 1,
    "production.fleet.ready": 2,
    "production.maintenance.manage": 2,
}
_TABLES = (  # Mutation and invalidation surfaces affected by readiness and maintenance.
    "printer_profile", "printer_guard", "readiness", "execution_claim", "command_intent", "command_outbox",
    "operator_task", "automation_grant", "automation_latch", "private_event",
)
_SECTION = "x0038-printers"  # Test scope domain, deliberately independent of the resource owner.
_SITE = "x0038-site"  # Test site shared between the two distinct projects.
_MATCHING = "x0038-project-a"  # The station's mapped project domain.
_OTHER = "x0038-project-b"  # A real separate project domain at the same site.
_POOL = "x0038-pool-a"  # The station's actual pool ID and its corresponding pool scope.
_OTHER_POOL = "x0038-pool-b"  # A valid pool mapping that does not include the station.


def _memberships(db, uid, project_scope, pool_scope):
    for pool in ("", pool_scope):
        db.execute(
            "INSERT INTO production.scope_membership(user_id,department_key,site_key,project_scope,pool_scope) "
            "VALUES(%s,%s,%s,%s,%s)",
            (uid, _SECTION, _SITE, project_scope, pool),
        )


def _browser_session(cur, user):
    """Create a fresh fixture session for an existing account as the mounted API expects it."""
    token = "fks_" + uuid4().hex
    digest = hashlib.sha256(token.encode()).digest()
    # Same two hashes and web session fields as test_print_management_ownership._login.
    cur.execute(
        "INSERT INTO auth.session(token_hash,user_id,kind,client_type,auth_method,amr,aal,phishing_resistant,"
        "auth_time,expires_at,abs_expires_at,idle_s,sliding_s) "
        "VALUES (sha256(%s),%s,'browser','web','local',ARRAY['pwd'],1,false,now(),"
        "now()+interval '1 hour',now()+interval '8 hours',1800,0)",
        (digest, user),
    )
    return token


def _assert_actor(pg_store, token, user):
    digest = hashlib.sha256(token.encode()).digest()
    with pg_store["service"].read.user(digest, consistency="fresh") as (tx, _):
        tx.cur.execute(
            "SELECT ctx.user_id(), "
            "ctx.has('production.fleet.view',1::smallint), "
            "ctx.has('production.fleet.ready',2::smallint), "
            "ctx.has('production.maintenance.manage',2::smallint), "
            "ctx.has('production.jobs.manage_all',2::smallint)"
        )
        assert tx.cur.fetchone() == (user, True, True, True, False)


def _store_snapshot(db):
    # Every relation is part of the fixed whitelist above, and the database belongs only to this fixture.
    return {
        table: db.execute(
            f"SELECT coalesce(jsonb_agg(to_jsonb(entry) ORDER BY to_jsonb(entry)), '[]'::jsonb) "
            f"FROM production.{table} AS entry"
        ).fetchone()[0]
        for table in _TABLES
    }


@pytest.fixture
def least_privilege_station(station, pg_store):
    call, db, _, _, _, ready_path, original, _, _, _ = station
    printer = ready_path.split("/")[1]
    owner, project, generation = db.execute(
        "SELECT owner_id,coalesce(project_id,''),registry_generation FROM production.printer_profile WHERE printer_id=%s",
        (printer,),
    ).fetchone()

    with db.transaction(), db.cursor() as cur:
        cur.execute("SELECT name,canonical_key FROM policy.function WHERE canonical_key=ANY(%s)", (list(_LEVELS),))
        functions = cur.fetchall()
        assert {key for _, key in functions} == set(_LEVELS)
        _seed_role(cur, _ROLE, {name: _LEVELS[key] for name, key in functions})
        cur.execute("UPDATE identity.app_user SET role_id=%s WHERE id=%s", (_ROLE, owner))
        foreign = _seed_user(cur, "x0038-foreign-scope", _ROLE)
    # The role-change trigger must revoke the original administrator session.
    assert db.execute("SELECT count(*) FROM auth.session WHERE user_id=%s", (owner,)).fetchone() == (0,)

    db.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true) "
               "ON CONFLICT (singleton) DO UPDATE SET enabled=true")
    for domain in (_MATCHING, _OTHER):
        db.execute("INSERT INTO production.scope_domain(department_key,site_key,project_scope) VALUES(%s,%s,%s)",
                   (_SECTION, _SITE, domain))
    for uid, key, domain in ((owner, project, _MATCHING),
                             (owner, "x0038-other-project", _OTHER),
                             (foreign, "x0038-foreign-project", _OTHER)):
        db.execute("INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) "
                   "VALUES(%s,%s,%s,%s,%s)", (uid, key, _SECTION, _SITE, domain))
    # Both pool scopes exist; possession of the second scope must not grant the first one.
    for uid, key, pool in ((owner, project, _POOL), (owner, project, _OTHER_POOL),
                           (owner, "x0038-other-project", _OTHER_POOL), (foreign, "x0038-foreign-project", _OTHER_POOL)):
        db.execute("INSERT INTO production.scope_pool_map(owner_id,project_key,pool_id,pool_scope) VALUES(%s,%s,%s,%s)",
                   (uid, key, pool, pool))
    db.execute("UPDATE production.printer_profile SET pool_id=%s WHERE printer_id=%s", (_POOL, printer))
    assert db.execute("SELECT enabled FROM production.scope_deployment WHERE singleton").fetchone() == (True,)
    _memberships(db, owner, _MATCHING, _POOL)
    _memberships(db, foreign, _OTHER, _OTHER_POOL)
    with db.transaction(), db.cursor() as cur:
        owner_token = _browser_session(cur, owner)
        foreign_token = _browser_session(cur, foreign)
    _assert_actor(pg_store, owner_token, owner)
    _assert_actor(pg_store, foreign_token, foreign)

    # Changing pool invalidates the original enrollment. Use the real ingestion role with
    # its new generation rather than making the restricted actor's valid checklist stale.
    epoch = db.execute("SELECT event_epoch FROM production.control WHERE singleton").fetchone()[0]
    enrollment = db.execute("SELECT generation FROM production.endpoint_target_revision "
                            "WHERE kind='physical' AND target_id=%s", (printer,)).fetchone()[0]
    now = datetime.now(timezone.utc).timestamp()
    evidence = PhysicalSnapshot(**original["snapshot"])
    observation = Observation("klipper", generation, 2, now, now, "online", "idle", None, (), "e" * 32,
                              physical_snapshot=evidence)
    with pg_store["service"].write.task("production_ingest") as tx:
        production_runs.record(tx, printer, epoch, "collector", observation, [], enrollment)
    fleet_path = f"fleet/{printer}"
    assert call(owner_token, "GET", fleet_path).status_code == 200
    review = {"review_plate_id": original["plate_id"]}
    allowed_review = call(owner_token, "POST", ready_path, json=review)
    assert allowed_review.status_code == 200, allowed_review.text
    confirm = {key: value for key, value in allowed_review.json().items() if key != "outcome"}
    confirm["checklist"] = original["checklist"]
    accepted = call(owner_token, "POST", ready_path, json=confirm)
    assert accepted.status_code == 201, accepted.text

    maintenance = f"{fleet_path}/maintenance"
    seen = call(owner_token, "POST", maintenance, json={"review": True})
    assert seen.status_code == 200 and seen.json()["maintenance_locked"] is False, seen.text
    lock = {"locked": True, "reason": "X0038 fixture inspection", "revision": seen.json()["revision"]}
    return call, db, pg_store, owner, owner_token, foreign, foreign_token, fleet_path, (
        (ready_path, review),
        (ready_path, confirm),
        (maintenance, {"review": True}),
        (maintenance, lock),
    )


@pytest.mark.parametrize("boundary", ("same-owner-wrong-project", "same-owner-wrong-pool", "foreign-owner"))
@pytest.mark.parametrize("operation", (0, 1, 2, 3), ids=("readiness-review", "readiness-confirm",
                                                        "maintenance-review", "maintenance-lock"))
def test_x0038_scoped_station_actions_leave_private_state_untouched(least_privilege_station, boundary, operation):
    call, db, pg_store, owner, token, foreign, foreign_token, fleet_path, operations = least_privilege_station
    if boundary == "foreign-owner":
        token, user = foreign_token, foreign
    else:
        user = owner
        db.execute("DELETE FROM production.scope_membership WHERE user_id=%s", (owner,))
        _memberships(db, owner, _OTHER if boundary == "same-owner-wrong-project" else _MATCHING, _OTHER_POOL)
    _assert_actor(pg_store, token, user)
    assert call(token, "GET", fleet_path).status_code == 404, "The fixture's requested scope must hide the station"

    before = _store_snapshot(db)
    path, body = operations[operation]
    response = call(token, "POST", path, json=body)
    after = _store_snapshot(db)
    changed = [name for name in _TABLES if before[name] != after[name]]
    # This gate checks authority and persistence, independently of the response-oracle checks in X0190.
    assert response.status_code in (403, 404) and not changed, (boundary, response.status_code, changed)


def test_x0038_in_scope_maintenance_invalidates_existing_readiness(least_privilege_station):
    call, db, _, _, token, _, _, _, operations = least_privilege_station
    readiness_before = _store_snapshot(db)["readiness"]
    assert len(readiness_before) == 1 and readiness_before[0]["invalidated_at"] is None
    path, body = operations[3]
    reply = call(token, "POST", path, json=body)
    assert reply.status_code == 200 and reply.json()["maintenance_locked"] is True, reply.text
    assert reply.json()["revision"] == body["revision"] + 1
    readiness_after = _store_snapshot(db)["readiness"]
    assert len(readiness_after) == 1 and readiness_after[0]["invalidated_at"] is not None
