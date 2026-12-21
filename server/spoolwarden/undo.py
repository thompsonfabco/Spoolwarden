"""Event undo rules and execution (the design, Hub page Stage 13 )."""
from __future__ import annotations

from spoolwarden.inventory_port import inventory_provider

import json
import math
from datetime import datetime, timedelta, timezone

from . import event_sink, events, inventory, tags
from .alerts_api import say

UNDOABLE_KINDS: frozenset[str] = frozenset({
    "spool.weighed",
    "spool.moved",
    "spool.emptied",
    "spool.opened",
    "spool.loaded",
    "spool.unloaded",
    "spool.returned",
    "slot.cleared",
})

UNDO_WINDOW = timedelta(days=7)
LOAD_UNLOAD_NOTE = say("undo_load_note")
WHY_NOT = ("changed_since", "too_old", "already_undone", "not_undoable")
TAG_PENDING = "tag_save_pending"  # an unfinished save of a new spool has the tag the undo would give back
TAG_TAKEN = "tag_taken"  # another spool has that tag now


class EventNotFound(LookupError):
    """No event with this id exists in the store."""


class UndoError(Exception):
    """The event cannot be undone; `.code` is one of the `why_not` values, TAG_PENDING or TAG_TAKEN."""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        self.message = message or say(f"undo_why_{code}" if code in (*WHY_NOT, TAG_PENDING, TAG_TAKEN) else "undo_why_not_undoable")
        super().__init__(self.message)


def _utc(now: datetime | None = None) -> datetime:
    from . import iso_time
    return iso_time.utc_now(now)


def _parse_iso(ts: str) -> datetime:
    from . import iso_time
    dt = iso_time.parse_utc(ts)
    if dt is None:
        raise ValueError(f"Invalid isoformat string: {ts!r}")
    return dt


def _slots_of(ev: dict) -> set[str]:
    """The printer slots an event is about, each as the slot's location ("<printer> - <label>"), so slot A1 of one
    printer is not slot A1 of another; the bare label only when the event has no location for it."""
    d = ev.get("data") or {}
    out: set[str] = set()
    for label, loc in (("before_slot", "before_location"), ("after_slot", "after_location"), ("slot", "before_location")):
        if d.get(label):
            out.add(d.get(loc) or d[label])
    return out


def _home(data: dict, after_loc: str) -> str:
    """The home the spool had before the unload, return or clear: the event's `before_home` ("" for a spool that came
    from no place); an event written before it was recorded took the place it went to as the home."""
    return data["before_home"] if "before_home" in data else after_loc


def _location(data: dict, side: str) -> str | None:
    """The location before or after a change; a side the event left out was empty when the other side is given
    (the store drops an empty value), None when the event holds neither (it cannot be put back)."""
    if f"{side}_location" in data:
        return data[f"{side}_location"]
    return "" if ("before_location" in data or "after_location" in data) else None


def _grams(data: dict) -> float | None:
    try:
        value = data["before_grams"]
        grams = float(value)
        return grams if not isinstance(value, bool) and math.isfinite(grams) and grams >= 0 else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _restorable(ev: dict) -> bool:
    """Whether the event holds what undoing it must put back (events from before this version, or handed over
    without before-values, do not)."""
    kind, data = ev["kind"], ev.get("data") or {}
    if kind in ("spool.weighed", "spool.emptied"):
        return _grams(data) is not None
    if kind in ("spool.moved", "spool.loaded", "spool.unloaded", "spool.returned", "slot.cleared"):
        return _location(data, "before") is not None
    if kind == "spool.opened":
        return any(k in data for k in ("before_location", "before_grams", "before_tag", "before_first_used",
                                       "before_comment"))
    return True


def _matches_current_spool(ev: dict, cur: dict) -> bool:
    from .inventory_identity import observation
    d = ev.get("data") or {}
    observed = observation(cur)
    if observed or "inventory_authority" in d or "spool_registered" in d:
        if not observed or d.get("inventory_authority") != observed.get("inventory_authority"):
            return False
        if "spool_registered" in d and d["spool_registered"] != observed.get("spool_registered"):
            return False
    if "after_location" in d and (cur.get("location") or "") != d["after_location"]:
        return False
    if "after_grams" in d and d["after_grams"] != "":
        try:
            value = cur.get("remaining_weight")
            cur_g, expected = float(value), float(d["after_grams"])
            if (isinstance(value, bool) or isinstance(d["after_grams"], bool) or
                    not math.isfinite(cur_g) or not math.isfinite(expected) or min(cur_g, expected) < 0 or
                    round(cur_g, 1) != round(expected, 1)):
                return False
        except (TypeError, ValueError, OverflowError):
            return False
    if "after_tag" in d and (tags.stored(cur) or "") != d["after_tag"]:
        return False
    if ev["kind"] == "spool.emptied" and not cur.get("archived"):
        return False
    return True


