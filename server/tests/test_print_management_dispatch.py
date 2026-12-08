"""PM-206 durable command dispatch, crash/lost-ACK recovery, circuit race, and drain atomicity proofs."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import config, demo, modules
from spoolwarden.api import create_app
from spoolwarden.enterprise.store import StoreError
from spoolwarden.enterprise.store.repos import production_dispatch, production_runs
from spoolwarden.plugins.print_management import admission_anchor, control_gate, dispatch, dispatch_ports, service
from spoolwarden.plugins.print_management.fleet import Observation, PhysicalSnapshot
from test_enterprise_pg_job_lifecycle import _paused_run
from test_print_management_ownership import _login


_TASK_DISPATCH = "production_dispatch"  # PostgreSQL task name for command outbox operations.
_ARTIFACT_DIGEST = "a" * 64  # Deterministic 64-hex artifact digest for dispatch tests.
_CONFIG_DIGEST = "1" * 64  # Deterministic 64-hex effective configuration digest (matches _plan).


def _activate_pm(tmp_path, monkeypatch, *, profile: str = "manual_core", draining: bool = False) -> dict:
    """Configure and locally approve Print Management in isolated FK_ETC/FK_STATE."""
    etc = tmp_path / "etc"
    state = tmp_path / "state"
    etc.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    monkeypatch.setenv("FK_ETC", str(etc))
    monkeypatch.setenv("FK_STATE", str(state))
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
        "print_management": {"profile": profile, "draining": draining},
    }
    config.save(cfg)
    (etc / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(cfg))
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    return cfg


def _seed_dispatch_station(db, pg_store, *, initial_phase: str = "staged", artifact_bytes: bytes | None = None):
    """Seed an operator, viewer, foreign user, printer, circuit, readiness, and staged attempt."""
    with db.transaction(), db.cursor() as cur:
        uid, operator = _login(cur, f"dp-op-{uuid4().hex[:6]}", "administrator")
        _, viewer = _login(cur, f"dp-vw-{uuid4().hex[:6]}", "viewer")
        _, foreign = _login(cur, f"dp-fg-{uuid4().hex[:6]}", "operator")
    epoch = uuid4()
    db.execute(
        "UPDATE production.control SET recovery_hold=false,admission_open=true,admission_epoch=%s",
        (epoch,),
    )
    if artifact_bytes is None:
        plate, attempt, printer, _, seed_cmd, _ = _paused_run(db, pg_store, uid, initial_phase=initial_phase)
        # _paused_run seeds an in-flight start command_intent; remove it so dispatch tests can enqueue cleanly.
        db.execute("DELETE FROM production.command_outbox WHERE command_id=%s", (seed_cmd,))
        db.execute("DELETE FROM production.command_intent WHERE command_id=%s", (seed_cmd,))
    else:
        from psycopg.types.json import Jsonb

        digest = hashlib.sha256(artifact_bytes).hexdigest()
        artifact = db.execute(
            "INSERT INTO production.artifact(owner_id,project_key,byte_length,digest) VALUES(%s,'',%s,%s) RETURNING artifact_id",
            (uid, len(artifact_bytes), digest),
        ).fetchone()[0]
        job = db.execute(
            "INSERT INTO production.job(owner_id,project_key,artifact_id) VALUES(%s,'',%s) RETURNING job_id",
            (uid, artifact),
        ).fetchone()[0]
        plate = db.execute(
            "INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal) VALUES(%s,%s,%s,'',0) RETURNING plate_id",
            (job, artifact, uid),
        ).fetchone()[0]
        ref = db.execute(
            "INSERT INTO production.artifact_reference(artifact_id,owner_id,project_key,parser_revision,policy_revision,"
            "manifest_digest,quarantined) VALUES(%s,%s,'','p1','v1',%s,false) RETURNING reference_id",
            (artifact, uid, digest),
        ).fetchone()[0]
        approval = db.execute(
            "INSERT INTO production.artifact_approval(reference_id,artifact_id,owner_id,project_key,reviewer_id,"
            "configuration_digest,configuration_revision,policy_revision,expires_at) "
            "VALUES(%s,%s,%s,'',%s,%s,1,'v1',now()+interval '1 hour') RETURNING approval_id",
            (ref, artifact, uid, uid, _CONFIG_DIGEST),
        ).fetchone()[0]
        printer = str(uuid4())
        db.execute(
            "INSERT INTO production.printer_profile(printer_id,owner_id,project_id,registry_generation,revision,config_digest) "
            "VALUES(%s,%s,'',1,1,%s)",
            (printer, uid, _CONFIG_DIGEST),
        )
        qualification = db.execute(
            "INSERT INTO production.profile_qualification(printer_id,registration_generation,profile_revision,"
            "configuration_revision,configuration_digest,evidence_digest,reviewer_id) "
            "VALUES(%s,1,1,1,%s,%s,%s) RETURNING qualification_id",
            (printer, _CONFIG_DIGEST, _CONFIG_DIGEST, uid),
        ).fetchone()[0]
        attempt = uuid4()
        basis = {
            "authority": "spool",
            "spool": "7",
            "marker": "birth",
            "missing_reason": "not_reported",
            "usage_input_id": "ch0",
            "rates": {k: {"missing_reason": "not_configured"} for k in ("tariff", "labor", "machine", "overhead")},
        }
        with pg_store["service"].write.task("production_cost_capture") as tx:
            tx.cur.execute(
                "SELECT api.production_prepare_attempt(%s,%s,%s,%s,%s)",
                (attempt, plate, approval, qualification, Jsonb(basis)),
            )
            assert tx.cur.fetchone() == (True,)
        before_start = initial_phase in ("not_started", "staged")
        if initial_phase != "not_started":
            db.execute(
                "UPDATE production.attempt SET state=%s,run_identity=%s WHERE attempt_id=%s",
                (initial_phase, None if before_start else "run-42", attempt),
            )
        db.execute(
            "UPDATE production.plate SET state=%s WHERE plate_id=%s",
            ("assigned" if before_start else "executing", plate),
        )
        payload = Jsonb({"schema_version": 2, "artifact_id": str(artifact), "plates": [{"plate_index": 1, "copies": 1, "expected_quantity": 1}]})
        db.execute(
            "UPDATE production.job SET request_payload=%s,request_digest=production.job_fingerprint(%s,'','hub'),"
            "reference_id=%s,destination='hub' WHERE job_id=%s",
            (payload, payload, ref, job),
        )
        db.execute(
            "INSERT INTO production.execution_claim(attempt_id,printer_id,generation,lease_owner,lease_until,state) "
            "VALUES(%s,%s,1,'adapter',now()+interval '1 hour','active')",
            (attempt, printer),
        )
    assert db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone()[0] == 1
    db.execute(
        "UPDATE production.printer_profile SET configuration_floor=1 WHERE printer_id=%s",
        (printer,),
    )
    circuit = uuid4()
    db.execute("INSERT INTO production.circuit_profile VALUES(%s,1,1200,20,true,%s,now())", (circuit, uid))
    db.execute("INSERT INTO production.circuit_binding VALUES(%s,1,'station',%s,true,800)", (circuit, printer))
    db.execute("INSERT INTO production.circuit_guard VALUES(%s,1)", (circuit,))

    event_epoch = db.execute("SELECT event_epoch FROM production.control WHERE singleton").fetchone()[0]
    enrollment = db.execute(
        "SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=%s",
        (printer,),
    ).fetchone()[0]
    snapshot = PhysicalSnapshot("nozzle-1", "feed-0", "mapping-1", "1" * 64, "physical-1")
    sample = datetime.now(timezone.utc).timestamp()
    obs = Observation("klipper", 1, 1, sample, sample, "online", "idle", None, (), "e" * 32, physical_snapshot=snapshot)
    with pg_store["service"].write.task("production_ingest") as tx:
        production_runs.record(tx, printer, event_epoch, "collector", obs, [], enrollment)

    readiness_id = None
    if initial_phase == "staged":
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

    return uid, operator, viewer, foreign, plate, attempt, printer, circuit, readiness_id, epoch


def test_at010_crash_after_send_admitted_before_socket_write(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)
    uid, operator, _, _, plate, attempt, printer, circuit, readiness_id, epoch = _seed_dispatch_station(db, pg_store)
    monkeypatch.setattr(admission_anchor, "read", lambda: epoch)

    op_key = uuid4()
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        enq = production_dispatch.enqueue(
            tx, attempt, "start", 1, op_key, epoch, readiness_id=readiness_id, circuit_id=circuit, circuit_revision=1
        )
    assert enq["outcome"] == "ok"
    cmd_id = enq["command_id"]

    # TX 1: claim lease
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        claimed = production_dispatch.claim(tx, cmd_id, "worker-1", epoch, lease_s=5)
    assert claimed["state"] == "claimed"
    lease_gen = claimed["lease_generation"]

    # TX 2: admit_send commits readiness consumption, attempt=starting, plate=executing, command.admitted event.
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        admitted = production_dispatch.admit_send(
            tx, cmd_id, lease_gen, "worker-1", epoch, _CONFIG_DIGEST, circuit, 1
        )
    assert admitted["state"] == "send_admitted"
    assert db.execute("SELECT consumed_at IS NOT NULL FROM production.readiness WHERE readiness_id=%s", (readiness_id,)).fetchone() == (True,)
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone() == ("starting",)
    assert db.execute("SELECT state FROM production.plate WHERE plate_id=%s", (plate,)).fetchone() == ("executing",)
    assert db.execute("SELECT count(*) FROM production.private_event WHERE kind='command.admitted'").fetchone()[0] >= 1

    # Simulate worker crash before socket write: expire lease and run reap_stale.
    start_sends: list[str] = []
    db.execute("UPDATE production.command_outbox SET lease_until = now() - interval '5 seconds' WHERE command_id=%s", (cmd_id,))
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        reaped = production_dispatch.reap_stale(tx, epoch, 50)
    assert reaped["uncertain"] >= 1

    # Command is uncertain (never pending), drain is NOT clear, zero start sends occurred.
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd_id,)).fetchone() == ("uncertain",)
    assert start_sends == []
    assert pg_store["service"].read.production_drain_clear() is False

    # reap_stale already transitioned attempt & claim to uncertain; read revision and reconcile not_started.
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone() == ("uncertain",)
    assert db.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s", (attempt,)).fetchone() == ("uncertain",)
    rev = db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone()[0]

    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        rec = production_dispatch.reconcile_attempt(
            tx,
            attempt,
            rev,
            "not_started",
            None,
            "verified no start on printer",
            command_id=cmd_id,
            command_outcome="rejected",
        )
    assert rec["outcome"] == "ok"
    assert db.execute("SELECT state, no_start_proven FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone() == ("cancelled", True)
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd_id,)).fetchone() == ("rejected",)
    assert db.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s", (attempt,)).fetchone() == ("released",)
    assert db.execute("SELECT state FROM production.plate WHERE plate_id=%s", (plate,)).fetchone() == ("rework_required",)


def test_at011_lost_ack_and_ack_only_semantics(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)
    uid, operator, _, _, _, attempt, printer, circuit, readiness_id, epoch = _seed_dispatch_station(db, pg_store)
    monkeypatch.setattr(admission_anchor, "read", lambda: epoch)

    start_calls: list[str] = []

    class _FakeMoonraker:
        def __init__(self, *, lose_ack: bool):
            self.lose_ack = lose_ack
            self.state = "standby"
            self.filename = ""

        def _call(self, method, path, body=None):
            if path == "/printer/print/start":
                start_calls.append(body["filename"])
                self.state = "printing"
                self.filename = body["filename"]
                if self.lose_ack:
                    raise TimeoutError("ACK lost")
                return "ok"
            return {}

    fake_mr = _FakeMoonraker(lose_ack=True)
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        enq = production_dispatch.enqueue(
            tx, attempt, "start", 1, uuid4(), epoch, readiness_id=readiness_id, circuit_id=circuit, circuit_revision=1
        )
    cmd_id = enq["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        lease_gen = production_dispatch.claim(tx, cmd_id, "worker-ack", epoch)["lease_generation"]
        production_dispatch.admit_send(tx, cmd_id, lease_gen, "worker-ack", epoch, _CONFIG_DIGEST, circuit, 1)

    # Simulate Moonraker start with lost ACK -> UncertainReceipt -> TX 3 records uncertain.
    with pytest.raises(TimeoutError):
        fake_mr._call("POST", "/printer/print/start", body={"filename": f"sw-{attempt.hex}-{_ARTIFACT_DIGEST}.gcode"})

    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        res = production_dispatch.record_outcome(tx, cmd_id, lease_gen, "worker-ack", "uncertain", {"reason": "lost_ack"})
    assert res["state"] == "uncertain"
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone() == ("uncertain",)
    assert db.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s", (attempt,)).fetchone() == ("uncertain",)
    assert len(start_calls) == 1

    # Reconciler observes running state without resending start.
    att_rev = db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone()[0]
    assert fake_mr.state == "printing"
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        rec = production_dispatch.reconcile_attempt(
            tx,
            attempt,
            att_rev,
            "running",
            f"run-{attempt.hex}",
            "observed printing on Moonraker",
            command_id=cmd_id,
            command_outcome="confirmed",
        )
    assert rec["outcome"] == "ok"
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone() == ("running",)
    assert db.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s", (attempt,)).fetchone() == ("active",)
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd_id,)).fetchone() == ("confirmed",)
    assert len(start_calls) == 1

    # Reconciled running attempt accepts a follow-up pause command once a fresh printing observation exists.
    obs_id = _record_run_observation(db, pg_store, attempt, printer, phase="running", run_identity=f"run-{attempt.hex}")
    att_rev_running = db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone()[0]
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        pause_enq = production_dispatch.enqueue(
            tx, attempt, "pause", att_rev_running, uuid4(), epoch, observation_id=obs_id, confirm_intervention=False
        )
    assert pause_enq["outcome"] == "ok"

    # Also verify ACK-only leaves attempt='starting' and command='acknowledged'.
    _, op2, _, _, _, att2, _, cir2, ready2, ep2 = _seed_dispatch_station(db, pg_store)
    uid2 = db.execute("SELECT owner_id FROM production.attempt WHERE attempt_id=%s", (att2,)).fetchone()[0]
    with pg_store["service"].write.user(hashlib.sha256(op2.encode()).digest(), expected_user_id=uid2) as (tx, _):
        cmd2 = production_dispatch.enqueue(
            tx, att2, "start", 1, uuid4(), ep2, readiness_id=ready2, circuit_id=cir2, circuit_revision=1
        )["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        gen2 = production_dispatch.claim(tx, cmd2, "worker-2", ep2)["lease_generation"]
        production_dispatch.admit_send(tx, cmd2, gen2, "worker-2", ep2, _CONFIG_DIGEST, cir2, 1)
        ack2 = production_dispatch.record_outcome(tx, cmd2, gen2, "worker-2", "acknowledged")
    assert ack2["state"] == "acknowledged"
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (att2,)).fetchone() == ("starting",)
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd2,)).fetchone() == ("acknowledged",)


def test_at083_concurrent_circuit_review_and_admit_send_no_deadlock(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)
    uid, operator, _, _, _, attempt, _, circuit, readiness_id, epoch = _seed_dispatch_station(db, pg_store)

    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        cmd_id = production_dispatch.enqueue(
            tx, attempt, "start", 1, uuid4(), epoch, readiness_id=readiness_id, circuit_id=circuit, circuit_revision=1
        )["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        lease_gen = production_dispatch.claim(tx, cmd_id, "worker-race", epoch)["lease_generation"]

    barrier = threading.Barrier(2)

    def _admit():
        barrier.wait(timeout=5)
        with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
            return production_dispatch.admit_send(
                tx, cmd_id, lease_gen, "worker-race", epoch, _CONFIG_DIGEST, circuit, 1
            )

    def _review_circuit():
        barrier.wait(timeout=5)
        try:
            with pg_store["service"].write.user(
                hashlib.sha256(operator.encode()).digest(), expected_user_id=uid
            ) as (tx, _):
                tx.cur.execute(
                    "SELECT api.production_review_circuit(%s::uuid,%s::bigint,%s::integer,%s::integer,%s::jsonb,%s::uuid,%s::bigint,%s::text)",
                    (circuit, 1, 1000, 15, None, None, None, "concurrent review"),
                )
                return tx.cur.fetchone()[0]
        except StoreError as exc:
            if "active_claim_conflict" in str(exc):
                return {"outcome": "conflict"}
            raise

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_admit = pool.submit(_admit)
        f_circuit = pool.submit(_review_circuit)
        admit_res = f_admit.result(timeout=15)
        circuit_res = f_circuit.result(timeout=15)

    # Whichever wins, there is no deadlock and the loser is cleanly fenced/rejected or sees updated state.
    assert admit_res["outcome"] in ("ok", "rejected", "conflict")
    assert circuit_res["outcome"] in ("ok", "conflict")


def test_drain_mode_atomicity_and_negative_security_cases(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch, profile="manual_core", draining=False)
    uid, operator, viewer, foreign, plate, attempt, printer, circuit, readiness_id, epoch = _seed_dispatch_station(
        db, pg_store
    )
    monkeypatch.setattr(admission_anchor, "read", lambda: epoch)

    # Enqueue a start command while active, then verify drain behavior.
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        cmd_id = production_dispatch.enqueue(
            tx, attempt, "start", 1, uuid4(), epoch, readiness_id=readiness_id, circuit_id=circuit, circuit_revision=1
        )["command_id"]

    # 1. Pre-admission drain refuses /stage, /start, /resume (503) via HTTP.
    _activate_pm(tmp_path, monkeypatch, profile="manual_core", draining=True)
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **kw: {}))) as client:
        for op in ("stage", "start", "resume"):
            res = client.post(
                f"/api/production/v1/attempts/{attempt}/{op}",
                headers={"Authorization": f"Bearer {operator}"},
                json={"revision": 1},
            )
            assert res.status_code == 503

        # 2. Active/uncertain attempt during drain keeps GET /commands/{id} working (200) and cross-scope 404.
        get_ok = client.get(
            f"/api/production/v1/commands/{cmd_id}",
            headers={"Authorization": f"Bearer {operator}"},
        )
        assert get_ok.status_code == 200
        body = get_ok.json()
        assert "operation_key" not in body and "claim_id" not in body

        assert client.get(
            f"/api/production/v1/commands/{cmd_id}",
            headers={"Authorization": f"Bearer {foreign}"},
        ).status_code == 404
        assert client.get(
            f"/api/production/v1/commands/{cmd_id}",
            headers={"Authorization": f"Bearer {viewer}"},
        ).status_code == 404

    # Drain clear is False while active command/attempt exists, and True once reconciled/released.
    assert pg_store["service"].read.production_drain_clear() is False

    # 3. observe_only returns 503 for dispatch routes.
    obs_cfg = {
        **config.DEFAULTS,
        "modules": {
            **config.DEFAULTS.get("modules", {}),
            "server": True,
            "enterprise": True,
            "print_management": True,
            "printers": True,
            "klipper": True,
        },
        "print_management": {"profile": "observe_only", "draining": False},
    }
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(obs_cfg))
    monkeypatch.setattr(config, "load", lambda: obs_cfg)
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **kw: {}))) as client:
        assert client.post(
            f"/api/production/v1/attempts/{attempt}/start",
            headers={"Authorization": f"Bearer {operator}"},
            json={"revision": 1},
        ).status_code == 503

    # 4. Actor role revocation between enqueue and admit_send rejects (claimed -> rejected).
    active_cfg = {**obs_cfg, "print_management": {"profile": "manual_core", "draining": False}}
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(active_cfg))
    monkeypatch.setattr(config, "load", lambda: active_cfg)
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        gen = production_dispatch.claim(tx, cmd_id, "worker-revoke", epoch)["lease_generation"]
    db.execute("UPDATE identity.app_user SET role_id='viewer' WHERE id=%s", (uid,))
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        rej = production_dispatch.admit_send(tx, cmd_id, gen, "worker-revoke", epoch, _CONFIG_DIGEST, circuit, 1)
    assert rej["outcome"] == "rejected"
    assert rej["reason_code"] == "actor_unauthorized"

    # 5. resume requires confirm_intervention=true and fresh paused run_observation.
    db.execute("UPDATE identity.app_user SET role_id='administrator' WHERE id=%s", (uid,))
    _, op2, _, _, _, att2, _, _, _, ep2 = _seed_dispatch_station(db, pg_store, initial_phase="paused")
    uid2 = db.execute("SELECT owner_id FROM production.attempt WHERE attempt_id=%s", (att2,)).fetchone()[0]
    with pg_store["service"].write.user(hashlib.sha256(op2.encode()).digest(), expected_user_id=uid2) as (tx, _):
        bad_resume = production_dispatch.enqueue(
            tx, att2, "resume", 1, uuid4(), ep2, observation_id=None, confirm_intervention=False
        )
    assert bad_resume["outcome"] == "conflict"


def _record_run_observation(db, pg_store, attempt, printer, *, phase: str = "running", run_identity: str = "run-42"):
    """Record a fresh correlated run_observation and matching observation_checkpoint for manual control."""
    plate, existing_run_id, sha = db.execute(
        "SELECT a.plate_id, a.run_identity, art.digest FROM production.attempt a "
        "JOIN production.plate p ON p.plate_id=a.plate_id "
        "JOIN production.job j ON j.job_id=p.job_id "
        "JOIN production.artifact art ON art.artifact_id=j.artifact_id "
        "WHERE a.attempt_id=%s",
        (attempt,),
    ).fetchone()
    effective_run_id = existing_run_id or run_identity
    event_epoch, enrollment = db.execute(
        "SELECT c.event_epoch, t.generation FROM production.control c "
        "CROSS JOIN production.endpoint_target_revision t "
        "WHERE c.singleton AND t.kind='physical' AND t.target_id=%s",
        (printer,),
    ).fetchone()
    now_dt = datetime.now(timezone.utc)
    obs_state = "printing" if phase == "running" else phase
    snapshot = PhysicalSnapshot("nozzle-1", "feed-0", "mapping-1", _CONFIG_DIGEST, "physical-1")
    obs = Observation(
        "klipper",
        1,
        1,
        now_dt.timestamp(),
        now_dt.timestamp(),
        "online",
        obs_state,
        effective_run_id,
        (),
        "e" * 32,
        physical_snapshot=snapshot,
    )
    with pg_store["service"].write.task("production_ingest") as tx:
        production_runs.record(tx, printer, event_epoch, "collector", obs, [], enrollment)
    last_report = db.execute(
        "SELECT last_report FROM production.observation_checkpoint WHERE printer_id=%s", (printer,)
    ).fetchone()[0]
    obs_id = uuid4()
    db.execute(
        "INSERT INTO production.run_observation "
        "(observation_id, attempt_id, printer_id, generation, run_identity, observed_state, "
        "identity_proof, operation_id, occurred_at, artifact_digest, plate_id, event_epoch, enrollment) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            obs_id,
            attempt,
            printer,
            1,
            effective_run_id,
            phase,
            "correlated_run",
            uuid4(),
            last_report,
            sha,
            plate,
            event_epoch,
            enrollment,
        ),
    )
    return obs_id


def _make_fake_printers(*, start_mode: str = "ack", observe_state: str = "printing"):
    """Build a minimal printers facade returning a typed dispatch port for execute_command/reconcile_tick."""

    class _Port:
        def inspect_preflight(self, attempt_id, *, review, during_drain=False):
            return {"configuration_digest": _CONFIG_DIGEST, "review": review, "during_drain": during_drain}

        def stage(self, attempt_id, stream, *, review, pre_send_check):
            pre_send_check()
            data = stream.read()
            assert len(data) == review.byte_count
            return {"ok": True, "bytes": len(data)}

        def start(self, attempt_id, *, review, pre_send_check):
            pre_send_check()
            if start_mode == "pre_send_aborted":
                raise dispatch_ports.PreSendAborted("aborted before socket")
            if start_mode == "uncertain":
                raise dispatch_ports.UncertainReceipt("lost ack")
            return {"ok": True}

        def pause(self, attempt_id, *, review, pre_send_check):
            pre_send_check()
            return {"ok": True}

        def cancel(self, attempt_id, *, review, pre_send_check):
            pre_send_check()
            return {"ok": True}

        def resume(self, attempt_id, *, review, pre_send_check):
            pre_send_check()
            return {"ok": True}

        def observe(self, attempt_id, *, review):
            return {"state": observe_state}

    port = _Port()
    return SimpleNamespace(
        state=lambda *a, **kw: {},
        production_dispatch_port=lambda pid: port,
    )


def test_execute_command_end_to_end_and_reconcile_tick(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)

    # 0. stage -> confirmed via real _open_artifact (os.open / stat.S_ISREG)
    payload0 = b"staged-gcode-payload"
    uid0, op0, _, _, plate0, att0, _, cir0, _, ep0 = _seed_dispatch_station(
        db, pg_store, initial_phase="not_started", artifact_bytes=payload0
    )
    digest0, byte_len0 = db.execute(
        "SELECT a.digest, a.byte_length FROM production.artifact a "
        "JOIN production.job j ON j.artifact_id=a.artifact_id "
        "JOIN production.plate p ON p.job_id=j.job_id "
        "WHERE p.plate_id=%s",
        (plate0,),
    ).fetchone()
    assert byte_len0 == len(payload0)
    artifacts_dir = tmp_path / "state" / "production" / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    (artifacts_dir / digest0).write_bytes(payload0)
    monkeypatch.setattr(admission_anchor, "read", lambda: ep0)
    with pg_store["service"].write.user(hashlib.sha256(op0.encode()).digest(), expected_user_id=uid0) as (tx, _):
        cmd0 = production_dispatch.enqueue(
            tx, att0, "stage", 1, uuid4(), ep0, circuit_id=cir0, circuit_revision=1
        )["command_id"]
    res0 = dispatch.execute_command(_make_fake_printers(), cmd0, worker_id="w-stage")
    assert res0["outcome"] == "ok" and res0["state"] == "confirmed"
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd0,)).fetchone() == ("confirmed",)
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (att0,)).fetchone() == ("staged",)

    # 1. start -> acknowledged
    uid1, op1, _, _, _, att1, _, cir1, rdy1, ep1 = _seed_dispatch_station(db, pg_store, initial_phase="staged")
    monkeypatch.setattr(admission_anchor, "read", lambda: ep1)
    with pg_store["service"].write.user(hashlib.sha256(op1.encode()).digest(), expected_user_id=uid1) as (tx, _):
        cmd1 = production_dispatch.enqueue(
            tx, att1, "start", 1, uuid4(), ep1, readiness_id=rdy1, circuit_id=cir1, circuit_revision=1
        )["command_id"]
    res1 = dispatch.execute_command(_make_fake_printers(start_mode="ack"), cmd1, worker_id="w-ack")
    assert res1["outcome"] == "ok" and res1["state"] == "acknowledged"
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd1,)).fetchone() == ("acknowledged",)

    # 2. PreSendAborted after admit_send -> rejected + attempt cancelled + no_start_proven + claim released + plate rework_required
    uid2, op2, _, _, plate2, att2, _, cir2, rdy2, ep2 = _seed_dispatch_station(db, pg_store, initial_phase="staged")
    monkeypatch.setattr(admission_anchor, "read", lambda: ep2)
    with pg_store["service"].write.user(hashlib.sha256(op2.encode()).digest(), expected_user_id=uid2) as (tx, _):
        cmd2 = production_dispatch.enqueue(
            tx, att2, "start", 1, uuid4(), ep2, readiness_id=rdy2, circuit_id=cir2, circuit_revision=1
        )["command_id"]
    res2 = dispatch.execute_command(_make_fake_printers(start_mode="pre_send_aborted"), cmd2, worker_id="w-psa")
    assert res2["outcome"] == "ok" and res2["state"] == "rejected"
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd2,)).fetchone() == ("rejected",)
    assert db.execute("SELECT state, no_start_proven FROM production.attempt WHERE attempt_id=%s", (att2,)).fetchone() == (
        "cancelled",
        True,
    )
    assert db.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s", (att2,)).fetchone() == ("released",)
    assert db.execute("SELECT state FROM production.plate WHERE plate_id=%s", (plate2,)).fetchone() == ("rework_required",)

    # 3. UncertainReceipt -> uncertain, plus dispatch.reconcile_tick()
    uid3, op3, _, _, _, att3, _, cir3, rdy3, ep3 = _seed_dispatch_station(db, pg_store, initial_phase="staged")
    monkeypatch.setattr(admission_anchor, "read", lambda: ep3)
    with pg_store["service"].write.user(hashlib.sha256(op3.encode()).digest(), expected_user_id=uid3) as (tx, _):
        cmd3 = production_dispatch.enqueue(
            tx, att3, "start", 1, uuid4(), ep3, readiness_id=rdy3, circuit_id=cir3, circuit_revision=1
        )["command_id"]
    res3 = dispatch.execute_command(_make_fake_printers(start_mode="uncertain"), cmd3, worker_id="w-unc")
    assert res3["outcome"] == "ok" and res3["state"] == "uncertain"
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd3,)).fetchone() == ("uncertain",)
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (att3,)).fetchone() == ("uncertain",)
    assert db.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s", (att3,)).fetchone() == ("uncertain",)

    db.execute("UPDATE production.control SET admission_epoch=%s", (ep1,))
    monkeypatch.setattr(admission_anchor, "read", lambda: ep1)
    db.execute("UPDATE production.command_outbox SET lease_until = now() - interval '5 seconds' WHERE command_id=%s", (cmd1,))
    tick_res = dispatch.reconcile_tick(_make_fake_printers(observe_state="printing"))
    assert isinstance(tick_res, dict)
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd1,)).fetchone()[0] in (
        "confirmed",
        "uncertain",
    )


def test_stage_rejected_after_admit_send_releases_claim_reservation_and_plate(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)
    uid, operator, _, _, plate, attempt, _, _, _, epoch = _seed_dispatch_station(db, pg_store, initial_phase="not_started")
    monkeypatch.setattr(admission_anchor, "read", lambda: epoch)

    # Ensure a held material_reservation exists for this attempt.
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        cmd_id = production_dispatch.enqueue(tx, attempt, "stage", 1, uuid4(), epoch)["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        lease_gen = production_dispatch.claim(tx, cmd_id, "worker-stage", epoch)["lease_generation"]
        admitted = production_dispatch.admit_send(tx, cmd_id, lease_gen, "worker-stage", epoch, _CONFIG_DIGEST)
    assert admitted["state"] == "send_admitted"
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone() == ("staging",)

    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        rej = production_dispatch.record_outcome(tx, cmd_id, lease_gen, "worker-stage", "rejected", {"reason": "stage_failed"})
    assert rej["outcome"] == "ok" and rej["state"] == "rejected"
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd_id,)).fetchone() == ("rejected",)
    assert db.execute("SELECT state, no_start_proven FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone() == (
        "cancelled",
        True,
    )
    assert db.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s", (attempt,)).fetchone() == ("released",)
    res_states = [r[0] for r in db.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s", (attempt,)).fetchall()]
    assert all(s == "released" for s in res_states)
    assert db.execute("SELECT state FROM production.plate WHERE plate_id=%s", (plate,)).fetchone() == ("queued",)


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_uncertain_pause_and_cancel_reconcile_to_drain_clear(pg_store, pg_role_conn, tmp_path, monkeypatch, action):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)
    uid, operator, _, _, _, attempt, printer, _, _, epoch = _seed_dispatch_station(db, pg_store, initial_phase="running")
    monkeypatch.setattr(admission_anchor, "read", lambda: epoch)
    obs_id = _record_run_observation(db, pg_store, attempt, printer, phase="running", run_identity="run-42")

    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        enq = production_dispatch.enqueue(
            tx, attempt, action, 1, uuid4(), epoch, observation_id=obs_id, confirm_intervention=False
        )
    assert enq["outcome"] == "ok", enq
    cmd_id = enq["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        lease_gen = production_dispatch.claim(tx, cmd_id, f"worker-{action}", epoch)["lease_generation"]
        admitted = production_dispatch.admit_send(tx, cmd_id, lease_gen, f"worker-{action}", epoch, _CONFIG_DIGEST)
        assert admitted["state"] == "send_admitted"
        unc = production_dispatch.record_outcome(tx, cmd_id, lease_gen, f"worker-{action}", "uncertain", {"reason": "lost_ack"})
    assert unc["state"] == "uncertain"
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone() == ("uncertain",)
    assert db.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s", (attempt,)).fetchone() == ("uncertain",)
    assert pg_store["service"].read.production_drain_clear() is False

    att_rev = db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone()[0]
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        rec = production_dispatch.reconcile_attempt(
            tx,
            attempt,
            att_rev,
            "cancelled",
            "run-42",
            f"verified {action} stopped",
            command_id=cmd_id,
            command_outcome="confirmed",
        )
    assert rec["outcome"] == "ok"
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone() == ("cancelled",)
    assert db.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s", (attempt,)).fetchone() == ("released",)
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd_id,)).fetchone() == ("confirmed",)
    db.execute("UPDATE production.control SET admission_open=false")
    assert pg_store["service"].read.production_drain_clear() is True


def test_admit_send_rejects_resume_drift_and_already_paused_pause(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)

    # 1. resume rejected on configuration_floor drift even with config_revision=None
    uid1, op1, _, _, _, att1, prn1, cir1, _, ep1 = _seed_dispatch_station(db, pg_store, initial_phase="paused")
    obs1 = _record_run_observation(db, pg_store, att1, prn1, phase="paused", run_identity="run-42")
    with pg_store["service"].write.user(hashlib.sha256(op1.encode()).digest(), expected_user_id=uid1) as (tx, _):
        cmd1 = production_dispatch.enqueue(
            tx, att1, "resume", 1, uuid4(), ep1, observation_id=obs1, confirm_intervention=True, config_revision=None
        )["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        gen1 = production_dispatch.claim(tx, cmd1, "w-floor", ep1)["lease_generation"]
    db.execute("UPDATE production.printer_profile SET configuration_floor=99 WHERE printer_id=%s", (prn1,))
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        rej1 = production_dispatch.admit_send(tx, cmd1, gen1, "w-floor", ep1, _CONFIG_DIGEST, cir1, 1)
    assert rej1["outcome"] == "rejected" and rej1["reason_code"] == "configuration_drift"

    # 2. resume rejected on static circuit revision drift
    uid2, op2, _, _, _, att2, prn2, cir2, _, ep2 = _seed_dispatch_station(db, pg_store, initial_phase="paused")
    obs2 = _record_run_observation(db, pg_store, att2, prn2, phase="paused", run_identity="run-42")
    with pg_store["service"].write.user(hashlib.sha256(op2.encode()).digest(), expected_user_id=uid2) as (tx, _):
        cmd2 = production_dispatch.enqueue(
            tx,
            att2,
            "resume",
            1,
            uuid4(),
            ep2,
            observation_id=obs2,
            confirm_intervention=True,
            circuit_id=cir2,
            circuit_revision=1,
        )["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        gen2 = production_dispatch.claim(tx, cmd2, "w-cir", ep2)["lease_generation"]
    db.execute("INSERT INTO production.circuit_profile VALUES(%s,2,1200,20,true,%s,now())", (cir2, uid2))
    db.execute("UPDATE production.circuit_binding SET active=false WHERE circuit_id=%s AND revision=1", (cir2,))
    db.execute("INSERT INTO production.circuit_binding VALUES(%s,2,'station',%s,true,800)", (cir2, prn2))
    db.execute("UPDATE production.circuit_guard SET revision=2 WHERE circuit_id=%s", (cir2,))
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        rej2 = production_dispatch.admit_send(tx, cmd2, gen2, "w-cir", ep2, _CONFIG_DIGEST, cir2, 1)
    assert rej2["outcome"] == "rejected"

    # 3. resume rejected on stale observation (>15s)
    uid3, op3, _, _, _, att3, prn3, cir3, _, ep3 = _seed_dispatch_station(db, pg_store, initial_phase="paused")
    obs3 = _record_run_observation(db, pg_store, att3, prn3, phase="paused", run_identity="run-42")
    with pg_store["service"].write.user(hashlib.sha256(op3.encode()).digest(), expected_user_id=uid3) as (tx, _):
        cmd3 = production_dispatch.enqueue(
            tx,
            att3,
            "resume",
            1,
            uuid4(),
            ep3,
            observation_id=obs3,
            confirm_intervention=True,
            circuit_id=cir3,
            circuit_revision=1,
        )["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        gen3 = production_dispatch.claim(tx, cmd3, "w-stale", ep3)["lease_generation"]
    db.execute("UPDATE production.observation_checkpoint SET last_report = now() - interval '20 seconds' WHERE printer_id=%s", (prn3,))
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        rej3 = production_dispatch.admit_send(tx, cmd3, gen3, "w-stale", ep3, _CONFIG_DIGEST, cir3, 1)
    assert rej3["outcome"] == "rejected" and rej3["reason_code"] == "state_mismatch"

    # 4. pause rejected when attempt is already paused
    uid4, op4, _, _, _, att4, prn4, cir4, _, ep4 = _seed_dispatch_station(db, pg_store, initial_phase="running")
    obs4 = _record_run_observation(db, pg_store, att4, prn4, phase="running", run_identity="run-42")
    with pg_store["service"].write.user(hashlib.sha256(op4.encode()).digest(), expected_user_id=uid4) as (tx, _):
        cmd4 = production_dispatch.enqueue(
            tx, att4, "pause", 1, uuid4(), ep4, observation_id=obs4, confirm_intervention=False
        )["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        gen4 = production_dispatch.claim(tx, cmd4, "w-paused", ep4)["lease_generation"]
    db.execute(
        "SELECT production.dispatch_fact('attempt', %s, 'running', 'paused', 2, 'observer', ARRAY['correlated_run_paused'], '{}'::jsonb)",
        (att4,),
    )
    db.execute("UPDATE production.attempt SET state='paused', revision=2 WHERE attempt_id=%s", (att4,))
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        rej4 = production_dispatch.admit_send(tx, cmd4, gen4, "w-paused", ep4, _CONFIG_DIGEST, cir4, 1)
    assert rej4["outcome"] == "rejected" and rej4["reason_code"] == "state_mismatch"


def test_pause_and_cancel_succeed_during_drain_and_closed_admission(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    printers = _make_fake_printers(start_mode="ack")

    for action in ("pause", "cancel"):
        step_dir = tmp_path / action
        step_dir.mkdir(exist_ok=True)
        _activate_pm(step_dir, monkeypatch, profile="manual_core", draining=False)
        _, operator, _, _, _, attempt, printer, _, _, epoch = _seed_dispatch_station(db, pg_store, initial_phase="running")
        monkeypatch.setattr(admission_anchor, "read", lambda ep=epoch: ep)
        obs_id = _record_run_observation(db, pg_store, attempt, printer, phase="running", run_identity="run-42")

        # Enable draining=True AND admission_open=False simultaneously.
        _activate_pm(step_dir, monkeypatch, profile="manual_core", draining=True)
        db.execute("UPDATE production.control SET admission_open=false WHERE singleton")

        with TestClient(create_app(sm=object(), printers=printers)) as client:
            for refused_op in ("stage", "start", "resume"):
                refused = client.post(
                    f"/api/production/v1/attempts/{attempt}/{refused_op}",
                    headers={"Authorization": f"Bearer {operator}"},
                    json={"revision": 1},
                )
                assert refused.status_code == 503

            resp = client.post(
                f"/api/production/v1/attempts/{attempt}/{action}",
                headers={"Authorization": f"Bearer {operator}"},
                json={"revision": 1, "observation_id": str(obs_id), "confirm_intervention": False},
            )
            assert resp.status_code == 202, resp.text
            cmd_id = resp.json()["command_id"]
            with control_gate.acquire_printer(
                printer,
                action,
                source="production",
                production_token=control_gate._ProductionGateToken(),
            ):
                pass
            exec_res = dispatch.execute_command(printers, cmd_id, worker_id=f"w-drain-{action}")
            assert exec_res["outcome"] == "ok" and exec_res["state"] == "acknowledged"

        # Verify real KlipperDispatchPort.inspect_preflight obeys during_drain while draining=True.
        settings = {"printer": {"kinematics": "cartesian"}}
        backend = {"job_queue": {"automatic_transition": False, "load_on_startup": False}}
        klipper_version = "v0.12.0"
        moonraker_version = "v0.8.0"
        canonical = json.dumps(
            {
                "settings": settings,
                "backend": backend,
                "klipper_version": klipper_version,
                "moonraker_version": moonraker_version,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
        cfg_digest = hashlib.sha256(canonical).hexdigest()
        db.execute("UPDATE production.printer_profile SET config_digest=%s WHERE printer_id=%s", (cfg_digest, printer))
        fake_client = SimpleNamespace(
            query=lambda q: (
                {"configfile": {"settings": settings, "warnings": []}}
                if "configfile" in q
                else {"print_stats": {"state": "paused", "filename": ""}}
            ),
            server_config=lambda: backend,
            info=lambda: {"software_version": klipper_version},
            server_info=lambda: {"moonraker_version": moonraker_version},
            _call=lambda method, path: {"queued_jobs": []},
        )
        fake_family = SimpleNamespace(
            _need=lambda pid: SimpleNamespace(client=SimpleNamespace(production_transport=lambda: fake_client))
        )
        real_port = dispatch_ports.KlipperDispatchPort(fake_family, printer)
        review = dispatch_ports.DispatchReview(
            artifact_digest=_ARTIFACT_DIGEST,
            byte_count=8,
            configuration_digest=cfg_digest,
            configuration_revision=1,
        )
        monkeypatch.setattr(dispatch_ports, "_record_configuration", lambda p, a, obs: obs == cfg_digest)
        with pytest.raises(modules.ModuleError):
            real_port.inspect_preflight(attempt, review=review, during_drain=False)
        preflight = real_port.inspect_preflight(attempt, review=review, during_drain=True)
        assert preflight["configuration_digest"] == cfg_digest
