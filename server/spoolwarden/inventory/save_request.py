"""One Add as a client asked for it: with the client's save id, or without one.

Responsibility: the choice between a save that is finished exactly once (`save_replay`) and the plain Add for an inventory
that cannot mark spools; what a client that sends no id is told, in the words and codes it knows; and whether a client may
forget its save after a refusal. It does not read requests (the routes do) and does not write spools itself.

How to extend in 2 steps:
1. A new refusal of a save gets its place in `state_after`, so that no client drops a save that may exist.
2. A new way into the Hub calls `save` with its own history facts and sends `offer` with its preview.

Only for the Hub's own process: the records of saves are the Hub's (`save_records`)."""
from __future__ import annotations

import json

from .. import datastore_mode, intake_history, inventory, save_identity
from ..inventory_client import InventoryError
from . import save_intent, save_replay
from .spoolman_client import AddFailed, AddResult, ItemsInvalid, TagConflict

NONE = "none"  # nothing was saved under this id, so the client may change its request and use a new id
OPEN = "open"  # the save may exist or still be made: the client keeps it and sends exactly the same again
OVER = "over"  # this id is finished, with the spools the answer names: the person decides what comes next


class SaveOtherSender(save_replay.SaveError):
    """The save was prepared under another pairing or sign-in, where this Hub cannot find it. Nothing new was written."""

    code = "save_other_sender"  # the person must look at the list


def supported(sm) -> bool:
    """Whether a save with an id can be finished exactly once here and now."""
    try:
        if datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG:     # it has no place for the records yet
            return False
        save_replay._require_marks(sm)
    except (save_replay.SaveError, InventoryError, datastore_mode.DatastoreRefused):
        return False
    return True


def offer(sm, scope: str | None) -> dict:
    """What a preview tells the client: whether to send an id, and the mark of its sender to send with it."""
    if scope is None or not (supported(sm) or save_intent.offered(sm, scope)):
        return {"save_replay_v1": False}
    return {"save_replay_v1": True, "save_sender": save_identity.sender_mark(scope)}


def asked(body: dict, scope: str | None) -> tuple[str, str] | None:
    """(scope, id) of a real save that carries an id, None for a plain one. `body`: as `save_identity.unpack` gives it."""
    if "save_id" not in body or body.get("dry_run", False) is not False:
        return None
    if scope is None or body.get("save_sender") not in (None, save_identity.sender_mark(scope)):
        raise SaveOtherSender()
    return scope, body["save_id"]


def save(sm, items, rules, uid, *, save: tuple[str, str] | None, history: dict, keep_sealed: bool = False,
         tag_check=None) -> AddResult:
    """Add the spools, link the tag and write the history. `save`: what `asked` gave; without it the Hub makes an id of its
    own, which protects this one request against a stop, and the answer is what such a client always got."""
    if save is not None:
        if datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG:
            scope, save_id = save
            done = save_intent.before_the_move(sm, items, uid, save_id=save_id, scope=scope, keep_sealed=keep_sealed,
                                               history=history)
            if done is not None:
                return done             # only the station's one-spool save has a place among the intents
            return save_intent.save(sm, items, rules, uid, save_id=save_id, scope=scope, keep_sealed=keep_sealed,
                                    history=history, tag_check=tag_check)
        return _once(sm, items, rules, uid, save, history, keep_sealed, tag_check)
    if not supported(sm):
        return _plain(sm, items, rules, uid, history, keep_sealed, tag_check)
    try:
        result = _once(sm, items, rules, uid, save_identity.hub_save(), history, keep_sealed, tag_check)
    except save_replay.SaveError as e:
        raise _as_before(e) from e
    if result.tag_refused:
        raise AddFailed(not_linked(result), result)
    return result


def _once(sm, items, rules, uid, save, history, keep_sealed, tag_check) -> AddResult:
    scope, save_id = save
    return save_replay.save_once(sm, items, rules, uid, save_id=save_id, scope=scope, keep_sealed=keep_sealed,
                                 history=history, tag_check=tag_check)


def _plain(sm, items, rules, uid, history, keep_sealed, tag_check) -> AddResult:
    result = inventory.add_and_link(sm, items, rules, False, uid, keep_sealed=keep_sealed, tag_check=tag_check)
    try:
        result.history_id = intake_history.record_save(result.saved, **history)
    except Exception as e:  # noqa: BLE001 - preserve the completed write on a wrapped refusal too
        if datastore_mode.refusal_from(e) is None:
            raise
        raise AddFailed("the spools were added but intake history was refused", result) from e
    return result


def _as_before(e: save_replay.SaveError) -> Exception:
    """The refusal for a client without an id: it may not be told to send the same again."""
    if isinstance(e, save_replay.SaveUnknown):
        from ..station.page import say
        return AddFailed(say("save_check_list"), AddResult())
    if isinstance(e, save_replay.SaveUnavailable) and isinstance(e.__cause__, InventoryError):
        return e.__cause__
    return AddFailed(str(e), AddResult(spool_ids=e.spool_ids))


def not_linked(result: AddResult) -> str:
    """The sentence for a spool that is saved without its tag."""
    from ..station.page import say
    return say("save_tag_not_linked", id=result.spool_ids[0])


def notes(result: AddResult) -> dict:
    """What an answer says about a save beside its spools."""
    out = {"finishing": True} if result.finishing else {}
    if result.tag_refused:
        out |= {"tag_refused": result.tag_refused, "tag_text": result.tag_refused if result.dry else not_linked(result)}
    return out


def state_after(e: Exception) -> str | None:
    """What a client may do with a save that was refused with `e`: NONE, OPEN or OVER; None when that is not known, which
    a client must read as OPEN."""
    if isinstance(e, save_replay.SavePending | save_replay.SaveUnavailable):
        return OPEN
    if isinstance(e, save_replay.SaveError):
        return OVER
    if isinstance(e, TagConflict | ItemsInvalid) or getattr(e, "code", None) in ("tap_changed", "tag_reader_silent"):
        return NONE
    if isinstance(e, AddFailed):            # save_once raises it only when nothing was made
        return OPEN if datastore_mode.refusal_from(e) is not None else NONE
    if isinstance(e, InventoryError) or datastore_mode.refusal_from(e) is not None:
        return OPEN
    return NONE if isinstance(e, ValueError) else None


def with_fields(reply, **fields):
    """A JSON reply with more fields."""
    from starlette.responses import JSONResponse
    return JSONResponse({**json.loads(reply.body), **fields}, reply.status_code, headers={"Cache-Control": "no-store"})


def refusal(e: save_replay.SaveError) -> tuple[int, dict]:
    """(HTTP status, fields) of a save that was not answered with its spools."""
    status = 503 if state_after(e) == OPEN else 409
    return status, {"error": e.code, "message": str(e), "partial_spool_ids": e.spool_ids, "save_state": state_after(e)}
