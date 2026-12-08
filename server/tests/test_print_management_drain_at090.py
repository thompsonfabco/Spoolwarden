"""PM-212 AT-090: 5-state drain and lifecycle qualification tests."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import cli, config, modules
from spoolwarden.api import create_app
from spoolwarden.enterprise.store.repos import production_dispatch, production_jobs
from spoolwarden.plugins.print_management import admission_anchor, dispatch
from spoolwarden.plugins.print_management.external_runs import ExternalRuns
from spoolwarden.plugins.print_management.fleet import ManagedRunEvidence, Observation, PhysicalSnapshot
from test_enterprise_pg_job_lifecycle import _paused_run
from test_print_management_admission_anchor import host  # noqa: F401 -- POSIX admission anchor fixture.
from test_print_management_ownership import _login
from test_print_management_recovery_pm211 import _seed_send_admitted, _seed_valid_policy, _setup_backup_env


_CONFIG_DIGEST = "1" * 64  # Deterministic 64-hex effective configuration digest for test observations.
_TASK_DISPATCH = "production_dispatch"  # PostgreSQL task name for command outbox operations.


def _seed_observations(owner, targets):
    """Record fresh fleet observations via ExternalRuns in one tick and return observation_ids."""
    now = datetime.now(timezone.utc)
    snapshot = PhysicalSnapshot("nozzle-1", "feed-0", "mapping-1", _CONFIG_DIGEST, "physical-1")
    samples = {}
    for printer_id, attempt_id, plate_id, op_id, phase in targets:
        obs_id = uuid4()
        evidence_state = "running" if phase == "printing" else phase
        obs_state = "printing" if phase == "running" else phase
        evidence = ManagedRunEvidence(obs_id, attempt_id, plate_id, op_id, _CONFIG_DIGEST, "run-42", evidence_state, "correlated_run")
        samples[printer_id] = Observation(
            "klipper", 1, 1, now.timestamp(), now.timestamp(), "online", obs_state, None, (),
            session="0" * 32, managed_evidence=evidence, physical_snapshot=snapshot,
        )
    idle_sample = Observation(
        "klipper", 1, 1, now.timestamp(), now.timestamp(), "online", "idle", None, (),
        session="0" * 32, physical_snapshot=snapshot,
    )
    ExternalRuns(SimpleNamespace(observe=lambda pid, generation: samples.get(pid, idle_sample))).tick()
    return [
        owner.execute(
            "SELECT observation_id FROM production.run_observation WHERE printer_id=%s ORDER BY occurred_at DESC LIMIT 1",
            (printer_id,),
        ).fetchone()[0]
        for printer_id, _, _, _, _ in targets
    ]


def _seed_five_states(owner, pg_store, uid, admin):
    """Seed 5 simultaneous attempts in pending, send_admitted, running, paused, and uncertain states."""
    pending_plate, pending_attempt, _, _, pending_cmd, _ = _paused_run(owner, pg_store, uid, initial_phase="not_started")
    pending_job = owner.execute("SELECT job_id FROM production.plate WHERE plate_id=%s", (pending_plate,)).fetchone()[0]
    _, _, admitted_attempt, _, _, admitted_cmd, _ = _seed_send_admitted(owner, pg_store, uid, admin)
    admitted_gen = owner.execute(
        "SELECT lease_generation FROM production.command_outbox WHERE command_id=%s", (admitted_cmd,)
    ).fetchone()[0]
    def _seed_starting():
        _, plate, attempt, printer, _, cmd_id, _ = _seed_send_admitted(owner, pg_store, uid, admin)
        lease_owner, gen = owner.execute(
            "SELECT lease_owner, lease_generation FROM production.command_outbox WHERE command_id=%s", (cmd_id,)
        ).fetchone()
        with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
            res = production_dispatch.record_outcome(
                tx, cmd_id, gen, lease_owner, "acknowledged", {}
            )
            assert res.get("outcome") == "ok"
        op_id = owner.execute(
            "SELECT operation_key FROM production.command_intent WHERE command_id=%s", (cmd_id,)
        ).fetchone()[0]
        return plate, attempt, printer, op_id

    running_plate, running_attempt, running_printer, running_op = _seed_starting()
    paused_plate, paused_attempt, paused_printer, paused_op = _seed_starting()
    _, _, unc_attempt, _, _, unc_cmd, _ = _seed_send_admitted(owner, pg_store, uid, admin)
    unc_gen = owner.execute(
        "SELECT lease_generation FROM production.command_outbox WHERE command_id=%s", (unc_cmd,)
    ).fetchone()[0]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        assert production_dispatch.record_outcome(
            tx, unc_cmd, unc_gen, "w1", "uncertain", {"reason": "ambiguous"}
        )["state"] == "uncertain"
    unc_rev = owner.execute(
        "SELECT revision FROM production.attempt WHERE attempt_id=%s", (unc_attempt,)
    ).fetchone()[0]

    auth_row = owner.execute("SELECT authority_id FROM production.spool_guard LIMIT 1").fetchone()
    auth_id = auth_row[0] if auth_row is not None else "at090-auth"
    if auth_row is None:
        owner.execute("INSERT INTO production.spool_guard VALUES (%s, '7', 'birth')", (auth_id,))
    owner.execute(
        "INSERT INTO production.material_reservation("
        "  attempt_id, owner_id, project_key, channel, authority_id, spool_id, registration_marker,"
        "  authority_generation, mapping_revision, source_revision, remaining_lower_g, reserved_g, expires_at, state"
        ") VALUES (%s, %s, '', 0, %s, '7', 'birth', 1, 1, 'source-v1', 100, 15, now() + interval '1 hour', 'held')",
        (pending_attempt, uid, auth_id),
    )
    return {
        "pending": (pending_job, pending_attempt, pending_cmd),
        "admitted": (admitted_attempt, admitted_cmd, admitted_gen),
        "running": (running_plate, running_attempt, running_printer, running_op),
        "paused": (paused_plate, paused_attempt, paused_printer, paused_op),
        "uncertain": (unc_attempt, unc_cmd, unc_rev),
    }


def _assert_drain_controls(pg_store, owner, admin, seeded):
    """Verify ExternalRuns, 503 blocks, reservations, pause/cancel/reconcile, and refused config transitions."""
    r_plate, r_attempt, r_printer, r_op = seeded["running"]
    p_plate, p_attempt, p_printer, p_op = seeded["paused"]
    u_attempt, u_cmd, u_rev = seeded["uncertain"]

    obs_before = owner.execute("SELECT count(*) FROM production.run_observation").fetchone()[0]
    r_obs, p_obs = _seed_observations(
        owner,
        [
            (r_printer, r_attempt, r_plate, r_op, "printing"),
            (p_printer, p_attempt, p_plate, p_op, "paused"),
        ],
    )
    assert owner.execute("SELECT count(*) FROM production.run_observation").fetchone()[0] >= obs_before + 2
    r_rev = owner.execute(
        "SELECT revision FROM production.attempt WHERE attempt_id=%s", (r_attempt,)
    ).fetchone()[0]
    p_rev = owner.execute(
        "SELECT revision FROM production.attempt WHERE attempt_id=%s", (p_attempt,)
    ).fetchone()[0]

    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object())) as client:
        ctx_resp = client.post(
            "/api/production/v1/admission-contexts",
            headers={"Authorization": f"Bearer {admin}"},
            json={"artifact_id": str(uuid4()), "plates": [{"plate_index": 1, "copies": 1}]},
        )
        assert ctx_resp.status_code == 503, ctx_resp.text
        for action in ("stage", "start", "resume"):
            r = client.post(
                f"/api/production/v1/attempts/{p_attempt}/{action}",
                headers={"Authorization": f"Bearer {admin}"},
                json={"revision": p_rev},
            )
            assert r.status_code == 503, (action, r.status_code, r.text)

        assert client.get("/api/production/v1/reservations", headers={"Authorization": f"Bearer {admin}"}).status_code == 200
        pause_res = client.post(
            f"/api/production/v1/attempts/{r_attempt}/pause",
            headers={"Authorization": f"Bearer {admin}"},
            json={"revision": r_rev, "observation_id": str(r_obs), "confirm_intervention": False},
        )
        assert pause_res.status_code == 202, pause_res.text
        cancel_res = client.post(
            f"/api/production/v1/attempts/{p_attempt}/cancel",
            headers={"Authorization": f"Bearer {admin}"},
            json={"revision": p_rev, "observation_id": str(p_obs), "confirm_intervention": False},
        )
        assert cancel_res.status_code == 202, cancel_res.text
        rec_res = client.post(
            f"/api/production/v1/attempts/{u_attempt}/reconcile",
            headers={"Authorization": f"Bearer {admin}"},
            json={
                "revision": u_rev,
                "target_state": "cancelled",
                "run_identity": "run-42",
                "evidence": "verified stopped",
                "command_id": str(u_cmd),
                "command_outcome": "rejected",
            },
        )
        assert rec_res.status_code == 200, rec_res.text

    current_cfg = config.load()
    for dep in ("enterprise", "server", "klipper", "printers", "print_management"):
        with pytest.raises(modules.ModuleError):
            config.save({**current_cfg, "modules": {**current_cfg["modules"], dep: False}})
    with pytest.raises(modules.ModuleError):
        config.save({**current_cfg, "print_management": {"profile": "observe_only", "draining": True}})
    return r_obs, p_obs, pause_res.json()["command_id"], cancel_res.json()["command_id"]


def test_at090_five_state_drain_and_lifecycle_qualification(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """AT-090: 5-state drain blocks admission, preserves claims/observations across restart, and gates OFF/re-enable."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        uid, admin = _login(cur, "at090-admin", "administrator")
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)
    admin_digest = hashlib.sha256(admin.encode()).digest()
    seeded = _seed_five_states(owner, pg_store, uid, admin)

    # 1-2. Enter DRAINING and verify allowed/blocked operations and refused dependency/profile changes.
    assert cli.main(["print-management", "drain"]) == 0
    assert owner.execute("SELECT admission_open FROM production.control WHERE singleton").fetchone()[0] is False
    assert config.load()["print_management"]["draining"] is True
    assert pg_store["service"].read.production_drain_clear() is False
    r_obs, p_obs, pause_cmd, cancel_cmd = _assert_drain_controls(pg_store, owner, admin, seeded)

    # 3. Simulate process restart while DRAINING: reload config from disk and verify preserved state.
    orig_load = config.load
    reloaded = orig_load()
    monkeypatch.setattr(config, "load", lambda: reloaded)
    assert reloaded["print_management"]["draining"] is True
    assert owner.execute("SELECT admission_open FROM production.control WHERE singleton").fetchone()[0] is False
    active_ids = (seeded["pending"][1], seeded["admitted"][0], seeded["running"][1], seeded["paused"][1])
    assert owner.execute(
        "SELECT count(*) FROM production.execution_claim WHERE attempt_id IN (%s, %s, %s, %s) AND state='active'",
        active_ids,
    ).fetchone()[0] == 4
    assert owner.execute(
        "SELECT count(*) FROM production.run_observation WHERE observation_id IN (%s, %s)", (r_obs, p_obs)
    ).fetchone()[0] == 2

    # 4. Reconcile/complete all 5 attempts and release claims/reservations until production_drain_clear() is True.
    pending_job, _, pending_cmd = seeded["pending"]
    _, admitted_cmd, admitted_gen = seeded["admitted"]
    r_plate, r_attempt, r_printer, r_op = seeded["running"]
    p_plate, p_attempt, p_printer, p_op = seeded["paused"]
    with pg_store["service"].write.user(admin_digest, expected_user_id=uid) as (tx, _):
        assert production_jobs.change(tx, pending_job, action="hold", revision=1, reason="drain withdraw")["counts"] == {"held": 1}
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        assert production_dispatch.record_outcome(
            tx, admitted_cmd, admitted_gen, "w1", "rejected", {"reason": "drain_aborted"}
        )["state"] == "rejected"
    def _drain_port(pid):
        return SimpleNamespace(
            inspect_preflight=lambda attempt_id, *, review, during_drain=False: {
                "configuration_digest": _CONFIG_DIGEST,
                "print_stats": {"state": "printing" if pid == r_printer else "paused"},
            },
            pause=lambda attempt_id, *, review=None, pre_send_check=None: (
                pre_send_check() if pre_send_check is not None else None,
                {"operation": "pause", "state": "acknowledged"},
            )[1],
            cancel=lambda attempt_id, *, review=None, pre_send_check=None: (
                pre_send_check() if pre_send_check is not None else None,
                {"operation": "cancel", "state": "acknowledged"},
            )[1],
        )

    drain_printers = SimpleNamespace(production_dispatch_port=_drain_port)
    for cmd in (pause_cmd, cancel_cmd):
        exec_res = dispatch.execute_command(drain_printers, cmd, worker_id="w-drain")
        assert exec_res["outcome"] == "ok" and exec_res["state"] == "acknowledged", exec_res

    def _obs(state_name, obs_state, attempt_id=None, plate_id=None, op_id=None):
        now = datetime.now(timezone.utc)
        obs_id = uuid4()
        ev = (
            ManagedRunEvidence(obs_id, attempt_id, plate_id, op_id, _CONFIG_DIGEST, "run-42", state_name, "correlated_run")
            if attempt_id is not None
            else None
        )
        snap = PhysicalSnapshot("nozzle-1", "feed-0", "mapping-1", _CONFIG_DIGEST, "physical-1")
        return Observation(
            "klipper", 1, 1, now.timestamp(), now.timestamp(), "online", obs_state, None, (),
            session="0" * 32, managed_evidence=ev, physical_snapshot=snap,
        )

    ExternalRuns(
        SimpleNamespace(
            observe=lambda pid, generation: (
                _obs("paused", "paused", r_attempt, r_plate, r_op)
                if pid == r_printer
                else _obs("cancelled", "finished", p_attempt, p_plate, p_op)
                if pid == p_printer
                else _obs(None, "idle")
            )
        )
    ).tick()
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        for cmd in (pause_cmd, cancel_cmd):
            lease_gen = owner.execute(
                "SELECT lease_generation FROM production.command_outbox WHERE command_id=%s", (cmd,)
            ).fetchone()[0]
            assert production_dispatch.record_outcome(tx, cmd, lease_gen, "w-drain", "confirmed", {})["state"] == "confirmed"
    ExternalRuns(
        SimpleNamespace(
            observe=lambda pid, generation: (
                _obs("completed", "finished", r_attempt, r_plate, r_op)
                if pid == r_printer
                else _obs(None, "idle")
            )
        )
    ).tick()
    assert owner.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (r_attempt,)).fetchone()[0] == "completed"
    assert owner.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (p_attempt,)).fetchone()[0] == "cancelled"
    assert pg_store["service"].read.production_drain_clear() is True

    monkeypatch.setattr(config, "load", orig_load)
    off_cfg = {**reloaded, "modules": {**reloaded["modules"], "print_management": False}}
    config.save(off_cfg)
    assert config.load()["modules"]["print_management"] is False

    on_cfg = {**off_cfg, "modules": {**off_cfg["modules"], "print_management": True},
              "print_management": {"profile": "manual_core", "draining": False}}
    config.save(on_cfg)
    assert config.load()["modules"]["print_management"] is True
    assert owner.execute("SELECT admission_open FROM production.control WHERE singleton").fetchone()[0] is False

    sent = []
    fake_port = SimpleNamespace(
        inspect_preflight=lambda *a, **kw: sent.append("preflight"),
        stage=lambda *a, **kw: sent.append("stage"),
        start=lambda *a, **kw: sent.append("start"),
    )
    printers = SimpleNamespace(production_dispatch_port=lambda pid: fake_port)
    dispatch.reconcile_tick()
    for old_cmd in (pending_cmd, admitted_cmd, pause_cmd, cancel_cmd):
        dispatch.execute_command(printers, old_cmd, worker_id="w-post-reenable")
    assert sent == []
    assert owner.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (pending_cmd,)).fetchone()[0] == "cancelled"
    assert owner.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (admitted_cmd,)).fetchone()[0] == "rejected"
