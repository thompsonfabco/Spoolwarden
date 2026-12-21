"""Printer observations (O26) and printer care (O25) on the `printer` schema.

Every function takes the transaction from `spoolwarden.moved_store.read()` or `write()`."""
from __future__ import annotations

from typing import Any


def intervals(tx: Any, ref: str) -> list[list[Any]]:
    """The retained intervals of one printer, `[start, end, state]`, oldest first."""
    tx.cur.execute("SELECT started_at, ended_at, state FROM printer.observed_interval WHERE printer_ref = %s "
                   "ORDER BY started_at", (ref,))
    return [list(row) for row in tx.cur.fetchall()]


def busy_seconds(tx: Any, ref: str) -> float | None:
    """The lifetime busy time, or None when none has been observed."""
    tx.cur.execute("SELECT busy_seconds FROM printer.observed_total WHERE printer_ref = %s", (ref,))
    row = tx.cur.fetchone()
    return None if row is None else row[0]


def observe(tx: Any, ref: str, previous: float, wall: float, kind: str, *, cutoff: float, limit: int) -> None:
    """Add the span `previous`..`wall`: intervals that ended before `cutoff` go, the newest `limit` stay. Nothing
    changes when a retained interval already reaches past `previous`."""
    tx.cur.execute("SELECT started_at, ended_at, state FROM printer.observed_interval WHERE printer_ref = %s "
                   "AND ended_at >= %s ORDER BY started_at DESC LIMIT 1 FOR UPDATE", (ref, cutoff))
    last = tx.cur.fetchone()
    if last and last[1] > previous:
        return
    tx.cur.execute("DELETE FROM printer.observed_interval WHERE printer_ref = %s AND ended_at < %s", (ref, cutoff))
    if last and last[1] == previous and last[2] == kind:
        tx.cur.execute("UPDATE printer.observed_interval SET ended_at = %s WHERE printer_ref = %s AND started_at = %s",
                       (wall, ref, last[0]))
    else:
        tx.cur.execute("INSERT INTO printer.observed_interval (printer_ref, started_at, ended_at, state) "
                       "VALUES (%s, %s, %s, %s)", (ref, previous, wall, kind))
    tx.cur.execute("DELETE FROM printer.observed_interval WHERE printer_ref = %s AND started_at <= (SELECT started_at "
                   "FROM printer.observed_interval WHERE printer_ref = %s ORDER BY started_at DESC OFFSET %s LIMIT 1)",
                   (ref, ref, limit))
    if kind == "busy":
        tx.cur.execute("INSERT INTO printer.observed_total AS t (printer_ref, busy_seconds) VALUES (%s, %s) "
                       "ON CONFLICT (printer_ref) DO UPDATE SET busy_seconds = COALESCE(t.busy_seconds, 0) + "
                       "EXCLUDED.busy_seconds", (ref, wall - previous))
