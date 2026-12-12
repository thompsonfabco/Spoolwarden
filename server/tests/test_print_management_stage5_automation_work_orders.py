"""Stage 5 unit & fault-matrix tests: automation arm/disarm, work orders, shift tasks, and PM-506 exclusion."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from starlette.requests import Request

from spoolwarden import config, demo, modules, rule_execution, rules
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store.repos import (
    production_automation,
    production_dispatch,
    production_jobs,
    production_shift_tasks,
    production_work_orders,
)
from spoolwarden.plugins.print_management import (
    admission_anchor,
    automation,
    automation_api,
    control_gate,
    dispatch,
    dispatch_ports,
    external_exclusion,
    jobs_api,
    service,
    shift_tasks,
    shift_tasks_api,
    work_orders,
    work_orders_api,
)

_FAKE_EPOCH = uuid4()  # Deterministic admission epoch for Stage 5 unit tests.
_FAKE_PROOF = (b"\x01" * 32, "user-op-1")  # Fake authenticated user proof for API/service tests.


class _FakeTx:
    """Minimal fake transaction object for unit tests."""

    def __init__(self) -> None:
        self.cur = SimpleNamespace()  # Placeholder cursor attribute.


class _FakeStore:
    """Minimal fake store supporting write.user, read.user, and write.task context managers."""

    def __init__(self, user_id: str = "user-op-1") -> None:
        self._user_id = user_id  # Active user ID returned by read.user.
        self.write = SimpleNamespace(user=self._write_user, task=self._write_task)  # Write facade.
        self.read = SimpleNamespace(user=self._read_user)  # Read facade.

    @contextmanager
    def _write_user(self, token, *, expected_user_id=None):
        del token, expected_user_id
        yield _FakeTx(), SimpleNamespace(user_id=self._user_id)

    @contextmanager
    def _read_user(self, token, *, consistency="fresh"):
        del token, consistency
        yield _FakeTx(), SimpleNamespace(user_id=self._user_id)

    @contextmanager
    def _write_task(self, task_name):
        del task_name
        yield _FakeTx()


def _make_request(method: str, path: str, *, body: dict | None = None, path_params: dict | None = None, query: str = "") -> Request:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query.encode("ascii"),
        "headers": [(b"content-type", b"application/json")],
        "path_params": path_params or {},
        "state": {"token": "tok-1", "user": {"id": "user-op-1", "type": "user"}},
    }
    return Request(scope, receive)


# ---------------------------------------------------------------------------
# AT-098: Capability gating returns 404 {"error": "not_found"} when disabled
# ---------------------------------------------------------------------------

@pytest.mark.anyio
async def test_at098_stage5_apis_return_404_when_capability_disabled(monkeypatch):
    def _disabled(cap, *, during_drain=False):
        del cap, during_drain
        raise modules.ModuleError("print management capability is disabled")

    monkeypatch.setattr(service, "require_capability", _disabled)

    for handler, method, path in (
        (work_orders_api.handle, "GET", "/api/production/v1/work-orders"),
        (shift_tasks_api.handle, "GET", "/api/production/v1/tasks"),
        (automation_api.handle, "GET", "/api/production/v1/automation/status"),
        (automation_api.handle, "POST", "/api/production/v1/automation/arm"),
        (automation_api.handle, "POST", "/api/production/v1/automation/disarm"),
    ):
        resp = await handler(_make_request(method, path, body={} if method == "POST" else None))
        assert resp.status_code == 404
        assert json.loads(resp.body) == {"error": "not_found"}


# ---------------------------------------------------------------------------
# AT-019 & AT-086: Two-barrier disarm race & drain-safe operator disarm
# ---------------------------------------------------------------------------

def test_at019_two_barrier_disarm_race(monkeypatch):
    automation.clear_disarm_epochs()
    monkeypatch.setattr(admission_anchor, "read", lambda: _FAKE_EPOCH)
    monkeypatch.setattr(service, "require_capability", lambda cap, *, during_drain=False: {})
    monkeypatch.setattr(
        "spoolwarden.plugins.print_management.dispatch.store.get",
        lambda name="service": _FakeStore(),
    )

    @contextmanager
    def _noop_acquire(*args, **kwargs):
        del args, kwargs
        yield

    monkeypatch.setattr(control_gate, "acquire_printer", _noop_acquire)

    cmd_id = uuid4()
    attempt_id = uuid4()
    socket_writes = []
    outcomes = []

    class _FakePort:
        def inspect_preflight(self, att_id, *, review, during_drain=False):
            del att_id, review, during_drain
            return {"configuration_digest": "a" * 64}

        def start(self, att_id, *, review, pre_send_check):
            del att_id, review
            pre_send_check()
            socket_writes.append("sent")
            return {"started": True}

    printers = SimpleNamespace(production_dispatch_port=lambda pid: _FakePort())

    monkeypatch.setattr(
        "spoolwarden.plugins.print_management.dispatch.production_dispatch.claim",
        lambda tx, cid, w, e, l: {
            "outcome": "ok",
            "command_id": cid,
            "lease_generation": 1,
            "printer_id": "pr-1",
            "pool_id": "pool-1",
            "owner_id": "user-op-1",
            "attempt_id": attempt_id,
            "action": "start",
            "origin": "automation",
            "latch_generation": 1,
            "artifact_digest": "b" * 64,
            "byte_count": 100,
            "configuration_digest": "a" * 64,
            "configuration_revision": 1,
        },
    )
    monkeypatch.setattr(
        "spoolwarden.plugins.print_management.dispatch.production_dispatch.release_lease",
        lambda tx, cid, gen, w: {"outcome": "ok"},
    )

    # Barrier 1: disarm commits before admit_send -> rejected with automation_disarmed, zero socket I/O.
    monkeypatch.setattr(
        "spoolwarden.plugins.print_management.dispatch.production_dispatch.admit_send",
        lambda *a, **kw: {"outcome": "rejected", "reason_code": "automation_disarmed"},
    )
    res1 = dispatch.execute_command(printers, cmd_id, worker_id="w1")
    assert res1["outcome"] == "rejected"
    assert res1["reason_code"] == "automation_disarmed"
    assert socket_writes == []

    # Barrier 2: admit_send succeeds, but in-process disarm fires before socket write -> PreSendAborted -> rejected.
    monkeypatch.setattr(
        "spoolwarden.plugins.print_management.dispatch.production_dispatch.admit_send",
        lambda *a, **kw: {"outcome": "ok", "state": "send_admitted"},
    )
    monkeypatch.setattr(
        "spoolwarden.plugins.print_management.dispatch.production_dispatch.record_outcome",
        lambda tx, cid, gen, w, outcome, detail: outcomes.append((outcome, detail)) or {"outcome": outcome, "detail": detail},
    )
    automation.record_disarm("pool", "pool-1", 1, owner_id="user-op-1")
    res2 = dispatch.execute_command(printers, cmd_id, worker_id="w1")
    assert res2["outcome"] == "rejected"
    assert "disarmed" in res2["detail"]["reason"]
    assert socket_writes == []

    # Barrier 3: new latch_generation=2 succeeds socket write; subsequent disarm returns admitted_commands intact.
    automation.clear_disarm_epochs()
    monkeypatch.setattr(
        "spoolwarden.plugins.print_management.dispatch.production_dispatch.claim",
        lambda tx, cid, w, e, l: {
            "outcome": "ok",
            "command_id": cid,
            "lease_generation": 2,
            "printer_id": "pr-1",
            "pool_id": "pool-1",
            "owner_id": "user-op-1",
            "attempt_id": attempt_id,
            "action": "start",
            "origin": "automation",
            "latch_generation": 2,
            "artifact_digest": "b" * 64,
            "byte_count": 100,
            "configuration_digest": "a" * 64,
            "configuration_revision": 1,
        },
    )
    res3 = dispatch.execute_command(printers, cmd_id, worker_id="w1")
    assert res3["outcome"] == "acknowledged"
    assert socket_writes == ["sent"]


def test_at086_disarm_allowed_during_drain_and_records_epoch(monkeypatch):
    automation.clear_disarm_epochs()
    seen_drain = []
    seen_owners = []

    def _cap(cap, *, during_drain=False):
        seen_drain.append((cap, during_drain))

    monkeypatch.setattr(service, "require_capability", _cap)
    monkeypatch.setattr("spoolwarden.plugins.print_management.automation.store.get", lambda name="service": _FakeStore())
    def _disarm(_tx, *, scope_kind, scope_id, reason, owner_id):
        seen_owners.append(owner_id)
        return {
            "outcome": "ok",
            "owner_id": "workshop-a",
            "scope_kind": scope_kind,
            "scope_id": scope_id,
            "armed": False,
            "latch_generation": 4,
            "cancelled_commands": [],
            "admitted_commands": [{"command_id": str(uuid4()), "state": "send_admitted"}],
        }

    monkeypatch.setattr(automation.production_automation, "disarm", _disarm)
    res = automation.disarm_scope(
        _FAKE_PROOF, scope_kind="pool", scope_id="pool-a", reason="operator stop", owner_id="workshop-a",
    )
    assert res["armed"] is False
    assert seen_drain == [("auto_start", True)]
    assert seen_owners == ["workshop-a"]
    assert automation.is_disarmed([("pool", "pool-a")], 4, owner_id="workshop-a") is True
    assert automation.is_disarmed([("pool", "pool-a")], 5, owner_id="workshop-a") is False
    assert automation.is_disarmed([("pool", "pool-a")], 4, owner_id="workshop-b") is False

    # Covering scope (printer gen=1) disarmed after pool grant (gen=3, armed_at <= disarmed_at) -> True.
    automation.clear_disarm_epochs()
    armed_at = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    automation.record_disarm("printer", "pr-1", 1, disarmed_at=armed_at + timedelta(seconds=1))
    assert (
        automation.is_disarmed(
            [("printer", "pr-1"), ("pool", "pool-a")],
            3,
            grant_scope=("pool", "pool-a"),
            armed_at=armed_at,
        )
        is True
    )
    automation.clear_disarm_epochs()
    automation.record_disarm("printer", "pr-1", 1, disarmed_at=armed_at - timedelta(seconds=1))
    assert (
        automation.is_disarmed(
            [("printer", "pr-1"), ("pool", "pool-a")],
            3,
            grant_scope=("pool", "pool-a"),
            armed_at=armed_at,
        )
        is False
    )


# ---------------------------------------------------------------------------
# AT-076: ActionExecutor authorization, audit gate, and ControlBlocked interlock
# ---------------------------------------------------------------------------

def test_at076_recompute_schedule_executor(monkeypatch):
    monkeypatch.setattr(service, "require_capability", lambda cap, *, during_drain=False: {})
    wakeups = []
    executor = automation.recompute_schedule_executor(
        audit_sink=lambda intent, status, caller: True,
        wakeup_sink=wakeups.append,
        principal_check=lambda intent, caller: True,
    )
    intent = SimpleNamespace(action="print_management.recompute_schedule", target="pool-1")

    assert executor.authorize(intent, {"id": "admin-1", "active": True}) is True
    assert executor.authorize(intent, {"id": "admin-1", "active": False}) is False
    assert executor.audit(intent, "ok", {"id": "admin-1"}) is True
    executor.execute(intent)
    assert len(wakeups) == 1

    # Default _principal_authorized fails closed when token_hash is missing or malformed.
    default_executor = automation.recompute_schedule_executor(
        audit_sink=lambda intent, status, caller: True,
        wakeup_sink=wakeups.append,
    )
    assert automation._principal_authorized({"id": "admin-1", "active": True}) is False
    assert automation._principal_authorized({"id": "admin-1", "active": True, "token_hash": "not-hex"}) is False
    assert automation._principal_authorized({"id": "admin-1", "active": True, "token_hash": b"short"}) is False
    assert default_executor.authorize(intent, {"id": "admin-1", "active": True}) is False
    assert default_executor.authorize(intent, {"id": "admin-1", "active": True, "token_hash": "bad"}) is False

    # Audit failure aborts before execute.
    failing_audit = automation.recompute_schedule_executor(audit_sink=lambda i, s, c: False)
    assert failing_audit.audit(intent, "ok", {"id": "admin-1"}) is False

    # control_gate.forbid_printer_actuation() blocks any attempted printer transport.
    def _bad_wakeup(payload):
        del payload
        with control_gate.acquire_printer("pr-1", "start", source="production", production_token=control_gate._ProductionGateToken()):
            pass

    bad_executor = automation.recompute_schedule_executor(
        audit_sink=lambda i, s, c: True,
        wakeup_sink=_bad_wakeup,
    )
    with control_gate.forbid_printer_actuation():
        with pytest.raises(control_gate.ControlBlocked):
            bad_executor.execute(intent)


# ---------------------------------------------------------------------------
# PM-504: Bounded priority aging & deterministic queue ordering
# ---------------------------------------------------------------------------

def test_pm504_bounded_priority_aging_and_deterministic_sort():
    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    p_low_old = {
        "plate_id": "plate-b",
        "priority": 40,
        "aging_cap_bonus": 10,
        "created_at": now - timedelta(hours=100),  # capped at 40 + 10 = 50
        "due_at": now + timedelta(hours=4),
    }
    p_high_due_earlier = {
        "plate_id": "plate-a",
        "priority": 50,
        "aging_cap_bonus": 0,
        "created_at": now - timedelta(hours=1),  # effective = 50
        "due_at": now + timedelta(hours=2),
    }
    p_no_due = {
        "plate_id": "plate-c",
        "priority": 50,
        "aging_cap_bonus": 0,
        "created_at": now - timedelta(hours=5),  # effective = 50, due_at=None -> NULLS LAST
        "due_at": None,
    }
    assert work_orders.effective_priority(40, 10, p_low_old["created_at"], now=now) == 50
    ordered = work_orders.sort_work_order_items([p_no_due, p_low_old, p_high_due_earlier], now=now)
    assert [x["plate_id"] for x in ordered] == ["plate-a", "plate-b", "plate-c"]


# ---------------------------------------------------------------------------
# AT-021: Backward-compatible /quality + Stage 5 fields
# ---------------------------------------------------------------------------

def test_at021_jobs_api_quality_backward_compat_and_stage5_fields(monkeypatch):
    monkeypatch.setattr(service, "require_capability", lambda cap, *, during_drain=False: {})
    monkeypatch.setattr("spoolwarden.plugins.print_management.jobs_api.store.get", lambda name="service": _FakeStore())

    calls = []
    monkeypatch.setattr(
        "spoolwarden.plugins.print_management.jobs_api.production_jobs.inspect_attempt",
        lambda tx, att_id, **kw: calls.append(("v1", kw)) or {"outcome": "ok", "state": "accepted"},
    )
    monkeypatch.setattr(
        "spoolwarden.plugins.print_management.jobs_api.production_work_orders.inspect_attempt_v2",
        lambda tx, att_id, **kw: calls.append(("v2", kw)) or {"outcome": "ok", "state": "rework_required"},
    )

    att_id = str(uuid4())
    req_v1 = _make_request("POST", f"/api/production/v1/attempts/{att_id}/quality", path_params={"id": att_id})
    resp_v1 = jobs_api._run(req_v1, _FAKE_PROOF, {"revision": 1, "accepted": 2, "rejected": 0, "reason": "ok"})
    assert resp_v1.status_code == 200
    assert calls[-1][0] == "v1"

    qual_id = str(uuid4())
    req_v2 = _make_request("POST", f"/api/production/v1/attempts/{att_id}/quality", path_params={"id": att_id})
    resp_v2 = jobs_api._run(
        req_v2,
        _FAKE_PROOF,
        {
            "revision": 2,
            "accepted": 1,
            "rejected": 1,
            "uninspected": 1,
            "reason": "partial",
            "material_lot": "LOT-42",
            "qualification_id": qual_id,
            "defect_codes": ["warping"],
        },
    )
    assert resp_v2.status_code == 200
    assert calls[-1][0] == "v2"
    assert calls[-1][1]["material_lot"] == "LOT-42"
    assert calls[-1][1]["defect_codes"] == ["warping"]


# ---------------------------------------------------------------------------
# PM-502: Operator task overdue escalation detection
# ---------------------------------------------------------------------------

def test_pm502_operator_task_overdue_detection():
    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    assert shift_tasks.is_overdue({"state": "open", "escalate_after": (now - timedelta(minutes=1)).isoformat()}, now=now) is True
    assert shift_tasks.is_overdue({"state": "open", "escalate_after": (now + timedelta(minutes=5)).isoformat()}, now=now) is False
    assert shift_tasks.is_overdue({"state": "completed", "escalate_after": (now - timedelta(minutes=1)).isoformat()}, now=now) is False


# ---------------------------------------------------------------------------
# PM-506 & PM-503: External exclusion gate & deterministic software fault matrix
# ---------------------------------------------------------------------------

def test_pm506_exclusion_gate_refuses_unqualified():
    with pytest.raises(external_exclusion.ExternalExclusionUnqualified):
        external_exclusion.assert_qualified_for_auto_start(None)
    with pytest.raises(external_exclusion.ExternalExclusionUnqualified):
        external_exclusion.assert_qualified_for_auto_start({"mode": "unqualified"})
    with pytest.raises(external_exclusion.ExternalExclusionUnqualified):
        external_exclusion.assert_qualified_for_auto_start(
            external_exclusion.ExternalExclusion(
                printer_id="pr-1",
                qualification_id=uuid4(),
                mode="external_exclusion",
                resident_queue_verified=True,
                startup_macro_verified=False,
                delayed_action_verified=True,
                alternate_paths_inventory={"touchscreen": "locked"},
                residual_limits="operator local estop",
                evidence_digest="c" * 64,
            )
        )
    # Valid conditional_device_guard passes.
    external_exclusion.assert_qualified_for_auto_start({"mode": "conditional_device_guard", "invalidated_at": None})


def test_pm506_adapter_inspection_detects_delayed_gcode_and_resident_queue():
    fake_client = SimpleNamespace(
        query=lambda req: (
            {"configfile": {"settings": {"delayed_gcode bad": {}}, "warnings": []}}
            if "configfile" in req
            else {"print_stats": {"state": "idle", "filename": ""}}
        ),
        server_config=lambda: {"job_queue": {"automatic_transition": True, "load_on_startup": False}},
        _call=lambda method, path: {"queued_jobs": ["foo.gcode"], "queue_state": "ready"},
    )
    report = external_exclusion.inspect_adapter_exclusion(fake_client)
    assert report["resident_queue_verified"] is False
    assert report["delayed_action_verified"] is False
    with pytest.raises(external_exclusion.ExternalExclusionUnqualified):
        external_exclusion.verify_conditional_start_guard(fake_client)


@pytest.mark.parametrize(
    "mode",
    ["pre_admit_disarm", "post_admit_disarm_race", "pre_socket_crash", "worker_reboot", "external_start_race"],
)
def test_pm503_fault_matrix_pre_send_aborts_without_socket_write(mode):
    plan = external_exclusion.FaultPlan(mode=mode, inject_pre_send=True)
    hook = external_exclusion.build_fault_pre_send_hook(plan)
    with pytest.raises(dispatch_ports.PreSendAborted):
        hook()


# ---------------------------------------------------------------------------
# Real PostgreSQL Stage 5 Integration Tests (0029 migration)
# ---------------------------------------------------------------------------

_PG_CONFIG_DIGEST = "a" * 64  # Deterministic 64-hex configuration digest for PG integration tests.
_PG_EVIDENCE_DIGEST = "e" * 64  # Deterministic 64-hex evidence digest for PM-506 qualifications.


def _pg_setup_env(pg_role_conn, tmp_path, monkeypatch, *, profile: str = "full_production"):
    """Configure state directory, active PM profile, and open admission epoch in PostgreSQL."""
    etc_dir = tmp_path / "etc"
    etc_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FK_ETC", str(etc_dir))
    cfg = {
        "modules": {"server": True, "enterprise": True, "print_management": True},
        "print_management": {"profile": profile},
    }
    config.save(cfg)
    (etc_dir / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(cfg))
    monkeypatch.setattr(demo, "is_on", lambda: False)
    owner = pg_role_conn("sw_owner", autocommit=True)
    epoch = uuid4()
    owner.execute(
        "UPDATE production.control SET admission_epoch=%s, recovery_hold=false, admission_open=true WHERE singleton",
        (epoch,),
    )
    monkeypatch.setattr(admission_anchor, "read", lambda: epoch)
    return owner, epoch


def _pg_login(owner, pg_role_conn, username: str, role: str, *, aal: int = 2) -> tuple[str, bytes]:
    """Seed an active user and browser session, returning (user_id, token_hash)."""
    from test_print_management_ownership import _login

    with owner.transaction(), owner.cursor() as cur:
        uid, raw = _login(cur, username, role)
    if aal > 1:
        with pg_role_conn("sw_helper_w") as helper:
            with helper.cursor() as cur:
                cur.execute("UPDATE auth.session SET aal=%s, auth_time=now() WHERE user_id=%s", (aal, uid))
            helper.commit()
    return uid, hashlib.sha256(raw.encode()).digest()


def _pg_seed_automated_attempt(
    owner,
    pg_store,
    uid: str,
    *,
    pool_id: str = "pool-s5",
    printer_id: str | None = None,
    exclusion_mode: str = "external_exclusion",
    expected_quantity: int = 1,
    initial_phase: str = "staged",
):
    """Seed a qualified printer, ready attempt, and PM-506 exclusion for automation tests."""
    from test_enterprise_pg_job_lifecycle import _paused_run

    plate, attempt, seeded_printer, _claim, old_cmd, op = _paused_run(
        owner, pg_store, uid, expected_quantity=expected_quantity, initial_phase=initial_phase
    )
    if printer_id and printer_id != seeded_printer:
        seeded_printer = printer_id
    cfg_digest, cfg_rev, att_qual_id = owner.execute(
        "SELECT configuration_digest, configuration_revision, qualification_id FROM production.attempt WHERE attempt_id=%s",
        (attempt,),
    ).fetchone()
    owner.execute(
        "UPDATE production.printer_profile SET pool_id=%s, config_digest=%s, configuration_floor=%s WHERE printer_id=%s",
        (pool_id, cfg_digest, cfg_rev, seeded_printer),
    )
    if initial_phase in ("not_started", "staged"):
        owner.execute("DELETE FROM production.command_outbox WHERE command_id=%s", (old_cmd,))
        owner.execute("DELETE FROM production.command_intent WHERE command_id=%s", (old_cmd,))
    qual_id = att_qual_id or owner.execute(
        "SELECT qualification_id FROM production.profile_qualification WHERE printer_id=%s LIMIT 1",
        (seeded_printer,),
    ).fetchone()[0]
    owner.execute(
        "INSERT INTO production.printer_guard(printer_id, generation, idle_epoch, maintenance_locked) "
        "VALUES(%s, 1, 1, false) "
        "ON CONFLICT (printer_id) DO UPDATE SET idle_epoch = GREATEST(production.printer_guard.idle_epoch, 1)",
        (seeded_printer,),
    )
    project_key = owner.execute(
        "SELECT project_key FROM production.plate WHERE plate_id=%s",
        (plate,),
    ).fetchone()[0]
    idle_gen, idle_epoch = owner.execute(
        "SELECT generation, idle_epoch FROM production.printer_guard WHERE printer_id=%s",
        (seeded_printer,),
    ).fetchone()
    plate_rev = owner.execute(
        "SELECT revision FROM production.plate WHERE plate_id=%s",
        (plate,),
    ).fetchone()[0]
    circuit_id = uuid4()
    owner.execute(
        "INSERT INTO production.circuit_profile(circuit_id, revision, usable_budget_w, external_allowance_w, "
        "member_list_complete, reviewer_id, reviewed_at) VALUES(%s, 1, 1200, 20, true, %s, now())",
        (circuit_id, uid),
    )
    owner.execute(
        "INSERT INTO production.circuit_binding(circuit_id, revision, member_id, printer_id, active, max_input_w) "
        "VALUES(%s, 1, 'station', %s, true, 800)",
        (circuit_id, seeded_printer),
    )
    owner.execute("INSERT INTO production.circuit_guard(circuit_id, revision) VALUES(%s, 1)", (circuit_id,))
    enr = owner.execute(
        "SELECT coalesce((SELECT generation FROM production.endpoint_target_revision "
        "WHERE kind='physical' AND target_id=%s), 0)",
        (seeded_printer,),
    ).fetchone()[0]
    snap_json = json.dumps(
        {
            "nozzle": "nozzle-1",
            "feed": "feed-0",
            "mapping": "mapping-1",
            "configuration": cfg_digest,
            "physical": "physical-1",
        }
    )
    owner.execute(
        "UPDATE production.printer_guard "
        "SET ready_report=now(), ready_enrollment=%s, ready_snapshot=%s::jsonb "
        "WHERE printer_id=%s",
        (enr, snap_json, seeded_printer),
    )
    readiness_id = uuid4()
    owner.execute(
        "INSERT INTO production.readiness("
        "readiness_id, printer_id, plate_id, owner_id, project_key, checker_id, "
        "idle_generation, configuration_revision, circuit_id, circuit_revision, tool_slot, "
        "checked_at, expires_at, snapshot, plate_revision, qualification_id, checklist) "
        "VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, 1, 't0', "
        "now(), now() + interval '1 hour', %s::jsonb, %s, %s, '{\"bed_clear\": true}'::jsonb)",
        (
            readiness_id,
            seeded_printer,
            plate,
            uid,
            project_key,
            uid,
            idle_epoch,
            cfg_rev,
            circuit_id,
            snap_json,
            plate_rev,
            qual_id,
        ),
    )
    if initial_phase in ("not_started", "staged"):
        owner.execute(
            "INSERT INTO production.operator_task("
            "owner_id, project_key, pool_id, printer_id, task_kind, state, "
            "printer_generation, idle_epoch, config_revision, evidence, completed_by, completed_at) "
            "VALUES(%s, %s, %s, %s, 'bed_clearance', 'completed', %s, %s, %s, '{\"clear\": true}'::jsonb, %s, now())",
            (uid, project_key, pool_id, seeded_printer, idle_gen, idle_epoch, cfg_rev, uid),
        )
    excl_id = uuid4()
    owner.execute(
        "INSERT INTO production.external_exclusion_qualification("
        "exclusion_id, printer_id, qualification_id, mode, resident_queue_verified, "
        "startup_macro_verified, delayed_action_verified, alternate_paths_inventory, "
        "residual_limits, evidence_digest, reviewer_id) "
        "VALUES(%s, %s, %s, %s, true, true, true, '{}'::jsonb, 'local estop', %s, %s)",
        (excl_id, seeded_printer, qual_id, exclusion_mode, _PG_EVIDENCE_DIGEST, uid),
    )
    att_rev = owner.execute(
        "SELECT revision FROM production.attempt WHERE attempt_id=%s",
        (attempt,),
    ).fetchone()[0]
    return {
        "plate_id": plate,
        "attempt_id": attempt,
        "attempt_revision": att_rev,
        "printer_id": seeded_printer,
        "pool_id": pool_id,
        "qualification_id": qual_id,
        "readiness_id": readiness_id,
        "exclusion_id": excl_id,
        "operation_id": op,
        "configuration_digest": cfg_digest,
        "configuration_revision": cfg_rev,
    }


def _pg_complete_running_attempt(owner, pg_store, seeded: dict) -> None:
    """Transition a running seeded attempt to completed via guarded observation."""
    event_epoch, enrollment = owner.execute(
        "SELECT c.event_epoch, t.generation FROM production.control c "
        "CROSS JOIN production.endpoint_target_revision t "
        "WHERE t.kind='physical' AND t.target_id=%s",
        (seeded["printer_id"],),
    ).fetchone()
    with pg_store["service"].write.task("production_run_observe") as tx:
        obs = production_jobs.observe_attempt(
            tx,
            observation_id=uuid4(),
            attempt_id=seeded["attempt_id"],
            printer_id=seeded["printer_id"],
            generation=1,
            run="run-42",
            state="completed",
            artifact_digest="1" * 64,
            plate_id=seeded["plate_id"],
            operation_id=seeded["operation_id"],
            occurred_at=datetime.now(timezone.utc),
            proof="correlated_run",
            epoch=event_epoch,
            enrollment=enrollment,
        )
    assert obs["outcome"] == "ok"


def test_pg_at019_three_barriers_real_postgres(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """AT-019: Real PostgreSQL 3-barrier disarm race with claim, admit_send, and disarm."""
    automation.clear_disarm_epochs()
    owner, epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch)
    admin_id, admin_tok = _pg_login(owner, pg_role_conn, "at019-admin", "administrator", aal=2)
    seeded = _pg_seed_automated_attempt(owner, pg_store, admin_id, pool_id="pool-at019")
    now = datetime.now(timezone.utc)

    # Barrier 1: claim succeeds with automation metadata; disarm commits before admit_send -> rejected.
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        armed1 = production_automation.arm(
            tx,
            scope_kind="pool",
            scope_id="pool-at019",
            actions=["stage", "start"],
            window_start=now - timedelta(minutes=1),
            window_end=now + timedelta(hours=1),
            policy_revision=1,
            qualification_id=seeded["qualification_id"],
            exclusion_id=seeded["exclusion_id"],
        )
    assert armed1["outcome"] == "ok"
    assert armed1["latch_generation"] == 1

    with pg_store["service"].write.task("production_automation") as tx:
        enq1 = production_automation.enqueue_automated_command(
            tx,
            attempt_id=seeded["attempt_id"],
            action="start",
            attempt_revision=seeded["attempt_revision"],
            operation_key=uuid4(),
            epoch=epoch,
            readiness_id=seeded["readiness_id"],
            config_revision=seeded["configuration_revision"],
            grant_id=armed1["grant_id"],
            latch_generation=1,
        )
    assert enq1["outcome"] == "ok"

    with pg_store["service"].write.task("production_dispatch") as tx:
        claim1 = production_dispatch.claim(tx, enq1["command_id"], "w-at019", epoch, 30)
    assert claim1["outcome"] == "ok"
    assert claim1["origin"] == "automation"
    assert claim1["latch_generation"] == 1
    assert claim1["owner_id"] == admin_id
    assert claim1["pool_id"] == "pool-at019"

    disarm1 = automation.disarm_scope((admin_tok, admin_id), scope_kind="pool", scope_id="pool-at019", reason="barrier 1")
    assert disarm1["outcome"] == "ok"
    assert disarm1["armed"] is False
    assert str(enq1["command_id"]) in disarm1["cancelled_commands"]

    with pg_store["service"].write.task("production_dispatch") as tx:
        admit1 = production_dispatch.admit_send(
            tx, enq1["command_id"], claim1["lease_generation"], "w-at019", epoch, seeded["configuration_digest"]
        )
    assert admit1["outcome"] == "conflict"

    # Barrier 2: admit_send commits, in-process disarm fires before socket write -> PreSendAborted -> rejected.
    automation.clear_disarm_epochs()
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        armed2 = production_automation.arm(
            tx,
            scope_kind="pool",
            scope_id="pool-at019",
            actions=["stage", "start"],
            window_start=now - timedelta(minutes=1),
            window_end=now + timedelta(hours=1),
            policy_revision=2,
            qualification_id=seeded["qualification_id"],
            exclusion_id=seeded["exclusion_id"],
        )
    assert armed2["latch_generation"] == 3
    with pg_store["service"].write.task("production_automation") as tx:
        enq2 = production_automation.enqueue_automated_command(
            tx,
            attempt_id=seeded["attempt_id"],
            action="start",
            attempt_revision=seeded["attempt_revision"],
            operation_key=uuid4(),
            epoch=epoch,
            readiness_id=seeded["readiness_id"],
            config_revision=seeded["configuration_revision"],
            grant_id=armed2["grant_id"],
            latch_generation=armed2["latch_generation"],
        )
    assert enq2["outcome"] == "ok"

    socket_writes: list[str] = []

    class _Barrier2Port:
        """Port that triggers in-process disarm right before pre_send_check."""

        def inspect_preflight(self, att_id, *, review, during_drain=False):
            del att_id, review, during_drain
            return {"configuration_digest": seeded["configuration_digest"]}

        def start(self, att_id, *, review, pre_send_check):
            del att_id, review
            automation.record_disarm("pool", "pool-at019", armed2["latch_generation"], owner_id=admin_id)
            pre_send_check()
            socket_writes.append("sent-2")
            return {"started": True}

    printers2 = SimpleNamespace(production_dispatch_port=lambda pid: _Barrier2Port())
    res2 = dispatch.execute_command(printers2, enq2["command_id"], worker_id="w-at019")
    assert res2["outcome"] == "ok"
    assert res2["state"] == "rejected"
    assert socket_writes == []

    # Barrier 3: new latch_generation=4 admits & writes; subsequent disarm reports admitted_commands intact.
    automation.clear_disarm_epochs()
    seeded3 = _pg_seed_automated_attempt(owner, pg_store, admin_id, pool_id="pool-at019")
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        armed3 = production_automation.arm(
            tx,
            scope_kind="pool",
            scope_id="pool-at019",
            actions=["stage", "start"],
            window_start=now - timedelta(minutes=1),
            window_end=now + timedelta(hours=1),
            policy_revision=3,
            qualification_id=seeded3["qualification_id"],
            exclusion_id=seeded3["exclusion_id"],
        )
    assert armed3["latch_generation"] == 4
    with pg_store["service"].write.task("production_automation") as tx:
        enq3 = production_automation.enqueue_automated_command(
            tx,
            attempt_id=seeded3["attempt_id"],
            action="start",
            attempt_revision=seeded3["attempt_revision"],
            operation_key=uuid4(),
            epoch=epoch,
            readiness_id=seeded3["readiness_id"],
            config_revision=seeded3["configuration_revision"],
            grant_id=armed3["grant_id"],
            latch_generation=armed3["latch_generation"],
        )
    assert enq3["outcome"] == "ok"

    class _Barrier3Port:
        """Port that succeeds after pre_send_check passes."""

        def inspect_preflight(self, att_id, *, review, during_drain=False):
            del att_id, review, during_drain
            return {"configuration_digest": seeded3["configuration_digest"]}

        def start(self, att_id, *, review, pre_send_check):
            del att_id, review
            pre_send_check()
            socket_writes.append("sent-3")
            return {"started": True}

    printers3 = SimpleNamespace(production_dispatch_port=lambda pid: _Barrier3Port())
    res3 = dispatch.execute_command(printers3, enq3["command_id"], worker_id="w-at019")
    assert res3["outcome"] == "ok"
    assert res3["state"] == "acknowledged"
    assert socket_writes == ["sent-3"]

    disarm3 = automation.disarm_scope((admin_tok, admin_id), scope_kind="pool", scope_id="pool-at019", reason="barrier 3")
    assert disarm3["outcome"] == "ok"
    assert any(str(c["command_id"]) == str(enq3["command_id"]) for c in disarm3["admitted_commands"])


def test_pg_at076_recompute_schedule_real_audit_and_revocation(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """AT-076: Real PG default _audit via rule_execution.execute_one, revoked principal, failing audit, and actuation block."""
    owner, _epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch)
    admin_id, admin_tok = _pg_login(owner, pg_role_conn, "at076-admin", "administrator", aal=1)
    executor = automation.recompute_schedule_executor()
    registry = rule_execution.ContributionRegistry()
    registry.register(executor.key, executor)
    registry.seal()
    monkeypatch.setattr(rule_execution, "configured_registry", lambda cfg: registry)

    intent = rules.Intent("rule-1", "print_management.recompute_schedule", (("scope", "pool-at076"),), 1)
    caller = {"id": admin_id, "active": True, "token_hash": admin_tok}

    def _run_journal(**callbacks):
        if callbacks["authorize"](intent) is not True:
            return False
        callbacks["audit"](intent, "claimed")
        callbacks["execute"](intent)
        return True

    journal = SimpleNamespace(execute_one=_run_journal)
    assert rule_execution.execute_one(journal, {}, caller, permission=lambda c, i: True) is True
    audit_count = owner.execute(
        "SELECT count(*) FROM production.private_event WHERE source='schedule_recompute'"
    ).fetchone()[0]
    assert audit_count >= 2

    # Failing durable audit -> ValueError raised before execute.
    with monkeypatch.context() as mp:
        mp.setattr(
            production_automation,
            "record_schedule_recompute_audit",
            lambda tx, **kw: {"outcome": "denied"},
        )
        with pytest.raises(ValueError, match="durably acknowledged"):
            rule_execution.execute_one(journal, {}, caller, permission=lambda c, i: True)

    # Missing or malformed token_hash fails closed in real PG _principal_authorized; viewer audit is denied.
    assert automation._principal_authorized({"id": admin_id, "active": True}) is False
    assert automation._principal_authorized({"id": admin_id, "active": True, "token_hash": "malformed"}) is False
    assert rule_execution.execute_one(journal, {}, {"id": admin_id, "active": True}, permission=lambda c, i: True) is False

    viewer_id, viewer_tok = _pg_login(owner, pg_role_conn, "at076-viewer", "viewer", aal=1)
    with pg_store["service"].write.user(viewer_tok, expected_user_id=viewer_id) as (tx, _):
        viewer_audit = production_automation.record_schedule_recompute_audit(
            tx, actor=viewer_id, scope="pool-at076", reason="viewer denied"
        )
    assert viewer_audit["outcome"] == "denied"

    # Revoking principal in live DB ends sessions and causes _authorize to reject before audit/execute.
    owner.execute("UPDATE identity.app_user SET active=false WHERE id=%s", (admin_id,))
    assert rule_execution.execute_one(journal, {}, caller, permission=lambda c, i: True) is False

    # Direct execute under forbid_printer_actuation blocks any printer transport.
    def _bad_wakeup(_payload):
        with control_gate.acquire_printer("pr-1", "start", source="production", production_token=control_gate._ProductionGateToken()):
            pass

    bad_exec = automation.recompute_schedule_executor(wakeup_sink=_bad_wakeup)
    with pytest.raises(control_gate.ControlBlocked):
        bad_exec.execute(intent)


def test_pg_at086_operator_disarm_assigned_pool_denied_arm_and_foreign_plus_restore(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """AT-086: Built-in operator disarms admin-owned assigned pool, denied on arm and foreign pool, restore leaves disarmed."""
    owner, _epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch)
    admin_id, admin_tok = _pg_login(owner, pg_role_conn, "at086-admin", "administrator", aal=2)
    op_id, op_tok = _pg_login(owner, pg_role_conn, "at086-op", "operator", aal=1)

    owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true) ON CONFLICT DO NOTHING")
    owner.execute(
        "INSERT INTO production.scope_domain(department_key, site_key, project_scope) VALUES('d-86', 's-86', 'proj-86') "
        "ON CONFLICT DO NOTHING"
    )
    owner.execute(
        "INSERT INTO production.scope_project_map(owner_id, project_key, department_key, site_key, project_scope) "
        "VALUES(%s, '', 'd-86', 's-86', 'proj-86') ON CONFLICT DO NOTHING",
        (admin_id,),
    )
    for pool_name, scope_name in (("pool-owned", "ps-owned"), ("pool-foreign", "ps-foreign")):
        owner.execute(
            "INSERT INTO production.scope_pool_map(owner_id, project_key, pool_id, pool_scope) VALUES(%s, '', %s, %s)",
            (admin_id, pool_name, scope_name),
        )
    owner.execute(
        "INSERT INTO production.scope_membership(user_id, department_key, site_key, project_scope, pool_scope) "
        "VALUES(%s, 'd-86', 's-86', 'proj-86', ''), (%s, 'd-86', 's-86', 'proj-86', 'ps-owned'), "
        "(%s, 'd-86', 's-86', 'proj-86', 'ps-foreign'), "
        "(%s, 'd-86', 's-86', 'proj-86', ''), (%s, 'd-86', 's-86', 'proj-86', 'ps-owned')",
        (admin_id, admin_id, admin_id, op_id, op_id),
    )
    owner.execute(
        "INSERT INTO production.printer_profile(printer_id, owner_id, project_id, pool_id, registry_generation, revision, config_digest) "
        "VALUES('pr-owned-86', %s, '', 'pool-owned', 1, 1, %s), ('pr-foreign-86', %s, '', 'pool-foreign', 1, 1, %s)",
        (admin_id, _PG_CONFIG_DIGEST, admin_id, _PG_CONFIG_DIGEST),
    )

    seeded_owned = _pg_seed_automated_attempt(owner, pg_store, admin_id, pool_id="pool-owned")
    now = datetime.now(timezone.utc)
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        arm_owned = production_automation.arm(
            tx,
            scope_kind="pool",
            scope_id="pool-owned",
            actions=["stage", "start"],
            window_start=now - timedelta(minutes=1),
            window_end=now + timedelta(hours=1),
            policy_revision=1,
            qualification_id=seeded_owned["qualification_id"],
            exclusion_id=seeded_owned["exclusion_id"],
        )
    assert arm_owned["outcome"] == "ok"
    with pg_store["service"].write.task("production_automation") as tx:
        enq_owned = production_automation.enqueue_automated_command(
            tx,
            attempt_id=seeded_owned["attempt_id"],
            action="start",
            attempt_revision=seeded_owned["attempt_revision"],
            operation_key=uuid4(),
            epoch=_epoch,
            readiness_id=seeded_owned["readiness_id"],
            config_revision=seeded_owned["configuration_revision"],
            grant_id=arm_owned["grant_id"],
            latch_generation=arm_owned["latch_generation"],
        )
    assert enq_owned["outcome"] == "ok"

    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        arm_foreign = production_automation.arm(
            tx,
            scope_kind="pool",
            scope_id="pool-foreign",
            actions=["stage"],
            window_start=now - timedelta(minutes=1),
            window_end=now + timedelta(hours=1),
            policy_revision=1,
        )
    assert arm_foreign["outcome"] == "ok"

    # Admin arming scope_kind="site" in scoped mode (scope_deployment.enabled=true) succeeds.
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        arm_site = production_automation.arm(
            tx,
            scope_kind="site",
            scope_id=admin_id,
            actions=["stage"],
            window_start=now - timedelta(minutes=1),
            window_end=now + timedelta(hours=1),
            policy_revision=1,
        )
    assert arm_site["outcome"] == "ok"

    # Operator can disarm assigned pool-owned (cancelling pending automated command) and assigned printer pr-owned-86,
    # but is denied on arm, foreign pool-foreign, and site scope.
    disarm_owned = automation.disarm_scope((op_tok, op_id), scope_kind="pool", scope_id="pool-owned", reason="operator stop")
    assert disarm_owned["outcome"] == "ok"
    assert disarm_owned["armed"] is False
    assert str(enq_owned["command_id"]) in disarm_owned["cancelled_commands"]

    disarm_printer = automation.disarm_scope((op_tok, op_id), scope_kind="printer", scope_id="pr-owned-86", reason="printer stop")
    assert disarm_printer["outcome"] == "ok"
    assert disarm_printer["armed"] is False

    disarm_site_denied = automation.disarm_scope((op_tok, op_id), scope_kind="site", scope_id=admin_id, reason="site stop")
    assert disarm_site_denied["outcome"] == "denied"

    with pg_store["service"].write.user(op_tok, expected_user_id=op_id) as (tx, _):
        arm_denied = production_automation.arm(
            tx,
            scope_kind="pool",
            scope_id="pool-owned",
            actions=["stage"],
            window_start=now - timedelta(minutes=1),
            window_end=now + timedelta(hours=1),
            policy_revision=2,
        )
    assert arm_denied["outcome"] == "denied"

    disarm_foreign = automation.disarm_scope((op_tok, op_id), scope_kind="pool", scope_id="pool-foreign", reason="foreign")
    assert disarm_foreign["outcome"] == "denied"

    # Restore fencing leaves remaining armed latches disarmed.
    owner.execute("UPDATE production.control SET recovery_hold=true, admission_open=false WHERE singleton")
    owner.execute("SELECT production.fence_managed_recovery()")
    assert owner.execute(
        "SELECT armed FROM production.automation_latch WHERE scope_kind='pool' AND pool_id='pool-foreign' AND owner_id=%s",
        (admin_id,),
    ).fetchone() == (False,)


def test_x0039_fast_disarm_matches_the_owner_of_the_grant():
    automation.clear_disarm_epochs()
    try:
        now = datetime.now(timezone.utc)
        automation.record_disarm("pool", "default", 4, now, owner_id="workshop-one")
        scope = ("pool", "default")
        assert automation.is_disarmed([scope], 4, grant_scope=scope, armed_at=now, owner_id="workshop-one")
        assert not automation.is_disarmed([scope], 4, grant_scope=scope, armed_at=now, owner_id="workshop-two")
    finally:
        automation.clear_disarm_epochs()


def test_pg_x0039_owners_keep_independent_latches_for_the_same_pool(pg_store, pg_role_conn, tmp_path, monkeypatch):
    owner, epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch)
    first_id, first_token = _pg_login(owner, pg_role_conn, "x0039-owner-one", "administrator")
    second_id, second_token = _pg_login(owner, pg_role_conn, "x0039-owner-two", "administrator")
    operator_id, operator_token = _pg_login(owner, pg_role_conn, "x0039-operator", "operator", aal=1)
    pool = "x0039-default"
    second_attempt = _pg_seed_automated_attempt(owner, pg_store, second_id, pool_id=pool, initial_phase="not_started")
    for printer, identity in (("x0039-p1", first_id), ("x0039-p2", second_id)):
        owner.execute(
            "INSERT INTO production.printer_profile(printer_id, owner_id, project_id, pool_id, registry_generation, revision) "
            "VALUES(%s, %s, '', %s, 1, 1)",
            (printer, identity, pool),
        )

    now = datetime.now(timezone.utc)
    grants = {}
    for token, identity in ((first_token, first_id), (second_token, second_id)):
        with pg_store["service"].write.user(token, expected_user_id=identity) as (tx, _):
            armed = production_automation.arm(
                tx, scope_kind="pool", scope_id=pool, owner_id=identity, actions=["stage"],
                window_start=now - timedelta(minutes=1), window_end=now + timedelta(hours=1), policy_revision=1,
            )
        assert armed["outcome"] == "ok"
        assert (armed["owner_id"], armed["scope_id"]) == (identity, pool)
        grants[identity] = armed
    assert grants[first_id]["grant_id"] != grants[second_id]["grant_id"]

    def enqueue(tx, grant):
        return production_automation.enqueue_automated_command(
            tx, attempt_id=second_attempt["attempt_id"], action="stage", attempt_revision=second_attempt["attempt_revision"],
            operation_key=uuid4(), epoch=epoch, grant_id=grant["grant_id"], latch_generation=grant["latch_generation"],
        )

    with pg_store["service"].write.task("production_automation") as tx:
        assert enqueue(tx, grants[first_id]) == {"outcome": "denied"}
        accepted = enqueue(tx, grants[second_id])
        assert accepted["outcome"] == "ok"

    with pg_store["service"].write.user(operator_token, expected_user_id=operator_id) as (tx, _):
        unexpected = production_automation.disarm(
            tx, scope_kind="pool", scope_id=pool, owner_id=second_id, reason="outside assigned scope"
        )
        assert unexpected == {"outcome": "denied"}

    # The first owner's label is later reused in a second project. The emergency
    # stop must still target the existing latch and its original project.
    owner.execute(
        "INSERT INTO production.scope_domain(department_key,site_key,project_scope) "
        "VALUES('x0039-new-dept','x0039-new-site','x0039-new-project')"
    )
    owner.execute(
        "INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) "
        "VALUES(%s,'second-project','x0039-new-dept','x0039-new-site','x0039-new-project')", (first_id,),
    )
    owner.execute(
        "INSERT INTO production.scope_pool_map(owner_id,project_key,pool_id,pool_scope) "
        "VALUES(%s,'second-project',%s,'x0039-new-pool')", (first_id, pool),
    )
    with pg_store["service"].write.user(first_token, expected_user_id=first_id) as (tx, _):
        unresolved = production_automation.disarm(tx, scope_kind="pool", scope_id=pool, reason="select an owner")
        assert unresolved == {"outcome": "conflict"}
        disarmed = production_automation.disarm(
            tx, scope_kind="pool", scope_id=pool, owner_id=first_id, reason="stop first owner"
        )
        assert disarmed["outcome"] == "ok"
    assert owner.execute(
        "SELECT armed, active_grant_id::text FROM production.automation_latch "
        "WHERE scope_kind='pool' AND owner_id=%s AND pool_id=%s", (second_id, pool),
    ).fetchone() == (True, grants[second_id]["grant_id"])
    assert owner.execute(
        "SELECT revoked_at IS NOT NULL FROM production.automation_grant WHERE grant_id=%s", (grants[first_id]["grant_id"],),
    ).fetchone() == (True,)
    assert owner.execute(
        "SELECT state FROM production.command_intent WHERE command_id=%s", (accepted["command_id"],),
    ).fetchone() == ("pending",)
    with pg_store["service"].read.user(second_token, consistency="fresh") as (tx, _):
        status = production_automation.latch_status(tx, scope_kind="pool", scope_id=pool)
    assert {(row["owner_id"], row["scope_id"], row["armed"]) for row in status["latches"]} >= {
        (second_id, pool, True),
    }


def test_pg_at021_run_inspection_immutability_correction_and_plate_rework(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """AT-021: Real PG run_inspection immutability (23514), correction_of, 0/0/N rejection, and api.production_plate_rework."""
    owner, _epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch)
    admin_id, admin_tok = _pg_login(owner, pg_role_conn, "at021-admin", "administrator", aal=2)
    seeded = _pg_seed_automated_attempt(
        owner, pg_store, admin_id, pool_id="pool-at021", expected_quantity=2, initial_phase="running"
    )
    _pg_complete_running_attempt(owner, pg_store, seeded)

    rev = owner.execute("SELECT revision FROM production.plate WHERE plate_id=%s", (seeded["plate_id"],)).fetchone()[0]
    # 0/0/N (accepted=0, rejected=0, uninspected=2) is rejected as invalid.
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        zero_res = production_work_orders.inspect_attempt_v2(
            tx,
            seeded["attempt_id"],
            revision=rev,
            accepted=0,
            rejected=0,
            uninspected=2,
            reason="all uninspected",
        )
    assert zero_res["outcome"] == "invalid"

    # Initial inspection with 1 accepted, 1 rejected -> rework_required.
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        insp1 = production_work_orders.inspect_attempt_v2(
            tx,
            seeded["attempt_id"],
            revision=rev,
            accepted=1,
            rejected=1,
            uninspected=0,
            reason="warped corner",
            material_lot="LOT-21",
            defect_codes=["warping"],
        )
    assert insp1["outcome"] == "ok"
    assert insp1["state"] == "rework_required"

    # Immutability check: UPDATE/DELETE on production.run_inspection raises 23514 (check_violation).
    with pytest.raises(psycopg.errors.CheckViolation) as exc_info:
        owner.execute("UPDATE production.run_inspection SET accepted=2 WHERE inspection_id=%s", (insp1["inspection_id"],))
    assert exc_info.value.sqlstate == "23514"

    # Append-only correction_of succeeds.
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        insp2 = production_work_orders.inspect_attempt_v2(
            tx,
            seeded["attempt_id"],
            revision=insp1["revision"],
            accepted=1,
            rejected=1,
            uninspected=0,
            reason="confirmed count",
            correction_of=insp1["inspection_id"],
        )
    assert insp2["outcome"] == "ok"
    assert insp2["correction_of"] == insp1["inspection_id"]

    # Rework plate moves rework_required -> validating -> awaiting_approval/held via job_review + move_plate.
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        rework = production_work_orders.rework_plate(
            tx,
            seeded["plate_id"],
            revision=insp2["revision"],
            reason="re-slice and reprint",
        )
    assert rework["outcome"] == "ok"
    assert rework["state"] in ("awaiting_approval", "held")


def test_pg_pm502_terminal_attempt_tasks_config_revision_invalidation_and_handoff(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """PM-502: Terminal attempt auto-creates tasks, task_complete derives config_revision, drift/maint/restore invalidates, handoff works."""
    owner, _epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch)
    admin_id, admin_tok = _pg_login(owner, pg_role_conn, "pm502-admin", "administrator", aal=2)
    seeded = _pg_seed_automated_attempt(owner, pg_store, admin_id, pool_id="pool-pm502", initial_phase="running")

    # Terminal attempt transition (running -> completed) auto-creates bed_clearance + qa_inspection tasks.
    _pg_complete_running_attempt(owner, pg_store, seeded)
    kinds = {
        row[0]
        for row in owner.execute(
            "SELECT task_kind FROM production.operator_task WHERE attempt_id=%s",
            (seeded["attempt_id"],),
        ).fetchall()
    }
    assert {"bed_clearance", "qa_inspection"} <= kinds

    # Completing bed_clearance derives config_revision from profile_qualification without crashing.
    bed_task_id, bed_rev = owner.execute(
        "SELECT task_id, revision FROM production.operator_task WHERE attempt_id=%s AND task_kind='bed_clearance'",
        (seeded["attempt_id"],),
    ).fetchone()
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        done = production_shift_tasks.complete_task(tx, bed_task_id, revision=bed_rev, evidence={"clear": True})
    assert done["outcome"] == "ok"
    assert done["config_revision"] == seeded["configuration_revision"]

    # Config drift, maintenance lock, and restore fence each invalidate bed_clearance.
    owner.execute(
        "UPDATE production.printer_profile SET config_digest=%s WHERE printer_id=%s",
        ("f" * 64, seeded["printer_id"]),
    )
    assert owner.execute(
        "SELECT state FROM production.operator_task WHERE task_id=%s",
        (bed_task_id,),
    ).fetchone() == ("invalidated",)

    # Create another bed_clearance and verify maintenance + restore invalidation.
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        created2 = production_shift_tasks.create_task(tx, task_kind="bed_clearance", printer_id=seeded["printer_id"])
    assert created2["outcome"] == "ok"
    maint_rev = owner.execute(
        "SELECT maintenance_revision FROM production.printer_guard WHERE printer_id=%s",
        (seeded["printer_id"],),
    ).fetchone()[0]
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        tx.cur.execute(
            "SELECT api.production_maintenance(%s, %s, %s, %s)",
            (seeded["printer_id"], True, "pm502 maintenance lock", maint_rev),
        )
        maint_res = tx.cur.fetchone()[0]
    assert maint_res["outcome"] == "ok"
    assert owner.execute(
        "SELECT state FROM production.operator_task WHERE task_id=%s",
        (created2["task_id"],),
    ).fetchone() == ("invalidated",)

    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        created3 = production_shift_tasks.create_task(tx, task_kind="bed_clearance", printer_id=seeded["printer_id"])
    owner.execute("UPDATE production.control SET recovery_hold=true, admission_open=false WHERE singleton")
    owner.execute("SELECT production.fence_managed_recovery()")
    assert owner.execute(
        "SELECT state FROM production.operator_task WHERE task_id=%s",
        (created3["task_id"],),
    ).fetchone() == ("invalidated",)

    # Scoped shift handoff creation succeeds with frozen snapshot.
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        handoff = production_shift_tasks.create_handoff(tx, pool_id="pool-pm502", notes="shift end")
    assert handoff["outcome"] == "ok"
    assert "open_operator_tasks" in handoff["snapshot"]


@pytest.mark.parametrize(
    "fault_mode",
    ["pre_admit_disarm", "post_admit_disarm_race", "pre_socket_crash", "worker_reboot", "external_start_race"],
)
def test_pg_pm503_end_to_end_fault_matrix_via_execute_command(pg_store, pg_role_conn, tmp_path, monkeypatch, fault_mode):
    """PM-503: End-to-end fault matrix via dispatch.execute_command against real PostgreSQL."""
    automation.clear_disarm_epochs()
    owner, epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch)
    admin_id, admin_tok = _pg_login(owner, pg_role_conn, "pm503-admin-" + fault_mode, "administrator", aal=2)
    seeded = _pg_seed_automated_attempt(
        owner,
        pg_store,
        admin_id,
        pool_id="pool-pm503-" + fault_mode,
        exclusion_mode="conditional_device_guard",
    )
    now = datetime.now(timezone.utc)
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        armed = production_automation.arm(
            tx,
            scope_kind="pool",
            scope_id=seeded["pool_id"],
            actions=["stage", "start"],
            window_start=now - timedelta(minutes=1),
            window_end=now + timedelta(hours=1),
            policy_revision=1,
            qualification_id=seeded["qualification_id"],
            exclusion_id=seeded["exclusion_id"],
        )
    assert armed["outcome"] == "ok"

    with pg_store["service"].write.task("production_automation") as tx:
        enq = production_automation.enqueue_automated_command(
            tx,
            attempt_id=seeded["attempt_id"],
            action="start",
            attempt_revision=seeded["attempt_revision"],
            operation_key=uuid4(),
            epoch=epoch,
            readiness_id=seeded["readiness_id"],
            config_revision=seeded["configuration_revision"],
            grant_id=armed["grant_id"],
            latch_generation=armed["latch_generation"],
        )
    assert enq["outcome"] == "ok"

    socket_writes: list[str] = []
    fake_guard_client = (
        SimpleNamespace(
            query=lambda req: (
                {"configfile": {"settings": {}, "warnings": []}}
                if "configfile" in req
                else {"print_stats": {"state": "printing", "filename": "external.gcode"}}
            ),
            server_config=lambda: {"job_queue": {"automatic_transition": False, "load_on_startup": False}},
            _call=lambda method, path: {"queued_jobs": [], "queue_state": "paused"},
        )
        if fault_mode == "external_start_race"
        else None
    )

    class _FaultPort:
        """Fake dispatch port invoking pre_send_check before recording any socket write."""

        def __init__(self) -> None:
            self.guard_client = fake_guard_client  # Fake Moonraker client for external_start_race guard check.

        def inspect_preflight(self, att_id, *, review, during_drain=False):
            del att_id, review, during_drain
            if fault_mode == "pre_admit_disarm":
                disarmed = automation.disarm_scope(
                    (admin_tok, admin_id),
                    scope_kind="pool",
                    scope_id=seeded["pool_id"],
                    reason="pre-admit disarm",
                )
                assert disarmed["outcome"] == "ok"
            return {
                "configuration_digest": seeded["configuration_digest"],
                "exclusion_mode": "conditional_device_guard",
            }

        def start(self, att_id, *, review, pre_send_check):
            del att_id, review
            if fault_mode == "post_admit_disarm_race":
                automation.record_disarm("pool", seeded["pool_id"], armed["latch_generation"], owner_id=admin_id)
            pre_send_check()
            socket_writes.append("sent")
            return {"started": True}

    hook = None
    if fault_mode in ("pre_socket_crash", "worker_reboot"):
        plan = external_exclusion.FaultPlan(mode=fault_mode, inject_pre_send=True)
        hook = external_exclusion.build_fault_pre_send_hook(plan)
    elif fault_mode == "post_admit_disarm_race":
        hook = lambda: automation.record_disarm("pool", seeded["pool_id"], armed["latch_generation"], owner_id=admin_id)

    printers = SimpleNamespace(production_dispatch_port=lambda pid: _FaultPort())
    res = dispatch.execute_command(printers, enq["command_id"], worker_id="w-503", pre_send_hook=hook)
    if fault_mode == "pre_admit_disarm":
        assert res["outcome"] in ("rejected", "conflict")
    else:
        assert res["outcome"] == "ok"
        assert res["state"] == "rejected"
    assert socket_writes == []
