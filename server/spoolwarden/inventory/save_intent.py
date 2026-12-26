"""The Weigh Station's save in the Enterprise database: one new spool and its tag, once, however often it is asked.

Responsibility: the order of that save and what a repeated one is answered. The inventory stores the spool and the pending
tag (`inventory.save_intent`) in one transaction; this module links the tag and settles the intent. A missing link is
finished by the same station sending the same save, or by the Hub's keeper from the stored row (`recover`). Every other
sender's save, and every save in the other modes, is `save_replay`'s."""
from __future__ import annotations

import datetime
import json
import logging
import threading

from .. import config, datastore_mode, demo, event_sink, intake_history, save_identity, spool_reuse, tags
from ..inventory_client import InventoryError
from ..inventory_identity import client_authority
from . import mutations, save_records as records, save_replay
from .mutations import _LOCK, AddFailed, AddResult, TagConflict, TagReserved, _record_lines
from .provider import inventory_provider

log = logging.getLogger(__name__)  # this module's logger
LEFT_OVER_S = 300  # a tag still pending this long after its spool was made: the save did not finish
LINKED = "linked"  # what `give_up` answers when the save ended with its tag linked



class Unwritten(Exception):
    """The history or activity of a save cannot be written now, so the save is not given up."""


_SETTLE = threading.Lock()  # one settling of an intent at a time: a request's or the keeper's; taken before _LOCK


def carried(sm, scope: str, save_id: str) -> bool:
    """Whether this save was finished before the move to PostgreSQL: `save` answers it from the row of the conversion."""
    key = records.key_of(scope, save_identity.save_id(save_id))
    save_replay._require_marks(sm)
    try:
        return inventory_provider(sm).save_intent(producer=records.IMPORTED, save_id=key) is not None
    except InventoryError as e:
        raise save_replay.SaveUnavailable(reason=save_replay._reason(e)) from e


def _inventory():
    """The built-in inventory where intents can be (the Enterprise database, not the demo), else None."""
    if datastore_mode.read_mode().mode != datastore_mode.ENTERPRISE_PG or demo.is_on():
        return None
    from ..inventory_backends import configured_client
    sm = configured_client(config.load())
    return sm if getattr(sm, "inventory_backend_key", None) == "native" else None


def left_over(sm=None) -> list[dict]:
    """The station saves that did not finish, their tag still reserved: {number, producer, save_id, spool_id,
    pending_uid, at, linked}; `linked`: the tag is on the spool, so only the history or activity is missing. [] where
    there can be none; an inventory that does not answer raises."""
    sm = sm if sm is not None else _inventory()
    if sm is None:
        return []
    return [{**found, "number": records.key_of(found["producer"], found["save_id"])[:records.SHOWN],
             "linked": _has_tag(sm, found)}
            for found in inventory_provider(sm).left_over_intents(LEFT_OVER_S)]


def _has_tag(sm, found: dict) -> bool:
    """Whether the spool of a left-over save carries its tag."""
    try:
        spool = inventory_provider(sm).get_spool(found["spool_id"])
    except InventoryError as e:
        if e.status == 404:
            return False
        raise
    return tags.holds(spool, found["pending_uid"])


def give_up(number: str, sm=None) -> bool | str:
    """End the left-over save `number`, as a person asks: the spool stays, the tag is free, and a later resend of the
    save is answered that its tag is not linked. Its history and `spool.added` are written first; `Unwritten` when they
    cannot be, and the save stays. A tag that another process linked meanwhile stays linked, and the answer is `LINKED`.
    False: there is no such save."""
    sm = sm if sm is not None else _inventory()
    if sm is None:
        return False
    with _SETTLE:
        found = next((x for x in left_over(sm) if x["number"] == number), None)
        if found is None:
            return False
        scope, save_id = found["producer"], found["save_id"]
        intent = _find(sm, scope, save_id)
        if intent is None or intent["link_state"] != "pending":
            return False
        spool = _spool_of(sm, intent)
        if spool is not None:           # a spool that is gone has nothing to report
            tag = intent["pending_uid"] if tags.holds(spool, intent["pending_uid"]) else None
            if not _report(sm, intent, scope, save_id, AddResult(), _from_row(tag), None):
                raise Unwritten()
        inventory_provider(sm).end_save_intent(scope, save_id, "conflict")     # "linked" when the spool has the tag
        linked = _find(sm, scope, save_id)["link_state"] == "linked"
    log.warning("the save of spool %s is given up, its tag %s", found["spool_id"], "linked" if linked else "free")
    return LINKED if linked else True


