"""Printer observations (O26) and printer care (O25) on the `printer` schema.

Every function takes the transaction from `spoolwarden.moved_store.read()` or `write()`."""
from __future__ import annotations

import json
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


_SPLIT = ("completions", "downtime", "failures", "capability_history", "meter_history")  # parts kept as rows


def load_care(tx: Any, pid: str) -> dict | None:
    """One printer's record as the file holds it, or None. One statement, so it is one snapshot."""
    tx.cur.execute(
        "SELECT r.version, r.document,"
        " (SELECT json_agg(json_build_array(e.kind, e.entry_id, e.body) ORDER BY e.seq)"
        " FROM printer.care_entry e WHERE e.printer_id = r.printer_id),"
        " (SELECT array_agg(m.unit ORDER BY m.unit, m.at) FROM printer.care_meter_reading m"
        " WHERE m.printer_id = r.printer_id),"
        " (SELECT array_agg(m.at ORDER BY m.unit, m.at) FROM printer.care_meter_reading m"
        " WHERE m.printer_id = r.printer_id),"
        " (SELECT array_agg(m.total ORDER BY m.unit, m.at) FROM printer.care_meter_reading m"
        " WHERE m.printer_id = r.printer_id),"
        " (SELECT array_agg(m.source ORDER BY m.unit, m.at) FROM printer.care_meter_reading m"
        " WHERE m.printer_id = r.printer_id)"
        " FROM printer.care_record r WHERE r.printer_id = %s", (pid,))
    row = tx.cur.fetchone()
    if row is None:
        return None
    version, document, entries, units, times, totals, sources = row
    state = {**document, "version": version, "completions": [], "downtime": [], "failures": {}}
    for kind, entry_id, body in entries or ():
        if kind == "completion":
            state["completions"].append(body)
        elif kind == "downtime":
            state["downtime"].append(body)
        elif kind == "failure":
            state["failures"][entry_id] = body
        else:
            state.setdefault("capability_history", []).append(body)
    for unit, at, total, source in zip(units or (), times or (), totals or (), sources or ()):
        record = state.setdefault("meter_history", {}).setdefault(
            unit, {"version": 1, "printer": pid, "unit": unit, "readings": []})
        record["readings"].append({"at": at, "total": total, "source": source})
    return state


def save_care(tx: Any, pid: str, state: dict) -> None:
    """Store a record. Entries and readings are only added (a failure is overwritten by its event id); nothing the
    caller leaves out is removed."""
    document = {k: v for k, v in state.items() if k not in _SPLIT}
    tx.cur.execute("INSERT INTO printer.care_record (printer_id, version, document) VALUES (%s, %s, %s) "
                   "ON CONFLICT (printer_id) DO UPDATE SET version = EXCLUDED.version, document = EXCLUDED.document",
                   (pid, state["version"], _json(document)))
    tx.cur.execute("SELECT kind, entry_id, body FROM printer.care_entry WHERE printer_id = %s", (pid,))
    stored = {(kind, entry_id): body for kind, entry_id, body in tx.cur.fetchall()}
    wanted = [*(("completion", row["id"], row) for row in state["completions"]),
              *(("downtime", row["id"], row) for row in state["downtime"]),
              *(("failure", event, row) for event, row in state["failures"].items()),
              *(("capability", row["id"], row) for row in state.get("capability_history", ()))]
    for kind, entry_id, body in wanted:
        if stored.get((kind, entry_id)) != body:
            tx.cur.execute("INSERT INTO printer.care_entry (printer_id, kind, entry_id, at, body) "
                           "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (printer_id, kind, entry_id) "
                           "DO UPDATE SET at = EXCLUDED.at, body = EXCLUDED.body",
                           (pid, kind, entry_id, body["at"], _json(body)))
    readings = [(pid, unit, r["at"], r["total"], r["source"])
                for unit, record in state.get("meter_history", {}).items() for r in record["readings"]]
    if readings:
        tx.cur.executemany("INSERT INTO printer.care_meter_reading (printer_id, unit, at, total, source) "
                           "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING", readings)


def has_care(tx: Any, pid: str) -> bool:
    tx.cur.execute("SELECT 1 FROM printer.care_record WHERE printer_id = %s", (pid,))
    return tx.cur.fetchone() is not None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)
