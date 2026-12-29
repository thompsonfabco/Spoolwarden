"""Read-only spool passport and last-known-location projections."""
from __future__ import annotations

from datetime import datetime, timezone
import math
from urllib.parse import urlencode

from . import alerts_api, analytics, events, inventory
from .events.schema import PRUNE_FILE
from .secret_text import secrets

_LIFECYCLE = ("spool.added", "spool.opened", "spool.loaded", "spool.unloaded", "spool.moved",
              "spool.returned", "spool.weighed", "spool.emptied", "slot.cleared")  # Operational spool changes.
_MOVES = {"spool.loaded", "spool.unloaded", "spool.moved", "spool.returned", "slot.cleared"}  # Physical moves.
_USAGE_DAYS = 397  # Read the retained printer window of up to thirteen months.


def _iso(value):
    try:
        if isinstance(value, str):
            when = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if when.tzinfo is None:
                return None
        elif type(value) in (float, int) and math.isfinite(value):
            when = datetime.fromtimestamp(value, timezone.utc)
        else:
            return None
        return when.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError, OSError):
        return None


def locator(spool: dict, movement=None) -> dict:
    home, since = inventory.prev_entry(spool)
    location = spool.get("location") or None
    at = _iso(since) if location and inventory.checked_out(spool) else None
    source = "checkout" if at else "record"
    if movement and location and movement["location"] == location and (at is None or movement["at"] >= at):
        at, source = movement["at"], "event"
    return {"location": location, "home": home or None, "at": at,
            "confidence": "last_known" if location else "unknown", "source": source}


def _matches_record(data: dict, authority: str, spool: dict, at) -> bool:
    if data.get("inventory_authority") != authority or at is None:
        return False
    registered = spool.get("registered")
    if data.get("spool_registered") and data["spool_registered"] != registered:
        return False
    first = _iso(registered)
    if first and data.get("spool_registered") == registered and at[:19] == first[:19]:
        return True  # Exact birth evidence survives the journal clock's whole-second precision.
    return first is None or at >= first


def _number(value):
    try:
        value = float(value)
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) else None


