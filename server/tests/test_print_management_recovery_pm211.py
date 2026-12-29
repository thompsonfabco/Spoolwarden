"""PM-211 recovery, encrypted backup/restore, blob hold, RuleJournal fencing, anchor rotation, and drain tests."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import shutil
import sqlite3
import stat
from types import SimpleNamespace
from uuid import uuid4
import zipfile

import enterprise_seal
import pytest
from starlette.testclient import TestClient

from spoolwarden import backup, cli, config, demo, inventory_backends, inventory_identity, modules
from spoolwarden.api import create_app
from spoolwarden.cli import context
from spoolwarden.backup import assurance
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store.repos import (
    production_dispatch,
    production_jobs,
    production_reservations,
    production_runs,
)
from spoolwarden.plugins.print_management import (
    admission_anchor,
    dispatch,
    dispatch_ports,
    fleet,
    service,
    usage_cutover,
)
from spoolwarden.plugins.print_management.fleet import Observation, PhysicalSnapshot
from spoolwarden.rule_journal import FILE as RULE_JOURNAL_FILE, RuleJournal
from test_enterprise_pg_job_lifecycle import _paused_run, _session, _terminal_fact
from test_enterprise_pg_restore_scope import _ci, _release
from test_print_management_admission_anchor import host  # noqa: F401 -- POSIX admission anchor fixture.
from test_print_management_ownership import _login


_BACKUP_PASSWORD = "pm211-recovery-test-password"  # Deterministic passphrase for encrypted test backups.
_CONFIG_DIGEST = "1" * 64  # Deterministic 64-hex effective configuration digest.
_TASK_DISPATCH = "production_dispatch"  # PostgreSQL task name for command outbox operations.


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


def _setup_backup_env(tmp_path, monkeypatch, pg_store, *, backend: str = "spoolman"):
    """Configure isolated FK_ETC, FK_STATE, FK_BACKUPS, database.xml, and backup password."""
    db_xml = (config.paths().etc / "enterprise" / "database.xml").read_bytes()
    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir(exist_ok=True)
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FK_OPT", str(tmp_path / "opt"))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_SPOOLMAN_DB", str(tmp_path / "spoolman" / "spoolman.db"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    (tmp_path / "etc" / "enterprise").mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc" / "enterprise" / "database.xml").write_bytes(db_xml)
    (tmp_path / "etc").chmod(0o750)
    (tmp_path / "state").chmod(0o750)
    for sub in ("production", "production/quarantine", "production/artifacts"):
        sub_dir = tmp_path / "state" / sub
        sub_dir.mkdir(parents=True, exist_ok=True)
        sub_dir.chmod(0o750)
    monkeypatch.setattr(admission_anchor, "_trusted_owner", os.geteuid)
    monkeypatch.setattr(context, "_require_root", lambda: True)
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "kitbox")
    enterprise_seal.fast_scrypt(monkeypatch)
    cfg = {
        **config.DEFAULTS,
        "modules": {
            **config.DEFAULTS.get("modules", {}),
            "server": True,
            "enterprise": True,
            "print_management": True,
            "printers": True,
            "klipper": True,
            "spoolman": backend == "spoolman",
        },
        "inventory_backend": backend,
        "spoolman_url": inventory_backends.NATIVE_URL if backend == "native" else "http://writer.invalid",
        "print_management": {"profile": "manual_core", "draining": False},
    }
    config.save(cfg)
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(cfg))
    backup.write_password(_BACKUP_PASSWORD)
    if backend == "spoolman":
        from test_inventory_migration import _spoolman_db
        (tmp_path / "spoolman").mkdir(exist_ok=True)
        _spoolman_db(tmp_path / "spoolman" / "spoolman.db")      # a real v0.27.0 file: its backup is imported on restore
    if backend == "native":
        native_db_path = tmp_path / "native-inventory.db"
        monkeypatch.setenv("FK_NATIVE_INVENTORY_DB", str(native_db_path))
        ndb = sqlite3.connect(native_db_path)
        ndb.execute("CREATE TABLE vendor(id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL)")
        ndb.execute(
            "CREATE TABLE filament(id INTEGER PRIMARY KEY AUTOINCREMENT, vendor_id INTEGER "
            "REFERENCES vendor(id), payload TEXT NOT NULL)"
        )
        ndb.execute(
            "CREATE TABLE spool(id INTEGER PRIMARY KEY AUTOINCREMENT, filament_id INTEGER NOT NULL "
            "REFERENCES filament(id), payload TEXT NOT NULL)"
        )
        ndb.execute("INSERT INTO vendor VALUES (1, '{\"id\":1,\"name\":\"PM211 Vendor\"}')")
        ndb.execute("INSERT INTO filament VALUES (1, 1, '{\"id\":1,\"name\":\"PM211 Native PLA\"}')")
        ndb.execute("INSERT INTO spool VALUES (1, 1, '{\"id\":1,\"name\":\"PM211 Native Spool\"}')")
        ndb.execute("PRAGMA user_version=1")
        ndb.commit()
        ndb.close()
    monkeypatch.setattr(demo, "is_on", lambda: False)
    return cfg


def _seed_send_admitted(owner, pg_store, uid, operator, *, write_blob: bool = True, corrupt_blob: bool = False):
    """Seed an attempt with an unresolved send_admitted command and optional missing/corrupt artifact blob."""
    plate, attempt, printer, _, seed_cmd, _ = _paused_run(owner, pg_store, uid, initial_phase="staged")
    owner.execute("DELETE FROM production.command_outbox WHERE command_id=%s", (seed_cmd,))
    owner.execute("DELETE FROM production.command_intent WHERE command_id=%s", (seed_cmd,))
    owner.execute("UPDATE production.printer_profile SET configuration_floor=1 WHERE printer_id=%s", (printer,))
    circuit = uuid4()
    owner.execute("INSERT INTO production.circuit_profile VALUES(%s,1,1200,20,true,%s,now())", (circuit, uid))
    owner.execute("INSERT INTO production.circuit_binding VALUES(%s,1,'station',%s,true,800)", (circuit, printer))
    owner.execute("INSERT INTO production.circuit_guard VALUES(%s,1)", (circuit,))

    event_epoch = owner.execute("SELECT event_epoch FROM production.control WHERE singleton").fetchone()[0]
    enrollment = owner.execute(
        "SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=%s",
        (printer,),
    ).fetchone()[0]
    snapshot = PhysicalSnapshot("nozzle-1", "feed-0", "mapping-1", _CONFIG_DIGEST, "physical-1")
    sample = datetime.now(timezone.utc).timestamp()
    obs = Observation("klipper", 1, 1, sample, sample, "online", "idle", None, (), "e" * 32, physical_snapshot=snapshot)
    with pg_store["service"].write.task("production_ingest") as tx:
        production_runs.record(tx, printer, event_epoch, "collector", obs, [], enrollment)

    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **kw: {}))) as client:
        preview = client.post(
            f"/api/production/v1/fleet/{printer}/readiness",
            headers={"Authorization": f"Bearer {operator}"},
            json={"review_plate_id": str(plate)},
        )
        assert preview.status_code == 200, preview.text
        rbody = {k: v for k, v in preview.json().items() if k != "outcome"}
        rbody["checklist"] = {
            "bed_cleared": True,
            "plate_checked": True,
            "tool_checked": True,
            "filament_checked": True,
            "area_safe": True,
        }
        res = client.post(
            f"/api/production/v1/fleet/{printer}/readiness",
            headers={"Authorization": f"Bearer {operator}"},
            json=rbody,
        )
        assert res.status_code == 201, res.text
        readiness_id = res.json()["readiness_id"]

    job_id, art_id = owner.execute(
        "SELECT j.job_id, j.artifact_id FROM production.plate p JOIN production.job j USING(job_id) WHERE p.plate_id=%s",
        (plate,),
    ).fetchone()
    digest, byte_len = owner.execute(
        "SELECT digest, byte_length FROM production.artifact WHERE artifact_id=%s",
        (art_id,),
    ).fetchone()
    epoch = owner.execute("SELECT admission_epoch FROM production.control WHERE singleton").fetchone()[0]
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        enq = production_dispatch.enqueue(
            tx, attempt, "start", 1, uuid4(), epoch, readiness_id=readiness_id, circuit_id=circuit, circuit_revision=1
        )
    assert enq["outcome"] == "ok", enq
    cmd_id = enq["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        claimed = production_dispatch.claim(tx, cmd_id, "w1", epoch, lease_s=60)
    assert claimed["state"] == "claimed", claimed
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        admitted = production_dispatch.admit_send(
            tx, cmd_id, claimed["lease_generation"], "w1", epoch, _CONFIG_DIGEST, circuit, 1
        )
    assert admitted["outcome"] == "ok" and admitted["state"] == "send_admitted", admitted

    art_path = config.paths().state / "production" / "artifacts" / digest
    art_path.parent.mkdir(parents=True, exist_ok=True)
    if write_blob:
        art_path.write_bytes((b"X" * byte_len) if corrupt_blob else (b"; valid\n" + b"0" * max(0, byte_len - 8))[:byte_len])
    elif art_path.exists():
        art_path.unlink()
    return job_id, plate, attempt, printer, art_id, cmd_id, digest


@pytest.mark.parametrize("blob_mode", ["missing_blob", "digest_mismatch"])
def test_at012_backup_during_unresolved_send_and_missing_blob_restores_isolated_disarmed_held(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch, blob_mode
):
    """AT-012: backup during send_admitted + missing/corrupt blob restores disarmed, held, and blocks replay."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        uid, operator = _login(cur, f"at012-{blob_mode}", "administrator")
        initial_epoch = admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)
    initial_event_epoch = owner.execute("SELECT event_epoch FROM production.control WHERE singleton").fetchone()[0]

    job_id, plate_id, attempt_id, printer_id, _, cmd_id, digest = _seed_send_admitted(
        owner,
        pg_store,
        uid,
        operator,
        write_blob=(blob_mode == "digest_mismatch"),
        corrupt_blob=(blob_mode == "digest_mismatch"),
    )
    archive = backup.create()
    drill_res = assurance.inspect_retained(archive.name, drill=True)
    assert drill_res["integrity"] == "verified" and drill_res["drill"] == "isolated"
    assert {"digest": digest, "reason": blob_mode} in drill_res["production_blobs"]["held"]

    _release(owner)
    assert backup.restore(archive, yes=True, run=lambda cmd: 0) == 0
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(config.load()))

    owner = pg_role_conn("sw_owner", autocommit=True)
    adm_epoch, adm_open, rec_hold, ev_epoch = owner.execute(
        "SELECT admission_epoch, admission_open, recovery_hold, event_epoch FROM production.control WHERE singleton"
    ).fetchone()
    assert adm_open is False and rec_hold is True
    assert adm_epoch != initial_epoch and ev_epoch != initial_event_epoch
    assert owner.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (attempt_id,)).fetchone()[0] == "uncertain"
    assert owner.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd_id,)).fetchone()[0] == "uncertain"
    assert owner.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s", (attempt_id,)).fetchone()[0] == "uncertain"
    assert owner.execute(
        "SELECT count(*) FROM production.readiness WHERE printer_id=%s AND invalidated_at IS NULL AND consumed_at IS NULL",
        (printer_id,),
    ).fetchone()[0] == 0
    assert owner.execute(
        "SELECT ready_snapshot FROM production.printer_guard WHERE printer_id=%s",
        (printer_id,),
    ).fetchone()[0] is None
    assert owner.execute("SELECT recovery_held FROM production.job WHERE job_id=%s", (job_id,)).fetchone()[0] is True
    hold_reason = owner.execute(
        "SELECT reason FROM production.artifact_blob_hold WHERE digest=%s AND resolved_at IS NULL",
        (digest,),
    ).fetchone()
    assert hold_reason is not None and hold_reason[0] == blob_mode

    # Zero replay on execute_command / reconcile_tick.
    sent = []
    fake_port = SimpleNamespace(
        inspect_preflight=lambda *a, **kw: sent.append("preflight"),
        stage=lambda *a, **kw: sent.append("stage"),
        start=lambda *a, **kw: sent.append("start"),
    )
    printers = SimpleNamespace(production_dispatch_port=lambda pid: fake_port)
    exec_res = dispatch.execute_command(printers, cmd_id, worker_id="w-post-restore")
    assert exec_res.get("outcome") in ("held", "conflict", "rejected", "not_found", "pre_send_aborted")
    dispatch.reconcile_tick()
    assert sent == []

    # Reconcile uncertain attempt/command and align anchor before clearing recovery hold; held blob still blocks enqueue.
    rev = owner.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt_id,)).fetchone()[0]
    fresh_tok = f"at012-post-{uuid4().hex}"
    fresh_digest = hashlib.sha256(fresh_tok.encode()).digest()
    owner.execute(
        "INSERT INTO auth.session(token_hash,user_id,kind,client_type,auth_method,amr,aal,phishing_resistant,"
        "auth_time,expires_at,abs_expires_at,idle_s,sliding_s) "
        "VALUES (sha256(%s),%s,'browser','web','local',ARRAY['pwd'],1,false,now(),"
        "now()+interval '1 hour',now()+interval '8 hours',1800,0)",
        (fresh_digest, uid),
    )
    with store.get("service").write.user(fresh_digest, expected_user_id=uid) as (tx, _):
        rec = production_dispatch.reconcile_attempt(
            tx,
            attempt_id,
            rev,
            "not_started",
            None,
            "verified no start on printer",
            command_id=cmd_id,
            command_outcome="rejected",
        )
    assert rec["outcome"] == "ok", rec
    assert cli.main(["print-management", "admission-anchor", "--recover"]) == 0
    assert cli.main(["print-management", "admission-anchor", "--clear-recovery-hold", "--evidence", "verified"]) == 0
    assert cli.main(["print-management", "admission-anchor", "--open-intake"]) == 0
    post_epoch = owner.execute("SELECT admission_epoch FROM production.control WHERE singleton").fetchone()[0]
    qual_id, approval_id = owner.execute(
        "SELECT qualification_id, approval_id FROM production.attempt WHERE attempt_id=%s",
        (attempt_id,),
    ).fetchone()
    plate_rev = owner.execute("SELECT revision FROM production.plate WHERE plate_id=%s", (plate_id,)).fetchone()[0]
    with store.get("service").write.user(fresh_digest, expected_user_id=uid) as (tx, _):
        plan_res = production_reservations.plan(tx, plate_id, printer_id, qual_id, approval_id, uuid4(), plate_rev)
        assert plan_res == {"outcome": "held", "reason_code": "missing_blob"}

    # Keep an active claim on the held-blob attempt so enqueue hits artifact_blob_held (not conflict).
    owner.execute(
        "INSERT INTO production.execution_claim(claim_id, attempt_id, printer_id, generation, lease_owner, lease_until, state) "
        "VALUES (%s, %s, %s, 99, 'w-blob-check', now() + interval '1 hour', 'active')",
        (uuid4(), attempt_id, printer_id),
    )
    with store.get("service").write.user(fresh_digest, expected_user_id=uid) as (tx, _):
        enq = production_dispatch.enqueue(tx, attempt_id, "stage", rev + 1, uuid4(), post_epoch)
        assert enq == {"outcome": "held", "reason_code": "missing_blob"}

    # admit_send rejects with missing_blob when blob hold becomes active before send admission.
    owner.execute("UPDATE production.job SET recovery_held=false WHERE job_id=%s", (job_id,))
    owner.execute(
        "UPDATE production.artifact_blob_hold SET resolved_at=now(), resolved_by='test', evidence='temp' WHERE digest=%s",
        (digest,),
    )
    plate_state, plate_rev = owner.execute(
        "SELECT state, revision FROM production.plate WHERE plate_id=%s",
        (plate_id,),
    ).fetchone()
    if plate_state == "awaiting_approval":
        job_rev = owner.execute("SELECT revision FROM production.job WHERE job_id=%s", (job_id,)).fetchone()[0]
        with owner.transaction(), owner.cursor() as cur:
            uid_rev, reviewer = _login(cur, f"at012-rev-{blob_mode}", "administrator")
        with store.get("service").write.user(hashlib.sha256(reviewer.encode()).digest(), expected_user_id=uid_rev) as (tx, _):
            app_res = production_jobs.change(tx, job_id, action="approve", revision=job_rev, reason="approved")
            assert app_res["outcome"] == "ok", app_res
        plate_state, plate_rev = owner.execute(
            "SELECT state, revision FROM production.plate WHERE plate_id=%s",
            (plate_id,),
        ).fetchone()
    next_to_assigned = {
        "rework_required": "validating",
        "held": "validating",
        "validating": "queued",
        "awaiting_approval": "queued",
        "queued": "assigned",
    }
    while plate_state != "assigned":
        next_state = next_to_assigned[plate_state]
        plate_rev += 1
        owner.execute(
            "INSERT INTO production.lifecycle_fact(machine, subject_id, from_state, to_state, revision, actor, evidence) "
            "VALUES ('plate', %s, %s, %s, %s, %s, '{}'::jsonb)",
            (plate_id, plate_state, next_state, plate_rev, uid),
        )
        owner.execute(
            "UPDATE production.plate SET state=%s, revision=%s WHERE plate_id=%s",
            (next_state, plate_rev, plate_id),
        )
        plate_state = next_state
    owner.execute("UPDATE production.material_reservation SET state='released' WHERE attempt_id=%s", (attempt_id,))
    owner.execute("UPDATE production.execution_claim SET state='released' WHERE attempt_id=%s", (attempt_id,))
    has_approve = owner.execute(
        "SELECT EXISTS("
        "  SELECT 1 FROM production.job_review r JOIN production.job j USING (job_id)"
        "  WHERE r.job_id=%s AND r.action='approve' AND r.digest=j.request_digest"
        "    AND r.expires_at>clock_timestamp() AND r.actor<>j.owner_id"
        "    AND NOT EXISTS("
        "      SELECT 1 FROM production.job_review rev"
        "      WHERE rev.job_id=r.job_id AND rev.action IN ('hold','release') AND rev.revision>r.revision"
        "    )"
        ")",
        (job_id,),
    ).fetchone()[0]
    if not has_approve:
        owner.execute(
            "INSERT INTO production.job_review(job_id, action, actor, reason, digest, revision, evidence, expires_at) "
            "SELECT j.job_id, 'approve', %s, 'approved', j.request_digest, "
            "COALESCE((SELECT MAX(revision) FROM production.job_review WHERE job_id=j.job_id), 0) + 1, "
            "'{}'::jsonb, now() + interval '1 hour' "
            "FROM production.job j WHERE j.job_id=%s AND j.request_digest IS NOT NULL",
            (f"{uid}-reviewer", job_id),
        )
    assert owner.execute(
        "SELECT p.state, j.recovery_held FROM production.plate p JOIN production.job j USING (job_id) WHERE p.plate_id=%s",
        (plate_id,),
    ).fetchone() == ("assigned", False)
    if not owner.execute("SELECT EXISTS(SELECT 1 FROM production.idempotency_receipt WHERE job_id=%s)", (job_id,)).fetchone()[0]:
        sub_key = uuid4()
        req_digest = owner.execute("SELECT request_digest FROM production.job WHERE job_id=%s", (job_id,)).fetchone()[0]
        ctx_id = owner.execute(
            "INSERT INTO production.admission_context(origin_epoch, owner_id, project_key, operation, destination, "
            "submission_key, request_digest, normalization_version, issued_at, expires_at) "
            "VALUES (%s, %s, '', 'submit', 'hub', %s, %s, 1, now(), now() + interval '1 hour') RETURNING context_id",
            (post_epoch, uid, sub_key, req_digest),
        ).fetchone()[0]
        owner.execute(
            "INSERT INTO production.idempotency_receipt(owner_id, project_key, operation, submission_key, "
            "origin_epoch, context_id, request_digest, job_id, original_outcome, recorded_at, retain_until) "
            "VALUES (%s, '', 'submit', %s, %s, %s, %s, %s, 'admitted', now(), now() + interval '14 months')",
            (uid, sub_key, post_epoch, ctx_id, req_digest, job_id),
        )
    owner.execute("ALTER TABLE production.artifact_reference DISABLE TRIGGER artifact_reference_immutable")
    try:
        owner.execute(
            "UPDATE production.artifact_reference r SET parser_manifest='{\"disposition\":\"validated\"}'::jsonb "
            "FROM production.job j WHERE j.job_id=%s AND r.reference_id=j.reference_id",
            (job_id,),
        )
    finally:
        owner.execute("ALTER TABLE production.artifact_reference ENABLE TRIGGER artifact_reference_immutable")
    assert owner.execute("SELECT production.job_preflight(%s)", (job_id,)).fetchone()[0] is True
    attempt2_id = uuid4()
    owner.execute(
        "INSERT INTO production.cost_basis_snapshot(attempt_id, plate_id, owner_id, project_key, captured_at, effective_at, "
        "authority_id, source_spool_id, registration_marker, source_revision, source_price, source_unit, priced_grams, "
        "currency, currency_revision, missing_reason, usage_input_id, rate_evidence, retain_until) "
        "SELECT %s, plate_id, owner_id, project_key, captured_at, effective_at, authority_id, source_spool_id, "
        "registration_marker, source_revision, source_price, source_unit, priced_grams, currency, currency_revision, "
        "missing_reason, usage_input_id, rate_evidence, retain_until "
        "FROM production.cost_basis_snapshot WHERE attempt_id=%s",
        (attempt2_id, attempt_id),
    )
    owner.execute(
        "INSERT INTO production.attempt(attempt_id, plate_id, artifact_id, approval_id, owner_id, project_key, printer_id, "
        "qualification_id, configuration_digest, configuration_revision, revision, state, no_start_proven) "
        "SELECT %s, plate_id, artifact_id, approval_id, owner_id, project_key, printer_id, qualification_id, "
        "configuration_digest, configuration_revision, 1, 'not_started', false "
        "FROM production.attempt WHERE attempt_id=%s",
        (attempt2_id, attempt_id),
    )
    owner.execute(
        "INSERT INTO production.execution_claim(claim_id, attempt_id, printer_id, generation, lease_owner, lease_until, state) "
        "VALUES (%s, %s, %s, 100, 'w-blob-check-2', now() + interval '1 hour', 'active')",
        (uuid4(), attempt2_id, printer_id),
    )
    with store.get("service").write.user(fresh_digest, expected_user_id=uid) as (tx, _):
        enq_admit = production_dispatch.enqueue(tx, attempt2_id, "stage", 1, uuid4(), post_epoch)
        assert enq_admit["outcome"] == "ok", enq_admit
    with store.get("service").write.task(_TASK_DISPATCH) as tx:
        clm_admit = production_dispatch.claim(tx, enq_admit["command_id"], "w-admit", post_epoch, lease_s=60)
        assert clm_admit["outcome"] == "ok", clm_admit
    owner.execute(
        "UPDATE production.artifact_blob_hold SET resolved_at=NULL, resolved_by=NULL, evidence=NULL WHERE digest=%s",
        (digest,),
    )
    with store.get("service").write.task(_TASK_DISPATCH) as tx:
        adm_rej = production_dispatch.admit_send(
            tx, enq_admit["command_id"], clm_admit["lease_generation"], "w-admit", post_epoch, _CONFIG_DIGEST, None, None
        )
        assert adm_rej["outcome"] == "rejected" and adm_rej["reason_code"] == "missing_blob"

    # Missing/corrupt blob at stage execution returns rejected (not uncertain).
    owner.execute(
        "UPDATE production.artifact_blob_hold SET resolved_at=now(), resolved_by='test', evidence='temp' WHERE digest=%s",
        (digest,),
    )
    with store.get("service").write.user(fresh_digest, expected_user_id=uid) as (tx, _):
        enq_stage = production_dispatch.enqueue(tx, attempt2_id, "stage", 1, uuid4(), post_epoch)
        assert enq_stage["outcome"] == "ok", enq_stage
    # Exercise the real reservation release and its outstanding-mass trigger.
    owner.execute(
        "INSERT INTO production.spool_guard(authority_id, spool_id, registration_marker) "
        "VALUES ('at012', '7', 'birth')"
    )
    owner.execute(
        "INSERT INTO production.material_reservation("
        "attempt_id, owner_id, project_key, channel, authority_id, spool_id, registration_marker, "
        "authority_generation, mapping_revision, source_revision, remaining_lower_g, reserved_g, expires_at, state) "
        "VALUES (%s, %s, '', 0, 'at012', '7', 'birth', 1, 1, 'source-v1', 100, 15, now() + interval '1 hour', 'held')",
        (attempt2_id, uid),
    )

    def commitments():
        return owner.execute(
            "SELECT a.state, a.no_start_proven, c.state, r.state, g.outstanding_g "
            "FROM production.attempt a JOIN production.execution_claim c USING (attempt_id) "
            "JOIN production.material_reservation r USING (attempt_id) "
            "JOIN production.spool_guard g ON (g.authority_id,g.spool_id,g.registration_marker) "
            "= (r.authority_id,r.spool_id,r.registration_marker) WHERE a.attempt_id=%s",
            (attempt2_id,),
        ).fetchall()

    assert commitments() == [("not_started", False, "active", "held", 15)]
    stage_port = SimpleNamespace(
        inspect_preflight=lambda *a, **kw: {"configuration_digest": _CONFIG_DIGEST, "print_stats": {"state": "standby"}},
        stage=lambda *a, **kw: sent.append("unexpected_stage"),
    )
    stage_res = dispatch.execute_command(
        SimpleNamespace(production_dispatch_port=lambda pid: stage_port),
        enq_stage["command_id"],
        worker_id="w-stage",
    )
    assert stage_res["state"] == "rejected"
    assert owner.execute(
        "SELECT state FROM production.command_intent WHERE command_id=%s",
        (enq_stage["command_id"],),
    ).fetchone()[0] == "rejected"
    assert commitments() == [("cancelled", True, "released", "released", 0)]
    assert sent == []
    owner.execute(
        "UPDATE production.artifact_blob_hold SET resolved_at=NULL, resolved_by=NULL, evidence=NULL WHERE digest=%s",
        (digest,),
    )

    # pause and cancel still succeed when the artifact blob is held.
    owner.execute(
        "UPDATE production.artifact_blob_hold SET resolved_at=now(), resolved_by='test', evidence='temp' WHERE digest=%s",
        (digest,),
    )
    plate_state, plate_rev = owner.execute(
        "SELECT state, revision FROM production.plate WHERE plate_id=%s",
        (plate_id,),
    ).fetchone()
    while plate_state != "assigned":
        next_state = next_to_assigned[plate_state]
        plate_rev += 1
        owner.execute(
            "INSERT INTO production.lifecycle_fact(machine, subject_id, from_state, to_state, revision, actor, evidence) "
            "VALUES ('plate', %s, %s, %s, %s, %s, '{}'::jsonb)",
            (plate_id, plate_state, next_state, plate_rev, uid),
        )
        owner.execute(
            "UPDATE production.plate SET state=%s, revision=%s WHERE plate_id=%s",
            (next_state, plate_rev, plate_id),
        )
        plate_state = next_state
    assert owner.execute("SELECT state FROM production.plate WHERE plate_id=%s", (plate_id,)).fetchone()[0] == "assigned"
    assert owner.execute("SELECT production.job_preflight(%s)", (job_id,)).fetchone()[0] is True
    attempt3_id = uuid4()
    owner.execute(
        "INSERT INTO production.cost_basis_snapshot(attempt_id, plate_id, owner_id, project_key, captured_at, effective_at, "
        "authority_id, source_spool_id, registration_marker, source_revision, source_price, source_unit, priced_grams, "
        "currency, currency_revision, missing_reason, usage_input_id, rate_evidence, retain_until) "
        "SELECT %s, plate_id, owner_id, project_key, captured_at, effective_at, authority_id, source_spool_id, "
        "registration_marker, source_revision, source_price, source_unit, priced_grams, currency, currency_revision, "
        "missing_reason, usage_input_id, rate_evidence, retain_until "
        "FROM production.cost_basis_snapshot WHERE attempt_id=%s",
        (attempt3_id, attempt_id),
    )
    owner.execute(
        "INSERT INTO production.attempt(attempt_id, plate_id, artifact_id, approval_id, owner_id, project_key, printer_id, "
        "qualification_id, configuration_digest, configuration_revision, revision, state, no_start_proven) "
        "SELECT %s, plate_id, artifact_id, approval_id, owner_id, project_key, printer_id, qualification_id, "
        "configuration_digest, configuration_revision, 1, 'not_started', false "
        "FROM production.attempt WHERE attempt_id=%s",
        (attempt3_id, attempt_id),
    )
    owner.execute(
        "INSERT INTO production.execution_claim(claim_id, attempt_id, printer_id, generation, lease_owner, lease_until, state) "
        "VALUES (%s, %s, %s, 101, 'w-blob-check-3', now() + interval '1 hour', 'active')",
        (uuid4(), attempt3_id, printer_id),
    )
    owner.execute(
        "UPDATE production.artifact_blob_hold SET resolved_at=NULL, resolved_by=NULL, evidence=NULL WHERE digest=%s",
        (digest,),
    )
    ev_epoch = owner.execute("SELECT event_epoch FROM production.control WHERE singleton").fetchone()[0]
    enrollment = owner.execute(
        "SELECT COALESCE("
        "(SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=%s), "
        "(SELECT registry_generation FROM production.printer_profile WHERE printer_id=%s)"
        ")",
        (printer_id, printer_id),
    ).fetchone()[0]
    owner.execute(
        "INSERT INTO production.endpoint_target_revision(kind, target_id, generation) "
        "VALUES ('physical', %s, %s) ON CONFLICT (kind, target_id) DO NOTHING",
        (printer_id, enrollment),
    )
    enrollment = owner.execute(
        "SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=%s",
        (printer_id,),
    ).fetchone()[0]
    reg_gen = owner.execute(
        "SELECT registry_generation FROM production.printer_profile WHERE printer_id=%s",
        (printer_id,),
    ).fetchone()[0]
    snap = PhysicalSnapshot("nozzle-1", "feed-0", "mapping-1", _CONFIG_DIGEST, "physical-1")
    sample = datetime.now(timezone.utc).timestamp()
    obs = Observation("klipper", reg_gen, 1, sample, sample, "online", "printing", "run-blob", (), "e" * 32, physical_snapshot=snap)
    with store.get("service").write.task("production_ingest") as tx:
        production_runs.record(tx, printer_id, ev_epoch, "collector", obs, [], enrollment)
    last_report = owner.execute(
        "SELECT last_report FROM production.observation_checkpoint WHERE printer_id=%s",
        (printer_id,),
    ).fetchone()[0]
    obs_id = uuid4()
    attempt3_rev = owner.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt3_id,)).fetchone()[0]
    for from_state, to_state in (
        ("allocated", "staging"),
        ("staging", "staged"),
        ("staged", "starting"),
        ("starting", "running"),
    ):
        attempt3_rev += 1
        owner.execute(
            "INSERT INTO production.lifecycle_fact(machine, subject_id, from_state, to_state, revision, actor, evidence) "
            "VALUES ('attempt', %s, %s, %s, %s, %s, '{}'::jsonb)",
            (attempt3_id, from_state, to_state, attempt3_rev, uid),
        )
        if to_state == "running":
            owner.execute(
                "UPDATE production.attempt SET state=%s, revision=%s, run_identity='run-blob' WHERE attempt_id=%s",
                (to_state, attempt3_rev, attempt3_id),
            )
        else:
            owner.execute(
                "UPDATE production.attempt SET state=%s, revision=%s WHERE attempt_id=%s",
                (to_state, attempt3_rev, attempt3_id),
            )
    plate_rev = owner.execute("SELECT revision FROM production.plate WHERE plate_id=%s", (plate_id,)).fetchone()[0] + 1
    owner.execute(
        "INSERT INTO production.lifecycle_fact(machine, subject_id, from_state, to_state, revision, actor, evidence) "
        "VALUES ('plate', %s, 'assigned', 'executing', %s, %s, '{}'::jsonb)",
        (plate_id, plate_rev, uid),
    )
    owner.execute("UPDATE production.plate SET state='executing', revision=%s WHERE plate_id=%s", (plate_rev, plate_id))
    owner.execute(
        "INSERT INTO production.run_observation "
        "(observation_id, attempt_id, printer_id, generation, run_identity, observed_state, "
        "identity_proof, operation_id, occurred_at, artifact_digest, plate_id, event_epoch, enrollment) "
        "VALUES (%s, %s, %s, %s, 'run-blob', 'running', 'correlated_run', %s, %s, %s, %s, %s, %s)",
        (obs_id, attempt3_id, printer_id, reg_gen, uuid4(), last_report, digest, plate_id, ev_epoch, enrollment),
    )
    with store.get("service").write.user(fresh_digest, expected_user_id=uid) as (tx, _):
        pause_enq = production_dispatch.enqueue(tx, attempt3_id, "pause", attempt3_rev, uuid4(), post_epoch, observation_id=obs_id)
        assert pause_enq["outcome"] == "ok", pause_enq
    with store.get("service").write.task(_TASK_DISPATCH) as tx:
        clm_p = production_dispatch.claim(tx, pause_enq["command_id"], "w-pause", post_epoch, lease_s=60)
        assert clm_p["outcome"] == "ok", clm_p
        adm_p = production_dispatch.admit_send(tx, pause_enq["command_id"], clm_p["lease_generation"], "w-pause", post_epoch, _CONFIG_DIGEST, None, None)
        assert adm_p["outcome"] == "ok", adm_p
        rec_p = production_dispatch.record_outcome(tx, pause_enq["command_id"], clm_p["lease_generation"], "w-pause", "confirmed", {"ok": True})
        assert rec_p["outcome"] == "ok", rec_p
    with store.get("service").write.user(fresh_digest, expected_user_id=uid) as (tx, _):
        cancel_enq = production_dispatch.enqueue(tx, attempt3_id, "cancel", attempt3_rev, uuid4(), post_epoch, observation_id=obs_id)
        assert cancel_enq["outcome"] == "ok", cancel_enq
    with store.get("service").write.task(_TASK_DISPATCH) as tx:
        clm_c = production_dispatch.claim(tx, cancel_enq["command_id"], "w-cancel", post_epoch, lease_s=60)
        assert clm_c["outcome"] == "ok", clm_c
        adm_c = production_dispatch.admit_send(tx, cancel_enq["command_id"], clm_c["lease_generation"], "w-cancel", post_epoch, _CONFIG_DIGEST, None, None)
        assert adm_c["outcome"] == "ok", adm_c
        rec_c = production_dispatch.record_outcome(tx, cancel_enq["command_id"], clm_c["lease_generation"], "w-cancel", "confirmed", {"ok": True})
        assert rec_c["outcome"] == "ok", rec_c


