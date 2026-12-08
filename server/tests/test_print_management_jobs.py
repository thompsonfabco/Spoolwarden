"""Mounted v2 order admission, owner boundaries and replay semantics."""
from uuid import uuid4

import pytest

from spoolwarden import cli
from spoolwarden.cli import context
from test_print_management_admission_anchor import host
from test_print_management_uploads import declaration, uploads


@pytest.fixture
def orders(host, uploads, monkeypatch):
    call, db, alice, bob, viewer = uploads
    monkeypatch.setattr(context, "_require_root", lambda: True)
    assert cli.main(["print-management", "admission-anchor", "--open-intake"]) == 0
    data = b"; PM203 inert local reference\n"
    created = call(alice, "POST", "uploads", json=declaration(data))
    assert created.status_code == 201, created.text
    upload = "uploads/" + created.json()["upload_id"]
    assert call(alice, "PUT", upload + "/chunks", content=data, headers={"Upload-Offset": "0"}).status_code == 200
    response = call(alice, "POST", upload + "/finalize")
    assert response.status_code == 200, response.text
    body = {"schema_version": 2, "artifact_id": response.json()["artifact_id"],
            "plates": [{"plate_index": 1, "copies": 2}], "approval_required": False}
    return call, db, alice, bob, viewer, body


def _new_order(call, token, body):
    response = call(token, "POST", "admission-contexts", json=body)
    assert response.status_code in (200, 201), response.text
    return {**body, **{key: response.json()[key] for key in ("admission_context_id", "admission_epoch", "idempotency_key")}}


def test_manual_order_copies_replay_and_scoped_reads(orders):
    call, db, alice, bob, viewer, body = orders
    assert call(alice, "POST", "jobs", json=body).json() == {"error": "admission_context_required"}
    assert call(viewer, "POST", "admission-contexts", json=body).status_code == 403
    submitted = _new_order(call, alice, body)
    response = call(alice, "POST", "jobs", json=submitted)
    assert response.status_code == 201, response.text
    jid = response.json()["job_id"]
    assert response.json()["approval_required"] is True
    assert response.json()["counts"] == {"awaiting_approval": 2}
    again = call(alice, "POST", "jobs", json=submitted)
    assert again.status_code == 200 and again.json()["job_id"] == jid
    changed = call(alice, "POST", "jobs", json={**submitted, "plates": [{"plate_index": 1, "copies": 3}]})
    assert changed.status_code == 409 and changed.json()["error"] == "idempotency_conflict"
    assert db.execute("SELECT count(*) FROM production.plate WHERE job_id=%s", (jid,)).fetchone() == (2,)
    assert db.execute("SELECT count(*) FROM production.artifact_approval").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM production.command_intent").fetchone() == (0,)
    path = "jobs/" + jid
    detail = call(alice, "GET", path)
    assert detail.status_code == 200 and detail.json()["id"] == jid
    assert detail.json()["artifact_id"] == body["artifact_id"]
    assert detail.json()["approval_required"] is True
    assert [plate["state"] for plate in detail.json()["plates"]] == ["awaiting_approval", "awaiting_approval"]
    assert call(bob, "GET", path).status_code == call(bob, "GET", "jobs/" + str(uuid4())).status_code == 404
    assert call(viewer, "POST", path + "/approve", json={"revision": 1}).status_code == 403
    assert call(alice, "POST", path + "/hold", json={"revision": 99999, "reason": "fixture"}).status_code == 409


def test_retired_context_never_creates_demand(orders):
    call, db, alice, bob, _, body = orders
    submitted = _new_order(call, alice, body)
    # An external recovery epoch supersedes every unused context without automatically creating a new one.
    db.execute("UPDATE production.control SET recovery_hold=true,admission_open=false")
    reply = call(alice, "POST", "jobs", json=submitted)
    assert reply.status_code == 409, reply.text
    assert reply.json()["error"] == "submission_reconciliation_required"
    assert db.execute("SELECT count(*) FROM production.job").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM production.plate").fetchone() == (0,)
    other = call(bob, "GET", "submission-reconciliation?key=" + submitted["idempotency_key"])
    assert other.status_code == 200 and submitted["admission_context_id"] not in other.text


def test_rejects_duplicate_keys_and_ambiguous_order_inputs(orders):
    call, db, alice, _, _, body = orders
    raw = b'{"schema_version":2,"plates":[{"plate_index":1,"copies":1,"copies":2}]}'
    assert call(alice, "POST", "admission-contexts", content=raw).status_code == 422
    for change in ({"plates": [{"plate_index": 1, "copies": True}]}, {"due_at": "2026-12-10T20:00:00"},
                   {"owner_id": "other"}, {"pool_id": "p", "printer_id": "q"},
                   {"plates": [{"plate_index": 1, "copies": 51}, {"plate_index": 2, "copies": 51}]}):
        assert call(alice, "POST", "admission-contexts", json={**body, **change}).status_code == 422
    assert db.execute("SELECT count(*) FROM production.admission_context").fetchone() == (0,)


