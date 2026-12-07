"""Typed production operator tasks and shift handoff repository."""
from __future__ import annotations

from .. import jsonb

DEFAULT_PAGE_LIMIT = 50  # Default page size for operator tasks and shift handoffs.


def list_tasks(
    tx,
    *,
    pool_id: str | None = None,
    task_kind: str | None = None,
    state: str | None = None,
    offset: int = 0,
    limit: int = DEFAULT_PAGE_LIMIT,
):
    """Return scoped operator tasks ordered by escalation and creation time."""
    tx.cur.execute(
        "SELECT ctx.production_operator_tasks(%s,%s,%s,%s,%s)",
        (pool_id, task_kind, state, offset, limit),
    )
    return tx.cur.fetchone()[0]


def create_task(
    tx,
    *,
    task_kind: str,
    printer_id: str | None = None,
    plate_id=None,
    attempt_id=None,
    work_order_id=None,
    escalate_after=None,
    evidence: dict | None = None,
):
    """Create a new operator task bound to current printer generation if applicable."""
    tx.cur.execute(
        "SELECT api.production_operator_task_create(%s,%s,%s,%s,%s,%s,%s)",
        (
            task_kind,
            printer_id,
            plate_id,
            attempt_id,
            work_order_id,
            escalate_after,
            None if evidence is None else jsonb(evidence),
        ),
    )
    return tx.cur.fetchone()[0]


def complete_task(tx, task_id, *, revision: int, evidence: dict | None = None):
    """Complete an operator task and bind it to the live printer generation/idle epoch."""
    tx.cur.execute(
        "SELECT api.production_operator_task_complete(%s,%s,%s)",
        (task_id, revision, None if evidence is None else jsonb(evidence)),
    )
    return tx.cur.fetchone()[0]


def escalate_task(tx, task_id, *, revision: int, reason: str):
    """Escalate an overdue or blocked operator task."""
    tx.cur.execute(
        "SELECT api.production_operator_task_escalate(%s,%s,%s)",
        (task_id, revision, reason),
    )
    return tx.cur.fetchone()[0]


def list_handoffs(tx, *, pool_id: str | None = None, offset: int = 0, limit: int = DEFAULT_PAGE_LIMIT):
    """Return scoped shift handoffs ordered newest first."""
    tx.cur.execute(
        "SELECT ctx.production_shift_handoffs(%s,%s,%s)",
        (pool_id, offset, limit),
    )
    return tx.cur.fetchone()[0]


def create_handoff(tx, *, pool_id: str | None = None, notes: str = "", project: str = ""):
    """Create a shift handoff with a frozen snapshot of holds, uncertain runs, and due work."""
    tx.cur.execute(
        "SELECT api.production_shift_handoff_create(%s,%s,%s)",
        (pool_id, notes, project),
    )
    return tx.cur.fetchone()[0]


def ack_handoff(tx, handoff_id):
    """Acknowledge a shift handoff as the incoming operator."""
    tx.cur.execute("SELECT api.production_shift_handoff_ack(%s)", (handoff_id,))
    return tx.cur.fetchone()[0]
