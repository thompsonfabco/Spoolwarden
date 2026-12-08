"""PM-706 (AT-029, AT-092, AT-098) release compatibility, drain/rollback, and refusal matrix."""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import cli, config, demo, modules, webhooks
from spoolwarden.api import create_app
from spoolwarden.cli import context
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store.repos import production_dispatch
from spoolwarden.plugins.print_management import (
    admission_anchor,
    control_gate,
    dispatch,
    plugin as pm_plugin,
    service,
)
from test_print_management_dispatch import _seed_dispatch_station
from test_print_management_ownership import _login


_CONFIG_DIGEST = "1" * 64  # Deterministic 64-hex effective configuration digest for dispatch claim/admit tests.
_TASK_DISPATCH = "production_dispatch"  # PostgreSQL task name for durable command outbox operations.
_DISABLED_CAPABILITIES_MANUAL_CORE = (
    "companion_submission",
    "native_slicer",
    "assignment",
    "work_orders",
    "auto_start",
    "analytics",
    "metering",
    "maintenance_schedule",
    "environment",
    "webhooks",
    "edge_design",
    "cura_profile",
    "prusalink_client_profile",
    "bambu_research",
)  # Stage 3-6 and optional extension capabilities disabled in frozen manual_core rev 8.
_UNSELECTED_STAGE_ROUTES = (
    ("GET", "plates/{}/candidates"),
    ("GET", "rules"),
    ("POST", "rules"),
    ("POST", "rules/{}/simulate"),
    ("POST", "rules/{}/publish"),
    ("POST", "automation/arm"),
    ("POST", "automation/disarm"),
    ("GET", "meters"),
    ("POST", "meters"),
    ("GET", "telemetry"),
    ("GET", "reports"),
    ("POST", "exports"),
    ("POST", "gateway/endpoints/{}/submit"),
    ("POST", "gateway/endpoints/{}/commands"),
    ("GET", "gateway/endpoints/{}/camera"),
    ("GET", "gateway/qualification"),
)  # Stage 3-6 API routes that must remain unmounted (404 not_found).
_WEBHOOK_AND_EDGE_ROUTES = (
    ("GET", "webhooks"),
    ("POST", "webhooks"),
    ("GET", "edge"),
    ("GET", "edge/sites"),
    ("POST", "edge/tunnel"),
    ("GET", "sites"),
)  # PM-704 webhooks and PM-705 edge-design routes that must not exist on /api/production/v1/.


def _activate_pm_disk(tmp_path: Path, monkeypatch, *, profile: str = "manual_core", draining: bool = False) -> dict:
    """Configure and locally approve Print Management in isolated FK_ETC/FK_STATE."""
    etc = tmp_path / "etc"
    state = tmp_path / "state"
    etc.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    etc.chmod(0o750)
    src_db_xml = config.paths().etc / "enterprise" / "database.xml"
    dst_db_xml = etc / "enterprise" / "database.xml"
    if src_db_xml.exists() and not dst_db_xml.exists():
        dst_db_xml.parent.mkdir(parents=True, exist_ok=True)
        dst_db_xml.write_bytes(src_db_xml.read_bytes())
    monkeypatch.setenv("FK_ETC", str(etc))
    monkeypatch.setenv("FK_STATE", str(state))
    monkeypatch.setattr(demo, "is_on", lambda: False)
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
    return cfg


def _withdraw_queued_attempt(db, command_id, attempt_id, actor: str) -> None:
    """Cancel a pre-admission pending command and staged attempt via guarded lifecycle facts."""
    evidence = '{"reason":"drain_withdrawal"}'
    db.execute(
        "SELECT production.dispatch_fact('command',%s,'pending','cancelled',2,%s,"
        "ARRAY['intent_withdrawal_authorized','no_prior_send_admission'],%s::jsonb)",
        (command_id, actor, evidence),
    )
    db.execute(
        "UPDATE production.command_intent SET state='cancelled',revision=revision+1 WHERE command_id=%s",
        (command_id,),
    )
    db.execute(
        "UPDATE production.command_outbox SET lease_owner=NULL,lease_until=NULL WHERE command_id=%s",
        (command_id,),
    )
    db.execute(
        "SELECT production.dispatch_fact('attempt',%s,'staged','not_started',2,%s,"
        "ARRAY['prestart_withdrawal_authorized','no_start_admission_proven','remote_stage_reconciled'],%s::jsonb)",
        (attempt_id, actor, evidence),
    )
    db.execute(
        "UPDATE production.attempt SET state='cancelled',no_start_proven=true,"
        "previous_known_state='staged',revision=revision+1 WHERE attempt_id=%s",
        (attempt_id,),
    )
    db.execute("UPDATE production.execution_claim SET state='released' WHERE attempt_id=%s", (attempt_id,))