def evaluate(ev: dict, *, all_evs: list[dict] | None = None, undone_ids: set[int] | None = None,
             now: datetime | None = None, sm=None) -> dict:
    """Compute `{possible, until?, why_not?}` for one event."""
    if ev.get("kind") not in UNDOABLE_KINDS or ev.get("undo_of") is not None:
        return {"possible": False, "why_not": "not_undoable"}
    data = ev.get("data") or {}
    subject = ev.get("subject") or {}
    if ev["kind"] == "slot.cleared" and not (subject.get("type") == "spool" and subject.get("id")):
        return {"possible": False, "why_not": "not_undoable"}       # an empty slot cleared has no spool to put back
    if not _restorable(ev):
        return {"possible": False, "why_not": "not_undoable"}

    if undone_ids is None and all_evs is not None:
        undone_ids = {e["undo_of"] for e in all_evs if e.get("undo_of") is not None}
    if undone_ids and ev["id"] in undone_ids:
        return {"possible": False, "why_not": "already_undone"}

    now_dt = _utc(now)
    ev_dt = _parse_iso(ev["at"])
    until_dt = ev_dt + UNDO_WINDOW
    if now_dt > until_dt:
        return {"possible": False, "why_not": "too_old"}

    subj = ev.get("subject") or {}
    sid = subj.get("id") if subj.get("type") == "spool" else ""
    my_slots = _slots_of(ev)

    if all_evs is not None:
        for later in all_evs:
            if later["id"] <= ev["id"] or later.get("kind") not in UNDOABLE_KINDS:
                continue
            lsubj = later.get("subject") or {}
            if sid and lsubj.get("type") == "spool" and lsubj.get("id") == sid:
                return {"possible": False, "why_not": "changed_since"}
            if my_slots and (my_slots & _slots_of(later)):
                return {"possible": False, "why_not": "changed_since"}

    if sm is not None and sid:
        try:
            cur = inventory_provider(sm).get_spool(sid)
        except Exception:  # noqa: BLE001
            cur = None
        if not isinstance(cur, dict) or not _matches_current_spool(ev, cur):
            return {"possible": False, "why_not": "changed_since"}

    return {"possible": True, "until": until_dt.strftime("%Y-%m-%dT%H:%M:%SZ")}


def enrich(evs: list[dict], *, all_evs: list[dict] | None = None,
           now: datetime | None = None, sm=None) -> list[dict]:
    """Attach `undone` and `undo` to each event dict in `evs`."""
    if all_evs is None:
        st = events.store()
        if isinstance(st, events.PgEventStore):
            all_evs = st.all_events(kinds=tuple(sorted(UNDOABLE_KINDS)))
        else:
            all_evs = st.all_events()
    undone_ids = {e["undo_of"] for e in all_evs if e.get("undo_of") is not None}
    for ev in evs:
        ev["undone"] = ev["id"] in undone_ids
        ev["undo"] = evaluate(ev, all_evs=all_evs, undone_ids=undone_ids, now=now, sm=sm)
    return evs


def _undo_view(st, eid: int) -> tuple[dict | None, list[dict], bool]:
    """The event `eid` and the events its undo is checked against, and whether the store read only part of them (a
    bounded read: PgEventStore.undo_window). The file store reads its kept month files."""
    window = getattr(st, "undo_window", None)
    if window is not None:
        return window(eid)
    all_evs = st.all_events()
    return next((e for e in all_evs if e["id"] == eid), None), all_evs, False


def undo_event(event_id: int, sm, *, store=None, now: datetime | None = None, actor=None) -> dict:
    """Undo event `event_id` in Spoolman `sm` and record the compensating event in `store`."""
    st = store if store is not None else events.store()
    try:
        eid = int(event_id)
    except (TypeError, ValueError):
        raise EventNotFound(say("undo_no_event", id=event_id)) from None
    ev, _later, _partial = _undo_view(st, eid)
    if ev is None:
        raise EventNotFound(say("undo_no_event", id=event_id))

    from . import inventory                                 # the lock every spool change takes
    with inventory._LOCK:                                   # check and change as one step: two undos, or an undo
        ev, all_evs, partial = _undo_view(st, eid)          # and a change, cannot both pass the check
        if ev is None:
            raise EventNotFound(say("undo_no_event", id=event_id))
        res = evaluate(ev, all_evs=all_evs, now=now)
        if res["possible"] and partial:                     # more later changes than one read holds: not guessed
            res = {"possible": False, "why_not": "changed_since"}
        if not res["possible"]:
            raise UndoError(res["why_not"])
        out = _apply(ev, sm, st, now, actor)
    if out["event"]["kind"] in ("spool.weighed", "spool.emptied"):
        event_sink.weight_changed(sm)                       # the running-low state need not wait for its loop
    return out


