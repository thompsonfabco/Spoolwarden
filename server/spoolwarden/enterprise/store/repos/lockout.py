"""PostgreSQL repository for auth attempt counters and network markers."""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from ..types import AttemptReserveResult
from . import _is_helper_writer, _require_utc

if TYPE_CHECKING:
    from ..tx import Tx


def attempt_count(tx: Tx, key: str, window_s: int) -> int:
    """Count recorded sign-in attempts within window_s via api.attempt_count. Handle: W."""
    tx.cur.execute(
        "SELECT api.attempt_count(%s, %s)",
        (key, int(window_s)),
    )
    row = tx.cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def attempt_reserve(
    tx: Tx,
    key: str,
    window_s: int,
    max_attempts: int,
) -> AttemptReserveResult:
    """Atomically count and reserve a sign-in attempt slot via api.attempt_reserve. Handle: W."""
    tx.cur.execute(
        "SELECT reservation, recent FROM api.attempt_reserve(%s, %s, %s)",
        (key, int(window_s), int(max_attempts)),
    )
    row = tx.cur.fetchone()
    return AttemptReserveResult(
        reservation=row[0],
        recent=int(row[1]),
    )


def attempt_refund(tx: Tx, reservation: UUID, *, clear_key: bool = False) -> None:
    """Refund a reserved attempt slot (and optionally clear the counter key) via api.attempt_refund. Handle: W."""
    tx.cur.execute("SELECT api.attempt_refund(%s, %s)", (reservation, bool(clear_key)))


def marker_set(tx: Tx, key: str, until: datetime) -> None:
    """Set or extend a network/device marker via api.marker_set. Handle: W."""
    until_utc = _require_utc(until, "until")
    tx.cur.execute("SELECT api.marker_set(%s, %s)", (key, until_utc))


def db_now(tx: Tx) -> datetime:
    """The database's clock, the one a marker's `until` is compared with: a delay is set and read on it, so a Hub
    clock that is behind or ahead neither ends it early nor stretches it. Handle: W."""
    tx.cur.execute("SELECT statement_timestamp()")
    return tx.cur.fetchone()[0]


def marker_live(tx: Tx, key: str) -> datetime | None:
    """Return the expiry of a live marker via api.marker_live, or None. Handle: W."""
    tx.cur.execute("SELECT api.marker_live(%s)", (key,))
    row = tx.cur.fetchone()
    return row[0] if row is not None else None


def marker_delete_prefix(tx: Tx, prefix: str) -> int:
    """Delete markers starting with prefix directly as helper_w or via api.marker_delete_prefix. Handle: W / HW."""
    if _is_helper_writer(tx):
        if not prefix:
            raise ValueError("prefix must not be empty")
        tx.cur.execute(
            "DELETE FROM auth.network_marker WHERE starts_with(key, %s)",
            (prefix,),
        )
        return int(tx.cur.rowcount)
    tx.cur.execute("SELECT api.marker_delete_prefix(%s)", (prefix,))
    row = tx.cur.fetchone()
    return int(row[0]) if row else 0


def attempt_clear(tx: Tx, keys: list[str], prefixes: list[str] | None = None) -> int:
    """Delete one account's attempt counters, by exact key or account-scoped prefix, via api.attempt_clear
    (administrator context only), or directly as helper_w (root's unlock). Handle: W / HW."""
    if _is_helper_writer(tx):
        removed = 0
        if keys:
            tx.cur.execute("DELETE FROM auth.attempt_counter WHERE key = ANY (%s::text[])", (list(keys),))
            removed += int(tx.cur.rowcount)
        for prefix in prefixes or []:
            if not prefix:
                raise ValueError("prefix must not be empty")
            tx.cur.execute("DELETE FROM auth.attempt_counter WHERE starts_with(key, %s)", (prefix,))
            removed += int(tx.cur.rowcount)
        return removed
    tx.cur.execute(
        "SELECT api.attempt_clear(%s::text[], %s::text[])",
        (list(keys), list(prefixes or [])),
    )
    row = tx.cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def account_unlock(tx: Tx, user_id: str, keys: list[str]) -> int:
    """One account's unlock in a signed-in caller's own transaction, via api.account_unlock: `keys`, its
    administrator-tier counters and its delay and known-network markers. The database decides: the built-in
    administrator any account; a caller that may manage it (ctx.may_manage), its own keys only. Handle: W (user)."""
    tx.cur.execute("SELECT api.account_unlock(%s, %s::text[])", (user_id, list(keys)))
    row = tx.cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def signin_admin_delay_clear(tx: Tx, user_id: str, address: str) -> int:
    """Lift the signing-in account's administrator delay on one address (`adm_delay:<id>:<address>|`), via
    api.signin_admin_delay_clear: task signin only. Handle: W (task signin)."""
    tx.cur.execute("SELECT api.signin_admin_delay_clear(%s, %s)", (user_id, address))
    row = tx.cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def signin_address_delay_clear(tx: Tx, key: str) -> int:
    """Lift one back-off delay marker (`delay:<key>|net:a:<hex>`, exactly that key) after a success: via
    api.signin_address_delay_clear (task signin), or directly as helper_w. Handle: W (task signin) / HW."""
    if _is_helper_writer(tx):
        tx.cur.execute("DELETE FROM auth.network_marker WHERE key = %s", (key,))
        return int(tx.cur.rowcount)
    tx.cur.execute("SELECT api.signin_address_delay_clear(%s)", (key,))
    row = tx.cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def account_markers_clear(tx: Tx, user_id: str) -> int:
    """One account's known-network, delay and administrator-delay markers, via api.account_markers_clear: a signed-in
    caller that may manage the account (ctx.may_manage), or task maintenance. Handle: W (user / maintenance)."""
    tx.cur.execute("SELECT api.account_markers_clear(%s)", (user_id,))
    row = tx.cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def clear_all_counters(tx: Tx) -> int:
    """Delete all attempt counters and network markers (emergency-unlock). Handle: HW."""
    tx.cur.execute("DELETE FROM auth.attempt_counter")
    removed = int(tx.cur.rowcount)
    tx.cur.execute("DELETE FROM auth.network_marker")
    removed += int(tx.cur.rowcount)
    return removed


def caller_context(tx: Tx) -> tuple[str, str, str]:
    """The context `tx` was opened in, as the database holds it: (kind, task, user id), "" where none. Handle: R / W."""
    tx.cur.execute("SELECT ctx.kind(), ctx.task(), ctx.user_id()")
    row = tx.cur.fetchone()
    if row is None:
        return "", "", ""
    return str(row[0] or ""), str(row[1] or ""), str(row[2] or "")


def is_helper_writer(tx: Tx) -> bool:
    """True when `tx` runs as helper_w (root's helper write handle), never the service's own roles."""
    return _is_helper_writer(tx)
