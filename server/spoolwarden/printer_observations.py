"""Bounded observed printer intervals and local-hour utilization. Gaps have no inferred state."""
from __future__ import annotations

import datetime as dt
import hashlib
from collections import defaultdict

from . import audit_read, config, datastore_mode, demo, events, moved_store, operational_state, operating_report, workshop_digest

CADENCE = 60  # Minimum seconds between persisted connection observations for a printer.
MAX_GAP = 120  # Status samples farther apart cannot establish an observed interval.
RETENTION = 90 * 86400  # Retained observed seconds per printer.
LIMIT = 32000  # Retained intervals per printer.
STATES = ("busy", "idle", "offline", "online", "fault")  # Online alone does not establish utilization.


def _guarded_path(pid):
    path = _path(pid)
    datastore_mode.guard_store("O26", path.parent)
    datastore_mode.guard_store("O26", path)
    return path


def _ref(pid):
    return hashlib.sha256(pid.encode()).hexdigest()


def _path(pid):
    name = _ref(pid) + ".json"
    return demo.where(config.paths().state / "printer-observations" / name, "printer-observations/" + name)


def check(pid):
    """The guard of this printer's record, made before it is used."""
    if not moved_store.in_database("O26"):
        _guarded_path(pid)


def totals(pid):
    """The saved record that holds `busy_seconds`; empty when nothing was observed."""
    if moved_store.in_database("O26"):
        from .enterprise.store.repos import operations_c
        with moved_store.read() as tx:
            busy = operations_c.busy_seconds(tx, _ref(pid))
        return {} if busy is None else {"busy_seconds": busy}
    return operational_state.read(_guarded_path(pid), {})


def intervals(pid):
    if moved_store.in_database("O26"):
        from .enterprise.store.repos import operations_c
        with moved_store.read() as tx:
            return operations_c.intervals(tx, _ref(pid))
    return operational_state.read(_guarded_path(pid), {"version": 1, "intervals": []})["intervals"]


class Recorder:
    def __init__(self):
        self.last = {}  # Continuity starts with the first sample after a process restart.

    def observe(self, pid, online, state, mono, wall):
        try:
            self._observe(pid, online, state, mono, wall)
        except datastore_mode.DatastoreRefused:
            # Refusal before admission or during publication breaks this printer's continuity.
            self.last.pop(pid, None)
            raise

    def _observe(self, pid, online, state, mono, wall):
        if demo.is_on():
            return
        kind = ("offline" if online is False else "busy" if online and state in ("RUNNING", "PAUSE")
                else "idle" if online and state in ("IDLE", "FINISH") else "fault" if online and state == "ERROR" else "online" if online else None)
        prev = self.last.get(pid)
        if prev and prev[0] == kind and 0 <= mono - prev[1] < CADENCE:
            return
        check(pid)
        self.last[pid] = (kind, mono, wall)
        if not prev or not kind or prev[0] != kind:
            return
        elapsed = mono - prev[1]
        if not 0 < elapsed <= MAX_GAP or abs(wall - prev[2] - elapsed) > 2 or wall <= prev[2]:
            return
        if moved_store.in_database("O26"):
            from .enterprise.store.repos import operations_c
            with moved_store.write() as tx:
                operations_c.observe(tx, _ref(pid), prev[2], wall, kind, cutoff=wall - RETENTION, limit=LIMIT)
            return
        saved = operational_state.read(_guarded_path(pid), {"version": 1, "intervals": []})
        rows = [r for r in saved["intervals"] if r[1] >= wall - RETENTION]
        if rows and rows[-1][1] > prev[2]:
            return
        if rows and rows[-1][1:] == [prev[2], kind]:
            rows[-1][1] = wall
        else:
            rows.append([prev[2], wall, kind])
        saved["intervals"] = rows[-LIMIT:]
        if kind == "busy":
            saved["busy_seconds"] = saved.get("busy_seconds", 0) + (wall - prev[2])
        operational_state.write(_guarded_path(pid), saved)


