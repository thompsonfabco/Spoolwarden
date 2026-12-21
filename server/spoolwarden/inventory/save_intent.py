"""The Weigh Station's save in the Enterprise database: one new spool and its tag, once, however often it is asked.

Responsibility: the order of that save and what a repeated one is answered. The inventory stores the spool and the pending
tag (`inventory.save_intent`) in one transaction; this module links the tag and settles the intent. Only the same station
sending the same save finishes a missing link: nothing does it without a request. Other modes use `save_replay`."""
from __future__ import annotations

import logging

from .. import config, datastore_mode, demo, event_sink, intake_history, save_identity, tags
from ..inventory_client import InventoryError
from ..inventory_identity import client_authority
from . import mutations, save_records as records, save_replay
from .mutations import _LOCK, AddFailed, AddResult, TagConflict, TagReserved, _record_lines
from .provider import inventory_provider

log = logging.getLogger(__name__)  # this module's logger
LEFT_OVER_S = 300  # a tag still pending this long after its spool was made: the save did not finish


def offered(sm, scope: str) -> bool:
    """Whether a save with an id of this sender has a place here: a station's, on the built-in inventory."""
    if datastore_mode.read_mode().mode != datastore_mode.ENTERPRISE_PG or not scope.startswith("station:"):
        return False
    try:
        save_replay._require_marks(sm)
    except (save_replay.SaveError, InventoryError, datastore_mode.DatastoreRefused):
        return False
    return True


def _inventory():
    """The built-in inventory where intents can be (the Enterprise database, not the demo), else None."""
    if datastore_mode.read_mode().mode != datastore_mode.ENTERPRISE_PG or demo.is_on():
        return None
    from ..inventory_backends import configured_client
    sm = configured_client(config.load())
    return sm if getattr(sm, "inventory_backend_key", None) == "native" else None


def left_over(sm=None) -> list[dict]:
    """The station saves that did not finish, their tag still reserved: {number, producer, save_id, spool_id,
    pending_uid, at}. [] where there can be none; an inventory that does not answer raises."""
    sm = sm if sm is not None else _inventory()
    if sm is None:
        return []
    return [{**found, "number": records.key_of(found["producer"], found["save_id"])[:records.SHOWN]}
            for found in inventory_provider(sm).left_over_intents(LEFT_OVER_S)]


def give_up(number: str, sm=None) -> bool:
    """End the left-over save `number`, as a person asks: the spool stays, the tag is free, and a later resend of the
    save is answered that its tag is not linked. False: there is no such save."""
    sm = sm if sm is not None else _inventory()
    if sm is None:
        return False
    found = next((x for x in left_over(sm) if x["number"] == number), None)
    if found is None:
        return False
    inventory_provider(sm).end_save_intent(found["producer"], found["save_id"], "conflict")
    log.warning("the pending tag of spool %s is given up", found["spool_id"])
    return True


def save(sm, items: list[dict], rules: dict, uid: str | None, *, save_id: str, scope: str, keep_sealed: bool = False,
         history: dict, tag_check=None) -> AddResult:
    """Add the station's spool and link its tag, at most once for this id of this station. 409 `TagReserved` while another
    save waits for the tag; `tag_refused` when the spool is there and its tag cannot be linked."""
    if not scope.startswith("station:") or uid is None or len(items) != 1 or items[0].get("count") != 1:
        raise save_replay.SaveUnsupported()
    uid, save_id = tags.normalize_uid(uid), save_identity.save_id(save_id)
    mutations.drop_half_characters(items)
    digest = records.digest([items, uid, keep_sealed, *(history.get(k) for k in ("read_id", "weight"))])
    save_replay._require_marks(sm)
    if _find(sm, scope, save_id) is None:
        mutations._validate(items)
        mutations._check_parents(items)     # before _LOCK: it may wait on the build's live.lock
    result, made = AddResult(), []
    try:
        with event_sink.held(), _LOCK:
            intent = _find(sm, scope, save_id)
            if intent is None:
                intent = _make(sm, items, rules, result, scope=scope, save_id=save_id, uid=uid,
                               keep_sealed=keep_sealed, digest=digest, tag_check=tag_check)
                made = result.added
            elif intent["request_digest"] != digest:
                raise save_replay.SaveConflict()
            _finish(sm, intent, scope, save_id, result)
    finally:
        if made:                            # after _LOCK is released
            _record_lines(made)
    if made:
        result.history_id = intake_history.record_save(result.saved, **history)
    return result


def _find(sm, scope: str, save_id: str) -> dict | None:
    """The recorded save; an inventory that does not answer is never "no save"."""
    try:
        return inventory_provider(sm).save_intent(producer=scope, save_id=save_id)
    except InventoryError as e:
        raise save_replay.SaveUnavailable(reason=save_replay._reason(e)) from e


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
    if not spool.get("replayed"):
        added = mutations._read_back(sm, spool["id"])
        event_sink.emit_spool("spool.added", added, spool["id"], after_location=spool.get("location"),
                              after_grams=spool.get("remaining_weight"))
    return {"spool_id": spool["id"], "spool_registered": str(spool["registered"]), "pending_uid": uid,
            "keep_sealed": keep_sealed, "link_state": "pending", "request_digest": digest}


def _finish(sm, intent: dict, scope: str, save_id: str, result: AddResult) -> None:
    """Link the tag of a pending intent, never by force, and settle it; answer the recorded spool."""
    sid, uid = intent["spool_id"], intent["pending_uid"]
    try:
        spool = inventory_provider(sm).get_spool(sid)
    except InventoryError as e:
        if e.status == 404:
            raise save_replay.SaveLost() from e
        raise save_replay.SavePending([sid], 1) from e
    if str(spool.get("registered")) != intent["spool_registered"]:      # the number names another spool now
        raise save_replay.SaveLost()
    result.spool_ids = [sid]
    if intent["link_state"] == "linked":
        return
    if intent["link_state"] == "conflict":
        from ..station.page import say
        result.tag_refused = say("save_tag_not_linked", id=sid)
        return
    state = "linked"
    try:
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
    try:
        inventory_provider(sm).end_save_intent(scope, save_id, state)
    except InventoryError as e:         # the station keeps its save, and the next send settles the intent
        log.warning("the pending tag of spool %s is not settled: %s", sid, e)
        raise save_replay.SavePending([sid], 1) from e
    result.lines.append(f"linked tag {uid} to spool {sid}" if state == "linked" else f"tag not linked: {result.tag_refused}")