@pytest.mark.parametrize("backend", ["native"])      # a Spoolman backend cannot be selected by this program any more
def test_at073_native_and_spoolman_restore_fences_rule_journal_and_production_commands(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch, backend
):
    """AT-073: restore fences RuleJournal, pending & send_admitted commands, epochs, and inventory_authority."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store, backend=backend)
    selected = inventory_identity.authority_id(config.load())
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        uid, operator = _login(cur, f"at073-{backend}", "administrator")
        assert usage_cutover.activate(
            cur,
            0,
            backend,
            selected,
            "a" * 64,
            "d" * 64 if backend == "native" else None,
            "at073 custody" if backend == "native" else None,
        ) == 1
        initial_epoch = admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)
    initial_event_epoch = owner.execute("SELECT event_epoch FROM production.control WHERE singleton").fetchone()[0]
    initial_gen = owner.execute("SELECT generation FROM production.inventory_authority WHERE singleton").fetchone()[0]

    # Seed RuleJournal unresolved claim + telemetry page + both pending and send_admitted commands.
    journal_path = config.paths().state / RULE_JOURNAL_FILE
    journal_path.write_text(
        json.dumps(
            {
                "version": 1,
                "cursor": 1,
                "pending": [{"status": "claimed", "rule": "r1", "event_id": 1, "action": "print.notify", "arguments": []}],
            }
        ),
        encoding="utf-8",
    )
    _, _, _, _, _, send_cmd, _ = _seed_send_admitted(owner, pg_store, uid, operator, write_blob=True)
    _, pending_attempt, _, _, seed_pending, _ = _paused_run(owner, pg_store, uid, initial_phase="not_started")
    owner.execute("DELETE FROM production.command_outbox WHERE command_id=%s", (seed_pending,))
    owner.execute("DELETE FROM production.command_intent WHERE command_id=%s", (seed_pending,))
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        enq = production_dispatch.enqueue(tx, pending_attempt, "stage", 1, uuid4(), initial_epoch)
    assert enq["outcome"] == "ok", enq
    pending_cmd = enq["command_id"]

    archive = backup.create()
    _release(owner)
    assert backup.restore(archive, yes=True, run=lambda cmd: 0) == 0
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(config.load()))

    owner = pg_role_conn("sw_owner", autocommit=True)
    assert RuleJournal().overview()["pending"] == []
    assert owner.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (pending_cmd,)).fetchone()[0] == "cancelled"
    assert owner.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (send_cmd,)).fetchone()[0] == "uncertain"

    adm_epoch, adm_open, rec_hold, ev_epoch = owner.execute(
        "SELECT admission_epoch, admission_open, recovery_hold, event_epoch FROM production.control WHERE singleton"
    ).fetchone()
    assert adm_open is False and rec_hold is True
    assert adm_epoch != initial_epoch and ev_epoch != initial_event_epoch

    gen, verified = owner.execute("SELECT generation, verified FROM production.inventory_authority WHERE singleton").fetchone()
    assert gen > initial_gen and verified is False


def test_at084_restore_old_backup_rotate_anchor_reenable_retry_k_returns_409_and_anchor_failure_denies(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch
):
    """AT-084: restore old backup B, recover/open-intake, retry K -> 409 submission_reconciliation_required; anchor failure denies."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        uid, alice = _login(cur, "at084-alice", "operator")
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    # Backup B before K is admitted.
    backup_b = backup.create()

    # Admit K after Backup B.
    data = b"; AT-084 artifact\n"
    decl = {"filename": "at084.gcode", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object())) as client:
        hdrs = {"Authorization": f"Bearer {alice}"}
        up_r = client.post("/api/production/v1/uploads", headers=hdrs, json=decl)
        assert up_r.status_code == 201, up_r.text
        upload_id = up_r.json()["upload_id"]
        chunk_r = client.put(
            f"/api/production/v1/uploads/{upload_id}/chunks",
            headers={**hdrs, "Upload-Offset": "0"},
            content=data,
        )
        assert chunk_r.status_code == 200, chunk_r.text
        fin_r = client.post(f"/api/production/v1/uploads/{upload_id}/finalize", headers=hdrs)
        assert fin_r.status_code == 200, fin_r.text
        order = {"schema_version": 2, "artifact_id": fin_r.json()["artifact_id"], "plates": [{"plate_index": 1, "copies": 1}]}
        ctx_r = client.post("/api/production/v1/admission-contexts", headers=hdrs, json=order)
        assert ctx_r.status_code in (200, 201), ctx_r.text
        k_payload = {**order, **{k: ctx_r.json()[k] for k in ("admission_context_id", "admission_epoch", "idempotency_key")}}
        admit_r = client.post("/api/production/v1/jobs", headers=hdrs, json=k_payload)
        assert admit_r.status_code == 201, admit_r.text

    # Restore B -> rotate anchor (--recover), clear recovery hold, open intake.
    _release(owner)
    assert backup.restore(backup_b, yes=True, run=lambda cmd: 0) == 0
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(config.load()))
    assert cli.main(["print-management", "admission-anchor", "--recover"]) == 0
    assert cli.main(["print-management", "admission-anchor", "--clear-recovery-hold", "--evidence", "at084-verified"]) == 0
    assert cli.main(["print-management", "admission-anchor", "--open-intake"]) == 0

    owner = pg_role_conn("sw_owner", autocommit=True)
    alice_after_restore = "fks_" + uuid4().hex
    alice_digest = hashlib.sha256(alice_after_restore.encode()).digest()
    owner.execute(
        "INSERT INTO auth.session(token_hash,user_id,kind,client_type,auth_method,amr,aal,phishing_resistant,"
        "auth_time,expires_at,abs_expires_at,idle_s,sliding_s) "
        "VALUES (sha256(%s),%s,'browser','web','local',ARRAY['pwd'],1,false,now(),"
        "now()+interval '1 hour',now()+interval '8 hours',1800,0)",
        (alice_digest, uid),
    )
    jobs_before = owner.execute("SELECT count(*) FROM production.job").fetchone()[0]
    plates_before = owner.execute("SELECT count(*) FROM production.plate").fetchone()[0]
    cmds_before = owner.execute("SELECT count(*) FROM production.command_intent").fetchone()[0]

    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object())) as client:
        retry = client.post("/api/production/v1/jobs", headers={"Authorization": f"Bearer {alice_after_restore}"}, json=k_payload)
        assert retry.status_code == 409 and retry.json()["error"] == "submission_reconciliation_required"

    assert owner.execute("SELECT count(*) FROM production.job").fetchone()[0] == jobs_before
    assert owner.execute("SELECT count(*) FROM production.plate").fetchone()[0] == plates_before
    assert owner.execute("SELECT count(*) FROM production.command_intent").fetchone()[0] == cmds_before

    # Anchor corruption/removal denies admission via HTTP admission-contexts & jobs.
    anchor_file = config.paths().etc / config.PRINT_ADMISSION_ANCHOR
    anchor_file.write_text("corrupt-anchor\n", encoding="utf-8")
    with pytest.raises(OSError):
        admission_anchor.read()
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object())) as client:
        hdrs = {"Authorization": f"Bearer {alice_after_restore}"}
        assert client.post("/api/production/v1/admission-contexts", headers=hdrs, json=order).status_code == 409
        assert client.post("/api/production/v1/jobs", headers=hdrs, json=k_payload).status_code == 409
    anchor_file.unlink()
    assert admission_anchor.read() is None
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object())) as client:
        hdrs = {"Authorization": f"Bearer {alice_after_restore}"}
        assert client.post("/api/production/v1/admission-contexts", headers=hdrs, json=order).status_code == 409
        assert client.post("/api/production/v1/jobs", headers=hdrs, json=k_payload).status_code == 409
    assert owner.execute("SELECT count(*) FROM production.job").fetchone()[0] == jobs_before


