"""Mounted static-policy reviews use all loads and retain each superseded revision."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from spoolwarden import config
from spoolwarden.enterprise import policy
from test_print_management_ownership import _login
from test_print_management_uploads import uploads

# Baseline valid static circuit budget and evidence shared across circuit review tests.
_FIXED_POLICY = {"usable_budget_w": 1000, "external_allowance_w": 100, "site_evidence": "Reviewed site fixture"}


def _member(name, watts, printer=None):
    return {"member_id": name, "max_input_w": watts, "printer_id": printer}


def _setup_circuit_env(db, pg_store):
    from enterprise_seal import mint_test_session

    with pg_store["helper"].write.helper() as tx:
        current = policy.load_policy(tx=tx, apply_break_glass=False)
        current["step_up"]["production.circuits.manage:RW"] = {"aal": 1, "max_age_s": 900, "min_level": 2}
        policy.save_policy(current, tx=tx)
    with db.transaction(), db.cursor() as cur:
        uid, _ = _login(cur, "circuit-reviewer", "administrator")
        outsider, _ = _login(cur, "circuit-stranger", "administrator")
    admin, _ = mint_test_session(uid, auth_method="local", kind="client")
    other, _ = mint_test_session(outsider, auth_method="local", kind="client")
    stale, _ = mint_test_session(uid, auth_method="local", kind="client",
                                 auth_time=datetime.now(timezone.utc) - timedelta(hours=3))
    for printer in ("unit-a", "unit-b", "unit-c"):
        db.execute("INSERT INTO production.printer_profile(printer_id,owner_id,project_id,pool_id,registry_generation,revision) "
                   "VALUES(%s,%s,'lab','machines',1,1)", (printer, uid))
    db.execute("INSERT INTO production.scope_domain VALUES('shop','east','labs')")
    db.execute("INSERT INTO production.scope_project_map VALUES(%s,'lab','shop','east','labs')", (uid,))
    db.execute("INSERT INTO production.scope_pool_map VALUES(%s,'lab','machines','all-machines')", (uid,))
    db.execute("INSERT INTO production.scope_membership VALUES(%s,'shop','east','labs',''),(%s,'shop','east','labs','all-machines')", (uid, uid))
    db.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")
    return uid, admin, other, stale


def _insert_readiness(db, uid, printer_id, circuit_id=None, circuit_revision=None):
    artifact = db.execute("INSERT INTO production.artifact(owner_id,project_key,byte_length,digest) VALUES(%s,'lab',1,%s) "
                          "RETURNING artifact_id", (uid, str(uuid4()).replace("-", "") * 2)).fetchone()[0]
    job = db.execute("INSERT INTO production.job(owner_id,project_key,artifact_id) VALUES(%s,'lab',%s) RETURNING job_id",
                     (uid, artifact)).fetchone()[0]
    plate = db.execute("INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal,state) "
                       "VALUES(%s,%s,%s,'lab',0,'draft') RETURNING plate_id", (job, artifact, uid)).fetchone()[0]
    db.execute("INSERT INTO production.printer_guard(printer_id,generation) VALUES(%s,1) ON CONFLICT DO NOTHING", (printer_id,))
    return db.execute(
        "INSERT INTO production.readiness(printer_id,plate_id,owner_id,project_key,checker_id,idle_generation,"
        "configuration_revision,circuit_id,circuit_revision,tool_slot,expires_at) "
        "VALUES(%s,%s,%s,'lab',%s,1,1,%s,%s,'slot',now()+interval '10 minutes') RETURNING readiness_id",
        (printer_id, plate, uid, uid, circuit_id, circuit_revision),
    ).fetchone()[0]


def test_complete_circuits_and_revisioned_rebinding(uploads, pg_store):
    call, db, denied, _, _ = uploads
    uid, admin, other, stale = _setup_circuit_env(db, pg_store)

    loads = [_member("first", 400, "unit-a"), _member("second", 300, "unit-b"), _member("unmanaged", 200)]
    declaration = {**_FIXED_POLICY, "member_list_complete": True, "members": loads}
    assert call(denied, "GET", "circuits").status_code == 403
    assert call(stale, "POST", "circuits", json=declaration).status_code == 403
    assert call(admin, "POST", "circuits", json={**declaration, "usable_budget_w": 999}).status_code == 422
    assert call(admin, "POST", "circuits", json={**declaration, "member_list_complete": False}).status_code == 422
    assert call(admin, "POST", "circuits", json={**declaration, "members": [_member("unknown", None, "unit-a")]}).status_code == 422
    response = call(admin, "POST", "circuits", json=declaration)
    assert response.status_code == 201, response.text
    first = response.json()["id"]
    a = "circuits/" + first
    assert call(admin, "GET", "circuits").json()["circuits"][0]["members"] == loads
    assert call(other, "GET", "circuits").json()["circuits"] == []
    patch = {**_FIXED_POLICY, "revision": 1, "usable_budget_w": 1100}
    assert call(other, "PATCH", a, json=patch).json() == call(other, "PATCH", "circuits/" + str(uuid4()), json=patch).json()

    readiness = _insert_readiness(db, uid, "unit-a", first, 1)
    assert call(admin, "PATCH", a, json=patch).status_code == 200
    assert call(admin, "PATCH", a, json=patch).status_code == 409
    assert db.execute("SELECT invalidated_at IS NOT NULL FROM production.readiness WHERE readiness_id=%s",
                      (readiness,)).fetchone() == (True,)
    right = [_member("third", 100, "unit-c")]
    response = call(admin, "POST", "circuits", json={**declaration, "members": right})
    assert response.status_code == 201, response.text
    second = response.json()["id"]
    rebinding = {"revision": 1, "member_list_complete": True, "site_evidence": "Reviewed shared supply and member move",
                 "members": right + [loads[1]], "from_circuit_id": first, "from_revision": 1}
    binding = "circuits/" + second + "/bindings"
    assert call(admin, "POST", binding, json=rebinding).status_code == 409
    response = call(admin, "POST", binding, json={**rebinding, "from_revision": 2})
    assert response.status_code == 200, response.text
    current = {c["id"]: c for c in call(admin, "GET", "circuits").json()["circuits"]}
    assert (current[first]["revision"], current[second]["revision"]) == (3, 2)
    assert current[first]["members"] == [loads[0], loads[2]]
    assert current[second]["members"] == [loads[1], right[0]]
    assert db.execute("SELECT revision,active FROM production.circuit_binding WHERE circuit_id=%s AND "
                      "printer_id='unit-b' ORDER BY revision", (first,)).fetchall() == [(1, False), (2, False)]
    assert db.execute("SELECT circuit_id::text FROM production.circuit_binding WHERE active AND printer_id='unit-b'").fetchall() == [(second,)]
    # One inaccessible managed member hides the complete circuit, including its still-visible printer and load.
    db.execute("UPDATE production.printer_profile SET pool_id='separate' WHERE printer_id='unit-b'")
    assert [c["id"] for c in call(admin, "GET", "circuits").json()["circuits"]] == [first]
    hidden = call(admin, "PATCH", "circuits/" + second, json={**patch, "revision": 2})
    assert hidden.status_code == 404 and "unit-b" not in hidden.text
    db.execute("DELETE FROM production.scope_membership WHERE user_id=%s AND pool_scope='all-machines'", (uid,))
    assert call(admin, "GET", "circuits").json()["circuits"] == []
    assert call(admin, "PATCH", a, json={**patch, "revision": 3}).status_code == 404


def test_circuit_modes_query_validation_and_conflicts(uploads, pg_store):
    call, db, _, _, _ = uploads
    _, admin, _, _ = _setup_circuit_env(db, pg_store)
    loads = [_member("first", 400, "unit-a")]
    declaration = {**_FIXED_POLICY, "member_list_complete": True, "members": loads}

    # Unexpected query parameters are rejected with 422.
    assert call(admin, "GET", "circuits?extra=1").status_code == 422
    assert call(admin, "POST", "circuits?extra=1", json=declaration).status_code == 422

    # Validation refusals: duplicate member_id, duplicate printer_id, int4 overflow, control chars / oversized member_id.
    assert call(admin, "POST", "circuits", json={
        **declaration, "members": [_member("dup", 100, "unit-a"), _member("dup", 100, "unit-b")],
    }).status_code == 422
    assert call(admin, "POST", "circuits", json={
        **declaration, "members": [_member("m1", 100, "unit-a"), _member("m2", 100, "unit-a")],
    }).status_code == 422
    assert call(admin, "POST", "circuits", json={
        **_FIXED_POLICY, "usable_budget_w": 2**31 - 1, "member_list_complete": True,
        "members": [_member("overflow", 2**31, "unit-a")],
    }).status_code == 422
    assert call(admin, "POST", "circuits", json={
        **declaration, "members": [_member("bad\x00name", 100, "unit-a")],
    }).status_code == 422
    assert call(admin, "POST", "circuits", json={
        **declaration, "members": [_member(" " + "x" * 160, 100, "unit-a")],
    }).status_code == 422

    created = call(admin, "POST", "circuits", json=declaration)
    assert created.status_code == 201, created.text
    first = created.json()["id"]

    # Cross-circuit conflict when binding an already-bound printer without from_circuit_id.
    assert call(admin, "POST", "circuits", json={
        **_FIXED_POLICY, "member_list_complete": True, "members": [_member("stolen", 200, "unit-a")],
    }).status_code == 409

    # Drain mode allows GET (200) and refuses mutations (503).
    config.save({"modules": {"server": True, "enterprise": True, "print_management": True},
                 "print_management": {"profile": "manual_core", "draining": True}})
    assert call(admin, "GET", "circuits").status_code == 200
    assert call(admin, "POST", "circuits", json={
        **_FIXED_POLICY, "member_list_complete": True, "members": [_member("c2", 100, "unit-b")],
    }).status_code == 503
    assert call(admin, "PATCH", f"circuits/{first}", json={**_FIXED_POLICY, "revision": 1}).status_code == 503

    # Observe-only mode refuses both reads and writes (503).
    config.save({"modules": {"server": True, "enterprise": True, "print_management": True},
                 "print_management": {"profile": "observe_only", "draining": False}})
    assert call(admin, "GET", "circuits").status_code == 503
    assert call(admin, "POST", "circuits", json={
        **_FIXED_POLICY, "member_list_complete": True, "members": [_member("c3", 100, "unit-c")],
    }).status_code == 503
    assert call(admin, "PATCH", f"circuits/{first}", json={**_FIXED_POLICY, "revision": 1}).status_code == 503


def test_last_printer_move_active_claim_readiness_and_event(uploads, pg_store):
    call, db, _, _, _ = uploads
    uid, admin, other, _ = _setup_circuit_env(db, pg_store)

    # Create source circuit with one managed printer (unit-a) and destination with unit-b.
    c1 = call(admin, "POST", "circuits", json={
        **_FIXED_POLICY, "member_list_complete": True, "members": [_member("m-a", 300, "unit-a")],
    })
    assert c1.status_code == 201, c1.text
    first = c1.json()["id"]
    c2 = call(admin, "POST", "circuits", json={
        **_FIXED_POLICY, "member_list_complete": True, "members": [_member("m-b", 300, "unit-b")],
    })
    assert c2.status_code == 201, c2.text
    second = c2.json()["id"]

    # Verify policy.changed private_event was emitted per managed printer on circuit creation.
    ev = db.execute(
        "SELECT kind, source, source_key, printer_id, payload FROM production.private_event "
        "WHERE source='circuit_review' AND source_key=%s",
        (f"{first}:1:unit-a",),
    ).fetchone()
    assert ev is not None
    assert ev[0] == "policy.changed" and ev[1] == "circuit_review" and ev[2] == f"{first}:1:unit-a"
    assert ev[3] == "unit-a"
    assert ev[4] == {"circuit_id": first, "revision": 1, "usable_budget_w": 1000,
                     "external_allowance_w": 100, "member_count": 1, "removed": False}

    # Active-claim interlock refuses rebinding/review with 409 while unsettled_claim is set.
    db.execute("INSERT INTO production.printer_guard(printer_id,generation) VALUES('unit-a',1) ON CONFLICT DO NOTHING")
    db.execute("UPDATE production.printer_guard SET unsettled_claim=%s WHERE printer_id='unit-a'", (uuid4(),))
    assert call(admin, "POST", f"circuits/{second}/bindings", json={
        "revision": 1, "member_list_complete": True, "site_evidence": "Move last managed printer",
        "members": [_member("m-b", 300, "unit-b"), _member("m-a", 300, "unit-a")],
        "from_circuit_id": first, "from_revision": 1,
    }).status_code == 409
    db.execute("UPDATE production.printer_guard SET unsettled_claim=NULL WHERE printer_id='unit-a'")

    # Readiness on newly bound/unbound/moved printers is invalidated regardless of circuit_id on readiness row.
    r_unbound_target = _insert_readiness(db, uid, "unit-c")
    r_moved = _insert_readiness(db, uid, "unit-a")

    # Move the last managed printer (unit-a) out of first into second; first becomes empty [].
    move = call(admin, "POST", f"circuits/{second}/bindings", json={
        "revision": 1, "member_list_complete": True, "site_evidence": "Move last managed printer",
        "members": [_member("m-b", 300, "unit-b"), _member("m-a", 300, "unit-a"), _member("m-c", 100, "unit-c")],
        "from_circuit_id": first, "from_revision": 1,
    })
    assert move.status_code == 200, move.text
    assert db.execute("SELECT invalidated_at IS NOT NULL FROM production.readiness WHERE readiness_id=%s",
                      (r_moved,)).fetchone() == (True,)
    assert db.execute("SELECT invalidated_at IS NOT NULL FROM production.readiness WHERE readiness_id=%s",
                      (r_unbound_target,)).fetchone() == (True,)

    # Source circuit (now 0 managed printers, []) remains visible and editable by scoped admin in mode 1,
    # returns members=[], and is hidden from foreign-department admin and in mode 2 (scope_deployment disabled).
    listed = {c["id"]: c for c in call(admin, "GET", "circuits").json()["circuits"]}
    assert first in listed and listed[first]["revision"] == 2
    assert listed[first]["member_list_complete"] is True
    assert listed[first]["members"] == []
    assert call(other, "GET", "circuits").json()["circuits"] == []
    assert call(other, "PATCH", f"circuits/{first}", json={**_FIXED_POLICY, "revision": 2}).status_code == 404

    db.execute("UPDATE production.scope_deployment SET enabled=false")
    assert call(admin, "GET", "circuits").json()["circuits"] == []
    assert call(admin, "PATCH", f"circuits/{first}", json={**_FIXED_POLICY, "revision": 2}).status_code == 404
    db.execute("UPDATE production.scope_deployment SET enabled=true")

    patch_empty = call(admin, "PATCH", f"circuits/{first}", json={**_FIXED_POLICY, "revision": 2, "usable_budget_w": 1100})
    assert patch_empty.status_code == 200, patch_empty.text
    rebind_empty = call(admin, "POST", f"circuits/{first}/bindings", json={
        "revision": 3, "member_list_complete": True, "site_evidence": "Re-populate emptied circuit",
        "members": [_member("m-c", 150, "unit-c")], "from_circuit_id": second, "from_revision": 2,
    })
    assert rebind_empty.status_code == 200, rebind_empty.text
    ev_move = db.execute(
        "SELECT source_key, payload->>'member_count', (payload->>'removed')::boolean FROM production.private_event "
        "WHERE source='circuit_review' AND source_key=%s",
        (f"{first}:2:unit-a",),
    ).fetchone()
    assert ev_move == (f"{first}:2:unit-a", "0", True)
    ev_multi = db.execute(
        "SELECT printer_id, source_key, (payload->>'removed')::boolean FROM production.private_event "
        "WHERE source='circuit_review' AND source_key LIKE %s ORDER BY printer_id",
        (f"{second}:2:%",),
    ).fetchall()
    assert ev_multi == [
        ("unit-a", f"{second}:2:unit-a", False),
        ("unit-b", f"{second}:2:unit-b", False),
        ("unit-c", f"{second}:2:unit-c", False),
    ]