def test_at029_manual_core_active_drain_and_rollback(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """AT-029: manual_core drain blocks pre-admission dispatch, allows reconciliation, retains observation, and enables rollback."""
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm_disk(tmp_path, monkeypatch, profile="manual_core", draining=False)
    uid, operator, _viewer, _foreign, _plate, attempt, printer, circuit, readiness_id, _ = _seed_dispatch_station(
        db, pg_store
    )
    uid2, op2, _vw2, _fg2, _pl2, queued_attempt, _pr2, queued_circuit, queued_readiness, epoch = _seed_dispatch_station(
        db, pg_store
    )
    monkeypatch.setattr(admission_anchor, "read", lambda: epoch)

    with pg_store["service"].write.user(hashlib.sha256(op2.encode()).digest(), expected_user_id=uid2) as (tx, _):
        queued_cmd = production_dispatch.enqueue(
            tx,
            queued_attempt,
            "start",
            1,
            uuid4(),
            epoch,
            readiness_id=queued_readiness,
            circuit_id=queued_circuit,
            circuit_revision=1,
        )["command_id"]
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        admitted_cmd = production_dispatch.enqueue(
            tx, attempt, "start", 1, uuid4(), epoch, readiness_id=readiness_id, circuit_id=circuit, circuit_revision=1
        )["command_id"]

    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        claimed = production_dispatch.claim(tx, admitted_cmd, "worker-admit", epoch, 30)
        assert claimed["outcome"] in ("ok", "claimed")
        admitted = production_dispatch.admit_send(
            tx, admitted_cmd, claimed["lease_generation"], "worker-admit", epoch, _CONFIG_DIGEST, circuit, 1
        )
        assert admitted["outcome"] == "ok"
        uncertain = production_dispatch.record_outcome(
            tx,
            admitted_cmd,
            claimed["lease_generation"],
            "worker-admit",
            "uncertain",
            detail={"evidence": "lost-ack-before-drain"},
        )
        assert uncertain["outcome"] == "ok"

    # Trigger active drain via CLI and close intake.
    monkeypatch.setattr(context, "_require_root", lambda: True)
    assert cli.main(["print-management", "drain"]) == 0
    assert config.load()["print_management"]["draining"] is True
    assert service.status()["state"] == "DRAINING"

    # 1. No new pre-admission dispatch via HTTP, worker facade, or control gate.
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **kw: {}))) as client:
        for op in ("stage", "start", "resume"):
            reply = client.post(
                f"/api/production/v1/attempts/{attempt}/{op}",
                headers={"Authorization": f"Bearer {operator}"},
                json={"revision": 1},
            )
            assert reply.status_code == 503, (op, reply.text)

        # 2. Observation is retained while draining.
        for path in ("jobs", "fleet", "events"):
            obs = client.get(f"/api/production/v1/{path}", headers={"Authorization": f"Bearer {operator}"})
            assert obs.status_code == 200, (path, obs.text)

        # 3. Admitted/uncertain command inspection and attempt reconciliation remain available during drain.
        cmd_res = client.get(
            f"/api/production/v1/commands/{admitted_cmd}",
            headers={"Authorization": f"Bearer {operator}"},
        )
        assert cmd_res.status_code == 200, cmd_res.text

        reconcile_res = client.post(
            f"/api/production/v1/attempts/{attempt}/reconcile",
            headers={"Authorization": f"Bearer {operator}"},
            json={
                "revision": 3,
                "target_state": "failed",
                "run_identity": f"run-{attempt.hex}",
                "evidence": "PM-706 drain reconciliation",
                "command_id": str(admitted_cmd),
                "command_outcome": "rejected",
            },
        )
        assert reconcile_res.status_code == 200, reconcile_res.text

    # Worker facade refuses pre-admission queued command before admit_send / device I/O.
    aborted = dispatch.execute_command(
        SimpleNamespace(), queued_cmd, worker_id="worker-drain"
    )
    assert aborted["outcome"] == "held"
    assert aborted["reason_code"] == "recovery_hold"

    # Control gate refuses production dispatch token during drain.
    with pytest.raises(control_gate.ControlBlocked):
        with control_gate.acquire_printer(
            printer, "start", source="production", production_token=control_gate._ProductionGateToken()
        ):
            pass

    # 4. Rollback is blocked until drain is clear, then succeeds cleanly against real PostgreSQL.
    off_cfg = {"modules": {"server": True, "enterprise": True}}
    assert pg_store["service"].read.production_drain_clear() is False
    with pytest.raises(modules.ModuleError, match="unresolved"):
        config.save(off_cfg)

    _withdraw_queued_attempt(db, queued_cmd, queued_attempt, uid2)
    assert pg_store["service"].read.production_drain_clear() is True
    config.save(off_cfg)
    assert "print_management" not in modules.enabled(config.load())