def test_pm211_active_disable_drain_and_restart_across_attempt_states(
    pg_store, pg_role_conn, tmp_path, monkeypatch
):
    """PM-211: print-management drain closes admission, blocks new demand/stage/start/resume across restart, and gates OFF."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        uid, admin = _login(cur, "pm211-drain-admin", "administrator")
        epoch = admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    plate, attempt, printer, _, _, op = _paused_run(owner, pg_store, uid, initial_phase="paused")

    assert cli.main(["print-management", "drain"]) == 0
    assert owner.execute("SELECT admission_open FROM production.control WHERE singleton").fetchone()[0] is False
    assert config.load()["print_management"]["draining"] is True

    # Simulated restart: re-load config from disk; new demand/stage/start/resume remain blocked, while pause/cancel/reconcile work.
    orig_load = config.load
    reloaded = orig_load()
    monkeypatch.setattr(config, "load", lambda: reloaded)
    with pytest.raises(modules.ModuleError, match="draining"):
        service.require_capability("manual_execution", during_drain=False)
    service.require_capability("manual_execution", during_drain=True)

    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object())) as client:
        for action in ("stage", "start", "resume"):
            r = client.post(
                f"/api/production/v1/attempts/{attempt}/{action}",
                headers={"Authorization": f"Bearer {admin}"},
                json={"revision": 1},
            )
            assert r.status_code == 503, (action, r.status_code, r.text)
        p_res = client.post(
            f"/api/production/v1/attempts/{attempt}/pause",
            headers={"Authorization": f"Bearer {admin}"},
            json={"revision": 1},
        )
        assert p_res.status_code in (202, 409), p_res.text

    # Dependency removal refused until drain is cleared; once cleared, OFF is allowed.
    with pytest.raises(modules.ModuleError):
        config.save({**reloaded, "modules": {**reloaded["modules"], "enterprise": False}})

    assert _terminal_fact(owner, pg_store, plate, attempt, printer, op, "completed")["state"] == "completed"

    monkeypatch.setattr(config, "load", orig_load)
    off_cfg = {**reloaded, "modules": {**reloaded["modules"], "print_management": False}}
    config.save(off_cfg)
    assert config.load()["modules"]["print_management"] is False


def test_pm211_post_restore_managed_staged_and_not_started_recovery(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch
):
    """Managed staged/not_started attempts transition to uncertain on restore; clear-recovery-hold requires reconciliation and records evidence."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        uid, operator = _login(cur, "pm211-managed-op", "operator")
        uid_rev, reviewer = _login(cur, "pm211-managed-rev", "administrator")
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    # Seed a managed job (request_payload IS NOT NULL) with two plates: one staged, one not_started, both with active claims.
    data = b"; PM-211 managed recovery\n"
    decl = {"filename": "managed.gcode", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object())) as client:
        hdrs = {"Authorization": f"Bearer {operator}"}
        up_r = client.post("/api/production/v1/uploads", headers=hdrs, json=decl)
        assert up_r.status_code == 201, up_r.text
        upload_id = up_r.json()["upload_id"]
        assert client.put(
            f"/api/production/v1/uploads/{upload_id}/chunks",
            headers={**hdrs, "Upload-Offset": "0"},
            content=data,
        ).status_code == 200
        fin_r = client.post(f"/api/production/v1/uploads/{upload_id}/finalize", headers=hdrs)
        assert fin_r.status_code == 200, fin_r.text
        order = {
            "schema_version": 2,
            "artifact_id": fin_r.json()["artifact_id"],
            "plates": [{"plate_index": 1, "copies": 1}, {"plate_index": 2, "copies": 1}],
        }
        ctx_r = client.post("/api/production/v1/admission-contexts", headers=hdrs, json=order)
        assert ctx_r.status_code in (200, 201), ctx_r.text
        payload = {**order, **{k: ctx_r.json()[k] for k in ("admission_context_id", "admission_epoch", "idempotency_key")}}
        job_r = client.post("/api/production/v1/jobs", headers=hdrs, json=payload)
        assert job_r.status_code == 201, job_r.text
        job_id = job_r.json()["job_id"]

    # Attach staged and not_started attempts with active execution_claims to the managed job's plates.
    _, a_seed_s, pr_staged, _, _, _ = _paused_run(owner, pg_store, uid, initial_phase="staged")
    _, a_seed_ns, pr_ns, _, _, _ = _paused_run(owner, pg_store, uid, initial_phase="not_started")
    art_id = owner.execute("SELECT artifact_id FROM production.job WHERE job_id=%s", (job_id,)).fetchone()[0]
    plates = [r[0] for r in owner.execute("SELECT plate_id FROM production.plate WHERE job_id=%s ORDER BY ordinal", (job_id,)).fetchall()]
    with pg_store["service"].write.user(hashlib.sha256(reviewer.encode()).digest(), expected_user_id=uid_rev) as (tx, _):
        app_res = production_jobs.change(tx, job_id, action="approve", revision=1, reason="approved")
        assert app_res["outcome"] == "ok", app_res
    for plate_id in plates:
        plate_rev = owner.execute("SELECT revision FROM production.plate WHERE plate_id=%s", (plate_id,)).fetchone()[0]
        owner.execute(
            "INSERT INTO production.lifecycle_fact(machine, subject_id, from_state, to_state, revision, actor, evidence) "
            "VALUES ('plate', %s, 'queued', 'assigned', %s, %s, '{}'::jsonb)",
            (plate_id, plate_rev + 1, uid),
        )
        owner.execute("UPDATE production.plate SET state='assigned', revision=%s WHERE plate_id=%s", (plate_rev + 1, plate_id))
    qual_s = owner.execute(
        "SELECT qualification_id FROM production.attempt WHERE attempt_id=%s",
        (a_seed_s,),
    ).fetchone()[0]
    qual_ns = owner.execute(
        "SELECT qualification_id FROM production.attempt WHERE attempt_id=%s",
        (a_seed_ns,),
    ).fetchone()[0]
    art_app_row = owner.execute(
        "SELECT approval_id FROM production.artifact_approval WHERE artifact_id=%s AND owner_id=%s AND project_key=''",
        (art_id, uid),
    ).fetchone()
    if art_app_row is None:
        art_app_id = owner.execute(
            "INSERT INTO production.artifact_approval(reference_id, artifact_id, owner_id, project_key, reviewer_id, "
            "configuration_digest, configuration_revision, policy_revision, approved_at, expires_at) "
            "SELECT reference_id, artifact_id, owner_id, project_key, %s, %s, 1, policy_revision, now(), now() + interval '1 hour' "
            "FROM production.artifact_reference WHERE artifact_id=%s AND owner_id=%s AND project_key='' "
            "RETURNING approval_id",
            (uid_rev, _CONFIG_DIGEST, art_id, uid),
        ).fetchone()[0]
    else:
        art_app_id = art_app_row[0]
    # Reconcile seed attempts to completed so their claims are released and the printers can hold the managed attempts.
    admin_digest = hashlib.sha256(reviewer.encode()).digest()
    for seed_id, from_phase in ((a_seed_s, "staged"), (a_seed_ns, "allocated")):
        owner.execute(
            "INSERT INTO production.lifecycle_fact(machine, subject_id, from_state, to_state, revision, actor, evidence) "
            "VALUES ('attempt', %s, %s, 'uncertain', 2, %s, '{}'::jsonb)",
            (seed_id, from_phase, uid),
        )
        owner.execute("UPDATE production.attempt SET state='uncertain', revision=2 WHERE attempt_id=%s", (seed_id,))
        with pg_store["service"].write.user(admin_digest, expected_user_id=uid_rev) as (tx, _):
            rec = production_dispatch.reconcile_attempt(
                tx,
                seed_id,
                2,
                "completed",
                f"seed-run-{seed_id.hex[:8]}",
                "seed attempt completed",
            )
            assert rec["outcome"] == "ok", rec
    assert owner.execute("SELECT production.job_preflight(%s)", (job_id,)).fetchone()[0] is True
    assert [
        r[0]
        for r in owner.execute(
            "SELECT state FROM production.plate WHERE plate_id=ANY(%s) ORDER BY ordinal",
            (plates,),
        ).fetchall()
    ] == ["assigned", "assigned"]
    a_staged, a_not_started = uuid4(), uuid4()
    for att_id, plate_id, seed_id in ((a_staged, plates[0], a_seed_s), (a_not_started, plates[1], a_seed_ns)):
        owner.execute(
            "INSERT INTO production.cost_basis_snapshot(attempt_id, plate_id, owner_id, project_key, captured_at, effective_at, "
            "authority_id, source_spool_id, registration_marker, source_revision, source_price, source_unit, priced_grams, "
            "currency, currency_revision, missing_reason, usage_input_id, rate_evidence, retain_until) "
            "SELECT %s, %s, %s, '', captured_at, effective_at, authority_id, source_spool_id, "
            "registration_marker, source_revision, source_price, source_unit, priced_grams, currency, currency_revision, "
            "missing_reason, usage_input_id, rate_evidence, retain_until "
            "FROM production.cost_basis_snapshot WHERE attempt_id=%s",
            (att_id, plate_id, uid, seed_id),
        )
    owner.execute(
        "INSERT INTO production.attempt(attempt_id, plate_id, printer_id, owner_id, project_key, artifact_id, "
        "qualification_id, approval_id, configuration_revision, configuration_digest, state) "
        "VALUES (%s, %s, %s, %s, '', %s, %s, %s, 1, %s, 'not_started'), "
        "(%s, %s, %s, %s, '', %s, %s, %s, 1, %s, 'not_started')",
        (
            a_staged, plates[0], pr_staged, uid, art_id, qual_s, art_app_id, _CONFIG_DIGEST,
            a_not_started, plates[1], pr_ns, uid, art_id, qual_ns, art_app_id, _CONFIG_DIGEST,
        ),
    )
    for rev_num, from_st, to_st in ((2, "allocated", "staging"), (3, "staging", "staged")):
        owner.execute(
            "INSERT INTO production.lifecycle_fact(machine, subject_id, from_state, to_state, revision, actor, evidence) "
            "VALUES ('attempt', %s, %s, %s, %s, %s, '{}'::jsonb)",
            (a_staged, from_st, to_st, rev_num, uid),
        )
        owner.execute(
            "UPDATE production.attempt SET state=%s, revision=%s WHERE attempt_id=%s",
            (to_st, rev_num, a_staged),
        )
    owner.execute(
        "INSERT INTO production.execution_claim(claim_id, attempt_id, printer_id, generation, lease_owner, lease_until, state) "
        "VALUES (%s, %s, %s, 1, 'w-managed-1', now() + interval '1 hour', 'active'), "
        "(%s, %s, %s, 1, 'w-managed-2', now() + interval '1 hour', 'active')",
        (uuid4(), a_staged, pr_staged, uuid4(), a_not_started, pr_ns),
    )

    archive = backup.create()
    _release(owner)
    assert backup.restore(archive, yes=True, run=lambda cmd: 0) == 0
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(config.load()))

    owner = pg_role_conn("sw_owner", autocommit=True)
    assert owner.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (a_staged,)).fetchone()[0] == "uncertain"
    assert owner.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (a_not_started,)).fetchone()[0] == "uncertain"
    assert cli.main(["print-management", "admission-anchor", "--recover"]) == 0
    assert cli.main(["print-management", "admission-anchor", "--clear-recovery-hold", "--evidence", "premature"]) != 0

    fresh_tok = f"pm211-managed-{uuid4().hex}"
    fresh_digest = hashlib.sha256(fresh_tok.encode()).digest()
    owner.execute(
        "INSERT INTO auth.session(token_hash,user_id,kind,client_type,auth_method,amr,aal,phishing_resistant,"
        "auth_time,expires_at,abs_expires_at,idle_s,sliding_s) "
        "VALUES (sha256(%s),%s,'browser','web','local',ARRAY['pwd'],1,false,now(),"
        "now()+interval '1 hour',now()+interval '8 hours',1800,0)",
        (fresh_digest, uid_rev),
    )
    for aid in (a_staged, a_not_started):
        rev = owner.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (aid,)).fetchone()[0]
        with store.get("service").write.user(fresh_digest, expected_user_id=uid_rev) as (tx, _):
            rec = production_dispatch.reconcile_attempt(tx, aid, rev, "not_started", None, "verified idle")
            assert rec["outcome"] == "ok", rec

    evidence_text = "managed-staged-and-not-started-reconciled"
    assert cli.main(["print-management", "admission-anchor", "--clear-recovery-hold", "--evidence", evidence_text]) == 0
    ev_payload = owner.execute(
        "SELECT payload FROM production.private_event WHERE source='admission_anchor' ORDER BY occurred_at DESC LIMIT 1"
    ).fetchone()
    assert ev_payload is not None and ev_payload[0] == {"action": "clear_recovery_hold", "evidence": evidence_text}


