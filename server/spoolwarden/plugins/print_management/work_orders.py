"""Stage 5 work orders, bounded priority aging, deterministic queue ordering, rework, and QA v2."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from ...enterprise import store
from ...enterprise.store.repos import production_work_orders
from . import service

ROUTING_POLICIES = frozenset({"manual", "recommend", "auto_assign", "auto_start_eligible"})  # Allowed work order routing policies.
WORK_ORDER_STATES = frozenset({"open", "held", "fulfilled", "cancelled"})  # Allowed work order states.
_MAX_DUE_AT = datetime.max.replace(tzinfo=timezone.utc)  # Sentinel for NULLS LAST due_at sorting.


def effective_priority(
    priority: int,
    aging_cap_bonus: int,
    created_at: datetime,
    *,
    now: datetime | None = None,
) -> int:
    """Compute bounded priority aging: min(priority + age_hours, priority + aging_cap_bonus)."""
    ref = now if now is not None else datetime.now(timezone.utc)
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    age_hours = max(0, int((ref - created_at).total_seconds() // 3600))
    return min(priority + age_hours, priority + aging_cap_bonus)


def sort_work_order_items(items: list[dict[str, Any]], *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Deterministically order plates/work orders by effective_priority DESC, due_at NULLS LAST, created_at, plate_id."""
    ref = now if now is not None else datetime.now(timezone.utc)

    def _key(item: dict[str, Any]) -> tuple:
        prio = effective_priority(
            int(item["priority"]),
            int(item.get("aging_cap_bonus", 25)),
            item["created_at"],
            now=ref,
        )
        due = item.get("due_at")
        if isinstance(due, datetime) and due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        created = item["created_at"]
        if isinstance(created, datetime) and created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        ident = str(item.get("plate_id") or item.get("work_order_id") or "")
        return (-prio, due is None, due or _MAX_DUE_AT, created, ident)

    return sorted(items, key=_key)


def list_work_orders(proof, *, state: str | None = None, offset: int = 0, limit: int = 50):
    """Return scoped work orders with quantity rollups."""
    service.require_capability("work_orders", during_drain=True)
    token, user_id = proof
    with store.get("service").read.user(token, consistency="fresh") as (tx, user):
        if not user or user.user_id != user_id:
            raise store.PermissionDenied("session unavailable")
        return production_work_orders.list_work_orders(tx, state=state, offset=offset, limit=limit)


def get_work_order(proof, work_order_id: UUID):
    """Return a single work order summary with plates and rollups."""
    service.require_capability("work_orders", during_drain=True)
    token, user_id = proof
    with store.get("service").read.user(token, consistency="fresh") as (tx, user):
        if not user or user.user_id != user_id:
            raise store.PermissionDenied("session unavailable")
        return production_work_orders.get_work_order(tx, work_order_id)


def _audit_work_order(tx, user, result, action: str, fields: dict[str, Any]) -> None:
    """Queue a security event so a failed append rolls back the work order."""
    if result["outcome"] != "ok":
        return
    tx.event(
        "settings.changed",
        {"type": "hub", "id": str(result["work_order_id"])},
        {"type": "user", "id": user.user_id},
        {
            "group": f"production.work_order.{action}",
            "names": ",".join(name for name, value in fields.items() if value is not None),
            "changes": f"revision={result['revision']}",
        },
        has_state_change=True,
    )


def create_work_order(
    proof,
    *,
    title: str,
    customer_ref: str | None = None,
    priority: int = 50,
    aging_cap_bonus: int = 25,
    due_at: datetime | None = None,
    requested_quantity: int = 1,
    routing_policy: str = "manual",
    project: str = "",
):
    """Create a work order."""
    service.require_capability("work_orders")
    token, actor = proof
    fields = {
        "title": title,
        "customer_ref": customer_ref,
        "priority": priority,
        "aging_cap_bonus": aging_cap_bonus,
        "due_at": due_at,
        "requested_quantity": requested_quantity,
        "routing_policy": routing_policy,
        "project": project,
    }
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, user):
        result = production_work_orders.create_work_order(tx, **fields)
        _audit_work_order(tx, user, result, "create", fields)
        return result


def update_work_order(
    proof,
    work_order_id: UUID,
    *,
    revision: int,
    title: str | None = None,
    priority: int | None = None,
    due_at: datetime | None = None,
    requested_quantity: int | None = None,
    routing_policy: str | None = None,
    state: str | None = None,
):
    """Update mutable work order fields using optimistic revision locking."""
    service.require_capability("work_orders")
    token, actor = proof
    fields = {
        "title": title,
        "priority": priority,
        "due_at": due_at,
        "requested_quantity": requested_quantity,
        "routing_policy": routing_policy,
        "state": state,
    }
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, user):
        result = production_work_orders.update_work_order(tx, work_order_id, revision=revision, **fields)
        _audit_work_order(tx, user, result, "update", fields)
        return result


def rework_plate(proof, plate_id: UUID, *, revision: int, reason: str):
    """Trigger rework for a rework_required plate after terminal attempt commitments settle."""
    service.require_capability("work_orders")
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        return production_work_orders.rework_plate(tx, plate_id, revision=revision, reason=reason)


def inspect_attempt_v2(
    proof,
    attempt_id: UUID,
    *,
    revision: int,
    accepted: int,
    rejected: int,
    uninspected: int = 0,
    reason: str,
    correction_of: UUID | None = None,
    material_lot: str | None = None,
    qualification_id: UUID | None = None,
    defect_codes: list[str] | None = None,
    checklist: dict[str, Any] | None = None,
):
    """Record an immutable Stage 5 QA inspection with lot/qualification/defect metadata."""
    service.require_capability("work_orders")
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        return production_work_orders.inspect_attempt_v2(
            tx,
            attempt_id,
            revision=revision,
            accepted=accepted,
            rejected=rejected,
            uninspected=uninspected,
            reason=reason,
            correction_of=correction_of,
            material_lot=material_lot,
            qualification_id=qualification_id,
            defect_codes=defect_codes,
            checklist=checklist,
        )
