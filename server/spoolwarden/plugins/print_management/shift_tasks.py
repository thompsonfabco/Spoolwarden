"""Stage 5 operator tasks (bed clearance, material load, QA, rework review) and shift handoffs."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from ...enterprise import store
from ...enterprise.store.repos import production_shift_tasks
from . import service

TASK_KINDS = frozenset({
    "bed_clearance",
    "material_load",
    "qa_inspection",
    "rework_review",
    "shift_handoff",
})  # Canonical Stage 5 operator task kinds.
TASK_STATES = frozenset({"open", "claimed", "completed", "invalidated", "escalated"})  # Canonical operator task states.
ACTIVE_TASK_STATES = frozenset({"open", "claimed", "escalated"})  # Unresolved operator task states.


def is_overdue(task: dict[str, Any], *, now: datetime | None = None) -> bool:
    """Return True if an open/claimed task has passed its escalate_after deadline."""
    if task.get("state") not in ("open", "claimed"):
        return False
    deadline = task.get("escalate_after")
    if deadline is None:
        return False
    if isinstance(deadline, str):
        deadline = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return deadline < ref


def list_tasks(
    proof,
    *,
    pool_id: str | None = None,
    task_kind: str | None = None,
    state: str | None = None,
    offset: int = 0,
    limit: int = 50,
):
    """Return scoped operator tasks."""
    service.require_capability("work_orders", during_drain=True)
    token, user_id = proof
    with store.get("service").read.user(token, consistency="fresh") as (tx, user):
        if not user or user.user_id != user_id:
            raise store.PermissionDenied("session unavailable")
        return production_shift_tasks.list_tasks(
            tx,
            pool_id=pool_id,
            task_kind=task_kind,
            state=state,
            offset=offset,
            limit=limit,
        )


def create_task(
    proof,
    *,
    task_kind: str,
    printer_id: str | None = None,
    plate_id: UUID | None = None,
    attempt_id: UUID | None = None,
    work_order_id: UUID | None = None,
    escalate_after: datetime | None = None,
    evidence: dict[str, Any] | None = None,
):
    """Create an operator task bound to current printer generation if printer_id is supplied."""
    service.require_capability("work_orders")
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        return production_shift_tasks.create_task(
            tx,
            task_kind=task_kind,
            printer_id=printer_id,
            plate_id=plate_id,
            attempt_id=attempt_id,
            work_order_id=work_order_id,
            escalate_after=escalate_after,
            evidence=evidence,
        )


def complete_task(proof, task_id: UUID, *, revision: int, evidence: dict[str, Any] | None = None):
    """Complete an operator task and bind bed_clearance to live printer generation/idle epoch."""
    service.require_capability("work_orders")
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        return production_shift_tasks.complete_task(tx, task_id, revision=revision, evidence=evidence)


def escalate_task(proof, task_id: UUID, *, revision: int, reason: str):
    """Escalate an overdue or blocked operator task."""
    service.require_capability("work_orders")
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        return production_shift_tasks.escalate_task(tx, task_id, revision=revision, reason=reason)


def list_handoffs(proof, *, pool_id: str | None = None, offset: int = 0, limit: int = 50):
    """Return scoped shift handoffs."""
    service.require_capability("work_orders", during_drain=True)
    token, user_id = proof
    with store.get("service").read.user(token, consistency="fresh") as (tx, user):
        if not user or user.user_id != user_id:
            raise store.PermissionDenied("session unavailable")
        return production_shift_tasks.list_handoffs(tx, pool_id=pool_id, offset=offset, limit=limit)


def create_handoff(proof, *, pool_id: str | None = None, notes: str = "", project: str = ""):
    """Create a shift handoff capturing a snapshot of holds, uncertain runs, and due work."""
    service.require_capability("work_orders")
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        return production_shift_tasks.create_handoff(tx, pool_id=pool_id, notes=notes, project=project)


def ack_handoff(proof, handoff_id: UUID):
    """Acknowledge a shift handoff as the incoming operator."""
    service.require_capability("work_orders")
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        return production_shift_tasks.ack_handoff(tx, handoff_id)