def test_pm211_same_host_configuration_floor_non_regression_on_restore(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch
):
    """Same-host restore preserves the live higher configuration_floor and never regresses it to the backup floor."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        uid, _ = _login(cur, "pm211-floor", "administrator")
        admission_anchor.prepare(cur)
    _, _, printer_id, _, _, _ = _paused_run(owner, pg_store, uid, initial_phase="not_started")
    owner.execute("UPDATE production.printer_profile SET revision=2, configuration_floor=2 WHERE printer_id=%s", (printer_id,))

    archive = backup.create()
    owner.execute("UPDATE production.printer_profile SET configuration_floor=7 WHERE printer_id=%s", (printer_id,))

    _release(owner)
    assert backup.restore(archive, yes=True, run=lambda cmd: 0) == 0
    owner = pg_role_conn("sw_owner", autocommit=True)
    floor = owner.execute(
        "SELECT configuration_floor FROM production.printer_profile WHERE printer_id=%s",
        (printer_id,),
    ).fetchone()[0]
    assert floor == 7


def test_pm211_work_guard_transitions_to_uncertain_on_restore(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch
):
    """Active production.work_guard rows transition to uncertain during restore fencing."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        uid, _ = _login(cur, "pm211-wg", "administrator")
        admission_anchor.prepare(cur)
    _, _, printer_id, _, _, _ = _paused_run(owner, pg_store, uid, initial_phase="not_started")
    work_id = uuid4()
    owner.execute(
        "INSERT INTO production.work_guard(work_id, printer_id, state) VALUES (%s, %s, 'active')",
        (work_id, printer_id),
    )

    archive = backup.create()
    _release(owner)
    assert backup.restore(archive, yes=True, run=lambda cmd: 0) == 0
    owner = pg_role_conn("sw_owner", autocommit=True)
    assert owner.execute("SELECT state FROM production.work_guard WHERE work_id=%s", (work_id,)).fetchone()[0] == "uncertain"