def test_at029_observe_only_refuses_execution_across_api_cli_and_facade(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """AT-029: observe_only refuses all manual execution entry points across HTTP API, CLI, and Python facades."""
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm_disk(tmp_path, monkeypatch, profile="manual_core", draining=False)
    uid, operator, _viewer, _foreign, plate, attempt, printer, circuit, readiness_id, epoch = _seed_dispatch_station(
        db, pg_store
    )
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        cmd_id = production_dispatch.enqueue(
            tx, attempt, "start", 1, uuid4(), epoch, readiness_id=readiness_id, circuit_id=circuit, circuit_revision=1
        )["command_id"]

    # Switch to observe_only via active drain, then clear drain flag on observe_only.
    monkeypatch.setattr(context, "_require_root", lambda: True)
    assert cli.main(["print-management", "drain"]) == 0
    _withdraw_queued_attempt(db, cmd_id, attempt, uid)
    assert pg_store["service"].read.production_drain_clear() is True
    _activate_pm_disk(tmp_path, monkeypatch, profile="observe_only", draining=False)
    monkeypatch.setattr(admission_anchor, "read", lambda: epoch)

    # 1. HTTP API manual execution routes return 503 while observation routes return 200.
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **kw: {}))) as client:
        headers = {"Authorization": f"Bearer {operator}"}
        for method, path, payload in (
            ("POST", "uploads", {"filename": "x.gcode", "byte_length": 4, "digest": "0" * 64}),
            ("POST", "jobs", {"schema_version": 2}),
            ("POST", f"plates/{plate}/assign", {"printer_id": printer, "revision": 1}),
            ("POST", "circuits", {"name": "c1"}),
            ("POST", f"fleet/{printer}/readiness", {"ready": True, "revision": 1}),
            ("POST", f"attempts/{attempt}/stage", {"revision": 1}),
            ("POST", f"attempts/{attempt}/start", {"revision": 1}),
            ("POST", f"attempts/{attempt}/resume", {"revision": 1}),
            ("POST", f"attempts/{attempt}/pause", {"revision": 1}),
            ("POST", f"attempts/{attempt}/cancel", {"revision": 1}),
            ("POST", f"attempts/{attempt}/reconcile", {"revision": 1, "target_state": "failed", "evidence": "obs"}),
        ):
            reply = client.request(method, f"/api/production/v1/{path}", headers=headers, json=payload)
            assert reply.status_code == 503, (method, path, reply.text)

        for path in ("jobs", "fleet", "events"):
            obs = client.get(f"/api/production/v1/{path}", headers=headers)
            assert obs.status_code == 200, (path, obs.text)

    # 2. CLI manual execution commands refuse in observe_only.
    monkeypatch.setattr(context, "_require_root", lambda: True)
    plan_file = tmp_path / "material.json"
    plan_file.write_text("{}", encoding="utf-8")
    assert cli.main(["print-management", "admission-anchor", "--open-intake"]) == 1
    assert cli.main(["print-management", "admission-anchor", "--clear-recovery-hold", "--evidence", "obs"]) == 1
    assert cli.main(["print-management", "review-material", "--file", str(plan_file)]) == 1

    # 3. Python facade / control gate / dispatch worker refuse execution.
    with pytest.raises(modules.ModuleError, match="disabled"):
        service.require_capability("manual_execution")
    with pytest.raises(control_gate.ControlBlocked):
        with control_gate.acquire_printer(
            printer, "start", source="production", production_token=control_gate._ProductionGateToken()
        ):
            pass
    aborted = dispatch.execute_command(SimpleNamespace(), cmd_id, worker_id="worker-observe")
    assert aborted["outcome"] == "pre_send_aborted"
    assert aborted["reason_code"] == "disarmed_or_epoch_changed"


