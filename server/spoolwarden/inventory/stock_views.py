"""History-bounded stock age, recent actual usage and recorded filament colors."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re

from .. import analytics, audit_read, events, spool_passport
from .queries import state_of


def recent_uses(spools, authority, *, decision=None, demo=False, now=None):
    """Return only observable operations belonging to the current stock generation."""
    now = now or datetime.now(timezone.utc)
    earliest = spool_passport._iso((now - timedelta(days=397)).timestamp())
    upper = spool_passport._iso(now.timestamp())
    by_id = {sp["id"]: sp for sp in spools}
    latest = {}
    def include(sid, at, record):
        spool = by_id.get(sid)
        when = spool_passport._iso(at)
        if spool and when and earliest <= when <= upper and spool_passport._matches_record(record, authority, spool, when):
            latest[sid] = max(latest.get(sid, ""), when)
    if decision is not None:
        store = events.store()
        if not audit_read.caller_of(decision) or not isinstance(store, events.PgEventStore) or events._is_root():
            raise PermissionError("Caller-scoped usage history unavailable.")
        with store.workshop_access(decision, inventory=True):
            recorded, reversed_entries = {}, set()
            kinds = ("usage.recorded", "usage.undone")
            for ev in spool_passport._pages(store, store.last_id(), kinds, "printer", decision, scoped=True):
                data = ev.get("data") or {}
                try:
                    sid = int(data.get("spool"))
                except (ValueError, TypeError):
                    continue
                spool = by_id.get(sid)
                printer, entry = data.get("printer"), data.get("entry")
                subject = ev.get("subject") or {}
                if (not spool or not spool.get("registered") or data.get("spool_registered") != spool["registered"]
                        or data.get("inventory_authority") != authority or not printer or not entry
                        or subject.get("type") != "printer" or subject.get("id") != printer):
                    continue
                key = (sid, printer, entry)
                if "workshop_occurrence" in ev:
                    if ev.get("undone"):
                        continue
                    key += (ev["workshop_occurrence"],)
                if ev["kind"] == "usage.undone" or ev.get("undone"):
                    if spool_passport._matches_record(data, authority, spool, spool_passport._iso(ev.get("at"))):
                        reversed_entries.add(key)
                    continue
                if not (spool_passport._number(data.get("grams")) or 0) > 0:
                    continue
                ended = data.get("ended")
                when = spool_passport._iso(ended) or spool_passport._iso(spool_passport._number(ended))
                if when and spool_passport._matches_record(data, authority, spool, when):
                    # Replayed copies must agree on the occurrence of this transaction.
                    recorded[key] = when if recorded.get(key, when) == when else None
            for key, when in recorded.items():
                if when and key not in reversed_entries and earliest <= when <= upper:
                    sid = key[0]
                    latest[sid] = max(latest.get(sid, ""), when)
    elif not demo:
        for _, _, row in analytics._collect_entries(397, None, source_ids=True):
            if row.get("undone") or row.get("error") or not (spool_passport._number(row.get("grams")) or 0) > 0:
                continue
            include(row.get("spool_id"), row.get("ended") or row.get("at"), row)
    return latest, earliest


def stock_history(spools, uses, earliest, *, days, excluded=(), now=None, scoped=False):
    if type(days) is not int or not 1 <= days <= 3650:
        raise ValueError("Choose an inactivity interval from 1 to 3650 days.")
    if not isinstance(excluded, (list, tuple)) or any(type(i) is not int or i <= 0 for i in excluded):
        raise ValueError("Choose current product IDs to exclude.")
    now = now or datetime.now(timezone.utc)
    recent, ages = {}, []
    for sp in spools:
        fid = (sp.get("filament") or {}).get("id")
        if type(fid) is not int:
            continue
        sid = sp["id"]
        at = uses.get(sid)
        if at:
            recent[fid] = max(recent.get(fid, ""), at)
        if state_of(sp) == "empty" or fid in excluded:
            continue
        added = spool_passport._iso(sp.get("registered"))
        sealed = state_of(sp) == "sealed"
        # A scoped user must never infer another user's usage from a global inventory timestamp.
        recorded = None if scoped else spool_passport._iso(sp.get("last_used"))
        used = max(filter(None, [at, recorded]), default=None)
        never = sealed and not sp.get("first_used") and sp.get("used_weight") == 0 and not used
        anchor = used or added
        age = (now.date() - datetime.fromisoformat(anchor).date()).days if anchor else None
        known = age is not None and age >= 0
        source = "usage" if used else "never_used" if never else "intake" if added else "unknown"
        status = "recent" if known and age < days else "idle" if known and (used or never) and not scoped else "unknown"
        ages.append({"id": sid, "filament_id": fid, "source": source, "status": status, "sealed": sealed,
                     "at": anchor, "days": age, "before_retention": bool(anchor and anchor < earliest)})
    return {"history_since": earliest, "basis": "retained_observations", "age": ages,
            "recent": [{"filament_id": fid, "at": at} for fid, at in sorted(recent.items(), key=lambda e: (-datetime.fromisoformat(e[1]).timestamp(), e[0]))]}


def _extra(f, key):
    val = (f.get("extra") or {}).get(key)
    if not isinstance(val, str):
        return None
    try:
        val = json.loads(val)
    except ValueError:
        pass
    return val if isinstance(val, str) else None


def palette(spools, filters):
    def clean(value):
        text = value.lstrip("#").upper() if isinstance(value, str) else ""
        return text if re.fullmatch("[A-F0-9]{6}(?:[A-F0-9]{2})?", text) else None
    groups = {}
    for sp in spools:
        if state_of(sp) == "empty":
            continue
        f = sp.get("filament") or {}
        attrs = {"material": f.get("material"), "finish": f.get("finish") or _extra(f, "finish"), "location": sp.get("location")}
        if any(filters.get(k) and (attrs[k] or "").casefold() != str(filters[k]).casefold() for k in attrs):
            continue
        raw = f.get("multi_color_hexes")
        if isinstance(raw, str):
            raw = raw.split(",")
        colors = tuple(clean(c) for c in raw) if isinstance(raw, list) and raw else (clean(f.get("color_hex")),)
        mode = f.get("multi_color_direction") if len(colors) > 1 else None
        key = (colors, mode)
        row = groups.setdefault(key, {"colors": list(colors), "direction": mode, "spools": []})
        row["spools"].append({"id": sp["id"], "name": f.get("name"), **attrs})
    return list(groups.values())
