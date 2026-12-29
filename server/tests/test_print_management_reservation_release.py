"""D860: after a restore a person settles every held material reservation, and the Hub takes jobs again."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from threading import Barrier
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from spoolwarden import backup, cli, config
from spoolwarden.api import create_app
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store.repos import production_assignment
from spoolwarden.plugins.print_management import admission_anchor, service
from test_enterprise_pg_job_lifecycle import _session
from test_enterprise_pg_reservations import _plan_and_assign, _ready_assignment
from test_enterprise_pg_restore_scope import _release
from test_print_management_admission_anchor import host  # noqa: F401 -- fixture
from test_print_management_ownership import _login
from test_print_management_recovery_pm211 import _seed_valid_policy, _setup_backup_env

_ONE = 148.5  # grams one assignment of `_ready_assignment` sets aside: 135 g and its 10 percent


def _client():
    """The API as the Hub serves it, without printers or cameras."""
    return TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object()))


def _bearer(token):
    """The sign-in header for `token`."""
    return {"Authorization": f"Bearer {token}"}


def _new_job(client, token, data):
    """Upload `data` and submit it as a job; the answer of the last call."""
    headers = _bearer(token)
    declared = {"filename": "after.gcode", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    upload = client.post("/api/production/v1/uploads", headers=headers, json=declared).json()["upload_id"]
    assert client.put(f"/api/production/v1/uploads/{upload}/chunks",
                      headers={**headers, "Upload-Offset": "0"}, content=data).status_code == 200
    artifact = client.post(f"/api/production/v1/uploads/{upload}/finalize", headers=headers).json()["artifact_id"]
    order = {"schema_version": 2, "artifact_id": artifact, "plates": [{"plate_index": 1, "copies": 1}]}
    context = client.post("/api/production/v1/admission-contexts", headers=headers, json=order)
    assert context.status_code in (200, 201), context.text
    order.update({k: context.json()[k] for k in ("admission_context_id", "admission_epoch", "idempotency_key")})
    return client.post("/api/production/v1/jobs", headers=headers, json=order)


def test_every_held_reservation_is_settled_and_the_hub_takes_jobs_again(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch
):
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store, backend="native")
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    # Three assigned plates, each with an attempt, a claim and a reservation: one not started, two printing.
    real_read = admission_anchor.read  # `_ready_assignment` replaces it; the restore needs the real one
    attempts = []
    jobs = []
    for name in ("unsent", "running", "done"):
        uid, token = _session(owner, f"resv-{name}")
        plate, body, _ = _ready_assignment(owner, pg_store, uid, monkeypatch, remaining=1000)
        result = _plan_and_assign(pg_store["service"].write, token, uid, plate, body)
        assert result["outcome"] == "ok", result
        attempts.append(body["attempt_id"])
        jobs.append(str(owner.execute("SELECT job_id FROM production.plate WHERE plate_id=%s", (plate,)).fetchone()[0]))
        if name != "unsent":
            for revision, before, after in ((2, "allocated", "staging"), (3, "staging", "staged"),
                                            (4, "staged", "starting"), (5, "starting", "running")):
                owner.execute("INSERT INTO production.lifecycle_fact(machine,subject_id,from_state,to_state,revision,"
                              "actor,evidence) VALUES('attempt',%s,%s,%s,%s,%s,'{}')",
                              (body["attempt_id"], before, after, revision, uid))
                owner.execute("UPDATE production.attempt SET state=%s,revision=%s,run_identity='run-1' "
                              "WHERE attempt_id=%s", (after, revision, body["attempt_id"]))
    monkeypatch.setattr(admission_anchor, "read", real_read)
    unsent, running, done = attempts

    archive = backup.create()
    _release(owner)
    assert backup.restore(archive, yes=True, run=lambda cmd: 0) == 0
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(config.load()))
    owner = pg_role_conn("sw_owner", autocommit=True)
    for table in ("attempt", "execution_claim", "material_reservation"):
        assert owner.execute(f"SELECT state FROM production.{table}").fetchall() == [("uncertain",)] * 3, table
    reservation = {str(a): str(r) for a, r in owner.execute(
        "SELECT attempt_id,reservation_id FROM production.material_reservation").fetchall()}
    assert cli.main(["print-management", "admission-anchor", "--recover"]) == 0
    with owner.transaction(), owner.cursor() as cur:
        admin_uid, admin = _login(cur, "resv-admin", "administrator")
        _, operator = _login(cur, "resv-operator", "operator")

    with _client() as client:
        def settle(attempt, choice, token=admin):
            return client.post(f"/api/production/v1/reservations/{reservation[attempt]}/reconcile",
                               headers=_bearer(token), json={"choice": choice, "evidence": "looked at the spool"})

        for attempt in attempts:  # the print is not settled yet
            assert settle(attempt, "release").status_code == 409
        for attempt, target in ((unsent, "not_started"), (running, "running"), (done, "completed")):
            revision = owner.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s",
                                     (attempt,)).fetchone()[0]
            body = {"revision": revision, "target_state": target, "evidence": "looked at the printer"}
            if target != "not_started":
                body["run_identity"] = "run-1"
            answer = client.post(f"/api/production/v1/attempts/{attempt}/reconcile", headers=_bearer(admin), json=body)
            assert answer.status_code == 200, answer.text
        assert cli.main(["print-management", "admission-anchor", "--clear-recovery-hold", "--evidence", "early"]) != 0

        shown = client.get(f"/api/production/v1/jobs/{jobs[0]}", headers=_bearer(admin)).json()["attempts"][0]
        assert shown["uncertain_reservations"] == [
            {"reservation_id": reservation[unsent], "channel": 0, "reserved_g": _ONE}]

        assert settle(unsent, "release", operator).status_code == 403
        assert settle(unsent, "consumed").status_code == 422
        assert settle(unsent, "keep").status_code == 409     # nothing would ever end it
        assert settle(running, "release").status_code == 409  # the print still draws from the spool
        released = settle(unsent, "release")
        assert released.status_code == 200, released.text
        assert released.json()["state"] == "released"
        assert settle(unsent, "release").status_code == 409
        kept = settle(running, "keep")
        assert kept.status_code == 200, kept.text
        assert kept.json()["state"] == "held"

        # Two people at once: one is answered, the other is told it is closed.
        barrier = Barrier(2)

        def race(action):
            digest = hashlib.sha256(admin.encode()).digest()
            with store.get("service").write.user(digest, expected_user_id=admin_uid) as (tx, _):
                barrier.wait(timeout=10)
                return production_assignment.reconcile_reservation_resolve(
                    tx, reservation[done], action, "counted the spool")

        with ThreadPoolExecutor(2) as pool:
            outcomes = sorted(r["outcome"] for r in pool.map(race, ("released", "released")))
        assert outcomes == ["conflict", "ok"]

        assert sorted(r[0] for r in owner.execute("SELECT state FROM production.material_reservation").fetchall()) == [
            "held", "released", "released"]
        assert owner.execute("SELECT sum(outstanding_g),sum(uncertain_count) FROM production.spool_guard"
                             ).fetchone() == (_ONE, 0)
        assert owner.execute("SELECT count(*) FROM production.private_event WHERE kind='reservation.changed' "
                             "AND source='manual_reconcile' AND payload->>'actor_id'=%s",
                             (str(admin_uid),)).fetchone()[0] == 3

        assert cli.main(["print-management", "admission-anchor", "--clear-recovery-hold", "--evidence", "settled"]) == 0
        assert cli.main(["print-management", "admission-anchor", "--open-intake"]) == 0
        job = _new_job(client, admin, b"; a job after the restore\n")
        assert job.status_code == 201, job.text
