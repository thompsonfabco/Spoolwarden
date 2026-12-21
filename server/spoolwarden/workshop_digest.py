"""Opt-in local workshop digests. Timers retain period identifiers, never account data."""
from __future__ import annotations

import datetime as dt
import hashlib
import threading
import time
from zoneinfo import ZoneInfo

from . import alert_delivery, alerts, analytics, config, datastore_mode, demo, events, moved_store, operating_report as reports, operational_state
from .enterprise.store.repos import forms

_LOCK = threading.Lock()  # Serialize maintenance checks and the Settings writer in the Hub.
_SCHEDULES = forms.Records("ops.digest_schedule", ("user_ref",), json_columns=("quiet",))  # one row for each user


def path():
    return demo.where(config.paths().state / "workshop-digests.json", "workshop-digests.json")


def _spec(row):
    spec = {"cadence": row["cadence"], "quiet": row["quiet"]}
    if row["since"] is not None:
        spec["since"] = row["since"].timestamp()
    for key, column in (("period", "period"), ("start", "start_date")):
        if row[column] is not None:
            spec[key] = row[column].isoformat()
    if row["inbox_ref"] is not None:
        spec["inbox"] = row["inbox_ref"]
    return spec


def _row(owner, spec):
    since, period, start = spec.get("since"), spec.get("period"), spec.get("start")
    return {"user_ref": owner, "cadence": spec["cadence"], "quiet": spec.get("quiet"),
            "since": None if since is None else dt.datetime.fromtimestamp(since, dt.timezone.utc),
            "period": None if period is None else dt.date.fromisoformat(period),
            "start_date": None if start is None else dt.date.fromisoformat(start), "inbox_ref": spec.get("inbox")}


def _read():
    """Every schedule, as the file holds them."""
    if moved_store.in_database("O23"):
        with moved_store.read() as tx:
            return {"version": 1, "users": {row["user_ref"]: _spec(row) for row in _SCHEDULES.rows(tx)}}
    datastore_mode.guard_store("O23", path())
    return operational_state.read(path(), {"version": 1, "users": {}})


def _write(state):
    """Replace the schedules in one step; the caller holds _LOCK."""
    if not moved_store.in_database("O23"):
        datastore_mode.guard_store("O23", path())
        operational_state.write(path(), state)
        return
    with moved_store.write() as tx:
        stored = {row["user_ref"]: _spec(row) for row in _SCHEDULES.rows(tx)}
        for owner, spec in state["users"].items():
            if stored.pop(owner, None) != spec:
                _SCHEDULES.put(tx, _row(owner, spec))
        for owner in stored:
            _SCHEDULES.delete(tx, {"user_ref": owner})


def settings(who, values=None, now=None):
    now = time.time() if now is None else now
    owner = hashlib.sha256(who.encode()).hexdigest()
    with _LOCK:
        state = _read()
        if state.get("version") != 1:
            raise ValueError("Unknown digest schedule version.")
        users = state["users"]
        if values is not None:
            cadence = values.get("cadence")
            if cadence == "off":
                users.pop(owner, None)
            else:
                if cadence not in ("daily", "weekly"):
                    raise ValueError("Choose a daily or weekly digest.")
                quiet = alert_delivery.schedule(values.get("quiet", {}))
                if owner not in users and len(users) >= 512:
                    raise ValueError("Too many digest schedules.")
                prior = users.get(owner, {})
                if prior.get("cadence") != cadence or prior.get("quiet") != quiet:
                    users[owner] = {"cadence": cadence, "quiet": quiet, "since": now}
            _write(state)
        return dict(users.get(owner, {"cadence": "off"}))


def tick(now=None):
    if demo.is_on():
        return
    if not moved_store.in_database("O23"):
        datastore_mode.guard_store("O23", path())
        if not path().exists():
            return
    now = time.time() if now is None else now
    with _LOCK:
        state = _read()
        changed = False
        for spec in state["users"].values():
            quiet = spec["quiet"]
            if alert_delivery.quiet(quiet, now):
                continue
            zone = ZoneInfo(quiet["zone"])
            end = dt.datetime.fromtimestamp(now, zone).date()
            weekly = spec["cadence"] == "weekly"
            if weekly:
                end -= dt.timedelta(days=end.weekday())
            start = end - dt.timedelta(days=7 if weekly else 1)
            boundary = dt.datetime.combine(end, dt.time.min, zone)
            if boundary.timestamp() <= spec["since"] or (spec.get("period") or "") >= end.isoformat():
                continue
            spec.update(period=end.isoformat(), start=start.isoformat())
            changed = True
        if changed:
            _write(state)


def scoped_events(start, end, decision):
    store = events.store()
    if decision is not None and (not reports.audit_read.caller_of(decision)
                                 or not isinstance(store, events.PgEventStore) or events._is_root()):
        raise PermissionError("The scoped event history is unavailable.")
    cursor, high = 0, store.last_id()
    while cursor < high:
        page = store.read(cursor, 1000, since_at=start, audit=decision)
        for row in page["events"]:
            when = reports._time(row)
            if row["id"] <= high and when is not None and start.timestamp() <= when < end.timestamp():
                if reports._public(row.get("data") or {}):
                    yield row
        if page["next"] <= cursor:
            break
        cursor = page["next"]


def view(who, decision, now=None):
    now = time.time() if now is None else now
    tick(now)
    spec = settings(who)
    result = {"cadence": spec["cadence"], "quiet": spec.get("quiet"), "period": spec.get("period")}
    if not spec.get("period") or alert_delivery.quiet(spec["quiet"], now):
        return result
    zone = ZoneInfo(spec["quiet"]["zone"])
    start, end = (dt.datetime.combine(dt.date.fromisoformat(spec[k]), dt.time.min, zone) for k in ("start", "period"))
    days = max(1, (now - start.timestamp()) / 86400 + 1)
    records = reports.visible_usage(start, end, None, decision, days) if decision is not None else analytics._collect_entries(days, None, source_ids=True)
    totals = reports.project(records, start, end, now)
    settings_alert = alerts.load()
    predicates = alerts.configured_predicates()
    failures = alert_count = 0
    for row in scoped_events(start, end, decision):
        failures += row["kind"] == "print.failed" and (row.get("data") or {}).get("reason") not in ("cancelled", "canceled", "cancel")
        alert_count += alerts.is_alert(row, settings_alert, hub=True, predicates=predicates)
    result["summary"] = {"start": start.date().isoformat(), "end": end.date().isoformat(), "prints": totals["identified"],
                         "grams": reports.formatted(totals["grams"]) if totals["grams"] is not None else None,
                         "known_mass": totals["known_mass"], "lines": totals["lines"], "unpriced": totals["unpriced"],
                         "costs": {code: reports.formatted(v) for code, v in totals["costs"].items()},
                         "failures": failures, "alerts": alert_count}
    # Publish a durable inbox reference only after this recipient's authorized projection succeeded.
    # Reopening the same card reprojects live permissions without creating another inbox entry.
    with _LOCK:
        state = _read()
        owner = hashlib.sha256(who.encode()).hexdigest()
        live = state["users"].get(owner)
        if not live or live.get("period") != spec.get("period") or live.get("quiet") != spec["quiet"]:
            return {"cadence": live["cadence"] if live else "off", "period": None}
        ref = hashlib.sha256(f'{owner}:hub:{spec["cadence"]}:{spec["quiet"]["zone"]}:{spec["period"]}'.encode()).hexdigest()
        if live.get("inbox") != ref:
            live["inbox"] = ref
            _write(state)
        result["channel"] = "hub"
        result["id"] = ref
    return result