def project(spool, authority, changes, usages, *, actors=False, removed_to=0, scoped=False) -> dict:
    """The passport of `spool`. Its coverage is "complete" only when the journal still holds the event that added this
    spool, no event after it was removed by age (`removed_to`: the highest removed event id), every older record can
    be linked, and the reader was not limited to some events (`scoped`)."""
    born = None  # id of the spool.added event of this very spool
    rows = {}
    ambiguous = False
    last_move = None
    reversed_usage = set()
    for ev in changes:
        kind, data = ev["kind"], ev.get("data") or {}
        subject = ev.get("subject") or {}
        if kind in ("usage.recorded", "usage.undone"):
            if str(data.get("spool")) != str(spool["id"]):
                continue
        elif kind not in _LIFECYCLE or (subject.get("type"), str(subject.get("id"))) != ("spool", str(spool["id"])):
            continue
        at = _iso(ev.get("at"))
        if not _matches_record(data, authority, spool, at):
            ambiguous = ambiguous or not data.get("inventory_authority")
            continue
        if kind == "spool.added" and spool.get("registered") and data.get("spool_registered") == spool["registered"]:
            born = ev["id"]
        if kind == "usage.undone":
            if (data.get("entry") and data.get("printer") and spool.get("registered")
                    and data.get("spool_registered") == spool["registered"]):
                reversed_usage.add(("usage", str(data["printer"]), str(data["entry"])))
            continue
        key = ("event", ev["id"])
        layer = "event"
        before, after = _number(data.get("before_grams")), _number(data.get("after_grams"))
        delta = after - before if before is not None and after is not None else None
        observed = None
        if kind == "usage.recorded":
            pid, entry = data.get("printer"), data.get("entry")
            if pid and entry:
                key = ("usage", str(pid), str(entry))
                if "workshop_occurrence" in ev:
                    key += (ev["workshop_occurrence"],)
            if ev.get("workshop_occurrence") is not None:
                at = _iso(ev["workshop_occurrence"])
            layer = "moonraker" if data.get("printer_job") else "printer"
            observed = _number(data.get("grams"))
            if layer != "moonraker" and observed is not None and not ev.get("undone"):
                delta = -observed
        title, text = map(secrets, alerts_api.words(ev))
        actor = (ev.get("actor") or {}).get("name") if actors else None
        link = "/setup/api/activity?" + urlencode({"subject": f"{subject['type']}:{subject['id']}",
                                                    "kinds": kind, "since": ev["id"] - 1, "limit": 1})
        rows[key] = {"id": f"event-{ev['id']}", "link": link, "at": at, "kind": kind, "source": layer,
                     "title": title, "text": text, "actor": secrets(actor) if isinstance(actor, str) else actor,
                     "mass_delta_g": delta, "observed_g": observed, "undone": bool(ev.get("undone"))}
        if kind in _LIFECYCLE and isinstance(data.get("after_location"), str):
            rows[key]["after_location"] = data["after_location"]
        if kind in _MOVES and not ev.get("undone") and (last_move is None or at >= last_move["at"]):
            last_move = {"at": at, "location": data.get("after_location")}
    for printer, name, entry in usages:
        if entry.get("spool_id") != spool["id"]:
            continue
        at = _iso(entry.get("ended") or entry.get("at"))
        if not _matches_record(entry, authority, spool, at):
            ambiguous = ambiguous or not entry.get("inventory_authority")
            continue
        eid = entry.get("id")
        if not eid:
            continue
        key = ("usage", str(printer), str(eid))
        if key in rows:
            rows[key]["undone"] |= bool(entry.get("undone"))
            continue
        grams = _number(entry.get("grams"))
        source = entry.get("source") or "printer"
        deducted = source != "moonraker" and not analytics._is_logged_only(entry)
        rows[key] = {"id": f"usage-{printer}-{eid}", "at": at, "kind": "usage.recorded", "source": source,
                     "title": name, "text": entry.get("file") or entry.get("job"), "actor": None,
                     "observed_g": grams, "mass_delta_g": -grams if grams is not None and deducted else None,
                     "undone": bool(entry.get("undone"))}
    for key in reversed_usage.intersection(rows):
        rows[key]["undone"] = True
        rows[key]["mass_delta_g"] = None
    timeline = sorted(rows.values(), key=lambda row: (row["at"], row["id"]))
    return {"authority": authority, "spool_id": spool["id"], "archived": bool(spool.get("archived")),
            "events": timeline, "earliest": timeline[0]["at"] if timeline else None,
            "coverage": "complete" if born is not None and born > removed_to and not ambiguous and not scoped else "partial",
            "unbound_history": ambiguous, "locator": locator(spool, last_move)}


def _pages(store, high, kinds, subject, audit, *, scoped=False):
    cursor = 0
    while cursor < high:
        page = store.read(cursor, 1000, kinds, subject=subject, activity=True, include_undo=True, audit=audit)
        rows = [event for event in page["events"] if event["id"] <= high]
        yield from store.workshop_rows(rows, audit, high, inventory=True) if scoped else rows
        if page["next"] <= cursor:
            break
        cursor = page["next"]


def read(spool, authority, audit, *, enterprise: bool, demo_mode: bool = False):
    from contextlib import nullcontext
    from itertools import chain
    from . import audit_read
    store = events.store()
    if enterprise and (not audit_read.caller_of(audit) or not isinstance(store, events.PgEventStore) or events._is_root()):
        raise PermissionError("Scoped inventory history is unavailable.")
    with store.workshop_access(audit, inventory=True, actors=audit.allowed) if enterprise else nullcontext():
        high = store.last_id()
        changes = chain(_pages(store, high, _LIFECYCLE, f"spool:{spool['id']}", audit, scoped=enterprise),
                        _pages(store, high, ("usage.recorded", "usage.undone"), "printer", audit, scoped=enterprise))
        # Local usage files have no caller-level resource scoping. Enterprise reads its scoped event projection.
        usages = [] if enterprise or demo_mode else analytics._collect_entries(_USAGE_DAYS, None, source_ids=True)
        note = None if enterprise else store.read_note(PRUNE_FILE)
        removed_to = max((int(e.get("id")) for e in (note.findall("removal") if note is not None else ())
                          if e.get("id", "").isdigit()), default=0)
        return project(spool, authority, changes, usages, actors=audit.allowed, removed_to=removed_to, scoped=enterprise)