@pytest.mark.parametrize("profile", ["observe_only", "manual_core"])
def test_at092_at098_disabled_capability_refusal_matrix(pg_store, pg_role_conn, tmp_path, monkeypatch, profile):
    """AT-092 + AT-098: unselected capabilities, Stage 3-6 routes, PM-704 webhooks, and PM-705 edge routes stay refused."""
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm_disk(tmp_path, monkeypatch, profile=profile, draining=False)
    with db.transaction(), db.cursor() as cur:
        _uid, operator = _login(cur, f"pm706-op-{uuid4().hex[:6]}", "administrator")

    # 1. Profile & capability admission refusal before DB access.
    with monkeypatch.context() as patch:
        patch.setattr(store, "get", lambda *a, **kw: pytest.fail("disabled capability reached PostgreSQL"))
        denied = list(_DISABLED_CAPABILITIES_MANUAL_CORE)
        if profile == "observe_only":
            denied.append("manual_execution")
        for cap in denied:
            with pytest.raises(modules.ModuleError, match="disabled"):
                service.require_capability(cap)

    # 2. unknown profile and transition safety refusals.
    full_cfg = {
        "modules": {"server": True, "enterprise": True, "print_management": True},
        "print_management": {"profile": "unknown_profile_v99", "draining": False},
    }
    with pytest.raises(modules.ModuleError, match="unsupported"):
        service.validate_config(full_cfg)
    with pytest.raises(modules.ModuleError, match="unsupported"):
        service.validate_transition({}, full_cfg)

    cur_cfg = config.load()
    with pytest.raises(modules.ModuleError, match="draining"):
        service.validate_transition(cur_cfg, {"modules": {"server": True, "enterprise": True}})
    if profile == "manual_core":
        obs_cfg = {**cur_cfg, "print_management": {"profile": "observe_only", "draining": False}}
        with pytest.raises(modules.ModuleError, match="draining"):
            service.validate_transition(cur_cfg, obs_cfg)

    # 3. Stage 3-6 routes, PM-704 webhooks routes, and PM-705 edge-design routes remain 404.
    sample_id = str(uuid4())
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **kw: {}))) as client:
        headers = {"Authorization": f"Bearer {operator}"}
        for method, template in (*_UNSELECTED_STAGE_ROUTES, *_WEBHOOK_AND_EDGE_ROUTES):
            reply = client.request(method, f"/api/production/v1/{template.format(sample_id)}", headers=headers)
            assert (reply.status_code, reply.json().get("error")) == (404, "not_found"), (
                profile,
                method,
                template,
                reply.text,
            )

    # 4. PM-705 edge-design routes/commands are absent from plugin descriptor.
    route_paths = {r.path for r in pm_plugin.PLUGIN.api_routes}
    assert not any("edge" in p or "/sites" in p for p in route_paths)
    assert not any("edge" in " ".join(c.path) for c in pm_plugin.PLUGIN.commands)

    # 5. PM-704 webhooks allowlist rejects private production events and non-public kinds.
    assert webhooks.KINDS == ("hub.started", "hub.updated", "backup.finished", "backup.failed")
    for bad_event in (
        {"id": 1, "at": "2026-12-06T00:00:00Z", "kind": "extension.print_management.service_status", "data": {}},
        {"id": 2, "at": "2026-12-06T00:00:00Z", "kind": "job.held", "data": {}},
        {"id": 3, "at": "2026-12-06T00:00:00Z", "kind": "hub.started", "subject": {"type": "printer"}, "data": {}},
        {"id": 4, "at": "2026-12-06T00:00:00Z", "kind": "hub.started", "data": {"owner_id": "u1"}},
        {"id": 5, "at": "2026-12-06T00:00:00Z", "kind": "hub.started", "data": {"project_id": "p1"}},
        {"id": 6, "at": "2026-12-06T00:00:00Z", "kind": "hub.started", "scope": "private", "data": {}},
    ):
        assert webhooks._public_event(bad_event) is False, bad_event

    with pytest.raises(ValueError, match="supported public event"):
        webhooks.configure({"url": "https://example.com/hook", "kinds": ["extension.print_management.service_status"]})