def test_unknown_context_is_reviewed_without_replaying_demand(orders):
    from test_enterprise_pg_ctx_catalog_grants import _seed_role
    from test_print_management_ownership import _login

    call, db, alice, bob, _, body = orders
    with db.transaction(), db.cursor() as cur:
        _seed_role(cur, "job-reviewer", {"production.submissions__reconcile": 2,
                                       "production.jobs__manage_all": 2, "production.jobs__view": 1})
        _, reviewer = _login(cur, "scoped-job-reviewer", "job-reviewer")

    submitted = _new_order(call, alice, body)
    retired = {**submitted, "admission_context_id": str(uuid4())}
    refusal = call(alice, "POST", "jobs", json=retired)
    assert refusal.status_code == 409 and refusal.json()["error"] == "submission_reconciliation_required"
    rid = refusal.json()["reconciliation_id"]
    assert call(alice, "POST", "jobs", json=retired).json()["reconciliation_id"] == rid
    assert rid not in call(bob, "GET", "submission-reconciliation").text
    path = "submission-reconciliation/" + rid + "/resolve"
    review = {"resolution": "explicit_new_order", "evidence": "Operator confirmed a separate local order."}
    assert call(alice, "POST", path, json=review).status_code == 403
    decision = call(reviewer, "POST", path, json=review)
    assert decision.status_code == 200, decision.text
    assert db.execute("SELECT count(*) FROM production.job").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM production.admission_context").fetchone() == (1,)
    assert call(alice, "POST", "jobs", json=retired).status_code == 409
    explicit = _new_order(call, alice, body)
    assert explicit["admission_context_id"] != submitted["admission_context_id"]
    assert explicit["idempotency_key"] != submitted["idempotency_key"]
    assert call(alice, "POST", "jobs", json=explicit).status_code == 201
    assert db.execute("SELECT count(*) FROM production.job").fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM production.command_intent").fetchone() == (0,)


def test_restored_job_review_preserves_run_history_and_independent_holds(orders):
    from spoolwarden.plugins.print_management import admission_anchor
    from test_enterprise_pg_ctx_catalog_grants import _seed_role
    from test_print_management_ownership import _login

    call, db, alice, bob, _, body = orders
    dispositions = ("retained_original", "already_fulfilled", "unresolved", "explicit_new_order")
    jobs = {}
    for disposition in dispositions:
        submitted = call(alice, "POST", "jobs", json=_new_order(call, alice, body))
        assert submitted.status_code == 201, submitted.text
        jobs[disposition] = (submitted.json()["job_id"], submitted.json()["receipt_id"])
    with db.transaction(), db.cursor() as cur:
        # The normal restore hook fences every restored order. Mount fresh reviewer sessions after fencing.
        admission_anchor.restored(cur, serving_host=True)
        _seed_role(cur, "restore-job-reviewer", {"production.submissions__reconcile": 2,
                    "production.jobs__manage_all": 2, "production.jobs__view": 1})
        _, reviewer = _login(cur, "review-restored-jobs", "restore-job-reviewer")
    for disposition, (jid, receipt) in jobs.items():
        review_path = "submission-reconciliation/" + receipt + "/resolve"
        detail_path = "jobs/" + jid
        evidence = {"resolution": disposition, "evidence": "Scoped recovery review for this order."}
        assert call(alice, "GET", detail_path).json()["recovery_held"] is True
        assert call(bob, "POST", review_path, json=evidence).status_code == 403
        reply = call(reviewer, "POST", review_path, json=evidence)
        assert reply.status_code == 200, reply.text
        detail = call(alice, "GET", detail_path).json()
        assert detail["recovery_held"] == (disposition in ("unresolved", "explicit_new_order"))
        if disposition == "retained_original":
            assert detail["counts"] == {"held": 2}
        if disposition == "already_fulfilled":
            assert detail["recovery_disposition"] == "already_fulfilled"
            assert detail["open_quantity"] == 0 and detail["accepted_quantity"] == 0
            release = call(alice, "POST", detail_path + "/release",
                           json={"revision": detail["revision"], "reason": "Recorded fulfillment"})
            assert release.status_code == 409
            conflicting = call(reviewer, "POST", review_path,
                               json={"resolution": "retained_original", "evidence": "Conflicting review"})
            assert conflicting.status_code == 409
        assert not ({"accepted", "executing", "quality_review"} & detail["counts"].keys())
    assert db.execute("SELECT count(*) FROM production.job").fetchone() == (4,)
    assert db.execute("SELECT count(*) FROM production.admission_context").fetchone() == (4,)
    assert db.execute("SELECT count(*) FROM production.attempt").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM production.command_intent").fetchone() == (0,)
    assert db.execute("SELECT admission_open,recovery_hold FROM production.control").fetchone() == (False, True)