def save(sm, items: list[dict], rules: dict, uid: str | None, *, save_id: str, scope: str, keep_sealed: bool = False,
         history: dict, tag_check=None) -> AddResult:
    """Add the station's spool and link its tag, at most once for this id of this station. 409 `TagReserved` while another
    save waits for the tag; `tag_refused` when the spool is there and its tag cannot be linked. A save of any sender that
    was finished before the move to PostgreSQL is answered as before it, and nothing is written."""
    station = scope.startswith("station:") and uid is not None and len(items) == 1 and items[0].get("count") == 1
    save_id = save_identity.save_id(save_id)
    mutations.drop_half_characters(items)
    uid = None if uid is None else tags.normalize_uid(uid)
    digest = records.digest([items, uid, keep_sealed, *(history.get(k) for k in ("read_id", "weight"))])
    save_replay._require_marks(sm)
    intent = _find(sm, scope, save_id)
    if intent is None:          # no row: the record was damaged and removed, or the save is new
        marks = _marks(sm, records.key_of(scope, save_id))
        if marks:               # look again: another send may have made the spool since the first look
            intent = _find(sm, scope, save_id)
            if intent is None:
                return save_replay._by_marks(marks, digest, items)
    elif intent.get("producer") == records.IMPORTED and (_ended(intent) or not station):
        return _carried(sm, intent, items, digest, records.key_of(scope, save_id))
    if not station:
        raise save_replay.SaveUnsupported()
    if intent is None:
        mutations._validate(items)
        mutations._check_parents(items)     # before _LOCK: it may wait on the build's live.lock
    result, made = AddResult(), []
    try:
        with _SETTLE:
            with event_sink.held(), _LOCK:
                intent = _find(sm, scope, save_id)
                if intent is None:
                    intent = _make(sm, items, rules, result, scope=scope, save_id=save_id, uid=uid,
                                   keep_sealed=keep_sealed, digest=digest, tag_check=tag_check)
                    made = result.added
                elif intent["request_digest"] != digest:
                    raise save_replay.SaveConflict()
                state = _finish(sm, intent, scope, save_id, result)
            if state is not None:           # outside _LOCK: history and events are written here
                _settle(sm, intent, scope, save_id, state, result, history, items[0])
    except BaseException:
        save_replay.look_again()            # an intent may be left: the keeper finishes it
        raise
    finally:
        if made:                            # after _LOCK is released
            _record_lines(made)
    return result


def _ended(intent: dict) -> bool:
    """A row the conversion wrote for a save that is not one spool with its tag: no spool has the number 0."""
    return intent["spool_id"] == 0


def _marks(sm, key: str, authority: str | None = None) -> list[dict]:
    """The spools with the mark of the save `key`."""
    try:
        return inventory_provider(sm).saved_spools(records.digest(["mark", authority or client_authority(sm), key]))
    except InventoryError as e:
        raise save_replay.SaveUnavailable(reason=save_replay._reason(e)) from e


def _carried(sm, row: dict, items: list[dict], digest: str, key: str) -> AddResult:
    """The answer to a save finished before the move from the row the conversion wrote for it: what it got then, or why it
    is over now. Nothing is written."""
    if row["request_digest"] not in ("", digest):       # "": the record was gone, the marks say what was asked
        raise save_replay.SaveConflict()
    if not _ended(row):
        try:
            spool = _spool_of(sm, row)
        except InventoryError as e:
            raise save_replay.SaveUnavailable(reason=save_replay._reason(e)) from e
        if spool is None:
            raise save_replay.SaveLost()
        result = AddResult(spool_ids=[row["spool_id"]])
        if row["link_state"] == "conflict":
            from ..station.page import say
            result.tag_refused = say("save_tag_not_linked", id=row["spool_id"])
        return result
    was = json.loads(row["spool_registered"])
    authority = client_authority(sm)
    if was.get("authority", authority) != authority:
        raise save_replay.SaveReplaced()
    marks = _marks(sm, key, authority)
    if was["ended"] == records.REMOVED_RECORD:
        if not marks:
            raise save_replay.SaveLost()
        return save_replay._by_marks(marks, digest, items)
    if save_replay._gone(was, marks):
        raise save_replay.SaveLost()
    ids = [r["id"] for r in was["rows"]]
    if was["ended"] == save_replay.GIVEN_UP:
        raise save_replay.SaveGivenUp(ids, was["total"])
    if was["ended"] == "partly":
        raise save_replay.SavePartly(ids, was["total"], reason=was["refusal"])
    return AddResult(spool_ids=ids, lines=[f"already saved as spool {', '.join(str(i) for i in ids)}"])