def test_at092_profile_narrowing_preserves_failures_and_enablement_invalidates(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """AT-092: verify frozen capability profiles, failure preservation on narrowing, and invalidation on enablement."""
    assert set(service._PROFILES) == {"observe_only", "manual_core", "manual_assignment_analytics", "native_manual", "full_production"}
    assert service._PROFILES["observe_only"] == frozenset({"core"})
    assert service._PROFILES["manual_core"] == frozenset({"core", "manual_execution"})

    db = pg_role_conn("sw_owner", autocommit=True)
    manual_cfg = _activate_pm_disk(tmp_path, monkeypatch, profile="manual_core", draining=False)
    uid, operator, _viewer, _foreign, _plate, attempt, printer, circuit, readiness_id, epoch = _seed_dispatch_station(
        db, pg_store
    )
    monkeypatch.setattr(admission_anchor, "read", lambda: epoch)

    # Record a failed manual_execution attempt + command under manual_core.
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        cmd_id = production_dispatch.enqueue(
            tx, attempt, "start", 1, uuid4(), epoch, readiness_id=readiness_id, circuit_id=circuit, circuit_revision=1
        )["command_id"]
    with pg_store["service"].write.task(_TASK_DISPATCH) as tx:
        claimed = production_dispatch.claim(tx, cmd_id, "worker-at092", epoch, 30)
        assert claimed["outcome"] in ("ok", "claimed")
        assert production_dispatch.admit_send(
            tx, cmd_id, claimed["lease_generation"], "worker-at092", epoch, _CONFIG_DIGEST, circuit, 1
        )["outcome"] == "ok"
        assert production_dispatch.record_outcome(
            tx, cmd_id, claimed["lease_generation"], "worker-at092", "uncertain", detail={"reason": "fault"}
        )["outcome"] == "ok"
    with pg_store["service"].write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        reconciled = production_dispatch.reconcile_attempt(
            tx,
            attempt,
            3,
            "failed",
            f"run-{attempt.hex}",
            "PM-706 AT-092 failure evidence",
            command_id=cmd_id,
            command_outcome="rejected",
        )
        assert reconciled["outcome"] == "ok"
    db.execute("UPDATE production.control SET admission_open=false")

    # Switching to limited observe_only requires draining first, then preserves prior failed state without relabeling PASS.
    observe_cfg = {**manual_cfg, "print_management": {"profile": "observe_only", "draining": False}}
    with pytest.raises(modules.ModuleError, match="draining"):
        service.validate_transition(manual_cfg, observe_cfg)

    draining_cfg = {**manual_cfg, "print_management": {"profile": "manual_core", "draining": True}}
    config.save(draining_cfg)
    assert pg_store["service"].read.production_drain_clear() is True
    config.save(observe_cfg)

    assert service.status()["profile"] == "observe_only"
    assert db.execute("SELECT state FROM production.attempt WHERE attempt_id=%s", (attempt,)).fetchone() == ("failed",)
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd_id,)).fetchone() == ("rejected",)
    with pytest.raises(modules.ModuleError, match="disabled"):
        service.require_capability("manual_execution")

    # Later capability enablement invalidates prior observe_only applicability/marker until explicitly re-approved.
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(observe_cfg))
    monkeypatch.setattr(config, "load", lambda: manual_cfg)
    with pytest.raises(modules.ModuleError, match="unavailable"):
        service.require_capability("core")

    full_cfg = {
        "modules": {"server": True, "enterprise": True, "print_management": True},
        "print_management": {"profile": "unknown_profile_v99", "draining": False},
    }
    with pytest.raises(modules.ModuleError, match="unsupported"):
        service.validate_config(full_cfg)
    with pytest.raises(modules.ModuleError, match="unsupported"):
        service.validate_transition(observe_cfg, full_cfg)
