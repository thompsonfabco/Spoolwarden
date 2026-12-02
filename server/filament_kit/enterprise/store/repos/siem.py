"""PostgreSQL SIEM target cursor repository (`audit.siem_target`, `api.siem_target_update`)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from ..types import SiemTargetRecord
from .events import _resolve_relation

if TYPE_CHECKING:
    from ..tx import Tx

_VALID_TARGETS = ("syslog", "webhook")


def _require_utc_opt(dt: datetime | None, name: str) -> datetime | None:
    if dt is None:
        return None
    if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware UTC datetime")
    return dt.astimezone(timezone.utc)


def _to_utc_opt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raise TypeError(f"Expected datetime or None, got {type(value).__name__}")


def get_target(tx: Tx, target: Literal["syslog", "webhook"]) -> SiemTargetRecord | None:
    """Return the persisted cursor row for `target` ('syslog' or 'webhook'), or None when absent."""
    from psycopg import sql

    if target not in _VALID_TARGETS:
        raise ValueError(f"Invalid SIEM target: {target!r}")
    schema, table = _resolve_relation(tx, "audit", "siem_target")
    stmt = (
        sql.SQL(
            "SELECT target, last_id, failures, gaps, anchored_at, anchor_event_id, "
            "retry_at, stuck_id, stuck_n, last_error, updated_at FROM "
        )
        + sql.Identifier(schema, table)
        + sql.SQL(" WHERE target = %s LIMIT 1")
    )
    tx.cur.execute(stmt, (target,))
    row = tx.cur.fetchone()
    if row is None:
        return None
    return SiemTargetRecord(
        target=row[0],
        last_id=int(row[1]),
        failures=int(row[2]),
        gaps=int(row[3]),
        anchored_at=_to_utc_opt(row[4]),
        anchor_event_id=int(row[5]) if row[5] is not None else None,
        retry_at=_to_utc_opt(row[6]),
        stuck_id=int(row[7]) if row[7] is not None else None,
        stuck_n=int(row[8]),
        last_error=str(row[9] or ""),
        updated_at=_to_utc_opt(row[10]) or datetime.now(timezone.utc),
    )


def update_target(
    tx: Tx,
    target: Literal["syslog", "webhook"],
    *,
    last_id: int,
    failures: int,
    gaps: int,
    anchored_at: datetime | None,
    anchor_event_id: int | None,
    retry_at: datetime | None,
    stuck_id: int | None,
    stuck_n: int,
    last_error: str,
    generation: int | None = None,
) -> None:
    """Persist SIEM target state via `api.siem_target_update` (requires task 'siem' or 'maintenance')."""
    if target not in _VALID_TARGETS:
        raise ValueError(f"Invalid SIEM target: {target!r}")
    anc_utc = _require_utc_opt(anchored_at, "anchored_at")
    ret_utc = _require_utc_opt(retry_at, "retry_at")
    tx.cur.execute(
        "SELECT api.siem_target_update(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            target,
            int(last_id),
            int(failures),
            int(gaps),
            anc_utc,
            int(anchor_event_id) if anchor_event_id is not None else None,
            ret_utc,
            int(stuck_id) if stuck_id is not None else None,
            int(stuck_n),
            str(last_error or "")[:300],
            int(generation) if generation is not None else None,
        ),
    )
