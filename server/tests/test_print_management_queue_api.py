"""PM-208 browser-facing production queue, job detail, durable dispatch, RBAC, step-up, and drain API tests."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, demo, envnames, helper, setup_page
from spoolwarden.enterprise import policy, rbac, sessions
from spoolwarden.enterprise.auth import signin
from spoolwarden.enterprise.store.repos import production_dispatch, production_jobs, production_runs
from spoolwarden.plugins.print_management import admission_anchor, fleet, service
from test_enterprise_pg_ctx_catalog_grants import _seed_role
from test_enterprise_pg_job_lifecycle import _paused_run, _terminal_fact
from test_print_management_admission_anchor import host  # noqa: F401 -- POSIX admission anchor fixture.
from test_print_management_ownership import _login


_ORIGIN = "https://workshop-hub:8710"  # Trusted Hub origin for mutating /setup/api/production requests.
_TASK_DISPATCH = "production_dispatch"  # PostgreSQL task name for durable command state transitions.
_CONFIG_DIGEST = "1" * 64  # Deterministic 64-hex effective configuration digest for readiness snapshots.


def _seed_valid_policy(cur) -> int:
    """Seed a minimal valid enterprise policy document that passes schema_table parsing."""
    doc = (
        '<enterprise-policy version="1">'
        '<toggles>'
        '<toggle name="multiuser_login" value="true"/>'
        '<toggle name="rbac" value="true"/>'
        '</toggles>'
        '</enterprise-policy>'
    )
    cur.execute(
        "INSERT INTO policy.document ("
        "  actor_type, actor_id, actor_name, reason, document, document_sha256, "
        "  toggles_on, admins_local_only, password_max_age_days, "
        "  browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
        "  sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
        "  manager_min_aal, admin_min_aal, audit_keep_days"
        ") VALUES ("
        "  'cli', 'root', 'root', 'test', %s, %s, '{multiuser_login,rbac}', false, 0, "
        "  1800, 28800, 86400, 604800, 86400, 604800, 10, 1, 1, 400"
        ") RETURNING version",
        (doc, hashlib.sha256(doc.encode("utf-8")).digest()),
    )
    return int(cur.fetchone()[0])


def _setup_browser_app(monkeypatch, *, draining: bool = False):
    """Build the SetupPage Starlette app with Print Management enabled."""
    cfg = {
        **config.DEFAULTS,
        "modules": {
            **config.DEFAULTS.get("modules", {}),
            "server": True,
            "enterprise": True,
            "print_management": True,
            "printers": True,
            "klipper": True,
        },
        "web": {**config.DEFAULTS.get("web", {}), "lan": ["192.0.2.0/24", "127.0.0.0/8"]},
        "print_management": {"profile": "manual_core", "draining": draining},
    }
    config.save(cfg)
    (config.paths().etc / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(cfg))
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    page = setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"})
    monkeypatch.setattr(page, "_lan", lambda _request: True)
    return Starlette(routes=page.routes())


def _call(client: TestClient, session_token: str | None, method: str, path: str, **kwargs):
    """Invoke a /setup/api/production route with browser session cookie and trusted Origin."""
    headers = dict(kwargs.pop("headers", {}))
    if method.upper() not in ("GET", "HEAD", "OPTIONS"):
        headers.setdefault("Origin", _ORIGIN)
    if session_token is not None:
        headers["Cookie"] = f"{sessions.SESSION_COOKIE}={session_token}"
    else:
        client.cookies.clear()
    return client.request(method, "/setup/api/production/" + path.lstrip("/"), headers=headers, **kwargs)


def _seed_artifact_and_job(db, owner_uid: str, *, project: str = "", pool: str = "hub", status: str = "awaiting_approval"):
    """Insert a minimal artifact, job, and plate row directly for queue listing and scope tests."""
    digest = uuid4().hex * 2
    art_dir = config.paths().state / "production" / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    payload = b"; PM-208 queue fixture\n"
    (art_dir / digest).write_bytes(payload)
    art_id = db.execute(
        "INSERT INTO production.artifact(owner_id,byte_length,digest,project_key) VALUES (%s,%s,%s,%s) RETURNING artifact_id",
        (owner_uid, len(payload), digest, project),
    ).fetchone()[0]
    db.execute(
        "INSERT INTO production.artifact_reference(artifact_id,owner_id,project_key,parser_revision,policy_revision,"
        "manifest_digest,quarantined,parser_manifest) VALUES(%s,%s,%s,'quarantine/1','1',%s,false,%s::jsonb)",
        (art_id, owner_uid, project, digest, '{"disposition":"validated","policy_revision":1}'),
    )
    job_id = db.execute(
        "INSERT INTO production.job(owner_id,artifact_id,project_key,destination) VALUES (%s,%s,%s,%s) RETURNING job_id",
        (owner_uid, art_id, project, pool),
    ).fetchone()[0]
    plate_id = db.execute(
        "INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal,state) "
        "VALUES (%s,%s,%s,%s,0,%s) RETURNING plate_id",
        (job_id, art_id, owner_uid, project, status),
    ).fetchone()[0]
    return str(art_id), str(job_id), str(plate_id)


def _seed_dispatchable_attempt(db, pg_store, owner_uid: str, *, initial_phase: str = "staged", pool_id: str | None = None):
    """Seed an attempt with printer profile, physical observation, and optional readiness snapshot."""
    plate, attempt, printer, _, seed_cmd, op = _paused_run(db, pg_store, owner_uid, initial_phase=initial_phase)
    db.execute("DELETE FROM production.command_outbox WHERE command_id=%s", (seed_cmd,))
    db.execute("DELETE FROM production.command_intent WHERE command_id=%s", (seed_cmd,))
    db.execute("UPDATE production.printer_profile SET configuration_floor=1 WHERE printer_id=%s", (printer,))
    if pool_id is not None:
        # A binding change advances the enrollment generation. Set it before sampling the printer.
        db.execute("UPDATE production.printer_profile SET pool_id=%s WHERE printer_id=%s", (pool_id, printer))
    event_epoch = db.execute("SELECT event_epoch FROM production.control WHERE singleton").fetchone()[0]
    enrollment = db.execute(
        "SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=%s",
        (printer,),
    ).fetchone()[0]
    snap = fleet.PhysicalSnapshot("nozzle-1", "feed-0", "mapping-1", _CONFIG_DIGEST, "physical-1")
    sample = datetime.now(timezone.utc).timestamp()
    obs_state = "printing" if initial_phase == "running" else ("paused" if initial_phase == "paused" else "idle")
    run_id = "run-42" if initial_phase in ("running", "paused") else None
    obs = fleet.Observation("klipper", 1, 1, sample, sample, "online", obs_state, run_id, (), "e" * 32, physical_snapshot=snap)
    with pg_store["service"].write.task("production_ingest") as tx:
        production_runs.record(tx, printer, event_epoch, "collector", obs, [], enrollment)
    if initial_phase in ("running", "paused"):
        last_report, sha = db.execute(
            "SELECT c.last_report, art.digest FROM production.observation_checkpoint c "
            "JOIN production.attempt a ON a.printer_id=c.printer_id "
            "JOIN production.plate p ON p.plate_id=a.plate_id "
            "JOIN production.job j ON j.job_id=p.job_id "
            "JOIN production.artifact art ON art.artifact_id=j.artifact_id "
            "WHERE a.attempt_id=%s",
            (attempt,),
        ).fetchone()
        db.execute(
            "INSERT INTO production.run_observation "
            "(observation_id, attempt_id, printer_id, generation, run_identity, observed_state, "
            "identity_proof, operation_id, occurred_at, artifact_digest, plate_id, event_epoch, enrollment) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                uuid4(),
                attempt,
                printer,
                1,
                "run-42",
                initial_phase,
                "correlated_run",
                uuid4(),
                last_report,
                sha,
                plate,
                event_epoch,
                enrollment,
            ),
        )
    job_id = db.execute("SELECT job_id FROM production.plate WHERE plate_id=%s", (plate,)).fetchone()[0]
    return str(job_id), str(plate), str(attempt), printer, op


def test_queue_jobs_filtering_paging_holds_and_scope_isolation(host, pg_store, pg_role_conn, tmp_path, monkeypatch):
    """GET /setup/api/production/jobs enforces status filtering, bounded paging, hold reasons, and scope isolation."""
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        _seed_role(
            cur,
            "scope-manager",
            {"production.jobs__view": 1, "production.jobs__manage_all": 2, "production.fleet__view": 1},
        )
        alice_uid, alice = _login(cur, "q-alice", "operator")
        bob_uid, bob = _login(cur, "q-bob", "operator")
        _, viewer = _login(cur, "q-viewer", "viewer")
        mgr_uid, manager = _login(cur, "q-manager", "scope-manager")
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    _, j_wait_1, _ = _seed_artifact_and_job(owner, alice_uid, project="proj-a", status="awaiting_approval")
    _, j_wait_2, _ = _seed_artifact_and_job(owner, alice_uid, project="proj-a", status="awaiting_approval")
    _, j_held, _ = _seed_artifact_and_job(owner, alice_uid, project="proj-a", status="held")
    owner.execute(
        "UPDATE production.job SET recovery_held=true WHERE job_id=%s",
        (j_held,),
    )
    _, j_bob, _ = _seed_artifact_and_job(owner, bob_uid, project="proj-b", status="awaiting_approval")
    # Scope manager is assigned to proj-a only; bob's proj-b job must remain invisible to both alice and manager.
    owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES (true) ON CONFLICT DO NOTHING")
    owner.execute(
        "INSERT INTO production.scope_domain(department_key,site_key,project_scope) "
        "VALUES ('dept-a','site-a','proj-a') ON CONFLICT DO NOTHING"
    )
    owner.execute(
        "INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) "
        "VALUES (%s,'proj-a','dept-a','site-a','proj-a') ON CONFLICT DO NOTHING",
        (alice_uid,),
    )
    for scoped_uid in (alice_uid, mgr_uid):
        owner.execute(
            "INSERT INTO production.scope_membership(user_id,department_key,site_key,project_scope,pool_scope) "
            "VALUES (%s,'dept-a','site-a','proj-a','') ON CONFLICT DO NOTHING",
            (scoped_uid,),
        )

    app = _setup_browser_app(monkeypatch)
    with TestClient(app, client=("192.0.2.20", 50000), base_url=_ORIGIN) as client:
        # Unauthenticated request is rejected.
        assert _call(client, None, "GET", "jobs").status_code == 401

        # Bounded paging on alice's jobs.
        p1 = _call(client, alice, "GET", "jobs?offset=0&limit=2")
        assert p1.status_code == 200, p1.text
        d1 = p1.json()
        assert len(d1["jobs"]) == 2 and d1["more"] is True
        p2 = _call(client, alice, "GET", "jobs?offset=2&limit=2")
        assert p2.status_code == 200, p2.text
        d2 = p2.json()
        seen_ids = {j["id"] for j in d1["jobs"]} | {j["id"] for j in d2["jobs"]}
        assert seen_ids == {j_wait_1, j_wait_2, j_held}
        assert j_bob not in seen_ids

        # Invalid paging bounds -> 422.
        assert _call(client, alice, "GET", "jobs?limit=101").status_code == 422
        assert _call(client, alice, "GET", "jobs?offset=-1").status_code == 422

        # Status filtering + hold reasons + omitted status full queue fields.
        for key in ("counts", "hold_reason", "requested_quantity", "accepted_quantity"):
            assert key in d1["jobs"][0]
        held_resp = _call(client, alice, "GET", "jobs?status=held")
        assert held_resp.status_code == 200, held_resp.text
        held_jobs = held_resp.json()["jobs"]
        assert [j["id"] for j in held_jobs] == [j_held]
        assert held_jobs[0].get("hold_reason") == "recovery_hold" and held_jobs[0].get("recovery_held") is True

        rec_held_resp = _call(client, alice, "GET", "jobs?status=recovery_held")
        assert rec_held_resp.status_code == 200, rec_held_resp.text
        assert [j["id"] for j in rec_held_resp.json()["jobs"]] == [j_held]

        unc_resp = _call(client, alice, "GET", "jobs?status=uncertain")
        assert unc_resp.status_code == 200, unc_resp.text
        assert unc_resp.json()["jobs"] == []

        assert _call(client, alice, "GET", "jobs?status=draft").status_code == 422
        assert _call(client, alice, "GET", "jobs?status=validating").status_code == 422

        # Scope isolation: manager sees proj-a jobs, never bob's proj-b job; viewer without scope sees none of alice/bob.
        mgr_ids = {j["id"] for j in _call(client, manager, "GET", "jobs").json()["jobs"]}
        assert {j_wait_1, j_wait_2, j_held} <= mgr_ids and j_bob not in mgr_ids
        vw_ids = {j["id"] for j in _call(client, viewer, "GET", "jobs").json()["jobs"]}
        assert not (vw_ids & {j_wait_1, j_wait_2, j_held, j_bob})
        assert _call(client, bob, "GET", f"jobs/{j_wait_1}").status_code == 404


def test_x0027_control_proof_route_is_a_read():
    path = "/setup/api/production/attempts/11111111-1111-4111-8111-111111111111/control-proof"
    assert rbac.route_permission("GET", path + "?action=resume") == ("production.jobs.view", rbac.RO)
    assert rbac.route_permission("HEAD", path) == ("production.jobs.view", rbac.RO)
    assert rbac.route_permission("POST", path) == ("production.unknown", rbac.RW)


def test_x0027_mounted_control_proof_checks_execution_and_scope(host, pg_store, pg_role_conn, tmp_path, monkeypatch):
    monkeypatch.setenv(envnames.NEW_PREFIX + "STATE", str(tmp_path / "state"))
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        uid, operator = _login(cur, "proof-operator", "operator")
        _, viewer = _login(cur, "proof-viewer", "viewer")
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)
    _, _, attempt, _, _ = _seed_dispatchable_attempt(
        owner, pg_store, uid, initial_phase="running", pool_id="attempt-pool",
    )
    observation = owner.execute(
        "SELECT observation_id FROM production.run_observation WHERE attempt_id=%s", (attempt,),
    ).fetchone()[0]
    path = f"attempts/{attempt}/control-proof"
    app = _setup_browser_app(monkeypatch)
    with TestClient(app, client=("192.0.2.20", 50000), base_url=_ORIGIN) as client:
        proof = _call(client, operator, "GET", f"{path}?action=pause")
        assert proof.status_code == 200, proof.text
        assert proof.json() == {
            "attempt_id": str(attempt), "revision": 1, "state": "running", "observation_id": str(observation),
            "circuit_id": None, "circuit_revision": None,
        }
        assert _call(client, viewer, "GET", f"{path}?action=pause").status_code == 404
        assert _call(client, operator, "GET", f"{path}?action=pause&action=cancel").status_code == 422

        owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES (true)")
        owner.execute(
            "INSERT INTO production.scope_domain VALUES ('dept','site','attempt-project'), ('dept','site','other-project')"
        )
        owner.execute(
            "INSERT INTO production.scope_project_map VALUES (%s,'','dept','site','attempt-project')", (uid,)
        )
        owner.execute(
            "INSERT INTO production.scope_pool_map VALUES (%s,'','attempt-pool','assigned-pool')", (uid,)
        )
        owner.execute(
            "INSERT INTO production.scope_membership VALUES (%s,'dept','site','other-project','')", (uid,)
        )
        assert _call(client, operator, "GET", f"{path}?action=pause").status_code == 404

        owner.execute(
            "INSERT INTO production.scope_membership VALUES "
            "(%s,'dept','site','attempt-project',''), (%s,'dept','site','attempt-project','assigned-pool')",
            (uid, uid),
        )
        scoped_proof = _call(client, operator, "GET", f"{path}?action=pause")
        assert scoped_proof.status_code == 200, scoped_proof.text
        assert scoped_proof.json() == proof.json()
        owner.execute(
            "DELETE FROM production.scope_membership WHERE user_id=%s AND department_key='dept' "
            "AND site_key='site' AND project_scope='attempt-project' AND pool_scope='assigned-pool'",
            (uid,),
        )
        assert _call(client, operator, "GET", f"{path}?action=pause").status_code == 404

        owner.execute(
            "INSERT INTO production.scope_membership VALUES (%s,'dept','site','attempt-project','assigned-pool')",
            (uid,),
        )
        restored_proof = _call(client, operator, "GET", f"{path}?action=pause")
        assert restored_proof.status_code == 200, restored_proof.text
        assert restored_proof.json() == proof.json()


def test_job_detail_qa_without_work_orders_and_202_command_receipts(host, pg_store, pg_role_conn, tmp_path, monkeypatch):
    """Job detail includes plates/attempts/commands/minimal QA; attempt control returns HTTP 202 and tracks states."""
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        admin_uid, admin = _login(cur, "q-admin", "administrator")
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    job_id, plate_id, attempt_id, printer_id, op_id = _seed_dispatchable_attempt(owner, pg_store, admin_uid, initial_phase="running")
    _, _, unc_attempt_id, _, _ = _seed_dispatchable_attempt(owner, pg_store, admin_uid, initial_phase="running")
    _, _, rej_attempt_id, _, _ = _seed_dispatchable_attempt(owner, pg_store, admin_uid, initial_phase="not_started")
    admission_epoch = owner.execute("SELECT admission_epoch FROM production.control WHERE singleton").fetchone()[0]

    app = _setup_browser_app(monkeypatch)
    with TestClient(app, client=("192.0.2.20", 50000), base_url=_ORIGIN) as client:
        # POST /setup/api/production/attempts/{id}/pause returns HTTP 202 with durable command_id.
        attempt_rev = owner.execute(
            "SELECT revision FROM production.attempt WHERE attempt_id=%s",
            (attempt_id,),
        ).fetchone()[0]
        obs_id = owner.execute(
            "SELECT observation_id FROM production.run_observation WHERE attempt_id=%s",
            (attempt_id,),
        ).fetchone()[0]
        cmd_resp = _call(
            client,
            admin,
            "POST",
            f"attempts/{attempt_id}/pause",
            json={"revision": attempt_rev, "observation_id": str(obs_id)},
        )
        assert cmd_resp.status_code == 202, cmd_resp.text
        cmd_id = cmd_resp.json()["command_id"]

        # GET /setup/api/production/commands/{id} distinguishes all durable command states.
        assert _call(client, admin, "GET", f"commands/{cmd_id}").json()["state"] == "pending"

        with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
            lease_gen = production_dispatch.claim(tx, cmd_id, "w1", admission_epoch)["lease_generation"]
        assert _call(client, admin, "GET", f"commands/{cmd_id}").json()["state"] == "claimed"

        with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
            admitted = production_dispatch.admit_send(tx, cmd_id, lease_gen, "w1", admission_epoch, _CONFIG_DIGEST)
            assert admitted["state"] == "send_admitted"
        assert _call(client, admin, "GET", f"commands/{cmd_id}").json()["state"] == "send_admitted"

        with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
            ack = production_dispatch.record_outcome(tx, cmd_id, lease_gen, "w1", "acknowledged", {"ok": True})
            assert ack["state"] == "acknowledged"
        assert _call(client, admin, "GET", f"commands/{cmd_id}").json()["state"] == "acknowledged"

        with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
            conf = production_dispatch.record_outcome(tx, cmd_id, lease_gen, "w1", "confirmed", {"ok": True})
            assert conf["state"] == "confirmed"
        assert _call(client, admin, "GET", f"commands/{cmd_id}").json()["state"] == "confirmed"

        # Verify uncertain and rejected command states via guarded dispatch transitions.
        unc_rev, unc_obs = owner.execute(
            "SELECT a.revision, o.observation_id FROM production.attempt a "
            "JOIN production.run_observation o ON o.attempt_id=a.attempt_id "
            "WHERE a.attempt_id=%s LIMIT 1",
            (unc_attempt_id,),
        ).fetchone()
        unc_resp = _call(
            client,
            admin,
            "POST",
            f"attempts/{unc_attempt_id}/pause",
            json={"revision": unc_rev, "observation_id": str(unc_obs)},
        )
        assert unc_resp.status_code == 202, unc_resp.text
        unc_cmd_id = unc_resp.json()["command_id"]
        with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
            unc_gen = production_dispatch.claim(tx, unc_cmd_id, "w-unc", admission_epoch)["lease_generation"]
            production_dispatch.admit_send(tx, unc_cmd_id, unc_gen, "w-unc", admission_epoch, _CONFIG_DIGEST)
            production_dispatch.record_outcome(tx, unc_cmd_id, unc_gen, "w-unc", "uncertain", {"reason": "lost_ack"})
        unc_receipt = _call(client, admin, "GET", f"commands/{unc_cmd_id}")
        assert unc_receipt.status_code == 200, unc_receipt.text
        assert unc_receipt.json()["state"] == "uncertain"
        unc_job_id = str(owner.execute(
            "SELECT p.job_id FROM production.attempt a JOIN production.plate p USING(plate_id) WHERE a.attempt_id=%s",
            (unc_attempt_id,),
        ).fetchone()[0])
        unc_q = _call(client, admin, "GET", "jobs?status=uncertain")
        assert unc_q.status_code == 200, unc_q.text
        assert unc_job_id in {j["id"] for j in unc_q.json()["jobs"]}

        rej_rev = owner.execute(
            "SELECT revision FROM production.attempt WHERE attempt_id=%s",
            (rej_attempt_id,),
        ).fetchone()[0]
        rej_resp = _call(client, admin, "POST", f"attempts/{rej_attempt_id}/stage", json={"revision": rej_rev})
        assert rej_resp.status_code == 202, rej_resp.text
        rej_cmd_id = rej_resp.json()["command_id"]
        with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
            rej_gen = production_dispatch.claim(tx, rej_cmd_id, "w-rej", admission_epoch)["lease_generation"]
            production_dispatch.admit_send(tx, rej_cmd_id, rej_gen, "w-rej", admission_epoch, _CONFIG_DIGEST)
            production_dispatch.record_outcome(tx, rej_cmd_id, rej_gen, "w-rej", "rejected", {"reason": "stage_failed"})
        rej_receipt = _call(client, admin, "GET", f"commands/{rej_cmd_id}")
        assert rej_receipt.status_code == 200, rej_receipt.text
        assert rej_receipt.json()["state"] == "rejected"

        # Minimal QA inspection works with work_orders disabled (requires terminal attempt + current plate revision).
        qa_plate, qa_attempt, qa_printer, _, _, qa_op = _paused_run(owner, pg_store, admin_uid, initial_phase="paused")
        assert _terminal_fact(owner, pg_store, qa_plate, qa_attempt, qa_printer, qa_op, "completed")["state"] == "completed"
        qa_job, qa_plate_rev = owner.execute(
            "SELECT job_id, revision FROM production.plate WHERE plate_id=%s",
            (qa_plate,),
        ).fetchone()
        qa_resp = _call(
            client,
            admin,
            "POST",
            f"attempts/{qa_attempt}/quality",
            json={"revision": qa_plate_rev, "accepted": 1, "rejected": 0, "reason": "First article verified"},
        )
        assert qa_resp.status_code in (200, 201), qa_resp.text
        assert qa_resp.json()["state"] == "accepted"
        qa_detail = _call(client, admin, "GET", f"jobs/{qa_job}")
        assert qa_detail.status_code == 200, qa_detail.text
        qa_body = qa_detail.json()
        assert qa_body["accepted_quantity"] == 1
        assert qa_body["plates"][0]["state"] == "accepted"

        detail = _call(client, admin, "GET", f"jobs/{job_id}")
        assert detail.status_code == 200, detail.text
        body = detail.json()
        assert body["id"] == job_id
        assert any(p.get("plate_id", p.get("id")) == plate_id for p in body["plates"])
        assert any(a.get("attempt_id", a.get("id")) == attempt_id for a in body.get("attempts", []))
        assert any(c["command_id"] == cmd_id for c in body.get("commands", []))
        assert body.get("work_orders_enabled", False) is False

        # Verify stage, start, cancel, resume endpoints return 202 (or 409 on state mismatch) and never 200/500.
        for op in ("stage", "start", "cancel", "resume"):
            attempt_rev = owner.execute(
                "SELECT revision FROM production.attempt WHERE attempt_id=%s",
                (attempt_id,),
            ).fetchone()[0]
            r = _call(client, admin, "POST", f"attempts/{attempt_id}/{op}", json={"revision": attempt_rev})
            assert r.status_code in (202, 409), (op, r.status_code, r.text)
            if r.status_code == 202:
                assert r.json().get("command_id")


def test_rbac_step_up_409_reconciliation_and_drain_availability(host, pg_store, pg_role_conn, tmp_path, monkeypatch):
    """Verify 403 RBAC, 403 step_up_required, 409 stale/held, reconciliation vs admission, and drain availability."""
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        admin_uid, admin = _login(cur, "q-rbac-admin", "administrator")
        op_uid, operator = _login(cur, "q-rbac-op", "operator")
        _, viewer = _login(cur, "q-rbac-vw", "viewer")
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    job_id, _, attempt_id, _, _ = _seed_dispatchable_attempt(owner, pg_store, op_uid, initial_phase="staged")
    art_id, _, _ = _seed_artifact_and_job(owner, op_uid, status="awaiting_approval")

    app = _setup_browser_app(monkeypatch)
    with TestClient(app, client=("192.0.2.20", 50000), base_url=_ORIGIN) as client:
        # 403 RBAC refusal on direct URLs.
        assert _call(client, viewer, "POST", f"attempts/{attempt_id}/stage", json={"revision": 1}).status_code == 403
        assert _call(client, operator, "POST", f"jobs/{job_id}/approve", json={"revision": 1}).status_code == 403
        assert _call(client, operator, "POST", f"attempts/{attempt_id}/start", json={"revision": 1}).status_code == 403

        # 409 stale revision / held refusal.
        stale = _call(client, admin, "POST", f"attempts/{attempt_id}/stage", json={"revision": 99999})
        assert stale.status_code == 409

        # Explicit admission-contexts -> jobs flow.
        order = {"schema_version": 2, "artifact_id": art_id, "plates": [{"plate_index": 1, "copies": 1}]}
        ctx_resp = _call(client, operator, "POST", "admission-contexts", json=order)
        assert ctx_resp.status_code in (200, 201), ctx_resp.text
        ctx = ctx_resp.json()
        submitted = {**order, "admission_context_id": ctx["admission_context_id"],
                     "admission_epoch": ctx["admission_epoch"], "idempotency_key": ctx["idempotency_key"]}
        created_job = _call(client, operator, "POST", "jobs", json=submitted)
        assert created_job.status_code == 201, created_job.text

        # Unknown context produces submission_reconciliation_required (409) and is visible on submission-reconciliation.
        retired = {**submitted, "admission_context_id": str(uuid4()), "idempotency_key": str(uuid4())}
        rec_refusal = _call(client, operator, "POST", "jobs", json=retired)
        assert rec_refusal.status_code == 409 and rec_refusal.json()["error"] == "submission_reconciliation_required"
        rec_id = rec_refusal.json()["reconciliation_id"]

        # 403 step_up_required propagation on browser routes.
        with monkeypatch.context() as m:
            m.setattr(
                signin,
                "step_up_requirement",
                lambda fn_key, level, principal, pol: {
                    "required_aal": 2,
                    "max_age_s": 300,
                    "pending_ref": "su_pm208",
                    "options": [{"id": "totp"}],
                },
            )
            su = _call(client, admin, "POST", f"jobs/{job_id}/approve", json={"revision": 1})
            assert su.status_code == 403 and su.json()["error"] == "step_up_required"

    # During drain: status reports draining=True, admission_open=False; reconciliation + pause/cancel remain available.
    drain_app = _setup_browser_app(monkeypatch, draining=True)
    with TestClient(drain_app, client=("192.0.2.20", 50000), base_url=_ORIGIN) as client:
        st = _call(client, admin, "GET", "status")
        assert st.status_code == 200, st.text
        assert st.json()["draining"] is True
        assert _call(client, admin, "GET", "submission-reconciliation").status_code == 200
        assert _call(
            client,
            admin,
            "POST",
            f"submission-reconciliation/{rec_id}/resolve",
            json={"resolution": "explicit_new_order", "evidence": "Confirmed during drain"},
        ).status_code == 200
        assert _call(client, admin, "POST", f"attempts/{attempt_id}/stage", json={"revision": 1}).status_code == 503
        assert _call(client, admin, "POST", f"attempts/{attempt_id}/pause", json={"revision": 1}).status_code in (202, 409)


def test_job_hold_release_clears_hold_reason_and_surfaces_blob_hold(host, pg_store, pg_role_conn, tmp_path, monkeypatch):
    """Releasing/approving a held job clears stale hold_reason; active artifact_blob_hold surfaces blob_hold_reason."""
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        admin_uid, admin = _login(cur, "q-hold-admin", "administrator")
        op_uid, operator = _login(cur, "q-hold-op", "operator")
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    art_id, _, _ = _seed_artifact_and_job(owner, op_uid, status="awaiting_approval")
    digest = owner.execute("SELECT digest FROM production.artifact WHERE artifact_id=%s", (art_id,)).fetchone()[0]

    app = _setup_browser_app(monkeypatch)
    with TestClient(app, client=("192.0.2.20", 50000), base_url=_ORIGIN) as client:
        order = {"schema_version": 2, "artifact_id": art_id, "plates": [{"plate_index": 1, "copies": 1}]}
        ctx_resp = _call(client, operator, "POST", "admission-contexts", json=order)
        assert ctx_resp.status_code in (200, 201), ctx_resp.text
        ctx = ctx_resp.json()
        submitted = {
            **order,
            "admission_context_id": ctx["admission_context_id"],
            "admission_epoch": ctx["admission_epoch"],
            "idempotency_key": ctx["idempotency_key"],
        }
        created = _call(client, operator, "POST", "jobs", json=submitted)
        assert created.status_code == 201, created.text
        job_id = created.json()["job_id"]

        hold_r = _call(client, operator, "POST", f"jobs/{job_id}/hold", json={"revision": 1, "reason": "Manual hold check"})
        assert hold_r.status_code == 200, hold_r.text
        held_detail = _call(client, operator, "GET", f"jobs/{job_id}").json()
        assert held_detail["hold_reason"] == "Manual hold check"

        rel_r = _call(client, operator, "POST", f"jobs/{job_id}/release", json={"revision": 2, "reason": "Blocker resolved"})
        assert rel_r.status_code == 200, rel_r.text
        released_detail = _call(client, operator, "GET", f"jobs/{job_id}").json()
        assert released_detail["hold_reason"] is None

        app_r = _call(client, admin, "POST", f"jobs/{job_id}/approve", json={"revision": 3})
        assert app_r.status_code == 200, app_r.text
        approved_detail = _call(client, operator, "GET", f"jobs/{job_id}").json()
        assert approved_detail["hold_reason"] is None
        queue_entry = next(j for j in _call(client, operator, "GET", "jobs").json()["jobs"] if j["id"] == job_id)
        assert queue_entry["hold_reason"] is None

        owner.execute(
            "INSERT INTO production.artifact_blob_hold(digest, expected_byte_length, reason) "
            "VALUES (%s, 1, 'missing_blob') ON CONFLICT (digest) DO UPDATE SET reason='missing_blob', resolved_at=NULL, resolved_by=NULL",
            (digest,),
        )
        blob_detail = _call(client, operator, "GET", f"jobs/{job_id}").json()
        assert blob_detail["blob_hold_reason"] == "missing_blob"
        assert blob_detail["hold_reason"] == "missing_blob"
