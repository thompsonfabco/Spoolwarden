"""User-confirmed drying history, kept apart by inventory authority and authenticated resource scope."""
from __future__ import annotations

import hashlib
import math
import threading
import uuid
from datetime import datetime, timezone

from ... import config, datastore_mode, demo, moved_store, operational_state
from ...enterprise.store.repos import operations_b
from ...iso_time import parse_utc

_LOCK = threading.RLock()  # One Hub writer serializes changes to its atomic snapshots.
PAGE_SIZE = 50  # Limit the number of drying sessions returned by each page.


class SessionConflict(ValueError):
    """A retry or transition conflicts with a previously recorded action."""


def _guard(path):
    datastore_mode.guard_store("O12", path.parent)
    datastore_mode.guard_store("O12", path)


def path_for(scope, authority):
    """The file of this scope's history; in the database, the scope itself."""
    if moved_store.in_database("O12"):
        return operations_b.Scope(scope, authority)
    key = hashlib.sha256((scope + ":" + authority).encode()).hexdigest()
    name = f"environment/drying/{key}.json"
    return demo.where(config.paths().state / name, name)


def session_id(value):
    if not isinstance(value, str):
        raise ValueError("Session ID required")
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ValueError("Invalid session ID") from None


def properties(body):
    ids = body.get("spool_ids")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 64 or
            any(type(i) is not int or i < 1 for i in ids) or len(ids) != len(set(ids))):
        raise ValueError("Choose one or more distinct spool numbers")
    kind, temp = body.get("temperature_kind"), body.get("temperature_c")
    if kind == "unknown":
        if temp is not None:
            raise ValueError("Unknown temperature cannot have a numeric value")
    elif kind in ("setpoint", "measured"):
        if type(temp) not in (int, float) or not math.isfinite(temp) or temp < -273.15:
            raise ValueError("Enter a finite temperature in degrees Celsius")
    else:
        raise ValueError("Choose the temperature source")
    location = body.get("dryer_location", "")
    if not isinstance(location, str) or len(location) > 120 or (location and not location.isprintable()):
        raise ValueError("Invalid dryer location")
    record = {"spool_ids": sorted(ids), "temperature_kind": kind, "temperature_c": temp}
    if location.strip():
        record["dryer_location"] = location.strip()
    return record


def _sessions(path):
    if moved_store.in_database("O12"):
        with moved_store.read() as tx:
            return operations_b.sessions(tx, path)
    _guard(path)
    return operational_state.read(path, {})


def _save(path, sessions, record, store):
    """Save `sessions`, in which `record` changed; `store` writes that one row."""
    if moved_store.in_database("O12"):
        operations_b.bounded(sessions)
        with moved_store.write() as tx:
            store(tx, path, record)
        return
    _guard(path)
    operational_state.write(path, sessions)


def records(path):
    with _LOCK:
        return list(_sessions(path).values())


def visible_records(path, allowed):
    return [r for r in records(path) if r.get("spool_ids") and all(s in allowed for s in r["spool_ids"])]


def history(path, offset=0, *, allowed=None):
    rows = records(path) if allowed is None else visible_records(path, allowed)
    ordered = sorted(rows, key=lambda row: (row["started_at"], row["id"]), reverse=True)
    return {"sessions": ordered[offset:offset + PAGE_SIZE], "total": len(ordered), "offset": offset}


def start(path, sid, definition, *, now=None):
    with _LOCK:
        sessions = _sessions(path)
        previous = sessions.get(sid)
        if previous:
            if previous.get("dryer_location") != definition.get("dryer_location") or any(previous.get(k) != value for k, value in definition.items()):
                raise SessionConflict("Session ID already used for different inputs")
            return previous
        record = {**definition, "id": sid, "source": "manual", "state": "in_progress",
                  "started_at": (now or datetime.now(timezone.utc)).isoformat(), "ended_at": None,
                  "duration_seconds": None, "outcome": None}
        sessions[sid] = record
        _save(path, sessions, record, operations_b.add_session)
        return record


def finish(path, sid, body, *, now=None):
    state, outcome = body.get("state"), body.get("outcome", "")
    if state not in ("interrupted", "completed"):
        raise ValueError("Choose how the session ended")
    if state == "completed" and body.get("confirmed") is not True:
        raise ValueError("Explicit completion confirmation required")
    if not isinstance(outcome, str) or len(outcome) > 400 or (outcome and not outcome.isprintable()):
        raise ValueError("Outcome must be a short plain-text note")
    outcome = outcome.strip()
    with _LOCK:
        sessions = _sessions(path)
        record = sessions.get(sid)
        if record is None:
            raise KeyError(sid)
        if record["state"] != "in_progress":
            if record["state"] == state and (record["outcome"] or "") == outcome:
                return record
            raise SessionConflict("This session already ended")
        ended = now or datetime.now(timezone.utc)
        duration = (ended - parse_utc(record["started_at"])).total_seconds()
        if duration < 0:
            raise SessionConflict("The Hub clock is earlier than the recorded start")
        record.update(state=state, ended_at=ended.isoformat(), duration_seconds=int(duration), outcome=outcome or None)
        _save(path, sessions, record, operations_b.end_session)
        return record
