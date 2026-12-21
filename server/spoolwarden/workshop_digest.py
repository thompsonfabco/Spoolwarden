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
_MAX_SCHEDULES = 512  # schedules kept at most, every user's together
_SAVE_LOCK = "LOCK TABLE ops.digest_schedule IN SHARE ROW EXCLUSIVE MODE"  # one Settings save at a time (no advisory locks)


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
    """Every schedule in the file (HOME and LEGACY_SPLIT)."""
    datastore_mode.guard_store("O23", path())
    return operational_state.read(path(), {"version": 1, "users": {}})


def _write(state):
    """Replace the file's schedules in one step; the caller holds _LOCK."""
    datastore_mode.guard_store("O23", path())
    operational_state.write(path(), state)


def _change(owner, users, values, now, stored):
    """Apply a Settings save of `owner` to `users` (owner -> schedule), `stored` schedules being kept now; ValueError
    when it is refused."""
    cadence = values.get("cadence")
    if cadence == "off":
        users.pop(owner, None)
        return
    if cadence not in ("daily", "weekly"):
        raise ValueError("Choose a daily or weekly digest.")
    quiet = alert_delivery.schedule(values.get("quiet", {}))
    if owner not in users and stored >= _MAX_SCHEDULES:
        raise ValueError("Too many digest schedules.")
    prior = users.get(owner, {})
    if prior.get("cadence") != cadence or prior.get("quiet") != quiet:
        users[owner] = {"cadence": cadence, "quiet": quiet, "since": now}


def _settings_database(owner, values, now):
    """ENTERPRISE_PG: read, change and write this user's one row in one transaction (T05-3). Saves are one at a time
    (a table lock: the cap counts every row), and no other user's row is read into the change or written back."""
    if values is None:
        with moved_store.read() as tx:
            row = _SCHEDULES.get(tx, owner)
        return _spec(row) if row is not None else {"cadence": "off"}
    with moved_store.write() as tx:
        tx.cur.execute(_SAVE_LOCK)
        row = _SCHEDULES.get(tx, owner, lock=True)
        before = None if row is None else _spec(row)
        users = {} if before is None else {owner: before}
        tx.cur.execute("SELECT count(*) FROM ops.digest_schedule")
        _change(owner, users, values, now, int(tx.cur.fetchone()[0]))
        after = users.get(owner)
        if after is None and before is not None:
            _SCHEDULES.delete(tx, {"user_ref": owner})
        elif after is not None and after != before:
            _SCHEDULES.put(tx, _row(owner, after))
    return dict(after) if after is not None else {"cadence": "off"}


def settings(who, values=None, now=None):
    now = time.time() if now is None else now
    owner = hashlib.sha256(who.encode()).hexdigest()
    if moved_store.in_database("O23"):
        return _settings_database(owner, values, now)
    with _LOCK:
        state = _read()
        if state.get("version") != 1:
            raise ValueError("Unknown digest schedule version.")
        users = state["users"]
        if values is not None:
            _change(owner, users, values, now, len(users))
            _write(state)
        return dict(users.get(owner, {"cadence": "off"}))


def _due(spec, now):
    """(start, end) dates of the period that is due for `spec` at `now`; None when none is due."""
    quiet = spec["quiet"]
    if alert_delivery.quiet(quiet, now):
        return None
    zone = ZoneInfo(quiet["zone"])
    end = dt.datetime.fromtimestamp(now, zone).date()
    weekly = spec["cadence"] == "weekly"
    if weekly:
        end -= dt.timedelta(days=end.weekday())
    start = end - dt.timedelta(days=7 if weekly else 1)
    boundary = dt.datetime.combine(end, dt.time.min, zone)
    if boundary.timestamp() <= spec["since"] or (spec.get("period") or "") >= end.isoformat():
        return None
    return start, end


def _tick_database(now):
    """ENTERPRISE_PG: each due row gets its new period, row by row, in one transaction that holds the rows it read
    (FOR UPDATE). A Settings save made meanwhile waits for it, and only the period columns are written: no user's
    save is undone or put back (T05-3). The rows are read first without a lock, and the lock is taken only when one
    is due, so a look at a digest with nothing due waits for no one and holds no one up."""
    with moved_store.read() as tx:
        if not any(_due(_spec(row), now) is not None for row in _SCHEDULES.rows(tx)):
            return
    with moved_store.write() as tx:
        tx.cur.execute(_SAVE_LOCK)    # every writer of the table takes it first: no lock order to deadlock on
        tx.cur.execute("SELECT * FROM ops.digest_schedule ORDER BY user_ref FOR UPDATE")
        rows = forms.Records._rows(tx.cur)
        for row in rows:
            due = _due(_spec(row), now)
            if due is not None:
                _SCHEDULES.change(tx, {"user_ref": row["user_ref"]}, {"start_date": due[0], "period": due[1]})


def tick(now=None):
    if demo.is_on():
        return
    now = time.time() if now is None else now
    if moved_store.in_database("O23"):
        with _LOCK:
            _tick_database(now)
        return
    datastore_mode.guard_store("O23", path())
    if not path().exists():
        return
    with _LOCK:
        state = _read()
        changed = False
        for spec in state["users"].values():
            due = _due(spec, now)
            if due is None:
                continue
            spec.update(period=due[1].isoformat(), start=due[0].isoformat())
            changed = True
        if changed:
            _write(state)


def _publish(owner, spec):
    """Keep the inbox reference of the period `spec` shows, when it is still the live one. The reference, or the
    reply for a schedule changed meanwhile."""
    def decide(live):
        if not live or live.get("period") != spec.get("period") or live.get("quiet") != spec["quiet"]:
            return None, {"cadence": live["cadence"] if live else "off", "period": None}
        return hashlib.sha256(f'{owner}:hub:{spec["cadence"]}:{spec["quiet"]["zone"]}:{spec["period"]}'.encode()).hexdigest(), None

    if moved_store.in_database("O23"):    # the one row, read and changed in one transaction (T05-3)
        with moved_store.write() as tx:
            tx.cur.execute(_SAVE_LOCK)
            row = _SCHEDULES.get(tx, owner, lock=True)
            live = _spec(row) if row is not None else None
            ref, changed = decide(live)
            if ref is not None and live.get("inbox") != ref:
                _SCHEDULES.change(tx, {"user_ref": owner}, {"inbox_ref": ref})
        return ref, changed
    with _LOCK:
        state = _read()
        live = state["users"].get(owner)
        ref, changed = decide(live)
        if ref is not None and live.get("inbox") != ref:
            live["inbox"] = ref
            _write(state)
    return ref, changed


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
    ref, changed = _publish(hashlib.sha256(who.encode()).hexdigest(), spec)
    if changed is not None:
        return changed
    result["channel"] = "hub"
    result["id"] = ref
    return result