def test_pm211_backup_create_under_umask_002_keeps_state_production_uploadable(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch
):
    """backup.create() under os.umask(0o002) keeps state/production mode & 0o022 == 0 and uploadable."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        _, operator = _login(cur, "pm211-umask-op", "operator")
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    prod_dir = config.paths().state / "production"
    shutil.rmtree(prod_dir, ignore_errors=True)
    old_umask = os.umask(0o002)
    try:
        backup.create()
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE(prod_dir.stat().st_mode) == 0o700

    data = b"; PM-211 umask upload\n"
    decl = {"filename": "umask.gcode", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object())) as client:
        hdrs = {"Authorization": f"Bearer {operator}"}
        up_r = client.post("/api/production/v1/uploads", headers=hdrs, json=decl)
        assert up_r.status_code == 201, up_r.text
        upload_id = up_r.json()["upload_id"]
        assert client.put(
            f"/api/production/v1/uploads/{upload_id}/chunks",
            headers={**hdrs, "Upload-Offset": "0"},
            content=data,
        ).status_code == 200
        assert client.post(f"/api/production/v1/uploads/{upload_id}/finalize", headers=hdrs).status_code == 200
    for sub in (prod_dir, prod_dir / "quarantine", prod_dir / "artifacts"):
        assert stat.S_IMODE(sub.stat().st_mode) & 0o022 == 0