def _find(sm, scope: str, save_id: str) -> dict | None:
    """The recorded save; an inventory that does not answer is never "no save"."""
    try:
        inventory = inventory_provider(sm)
        return (inventory.save_intent(producer=scope, save_id=save_id)     # else one finished before the conversion
                or inventory.save_intent(producer=records.IMPORTED, save_id=records.key_of(scope, save_id)))
    except InventoryError as e:
        raise save_replay.SaveUnavailable(reason=save_replay._reason(e)) from e


def recover(sm) -> bool:
    """Settle the pending intents from their rows, without their stations. True: something is left, try again later."""
    try:
        save_replay._require_marks(sm)
        rows = inventory_provider(sm).pending_save_intents()
    except save_replay.SaveUnsupported:
        return False
    except (save_replay.SaveError, InventoryError, datastore_mode.DatastoreRefused) as e:
        log.warning("the pending tags cannot be read now: %s", e)
        return True
    again = False
    for row in rows:
        try:
            again |= _take_up(sm, row["producer"], row["save_id"])
        except save_replay.SaveLost:        # settled as a conflict
            log.warning("the spool %s of a save is gone: its tag is free", row["spool_id"])
        except Exception as e:  # noqa: BLE001 - one save's trouble must not keep the others waiting
            log.warning("the tag of spool %s cannot be linked now: %s", row["spool_id"], e)
            again = True
    return again


def _take_up(sm, scope: str, save_id: str) -> bool:
    """Finish one intent, unless a request settled it meanwhile. True: something is left of it."""
    result = AddResult()
    with _SETTLE:
        with event_sink.held(), _LOCK:
            intent = _find(sm, scope, save_id)
            if intent is None or intent["link_state"] != "pending":
                return False
            state = _finish(sm, intent, scope, save_id, result)
        _settle(sm, intent, scope, save_id, state, result, _from_row(intent["pending_uid"]), None)
    return result.finishing


def _from_row(tag: str | None) -> dict:
    """The history of a save written without its station: what the row does not keep (the label read and its weight) is
    left out."""
    return {"source": "station", "device": "intake station", "tag": tag}


def _spool_of(sm, intent: dict) -> dict | None:
    """The spool of this save; None when it is gone or its number names another spool now."""
    try:
        spool = inventory_provider(sm).get_spool(intent["spool_id"])
    except InventoryError as e:
        if e.status == 404:
            return None
        raise
    return spool if str(spool.get("registered")) == intent["spool_registered"] else None


class _Once:
    """What `mutations._write_items` asks for the spool of this save."""

    def __init__(self, sm, mark: str, digest: str, intent: dict):
        self._inventory = inventory_provider(sm)  # where the spool is made
        self._mark, self._digest, self._intent = mark, digest, intent  # the spool's save mark and pending tag
        self.spool: dict | None = None  # the spool, once the inventory has answered

    def filament(self, it: dict) -> tuple[None, bool]:
        return None, False      # nothing was decided before: a save with a spool has an intent and is not made again

    def use(self, filament: dict) -> None:
        pass

    def create(self, body: dict) -> dict:
        self.spool = self._inventory.save_spool_once(body, save=self._mark, number=0, digest=self._digest,
                                                     intent=self._intent)
        return self.spool


def _make(sm, items, rules, result, *, scope, save_id, uid, keep_sealed, digest, tag_check) -> dict:
    """Make the spool with its intent and return the intent."""
    mutations.check_tag(sm, uid, tag_check=tag_check, save=records.key_of(scope, save_id))
    mark = records.digest(["mark", client_authority(sm), records.key_of(scope, save_id)])
    once = _Once(sm, mark, digest, {"producer": scope, "save_id": save_id, "uid": uid, "keep_sealed": keep_sealed})
    placed, vendors, fils, exact = mutations._place_items(sm, items, rules)
    try:
        mutations._write_items(sm, placed, vendors, fils, result, False, exact, once=once)
    except InventoryError as e:
        if e.body.get("code") == "tag_save_pending":
            raise TagReserved(uid) from e
        if save_replay._is_refused(e):
            raise AddFailed(f"the inventory refused: {save_replay._reason(e)}", result) from e
        if result.waiting:          # the spool was sent and may be there: the same save is sent again
            raise save_replay.SaveUnknown([], 1) from e
        raise save_replay.SaveUnavailable(reason=save_replay._reason(e)) from e
    spool = once.spool
    return {"spool_id": spool["id"], "spool_registered": str(spool["registered"]), "pending_uid": uid,
            "keep_sealed": keep_sealed, "link_state": "pending", "request_digest": digest,
            "fresh": not spool.get("replayed")}     # made by this call: nothing was reported for it before