@pytest.mark.parametrize(("accepted", "rejected", "state"), [(3, 0, "accepted"), (0, 3, "rework_required"),
                                                              (1, 1, "rework_required")],
                         ids=["accepted", "rejected", "partial"])
def test_scoped_inspection_only_after_completed_run(uploads, pg_store, accepted, rejected, state):
    from datetime import datetime, timezone
    from spoolwarden.enterprise.store.repos import production_jobs
    from test_enterprise_pg_job_lifecycle import _paused_run

    call, db, alice, bob, viewer = uploads
    actor = db.execute("SELECT id FROM identity.app_user WHERE username='upload-alice'").fetchone()[0]
    plate, attempt, printer, _, _, op = _paused_run(db, pg_store, actor, expected_quantity=3)
    path = "attempts/" + str(attempt) + "/quality"
    job = db.execute("SELECT job_id FROM production.plate WHERE plate_id=%s", (plate,)).fetchone()[0]
    detail_path = "jobs/" + str(job)
    demand = call(alice, "GET", detail_path).json()
    assert (demand["requested_quantity"], demand["accepted_quantity"], demand["rejected_quantity"],
            demand["pending_quantity"], len(demand["unresolved_attempts"])) == (3, 0, 0, 3, 1)
    attempt_rev = db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone()[0]
    assert demand["unresolved_attempts"] == [{"attempt_id": str(attempt), "plate_id": str(plate),
                                             "state": "paused", "revision": attempt_rev}]
    before = demand["plates"][0]
    assert before["expected_quantity"] == 3
    assert before["state"] == "executing"

    def record(token, revision, good=accepted, bad=rejected):
        return call(token, "POST", path, json={"revision": revision, "accepted": good, "rejected": bad,
                                               "reason": "Fixture inspection of physical units"})

    assert record(alice, before["revision"]).status_code == 409
    assert db.execute("SELECT count(*) FROM production.run_inspection").fetchone() == (0,)
    epoch, enrollment = db.execute("SELECT c.event_epoch,t.generation FROM production.control c "
                                   "CROSS JOIN production.endpoint_target_revision t WHERE t.kind='physical' "
                                   "AND t.target_id=%s", (printer,)).fetchone()
    with pg_store["service"].write.task("production_run_observe") as tx:
        observation = production_jobs.observe_attempt(tx, epoch=epoch, enrollment=enrollment, observation_id=uuid4(),
            attempt_id=attempt, printer_id=printer, generation=1, run="run-42", state="completed",
            artifact_digest="1"*64, plate_id=plate, operation_id=op, occurred_at=datetime.now(timezone.utc),
            proof="correlated_run")
    assert observation["state"] == "completed"
    completed = call(alice, "GET", detail_path).json()
    assert (completed["accepted_quantity"], completed["rejected_quantity"], completed["pending_quantity"],
            len(completed["unresolved_attempts"])) == (0, 0, 3, 0)
    assert completed["unresolved_attempts"] == []
    awaiting = completed["plates"][0]
    assert awaiting["state"] == "quality_review"
    revision = awaiting["revision"]
    assert record(viewer, revision).status_code == 403
    assert record(bob, revision).status_code == 404
    assert record(alice, before["revision"]).status_code == 409
    assert record(alice, revision, 2, 2).status_code == 422
    assert db.execute("SELECT count(*) FROM production.run_inspection").fetchone() == (0,)
    checked = record(alice, revision)
    assert checked.status_code == 200, checked.text
    assert checked.json()["state"] == state
    assert record(alice, revision).status_code == 409
    inspection = db.execute("SELECT accepted,rejected,actor FROM production.run_inspection WHERE attempt_id=%s",
                            (attempt,)).fetchall()
    assert inspection == [(accepted, rejected, actor)]
    final = call(alice, "GET", detail_path).json()
    assert (final["requested_quantity"], final["accepted_quantity"], final["rejected_quantity"],
            final["pending_quantity"], len(final["unresolved_attempts"])) == (3, accepted, rejected, 3-accepted-rejected, 0)
    assert final["open_quantity"] == 3 - accepted
    assert final["unresolved_attempts"] == []
    assert final["plates"][0]["state"] == state
    if (accepted, rejected) in ((1, 1), (3, 0)):
        original_id = checked.json()["inspection_id"]
        current_revision = checked.json()["revision"]
        recounted, damaged = (2, 1) if state == "accepted" else (3, 0)
        correction = {"accepted": recounted, "rejected": damaged, "reason": "Physical recount of all three units",
                      "correction_of": original_id, "revision": current_revision}
        assert call(viewer, "POST", path, json=correction).status_code == 403
        assert call(bob, "POST", path, json=correction).status_code == 404
        assert call(alice, "POST", path, json={**correction, "revision": revision}).status_code == 409
        assert call(alice, "POST", path, json={**correction, "correction_of": str(uuid4())}).status_code == 409
        amended = call(alice, "POST", path, json=correction)
        assert amended.status_code == 200, amended.text
        assert amended.json()["correction_of"] == original_id
        assert amended.json()["state"] == state
        assert call(alice, "POST", path, json={**correction, "revision": amended.json()["revision"]}).status_code == 409
        assert db.execute("SELECT accepted,rejected FROM production.run_inspection WHERE attempt_id=%s ORDER BY revision",
                          (attempt,)).fetchall() == [(accepted, rejected), (recounted, damaged)]
        revised = call(alice, "GET", detail_path).json()
        assert (revised["accepted_quantity"], revised["rejected_quantity"], revised["pending_quantity"]) == (recounted, damaged, 0)
        assert revised["open_quantity"] == 3 - recounted
        assert revised["quality_review_required"] is True
        assert revised["plates"][0]["state"] == state
        assert db.execute("SELECT count(*) FROM production.job").fetchone() == (1,)

