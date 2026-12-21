"""Tables of the telemetry and environment monitoring stores (O07 to O13; migration 0054).

Every function takes the transaction from `spoolwarden.moved_store.read()` or `write()`. Times are epoch seconds or
ISO text here, as in the files; the tables hold timestamptz."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, NamedTuple

from . import forms

DOCUMENT_BYTES = 8 << 20  # size limit of one state file, kept for the stored form (operational_state.MAX_BYTES)

SAMPLES = forms.Records("monitoring.sample", ("id",), json_columns=("observation",))  # O07 O08 retained samples
DAYS = forms.Records("monitoring.observation_day", ("utc_day", "source"), json_columns=("projection",))  # O07 rollups
CURSORS = forms.Records("monitoring.observation_cursor", ("source",))  # O07 delivery cursors
EVIDENCE = forms.Records("monitoring.projection_evidence", ("source", "epoch", "sequence", "receiver"))  # O09 rows
BINDINGS = forms.Records("monitoring.sensor_binding", ("device", "revision"),
                         json_columns=("battery", "calibration"))  # O10 enrollment versions
BATTERIES = forms.Records("monitoring.battery_state", ("device",), json_columns=("policy",))  # O11 detector states
DRYING = forms.Records("monitoring.drying_session", ("scope", "authority", "id"))  # O12 drying sessions
POLICIES = forms.Records("monitoring.environment_policy", ("scope", "authority"),
                         json_columns=("document",))  # O13 one document for each scope and inventory

_DAY_FIELDS = ("metric", "samples", "valid", "minimum", "maximum")  # rollup values stored as they are
_DAY_TIMES = ("first_received", "last_received")  # rollup values stored as timestamptz
_EVIDENCE_ALWAYS = ("receiver", "epoch", "sequence", "binding_revision", "location", "quality", "humidity_pct",
                    "temperature_c", "policy_revision", "policy_authority")  # keys of an environmental evidence row
_EVIDENCE_OPTIONAL = ("transition", "reference")  # keys present only when they have a value
_BINDING_KEYS = ("device", "scope", "model", "location", "firmware", "reference", "battery", "contact",
                 "calibration", "effective_at", "revision", "epoch")  # binding keys, in the file's order
_SESSION_KEYS = ("spool_ids", "temperature_kind", "temperature_c", "dryer_location", "id", "source", "state",
                 "started_at", "ended_at", "duration_seconds", "outcome")  # drying record keys, in the file's order


class Scope(NamedTuple):
    """Where one scope's drying history or policy is, in place of the file's path."""

    scope: str      # resource scope
    authority: str  # inventory authority


def bounded(document: Any) -> None:
    """Refuse what the file of this store would refuse for its size."""
    if len(json.dumps(document, allow_nan=False, separators=(",", ":")).encode("utf-8")) > DOCUMENT_BYTES:
        raise ValueError("operational state exceeds size limit")


def _time(seconds: float | None) -> datetime | None:
    return None if seconds is None else datetime.fromtimestamp(seconds, timezone.utc)


def _seconds(value: datetime | None) -> float | None:
    return None if value is None else value.timestamp()


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat()


def _named(cur: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


# -- telemetry (O07 to O09) ------------------------------------------------------------------------------------------

def lock_history(tx: Any) -> None:
    """One history writer at a time until the transaction ends; readers go on."""
    tx.cur.execute("LOCK TABLE monitoring.observation_cursor IN EXCLUSIVE MODE")


def add_sample(tx: Any, row: dict[str, Any]) -> None:
    SAMPLES.add(tx, {**row, "at": _time(row["at"])})


def samples(tx: Any, after: float, limit: int) -> list[dict[str, Any]]:
    """The newest `limit` samples taken after `after`, oldest first."""
    tx.cur.execute("SELECT metric, source, value, at, observation FROM monitoring.sample WHERE at > %s"
                   " ORDER BY id DESC LIMIT %s", (_time(after), limit))
    out = []
    for row in reversed(_named(tx.cur)):
        row["at"] = _seconds(row["at"])
        if row["observation"] is None:
            del row["observation"]
        out.append(row)
    return out


def trim_history(tx: Any, *, expired: float, capacity: int, first_day: int) -> None:
    """Drop samples older than retention or over capacity, and the days before `first_day`."""
    tx.cur.execute("DELETE FROM monitoring.sample WHERE at <= %s", (_time(expired),))
    tx.cur.execute("DELETE FROM monitoring.sample WHERE id IN"
                   " (SELECT id FROM monitoring.sample ORDER BY id DESC OFFSET %s)", (capacity,))
    tx.cur.execute("DELETE FROM monitoring.observation_day WHERE utc_day < %s", (first_day,))
    tx.cur.execute("DELETE FROM monitoring.projection_evidence WHERE utc_day < %s", (first_day,))


def _bucket(row: dict[str, Any]) -> dict[str, Any]:
    bucket = {key: row[key] for key in _DAY_FIELDS}
    bucket.update({key: _seconds(row[key]) for key in _DAY_TIMES})
    bucket.update(row["projection"] or {})
    return bucket


def day_bucket(tx: Any, day: int, source: str) -> dict[str, Any] | None:
    row = DAYS.get(tx, day, source)
    return None if row is None else _bucket(row)


def day_buckets(tx: Any, source: str, first_day: int) -> list[tuple[int, dict[str, Any]]]:
    tx.cur.execute("SELECT * FROM monitoring.observation_day WHERE source = %s AND utc_day >= %s ORDER BY utc_day",
                   (source, first_day))
    return [(row["utc_day"], _bucket(row)) for row in _named(tx.cur)]


def put_day(tx: Any, day: int, source: str, bucket: dict[str, Any]) -> None:
    projection = {key: bucket[key] for key in ("projection_copy", "projection_from") if key in bucket}
    DAYS.put(tx, {"utc_day": day, "source": source, **{key: bucket[key] for key in _DAY_FIELDS},
                  **{key: _time(bucket[key]) for key in _DAY_TIMES}, "projection": projection or None})


def add_evidence(tx: Any, day: int, source: str, row: dict[str, Any], limit: int) -> float:
    """Retain one projection row, at most `limit` for a day and source. Returns when the oldest kept row arrived."""
    stored = {key: row.get(key) for key in (*_EVIDENCE_ALWAYS, *_EVIDENCE_OPTIONAL)}
    stored["quality"] = stored["quality"] or ""  # a switch transition has none; the column is NOT NULL
    EVIDENCE.put(tx, {**stored, "utc_day": day, "source": source,
                      "observed_at": _time(row.get("observed_at_estimate")),
                      "received_at": _time(row["received_at"])})
    tx.cur.execute("DELETE FROM monitoring.projection_evidence WHERE (source, epoch, sequence, receiver) IN"
                   " (SELECT source, epoch, sequence, receiver FROM monitoring.projection_evidence"
                   "  WHERE utc_day = %s AND source = %s ORDER BY received_at DESC, sequence DESC OFFSET %s)",
                   (day, source, limit))
    cut = tx.cur.rowcount > 0
    tx.cur.execute("SELECT epoch, sequence, receiver, quality, received_at FROM monitoring.projection_evidence"
                   " WHERE utc_day = %s AND source = %s ORDER BY received_at, sequence LIMIT 1", (day, source))
    epoch, sequence, receiver, quality, received = tx.cur.fetchone()
    if cut and quality:
        # Preserve a discontinuity before the retained suffix.
        EVIDENCE.change(tx, {"source": source, "epoch": epoch, "sequence": sequence, "receiver": receiver},
                        {"quality": "retention_gap", "temperature_c": None, "humidity_pct": None})
    return _seconds(received)


def evidence(tx: Any, metric: str, sources: frozenset[str], first_day: int, last_day: int,
             limit: int, *, observed: tuple[float, float], received_after: float) -> list[dict[str, Any]]:
    """The rows of the time window. The window is part of the query, so `limit` counts only rows that are wanted."""
    tx.cur.execute(
        "SELECT e.* FROM monitoring.projection_evidence e JOIN monitoring.observation_day d"
        " ON d.utc_day = e.utc_day AND d.source = e.source"
        " WHERE d.metric = %s AND e.source = ANY(%s) AND e.utc_day BETWEEN %s AND %s"
        " AND e.observed_at BETWEEN %s AND %s AND e.received_at > %s"
        " ORDER BY e.utc_day, e.source, e.received_at, e.sequence LIMIT %s",
        (metric, sorted(sources), first_day, last_day, _time(observed[0]), _time(observed[1]), _time(received_after),
         limit))
    out = []
    for stored in _named(tx.cur):
        environmental = bool(stored["quality"])
        row = {key: stored[key] for key in _EVIDENCE_ALWAYS if environmental or stored[key] not in (None, "")}
        row.update({key: stored[key] for key in _EVIDENCE_OPTIONAL if stored[key] is not None})
        row["observed_at_estimate"] = _seconds(stored["observed_at"])
        row["received_at"] = _seconds(stored["received_at"])
        out.append(row)
    return out


# -- environment monitoring (O10 to O13) -----------------------------------------------------------------------------

def bindings(tx: Any) -> dict[str, list[dict[str, Any]]]:
    """`{device: [versions]}`, devices in the order they were first enrolled."""
    devices: dict[str, list[dict[str, Any]]] = {}
    for stored in BINDINGS.rows(tx):
        stored["effective_at"] = _iso(stored["effective_at"])
        devices.setdefault(stored["device"], []).append({key: stored[key] for key in _BINDING_KEYS})
    return dict(sorted(devices.items(), key=lambda item: item[1][0]["effective_at"]))


def add_binding(tx: Any, row: dict[str, Any]) -> None:
    """A version another writer added first is a ConstraintViolation."""
    BINDINGS.add(tx, row)


def batteries(tx: Any) -> dict[str, dict[str, Any]]:
    out = {}
    for stored in BATTERIES.rows(tx):
        row = {"sequence": stored["sequence"], "epoch": stored["epoch"], "low": stored["low"],
               "reported_at": _seconds(stored["reported_at"]), "policy": stored["policy"],
               "last_low_at": _seconds(stored["last_low_at"])}
        if stored["pending_incident"]:
            row["pending"] = stored["pending_incident"]
        out[stored["device"]] = row
    return out


def put_battery(tx: Any, device: str, row: dict[str, Any]) -> None:
    BATTERIES.put(tx, {"device": device, "epoch": row["epoch"], "sequence": row["sequence"], "low": row["low"],
                       "reported_at": _time(row["reported_at"]), "last_low_at": _time(row["last_low_at"]),
                       "policy": row["policy"], "pending_incident": row.get("pending")})


def _session(stored: dict[str, Any]) -> dict[str, Any]:
    stored["spool_ids"] = list(stored["spool_ids"])
    for key in ("started_at", "ended_at"):
        stored[key] = _iso(stored[key])
    return {key: stored[key] for key in _SESSION_KEYS if key != "dryer_location" or stored[key] is not None}


def sessions(tx: Any, where: Scope) -> dict[str, dict[str, Any]]:
    """`{session id: record}`, oldest first."""
    rows = DRYING.rows(tx, {"scope": where.scope, "authority": where.authority}, order=("started_at", "id"))
    return {row["id"]: _session(row) for row in rows}


def add_session(tx: Any, where: Scope, record: dict[str, Any]) -> None:
    DRYING.add(tx, {**record, "scope": where.scope, "authority": where.authority})


def end_session(tx: Any, where: Scope, record: dict[str, Any]) -> None:
    DRYING.change(tx, {"scope": where.scope, "authority": where.authority, "id": record["id"]},
                  {key: record[key] for key in ("state", "ended_at", "duration_seconds", "outcome")})


def policy(tx: Any, where: Scope) -> dict[str, Any] | None:
    row = POLICIES.get(tx, where.scope, where.authority)
    return None if row is None else row["document"]


def save_policy(tx: Any, where: Scope, document: dict[str, Any], *, expect: int) -> bool:
    """Store the document over revision `expect` (0: nothing stored yet). False when someone else saved first."""
    key = {"scope": where.scope, "authority": where.authority}
    values = {"revision": document["revision"], "document": document}
    if expect:
        return POLICIES.change(tx, {**key, "revision": expect}, values) == 1
    if POLICIES.get(tx, where.scope, where.authority) is not None:
        return False
    POLICIES.add(tx, {**key, **values})
    return True