def _outside(spans, taken):
    """The parts of the `spans` `[from, until]` that no `taken` span covers."""
    taken = sorted(taken)
    first = 0
    for a, b in sorted(spans):
        while first < len(taken) and taken[first][1] <= a:
            first += 1
        for x, y in taken[first:]:
            if x >= b:
                break
            if x > a:
                yield a, x
            a = max(a, y)
        if a < b:
            yield a, b


class IdleWithheld(list):
    """Spans without the idle time the caller may not read: no share of the observed time can be told from them."""


def scoped_intervals(pid, start, end, decision):
    if decision is None:
        return intervals(pid)
    # Print and network coverage comes only from paired run IDs and matched transitions already visible to this caller.
    # Idle time has no event and names no job or person: it comes from the recorded intervals, as on a Home Hub.
    starts, offline, out = {}, None, []
    for ev in workshop_digest.scoped_events(start, end, decision):
        if (ev.get("subject") or {}).get("id") != pid:
            continue
        when = operating_report._time(ev)
        kind, run = ev["kind"], (ev.get("data") or {}).get("run")
        if run and kind == "print.started":
            starts[run] = when
        elif run and kind in ("print.finished", "print.failed") and run in starts:
            out.append([starts.pop(run), when, "busy"])
        elif kind == "printer.offline":
            offline = when
            starts.clear()
        elif kind == "printer.online" and offline is not None:
            out.append([offline, when, "offline"])
            offline = None
    # The record has no row policy: a signed-in account gets it only for a printer its production scope holds.
    who = audit_read.caller_of(decision)
    if who is not None and who.kind in ("user", "service_account") and not events.store().scope_holds_printer(pid, who):
        return IdleWithheld(out)
    idle = [(a, b) for a, b, kind in intervals(pid) if kind == "idle"]   # after the events: they refuse a caller first
    return out + [[a, b, "idle"] for a, b in _outside(idle, [(a, b) for a, b, _ in out])]


def segments(rows, left, right):
    """Yield disjoint observed or unknown spans for the requested window."""
    if right <= left:
        return
    changes = defaultdict(lambda: defaultdict(int))
    for a, b, kind in rows:
        a, b = max(a, left), min(b, right)
        if kind in STATES and b > a:
            changes[a][kind] += 1
            changes[b][kind] -= 1
    active = defaultdict(int)
    cursor = left
    for boundary in sorted({left, right, *changes}):
        if cursor < boundary:
            covered = [k for k in STATES if active[k] > 0]
            yield cursor, boundary, covered[0] if len(covered) == 1 else "unknown"
        for state, delta in changes[boundary].items():
            active[state] += delta
        cursor = boundary


def heatmap(rows, start, end, now, denominator):
    if denominator not in ("observed", "capacity"):
        raise ValueError("Invalid utilization denominator.")
    buckets = {}
    for cursor, boundary, state in segments(rows, start.timestamp(), min(end.timestamp(), now)):
        while cursor < boundary:
            local = dt.datetime.fromtimestamp(cursor, start.tzinfo)
            # UTC minutes preserve folds, gaps and half-hour clock changes.
            stop = min(boundary, (int(cursor) // 60 + 1) * 60)
            key = local.strftime("%Y-%m-%d %H:00 %z")
            bucket = buckets.setdefault(key, dict.fromkeys((*STATES, "unknown"), 0))
            bucket[state] += stop - cursor
            cursor = stop
    result = []
    for hour, counts in buckets.items():
        base = counts["busy"] + counts["idle"] if denominator == "observed" else sum(counts.values())
        if denominator == "observed" and isinstance(rows, IdleWithheld):
            base = 0  # busy over busy alone would read as full use
        evidence = counts["busy"] + counts["idle"] + counts["offline"] + counts["fault"]
        result.append({"hour": hour, **counts, "utilization": counts["busy"] / base if base and evidence else None})
    return result