def test_cancelled_order_no_longer_contributes_open_or_pending_units(orders, pg_store):
    import hashlib
    from spoolwarden.enterprise.store.repos import production_jobs

    call, db, alice, bob, _, body = orders
    response = call(alice, "POST", "jobs", json=_new_order(call, alice, body))
    assert response.status_code == 201, response.text
    jid = response.json()["job_id"]
    path = "jobs/" + jid
    original = call(alice, "GET", path).json()
    assert (original["requested_quantity"], original["open_quantity"], original["pending_quantity"]) == (2, 2, 2)

    def cancel(token, username):
        owner = db.execute("SELECT id FROM identity.app_user WHERE username=%s", (username,)).fetchone()[0]
        with pg_store["service"].write.user(hashlib.sha256(token.encode()).digest(), expected_user_id=owner) as (tx, _):
            return production_jobs.change(tx, jid, action="cancel", revision=original["revision"],
                                          reason="Owner withdrew the outstanding order.")

    assert cancel(bob, "upload-bob")["outcome"] == "not_found"
    assert cancel(alice, "upload-alice")["outcome"] == "ok"
    detail = call(alice, "GET", path).json()
    assert detail["counts"] == {"cancelled": 2}
    assert {p["plate_id"] for p in detail["plates"]} == {p["plate_id"] for p in original["plates"]}
    assert (detail["requested_quantity"], detail["accepted_quantity"], detail["rejected_quantity"],
            detail["open_quantity"], detail["pending_quantity"]) == (2, 0, 0, 0, 0)
    assert cancel(alice, "upload-alice")["outcome"] == "conflict"
    assert db.execute("SELECT count(*) FROM production.command_intent").fetchone() == (0,)


def test_explicit_rework_preserves_accepted_sibling_in_mounted_detail(uploads, pg_store):
    from test_enterprise_pg_job_lifecycle import _paused_run, _terminal_fact

    call, db, alice, _, _ = uploads
    owner = db.execute("SELECT id FROM identity.app_user WHERE username='upload-alice'").fetchone()[0]
    plate, attempt, printer, _, _, operation = _paused_run(db, pg_store, owner, accepted_sibling=True)
    assert _terminal_fact(db, pg_store, plate, attempt, printer, operation, "failed")["state"] == "failed"
    jid = db.execute("SELECT job_id FROM production.plate WHERE plate_id=%s", (plate,)).fetchone()[0]
    path = "jobs/" + str(jid)
    previous = call(alice, "GET", path).json()
    assert previous["counts"] == {"accepted": 1, "rework_required": 1}
    settled = next(p for p in previous["plates"] if p["state"] == "accepted")
    reply = call(alice, "POST", path + "/validate", json={"revision": previous["revision"], "reason": "Review failed copy"})
    assert reply.status_code == 200, reply.text
    detail = call(alice, "GET", path).json()
    assert detail["counts"] == {"accepted": 1, "held": 1}
    assert next(p for p in detail["plates"] if p["plate_id"] == settled["plate_id"]) == settled
    assert detail["requested_quantity"] == previous["requested_quantity"] == 2
    for projection in (previous, detail):
        assert (projection["accepted_quantity"], projection["rejected_quantity"],
                projection["open_quantity"], projection["pending_quantity"]) == (1, 0, 1, 1)
    assert detail["unresolved_attempts"] == []
    assert db.execute("SELECT state FROM production.attempt WHERE plate_id=%s", (plate,)).fetchall() == [("failed",)]