def _refuse_taken_tags(sm, spool_id, data: dict) -> None:
    """Nothing is undone when a tag that the undo would put on a spool is on another one than `spool_id` now, or while an
    unfinished save still has to link it."""
    from .inventory import save_records, spoolman_client
    back = {tags.canonical(uid) for uid in (data.get("before_tag"), data.get("after_tag") if data.get("took_tag_from") else "") if uid}
    if back and any(tags.canonical(tags.stored(s) or "") in back and str(s["id"]) != str(spool_id) for s in spoolman_client._all_spools(sm)):
        raise UndoError(TAG_TAKEN)
    if any(save_records.holder(sm, uid) is not None for uid in back):
        raise UndoError(TAG_PENDING)


def _apply(ev: dict, sm, st, now, actor) -> dict:
    kind = ev["kind"]
    subj = ev["subject"]
    sid = subj["id"]
    data = ev.get("data") or {}
    cur = inventory_provider(sm).get_spool(sid)
    if not isinstance(cur, dict) or not _matches_current_spool(ev, cur):
        raise UndoError("changed_since")
    patch: dict = {}
    from .inventory_identity import observation
    new_data: dict = {"spool": str(sid), **observation(cur)}
    before_loc = _location(data, "before")

    if kind == "spool.weighed":
        patch["remaining_weight"] = _grams(data)
        new_data.update(before_grams=data.get("after_grams"), after_grams=data["before_grams"])
    elif kind == "spool.moved":
        patch["location"] = before_loc
        new_data.update(before_location=data.get("after_location"), after_location=before_loc)
    elif kind == "spool.emptied":
        before_arch = str(data.get("before_archived", "false")).lower() in ("true", "1", "yes")
        patch["remaining_weight"] = _grams(data)
        patch["archived"] = before_arch
        new_data.update(before_grams=data.get("after_grams"), after_grams=data["before_grams"],
                        before_archived="true")
    elif kind == "spool.opened":
        if "before_location" in data:
            patch["location"] = data["before_location"]
            new_data.update(before_location=data.get("after_location"), after_location=data["before_location"])
        if "before_grams" in data and data["before_grams"] != "":
            patch["remaining_weight"] = float(data["before_grams"])
            new_data.update(before_grams=data.get("after_grams"), after_grams=data["before_grams"])
        if "before_first_used" in data:                    # opening set it, and dropped the sealed note
            patch["first_used"] = data["before_first_used"] or None
        if "before_comment" in data:
            patch["comment"] = data["before_comment"]
        if "before_tag" in data:
            patch["extra"] = {**(cur.get("extra") or {}), "nfc_id": json.dumps(data["before_tag"])}
            new_data.update(before_tag=data.get("after_tag"), after_tag=data["before_tag"])
    elif kind == "spool.loaded":
        patch = {"location": before_loc}
        if not data.get("before_slot"):                    # from a shelf: it has no earlier place to go back to
            patch["extra"] = {**(cur.get("extra") or {}), **inventory.prev_extra("")}
        new_data.update(before_location=data.get("after_location"), after_location=before_loc,
                        before_slot=data.get("after_slot", ""), after_slot=data.get("before_slot", ""))
    elif kind in ("spool.unloaded", "spool.returned"):
        after_loc = data.get("after_location", "")
        patch = {"location": before_loc,
                 "extra": {**(cur.get("extra") or {}), **inventory.prev_extra(_home(data, after_loc), data.get("before_since"))}}
        new_data.update(before_location=after_loc, after_location=before_loc,
                        before_slot=data.get("after_slot", ""), after_slot=data.get("before_slot", ""))
    elif kind == "slot.cleared":
        after_loc = data.get("after_location", "")
        patch = {"location": before_loc,
                 "extra": {**(cur.get("extra") or {}), **inventory.prev_extra(_home(data, after_loc), data.get("before_since"))}}
        new_data.update(slot=data.get("slot", ""), before_location=after_loc, after_location=before_loc)

    if kind == "spool.opened":
        _refuse_taken_tags(sm, sid, data)
    inventory_provider(sm).update_spool(sid, patch)
    if kind == "spool.opened":                              # a tag the link took from other spools goes back to them
        for other in (data.get("took_tag_from") or "").split(","):
            if other.strip().isdigit() and data.get("after_tag"):
                o = inventory_provider(sm).get_spool(other.strip())
                if not tags.stored(o):
                    inventory_provider(sm).update_spool(other.strip(),
                             {"extra": {**(o.get("extra") or {}), "nfc_id": json.dumps(data["after_tag"])}})
    new_ev = st.write(kind, subj, actor or event_sink.current_actor(), new_data, undo_of=ev["id"])
    new_ev["undone"] = False
    new_ev["undo"] = {"possible": False, "why_not": "not_undoable"}
    out: dict = {"undone": True, "event": new_ev}
    if kind in ("spool.loaded", "spool.unloaded", "spool.returned"):
        out["note"] = say("undo_load_note")
    return out
