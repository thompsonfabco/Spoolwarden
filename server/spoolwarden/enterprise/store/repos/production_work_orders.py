"""Typed production work orders, rework, and extended inspection repository."""
from __future__ import annotations

from .. import jsonb

DEFAULT_PRIORITY = 50  # Default work order priority (0..100).
DEFAULT_AGING_CAP_BONUS = 25  # Default maximum bounded aging bonus (0..100).
DEFAULT_PAGE_LIMIT = 50  # Default page size for work order listings.


def create_work_order(
    tx,
    *,
    title: str,
    customer_ref: str | None = None,
    priority: int = DEFAULT_PRIORITY,
    aging_cap_bonus: int = DEFAULT_AGING_CAP_BONUS,
    due_at=None,
    requested_quantity: int = 1,
    routing_policy: str = "manual",
    project: str = "",
):
    """Create a production work order."""
    tx.cur.execute(
        "SELECT api.production_work_order_create(%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            title,
            customer_ref,
            priority,
            aging_cap_bonus,
            due_at,
            requested_quantity,
            routing_policy,
            project,
        ),
    )
    return tx.cur.fetchone()[0]


def update_work_order(
    tx,
    work_order_id,
    *,
    revision: int,
    title: str | None = None,
    priority: int | None = None,
    due_at=None,
    requested_quantity: int | None = None,
    routing_policy: str | None = None,
    state: str | None = None,
):
    """Update mutable work order fields using optimistic revision locking."""
    tx.cur.execute(
        "SELECT api.production_work_order_update(%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            work_order_id,
            revision,
            title,
            priority,
            due_at,
            requested_quantity,
            routing_policy,
            state,
        ),
    )
    return tx.cur.fetchone()[0]


def get_work_order(tx, work_order_id):
    """Return a single work order summary with batch quantity rollups and sorted plates."""
    tx.cur.execute("SELECT ctx.production_work_order_summary(%s)", (work_order_id,))
    return tx.cur.fetchone()[0]


def list_work_orders(tx, *, state: str | None = None, offset: int = 0, limit: int = DEFAULT_PAGE_LIMIT):
    """Return a deterministically ordered page of work order summaries."""
    tx.cur.execute(
        "SELECT ctx.production_work_order_list(%s,%s,%s)",
        (state, offset, limit),
    )
    return tx.cur.fetchone()[0]


def rework_plate(tx, plate_id, *, revision: int, reason: str):
    """Move a rework_required plate back through validating after commitments settle."""
    tx.cur.execute(
        "SELECT api.production_plate_rework(%s,%s,%s)",
        (plate_id, revision, reason),
    )
    return tx.cur.fetchone()[0]


def inspect_attempt_v2(
    tx,
    attempt_id,
    *,
    revision: int,
    accepted: int,
    rejected: int,
    uninspected: int = 0,
    reason: str,
    correction_of=None,
    material_lot: str | None = None,
    qualification_id=None,
    defect_codes: list[str] | None = None,
    checklist: dict | None = None,
):
    """Record an immutable Stage 5 inspection with lot/qualification/defect metadata."""
    tx.cur.execute(
        "SELECT api.production_inspect_attempt_v2(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            attempt_id,
            revision,
            accepted,
            rejected,
            uninspected,
            reason,
            correction_of,
            material_lot,
            qualification_id,
            defect_codes if defect_codes is not None else [],
            None if checklist is None else jsonb(checklist),
        ),
    )
    return tx.cur.fetchone()[0]
