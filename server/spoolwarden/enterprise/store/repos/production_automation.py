"""Typed production automation, arming latch, and external exclusion repository."""
from __future__ import annotations

from .. import jsonb

DEFAULT_JOB_CLASS = "standard"  # Default job class when arming an automation scope.


def qualify_exclusion(
    tx,
    *,
    printer_id: str,
    qualification_id,
    mode: str,
    resident_queue_verified: bool,
    startup_macro_verified: bool,
    delayed_action_verified: bool,
    alternate_paths: dict,
    residual_limits: str,
    evidence_digest: str,
):
    """Record a PM-506 external exclusion or conditional device guard qualification."""
    tx.cur.execute(
        "SELECT api.production_exclusion_qualify(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            printer_id,
            qualification_id,
            mode,
            resident_queue_verified,
            startup_macro_verified,
            delayed_action_verified,
            jsonb(alternate_paths),
            residual_limits,
            evidence_digest,
        ),
    )
    return tx.cur.fetchone()[0]


def list_exclusion_qualifications(tx, printer_id: str | None = None):
    """Return scoped external exclusion qualifications for a printer or all visible printers."""
    tx.cur.execute("SELECT ctx.production_exclusion_qualifications(%s)", (printer_id,))
    return tx.cur.fetchone()[0]


def arm(
    tx,
    *,
    scope_kind: str,
    scope_id: str,
    actions: list[str],
    window_start,
    window_end,
    policy_revision: int,
    qualification_id=None,
    exclusion_id=None,
    job_class: str = DEFAULT_JOB_CLASS,
    owner_id: str | None = None,
):
    """Arm delegated automation for a bounded scope, action set, and time window."""
    tx.cur.execute(
        "SELECT api.production_automation_arm(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            scope_kind,
            scope_id,
            actions,
            window_start,
            window_end,
            policy_revision,
            qualification_id,
            exclusion_id,
            job_class,
            owner_id,
        ),
    )
    return tx.cur.fetchone()[0]


def disarm(tx, *, scope_kind: str, scope_id: str, reason: str, owner_id: str | None = None):
    """Disarm an automation scope, revoke its active grant, and cancel unadmitted commands."""
    tx.cur.execute(
        "SELECT api.production_automation_disarm(%s,%s,%s,%s)",
        (scope_kind, scope_id, reason, owner_id),
    )
    return tx.cur.fetchone()[0]


def latch_status(tx, *, scope_kind: str | None = None, scope_id: str | None = None):
    """Return scoped automation latch states and visible admitted/uncertain commands."""
    tx.cur.execute(
        "SELECT ctx.production_automation_latch_status(%s,%s)",
        (scope_kind, scope_id),
    )
    return tx.cur.fetchone()[0]


def enqueue_automated_command(
    tx,
    *,
    attempt_id,
    action: str,
    attempt_revision: int,
    operation_key,
    epoch,
    readiness_id=None,
    circuit_id=None,
    circuit_revision: int | None = None,
    config_revision: int | None = None,
    grant_id=None,
    latch_generation: int | None = None,
):
    """Enqueue an automated stage/start command under an active grant and latch generation."""
    tx.cur.execute(
        "SELECT api.production_enqueue_automated_command(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            attempt_id,
            action,
            attempt_revision,
            operation_key,
            epoch,
            readiness_id,
            circuit_id,
            circuit_revision,
            config_revision,
            grant_id,
            latch_generation,
        ),
    )
    return tx.cur.fetchone()[0]


def record_schedule_recompute_audit(tx, *, actor: str, scope: str, reason: str):
    """Record a durable schedule recomputation audit event via the production API."""
    tx.cur.execute(
        "SELECT api.production_record_schedule_recompute_audit(%s,%s,%s)",
        (actor, scope, reason),
    )
    return tx.cur.fetchone()[0]


def has_fleet_view_actor(tx) -> bool:
    """Return True when the current transaction session resolves an effective fleet-view actor."""
    tx.cur.execute(
        "SELECT actor_id FROM ctx.production_effective_actor('production.fleet.view', 1::smallint, NULL, NULL, NULL, NULL)"
    )
    row = tx.cur.fetchone()
    return row is not None and row[0] is not None