def _finish(sm, intent: dict, scope: str, save_id: str, result: AddResult) -> str | None:
    """Link the tag of a pending intent, never by force; answer the recorded spool. What to settle the intent as, or None
    when it is settled already."""
    sid, uid = intent["spool_id"], intent["pending_uid"]
    try:
        spool = inventory_provider(sm).get_spool(sid)
    except InventoryError as e:
        if e.status == 404:
            _lost(sm, intent, scope, save_id, e)
        raise save_replay.SavePending([sid], 1) from e
    if str(spool.get("registered")) != intent["spool_registered"]:      # the number names another spool now
        _lost(sm, intent, scope, save_id)
    result.spool_ids = [sid]
    if intent["link_state"] == "linked":
        return None
    if intent["link_state"] == "conflict":
        from ..station.page import say
        result.tag_refused = say("save_tag_not_linked", id=sid)
        return None
    state = "linked"
    try:
        if not tags.holds(spool, uid):      # else the link arrived and only the settling is left
            if spool.get("archived"):
                raise TagConflict(None, f"spool {sid} is marked empty (archived)")
            mutations._pkg_fn("link_tag", mutations.link_tag)(sm, sid, uid, force=False, dry=False,
                                                              keep_sealed=intent["keep_sealed"],
                                                              _save=records.key_of(scope, save_id))
    except TagConflict as e:
        state, result.tag_refused = "conflict", str(e)
    except InventoryError as e:
        if not save_replay._is_refused(e):
            raise save_replay.SavePending([sid], 1) from e
        state, result.tag_refused = "conflict", save_replay._reason(e)
    except RuntimeError as e:           # the inventory answered, and the tag is not on the spool
        state, result.tag_refused = "conflict", str(e)
    if demo.is_on():                    # the demo answers instead of the inventory: nothing is settled
        raise save_replay.SavePending([sid], 1)
    result.lines.append(f"linked tag {uid} to spool {sid}" if state == "linked" else f"tag not linked: {result.tag_refused}")
    return state


def _settle(sm, intent: dict, scope: str, save_id: str, state: str, result: AddResult, history: dict,
            item: dict | None) -> None:
    """Write what follows this save, then settle its intent. What cannot be written now leaves the intent pending: the
    keeper comes back to it."""
    if not _report(sm, intent, scope, save_id, result, history, item):
        result.finishing = True
        save_replay.look_again()
        return
    _end(sm, scope, save_id, intent["spool_id"], state)


def _report(sm, intent: dict, scope: str, save_id: str, result: AddResult, history: dict, item: dict | None) -> bool:
    """Write the history and `spool.added` of this save, once per save key. False: they cannot be written now. `item`:
    the values as added, or None to take them from the spool."""
    sid, key = intent["spool_id"], records.key_of(scope, save_id)
    try:
        spool = inventory_provider(sm).get_spool(sid)
        at = datetime.datetime.fromisoformat(intent["spool_registered"])
        saved = [{"values": item or _values(spool), "spool_ids": [sid],
                  "filament_id": (spool.get("filament") or {}).get("id"),
                  "registered": spool_reuse.registered_of([{**spool, "id": sid}])}]
        result.history_id = intake_history.record_save(saved, save_key=key, at=at.astimezone().isoformat(timespec="seconds"),
                                                       **history)
        subject, data = event_sink.spool_event("spool.added", spool, sid, after_location=spool.get("location"),
                                               after_grams=spool.get("remaining_weight"), save=key)
        since = (at - save_replay.EARLIER).astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        told = event_sink.emit_once("spool.added", subject, data, field="save", since_at=since,
                                    first=intent.get("fresh", False))
    except Exception as e:  # noqa: BLE001 - the spool is there; what follows it is tried again
        log.warning("the history or activity of spool %s cannot be written now: %s", sid, e)
        told = False
    return told


def _values(spool: dict) -> dict:
    """The item fields of a history record, as the spool has them."""
    f = spool.get("filament") or {}
    return {"vendor": (f.get("vendor") or {}).get("name"), "name": f.get("name"), "material": f.get("material"),
            "color_hex": f.get("color_hex"), "net": f.get("weight"), "tare": f.get("spool_weight"),
            "density": f.get("density")}


def _end(sm, scope: str, save_id: str, sid: int, state: str) -> None:
    try:
        inventory_provider(sm).end_save_intent(scope, save_id, state)
    except InventoryError as e:         # the station keeps its save: the next send, or the keeper, settles the intent
        log.warning("the pending tag of spool %s is not settled: %s", sid, e)
        raise save_replay.SavePending([sid], 1) from e


def _lost(sm, intent: dict, scope: str, save_id: str, cause: Exception | None = None) -> None:
    """The spool of this save is gone: free its tag, then say so."""
    if intent["link_state"] == "pending":
        _end(sm, scope, save_id, intent["spool_id"], "conflict")
    raise save_replay.SaveLost() from cause
