"""Material readiness uses actual controller or tag reports for one selected printer."""
from __future__ import annotations

from collections import defaultdict

from .. import demo, elapsed, tags
from ..bridge import registry

MAX_AGE = 30  # Freshness bound in seconds for direct slot reports.


def choices(dispatcher):
    if dispatcher is None or demo.is_on():
        return {}
    return {pid: p for pid, p in registry.peek().items() if p.configured and p.family in ("bambu", "klipper")
            and callable(getattr(dispatcher, "provider_for", None)) and dispatcher.provider_for(p.family) is not None}


def read(dispatcher, pid, cfg, all_spools, visible):
    printer = choices(dispatcher).get(pid) if isinstance(pid, str) else None
    if not printer:
        return {}, "unknown"
    provider = dispatcher.provider_for(printer.family)
    observe = getattr(provider, "readiness_slots", None)
    if not callable(observe):
        return {}, "unknown"
    tag_ids = defaultdict(list)
    for spool in all_spools:
        raw = tags.stored(spool)
        if raw:
            try:
                tag_ids[tags.normalize_uid(raw)].append(spool["id"])
            except ValueError:
                continue
    started = elapsed.seconds()
    try:
        rows = observe(pid, cfg["spoolman_url"])
    except Exception:  # A failed provider read cannot authorize a slot; no private transport errors cross the route.
        return {}, "unknown"
    if not isinstance(rows, list) or elapsed.seconds()-started > MAX_AGE or len(rows) > 128:
        return {}, "unknown"
    assignments = defaultdict(set)
    labels = defaultdict(set)
    for row in rows:
        if not isinstance(row, dict):
            return {}, "unknown"
        label, sid, at = row.get("label"), row.get("spool_id"), row.get("observed")
        if not isinstance(label, str) or not label.strip() or len(label) > 64 or type(at) not in (float, int) or not 0 <= elapsed.seconds()-at <= MAX_AGE:
            return {}, "unknown"
        if printer.family == "bambu":
            tag = row.get("tag")
            if not isinstance(tag, str):
                continue
            try:
                uid = tags.normalize_uid(tag)
                if all(byte == "0" for byte in uid.split(":")):
                    continue
                ids = tag_ids[uid]
            except ValueError:
                continue
            sid = ids[0] if len(ids) == 1 else None
        if type(sid) is int and sid > 0:
            assignments[sid].add(label)
            labels[label].add(sid)
    allowed = {s["id"] for s in visible}
    return {sid: next(iter(slots)) for sid, slots in assignments.items() if sid in allowed and len(slots) == 1
            and len(labels[next(iter(slots))]) == 1}, "reported"
