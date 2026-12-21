"""Delivery decisions for one authorized recipient and one notification channel."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


MAX_KEYS = 256  # Recent fingerprints kept per recipient; no event payloads are stored.
CLOCK = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d\Z")  # Local wall-clock minute accepted by the schedule.


def schedule(values):
    """Validate the complete schedule before replacing an earlier preference."""
    if not isinstance(values, dict):
        raise ValueError("Expected quiet-hours settings.")
    start, end = values.get("start", "22:00"), values.get("end", "07:00")
    if not all(isinstance(s, str) and CLOCK.fullmatch(s) for s in (start, end)) or start == end:
        raise ValueError("Choose different start and end times in HH:MM format.")
    zone = values.get("zone", "UTC")
    if not isinstance(zone, str) or len(zone) > 100:
        raise ValueError("Choose an IANA time zone.")
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Choose an available IANA time zone.") from None
    out = {"start": start, "end": end, "zone": zone}
    for field in ("enabled", "urgent", "digest"):
        value = values.get(field, False)
        if type(value) is not bool:
            raise ValueError(f"{field} must be on or off.")
        out[field] = value
    return out


def quiet(policy, now):
    if not policy.get("enabled"):
        return False
    local = datetime.fromtimestamp(now, ZoneInfo(policy["zone"])).strftime("%H:%M")
    start, end = policy["start"], policy["end"]
    return start <= local < end if start < end else local >= start or local < end


def eligible(state, event, now):
    """Update the bounded recipient journal. Event IDs are only compared within a fingerprint."""
    cond = event.get("condition") or {}
    key = cond.get("key")
    ref = "c:" + key if key else "e:" + str(event["id"])
    entries = state.setdefault("entries", {})
    previous = entries.get(ref, {})
    pending_clear = previous.get("pending_clear", -1)
    clearing = bool(key and cond.get("state") == "cleared")
    if pending_clear >= 0 and not clearing:
        if event["id"] <= pending_clear:
            return False
        previous = {}  # A newly observed incident can raise even if the previous quiet replacement failed.
    if (clearing and event["id"] < pending_clear) or previous.get("id", -1) >= event["id"]:
        return False
    if key and cond.get("state") == "cleared":
        sent = previous.get("sent", False)
        entries.pop(ref, None)
        entries[ref] = {"id": event["id"], "cleared": True}
        while len(entries) > MAX_KEYS:
            entries.pop(next(iter(entries)))
        return bool(sent)
    if event.get("alert") is not True:
        return False
    severity = event.get("severity")
    ranks = {"bad": 2, "warn": 1}
    escalation = ranks.get(severity, 0) > ranks.get(previous.get("severity"), 0)
    until = previous.get("until", 0)
    snoozed = previous.get("ack") or until > now
    expired = bool(until and until <= now)
    duplicate = bool(previous and not expired and previous.get("severity") == severity and not previous.get("deferred"))
    policy = state.get("schedule", {})
    in_quiet = quiet(policy, now) and not (severity == "bad" and policy.get("urgent"))
    due = not duplicate and (not snoozed or escalation)
    deliver = due and not in_quiet
    entries.pop(ref, None)
    entries[ref] = {"id": event["id"], "severity": severity, "sent": deliver or previous.get("sent", False)}
    if due and in_quiet:
        if policy.get("digest"):
            state["pending"] = min(9999, state.get("pending", 0) + 1)
        elif key:
            # An earlier severity may have been sent. Allow the next repeat of this one after quiet hours.
            entries[ref]["deferred"] = True
    if snoozed and not escalation:
        entries[ref].update(until=until, ack=bool(previous.get("ack")))
    while len(entries) > MAX_KEYS:
        entries.pop(next(iter(entries)))
    return deliver


def change(state, values, now):
    if "schedule" in values:
        state["schedule"] = schedule(values["schedule"])
        if not state["schedule"]["digest"]:
            state.pop("pending", None)
    if "action" in values:
        ref = values.get("fingerprint")
        if not isinstance(ref, str) or ref not in state.get("entries", {}) or state["entries"][ref].get("cleared"):
            raise ValueError("That notification is no longer available.")
        action = values["action"]
        if action not in ("ack", "snooze", "resume"):
            raise ValueError("Unknown notification action.")
        entry = state["entries"][ref]
        entry.update(ack=action == "ack", until=now + 3600 if action == "snooze" else 0)
        if action == "resume":
            entry.pop("severity", None)


def hub_schedule(user_id, values=None):
    """Store a signed-in user's Hub schedule independently of device/push preferences."""
    from . import config, datastore_mode, demo, events, moved_store
    ref = hashlib.sha256(user_id.encode()).hexdigest()
    if moved_store.in_database("O15"):
        return _database_schedule(ref, values)
    name = f"alert-schedule-{ref}.json"
    path = demo.where(config.paths().state / name, name)
    datastore_mode.guard_store("O15", path)
    if values is None:
        try:
            saved = json.loads(events._read_bytes(path))
        except FileNotFoundError:
            return schedule({})
        if saved.get("version") != 1:
            raise ValueError("Unknown alert schedule version.")
        return schedule(saved["schedule"])
    checked = schedule(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    events.EventStore()._atomic(path, json.dumps({"version": 1, "schedule": checked}).encode())
    return checked


def _database_schedule(ref, values):
    """`hub_schedule` on `monitoring.alert_schedule`."""
    from . import moved_store
    from .enterprise.store.repos import forms
    table = forms.Records("monitoring.alert_schedule", ("user_ref",), json_columns=("schedule",))
    if values is None:
        with moved_store.read() as tx:
            row = table.get(tx, ref)
        return schedule({} if row is None else row["schedule"])
    checked = schedule(values)
    with moved_store.write() as tx:
        table.put(tx, {"user_ref": ref, "schedule": checked})
    return checked
