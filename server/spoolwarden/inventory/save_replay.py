"""Save new spools once, however often the same save is asked and wherever the Hub stops in between.

Responsibility: the order of one save, what a stop after each step leaves, how an unfinished save is finished without its
client, and what a repeated one is answered. The record's file is `save_records`, adding spools is `mutations`, the mark
on each spool is the inventory service's (`inventory_database.SAVE_MARK`).

How to extend in 2 steps:
1. Add the step to `_make` (under the inventory's lock) or to `finish` (after it), so that doing it twice changes nothing.
2. Add a stop before and after it to `tests/test_save_once.py`, which ends the process there and starts it twice.

The order: the record with the tag's reservation is stored -> vendors, filaments and spools are made, each spool with its
mark -> the tag is linked or refused -> the record says `made` and the lock is released -> history, product lines and
events, each once -> `closed`. The marks and not the record say whether a spool is there. The record says which filament a
line was begun with and which spools were seen, so neither a filament that a person changed meanwhile nor a spool that is
gone changes what is made. Only the Hub process saves here: a retry and the `Keeper` both work under `_LOCK` and then
`_FINISH`, so neither repeats what the other did."""
from __future__ import annotations

import copy
import dataclasses
import datetime
import errno
import logging
import threading
import time

from .. import datastore_mode, demo, event_sink, intake_history, moved_store, save_identity, tags
from ..bridge.settlement import DEFINITE_REFUSALS
from ..inventory_client import MAINTENANCE_CODE, InventoryError
from ..inventory_identity import client_authority
from . import mutations, save_records as records
from .provider import inventory_provider
from .spoolman_client import _LOCK, AddFailed, AddResult, TagConflict, _record_lines

log = logging.getLogger(__name__)  # this module's logger

RETRY_S = 60  # the pause before the Hub looks again at a save it could not finish
TIDY_S = 86400  # the pause between two looks for old records while the Hub runs
EARLIER = datetime.timedelta(days=1)  # how far before its save an event is looked for (a clock that was set back)
GIVEN_UP = "given up"  # the outcome of a save that a person ended before its spools were settled
THEIRS_S = 600  # so long the keeper leaves alone a save that another process is making

_FINISH = threading.Lock()  # one finisher at a time, so no two look for an event and both write it. Never take _LOCK inside


class FilamentGone(Exception):
    """The filament that a line was begun with is no longer in the inventory, so the rest of the line cannot be made."""


class SaveError(Exception):
    """A save with an id was not answered with its spools. `code` names the case; the text is for the person."""

    code = "save_error"  # the case, for a client

    def __init__(self, spool_ids=(), total: int = 0, **values):
        from ..station.page import say
        self.values = values  # what the sentence was filled with, e.g. the reason
        self.spool_ids = list(spool_ids)  # the spools of this save that are in the inventory
        self.total = total  # how many it was to make
        super().__init__(say(self.code, made=len(self.spool_ids), total=total, **values))


class SaveUnsupported(SaveError):
    """The inventory cannot mark spools, so an id would promise what it cannot keep. Nothing was written."""

    code = "save_unsupported"  # the client may save without an id


class SaveUnavailable(SaveError):
    """Not now; this request wrote nothing. The same id can be sent again."""

    code = "save_unavailable"  # a temporary failure


class SaveNoSpace(SaveUnavailable):
    """The Hub's disk is full. Nothing was written."""

    code = "save_no_space"  # its own sentence: the owner can do something


class SaveConflict(SaveError):
    """The id was used for other values. Nothing new was written."""

    code = "save_conflict"  # the client needs a new id


class SaveReplaced(SaveError):
    """The inventory is another one since this save."""

    code = "save_replaced"  # the person must look at the list


class SaveLost(SaveError):
    """The save was finished, and its spools are no longer in the inventory."""

    code = "save_lost"  # the person must look at the list


class SavePending(SaveError):
    """Some spools are made; the Hub goes on by itself. The same id can be sent again."""

    code = "save_pending"  # nothing for the person to do


class SaveUnknown(SavePending):
    """No spool is known to be made, but the inventory did not answer the last request."""

    code = "save_unknown"  # sending it again is safe


class SavePartly(SaveError):
    """The inventory made some spools and refused the next one. The save is over."""

    code = "save_partly"  # the rest needs a new save


class SaveGivenUp(SaveError):
    """A person ended the save in Checks before it was finished."""

    code = "save_given_up"  # the person must look at the list


# ---------------------------------------------------------------- one save

def save_once(sm, items: list[dict], rules: dict, uid: str | None, *, save_id: str, scope: str, keep_sealed: bool = False,
              history: dict | None = None, tag_check=None, part_of: str = "", theirs: bool = False,
              made_now: list | None = None) -> AddResult:
    """Add the spools and link the tag, as `add_and_link` does, at most once for this id of this sender (`save_identity`).
    The answer has `finishing` when the Hub still writes the history or the activity, and `tag_refused` when the spool is
    there without its tag. `history`: `intake_history.record_save`'s source, device, read_id, tag and weight. `tag_check`:
    called under the lock before a new save writes anything; it raises when the tag may not be used. `part_of`: what
    this save is one part of (`import_once`); the same id as part of something else is another request. `theirs`: this
    process is not the Hub, whose keeper then leaves the save alone for THEIRS_S. `made_now`: gets the ids of the spools
    that this call made, none for a repeat of a save that is made."""
    key = records.key_of(scope, save_identity.save_id(save_id))
    uid = None if uid is None else tags.normalize_uid(uid)
    digest = _digest(items, uid, keep_sealed, history, part_of)
    _require_marks(sm)
    try:
        new = key not in records.keys()
    except OSError as e:
        raise SaveUnavailable(reason=_reason(e)) from e
    if new:
        mutations._validate(items)
        mutations._check_parents(items)     # before _LOCK: it may wait on the build's live.lock
    with event_sink.held(), _LOCK:
        rec, marks = _known(sm, key, digest)
        if rec is None and marks:
            return _by_marks(marks, digest, items)
        fresh = rec is None or (rec["phase"] == records.PLANNED and not marks)
        if fresh:
            rec, known = _plan(sm, key, digest, items, rules, uid, keep_sealed, history, tag_check, theirs)
            _make(sm, rec, [], known)
        elif rec["phase"] == records.PLANNED:
            _make(sm, rec, marks)
        else:
            marks = rec["rows"]             # made before: this call made none of them
        if made_now is not None:
            before = {m["id"] for m in marks} if not fresh else set()
            made_now += [r["id"] for r in rec["rows"] if r["id"] not in before]
    try:
        done = finish(key, fresh=fresh)
    except (OSError, ValueError) as e:      # the spools are there; only the rest has to wait
        log.warning("what follows save %s waits: %s", key[:12], e)
        done = None
        look_again()
    return _answer(done or rec)


def _digest(items: list[dict], uid: str | None, keep_sealed: bool, history: dict | None, part_of: str) -> str:
    """What tells one request of an id from another."""
    mutations.drop_half_characters(items)
    return records.digest([items, uid, keep_sealed, *((history or {}).get(k) for k in ("read_id", "weight")),
                           *([part_of] if part_of else [])])


def trace(sm, *, save_id: str, scope: str) -> tuple[dict | None, bool, list[dict], bool]:
    """What is left of one save: (its record, whether it was finished and its record removed, the spools with its mark,
    whether the record is of an inventory that was replaced). Nothing is made."""
    key = records.key_of(scope, save_identity.save_id(save_id))
    authority = client_authority(sm)
    try:
        rec = _load(key)
        finished = rec is None and records.is_finished(key)
    except OSError as e:
        raise SaveUnavailable(reason=_reason(e)) from e
    try:
        marks = inventory_provider(sm).saved_spools(_mark(authority, key))
    except InventoryError as e:
        raise SaveUnavailable(reason=_reason(e)) from e
    return rec, finished, marks, rec is not None and rec["authority"] != authority


def require_marks(sm) -> None:
    """SaveUnsupported when a save of this inventory cannot be told from its repeat."""
    _require_marks(sm)


def gone(rec: dict, marks: list[dict]) -> bool:
    """A recorded spool of this save is no longer in the inventory."""
    return bool(_gone(rec, marks))


def _require_marks(sm) -> None:
    """The inventory is the Hub's own and of a release that marks spools, or the save is refused before any write."""
    if getattr(sm, "inventory_backend_key", None) != "native" or demo.is_on():
        raise SaveUnsupported()
    try:
        info = sm.get("info?save_replay_v1=true")
    except InventoryError as e:
        if (refused := datastore_mode.refusal_from(e)) is not None:
            raise refused from e
        if e.status is None or e.status >= 500:
            raise SaveUnavailable(reason=_reason(e)) from e
        raise SaveUnsupported() from e
    if not isinstance(info, dict) or info.get("save_replay_v1") is not True:
        raise SaveUnsupported()


def _known(sm, key: str, digest: str) -> tuple[dict | None, list[dict]]:
    """(the save's record, the spools with its mark). Raises when this request may not go on from them."""
    authority = client_authority(sm)
    try:
        rec = _load(key)
    except OSError as e:
        raise SaveUnavailable(reason=_reason(e)) from e
    if rec is not None and rec["digest"] != digest:
        raise SaveConflict()
    if rec is not None and rec["authority"] != authority:
        _close(rec, "replaced")
        raise SaveReplaced()
    try:
        marks = inventory_provider(sm).saved_spools(_mark(authority, key))
    except InventoryError as e:
        raise SaveUnavailable(reason=_reason(e)) from e
    if rec is not None and _gone(rec, marks):
        if rec["phase"] == records.PLANNED:
            _close(rec, "lost")
        raise SaveLost()
    try:
        finished = rec is None and not marks and records.is_finished(key)
    except OSError as e:
        raise SaveUnavailable(reason=_reason(e)) from e
    if finished:
        raise SaveLost()
    return rec, marks


def _load(key: str) -> dict | None:
    """The record; a damaged one is set aside and counts as none, because the marks decide."""
    try:
        return records.load(key)
    except records.NewerRecord as e:
        raise SaveUnavailable(reason=str(e)) from e
    except ValueError:
        records.set_aside(key)
        return None


def _mark(authority: str, key: str) -> str:
    return records.digest(["mark", authority, key])


def _rows_of(marks: list[dict]) -> list[dict]:
    """What a record keeps of each spool."""
    return [{"number": m["number"], "id": m["id"], "registered": str(m["registered"])} for m in marks]


def _gone(rec: dict, marks: list[dict]) -> set[int]:
    """The numbers of the recorded spools that the inventory no longer has under this save's mark."""
    there = _rows_of(marks)
    return {row["number"] for row in rec["rows"] if row not in there}


def _by_marks(marks: list[dict], digest: str, items: list[dict]) -> AddResult:
    """The spools are there and their record is not (damaged, or older than the records are kept). Nothing is written:
    what else the save did is not known."""
    if any(m["digest"] != digest for m in marks):
        raise SaveConflict()
    ids, total = [m["id"] for m in marks], sum(it["count"] for it in items)
    if len(ids) < total:
        from ..station.page import say
        raise SavePartly(ids, total, reason=say("save_no_record"))
    return AddResult(spool_ids=ids, lines=[f"already saved as spool {', '.join(str(i) for i in ids)}"])


def _plan(sm, key, digest, items, rules, uid, keep_sealed, history, tag_check, theirs=False) -> tuple[dict, tuple]:
    """Check the tag, decide what is written and store that as the save's record: (the record, the vendors, filaments and
    named filaments it was decided with)."""
    single = len(items) == 1 and items[0]["count"] == 1 and (items[0].get("sealed") is False or keep_sealed)
    link = uid if single else None
    if link is not None:
        mutations.check_tag(sm, link, tag_check=tag_check, save=key)
    placed, vendors, fils, exact = mutations._place_items(sm, items, rules)
    known = {str(n): f["id"] for n, it in enumerate(placed) if (f := exact.get(it["_i"]) or fils.get(_product(it)))}
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    authority = client_authority(sm)
    rec = {"version": records.VERSION, "key": key, "save": _mark(authority, key), "authority": authority, "digest": digest,
           "at": now.isoformat(), "stamp": int(now.timestamp()), "phase": records.PLANNED, "outcome": "", "refusal": "",
           "uid": uid, "keep_sealed": keep_sealed, "tag": "none" if link is None else records.RESERVED,
           "placed": copy.deepcopy(placed), "exact": {str(i): f["id"] for i, f in exact.items()}, "filaments": known,
           "total": sum(it["count"] for it in placed), "rows": [], "events": [], "result": None, "lined": False,
           "history": history, "recorded": "done" if history is None else "due",
           "actor": dict(event_sink.current_actor()), "batch": event_sink.current_batch() or event_sink.new_batch(),
           "audited": event_sink.is_recorded("spool.added"), "looks": 0, "why": "", "theirs": theirs}
    try:
        records.store(rec)
    except OSError as e:
        if not records.forget_left(key):
            look_again()                    # it keeps its reservation until the keeper can finish or remove it
        raise (SaveNoSpace() if e.errno == errno.ENOSPC else SaveUnavailable(reason=_reason(e))) from e
    return rec, (vendors, fils, exact)


def _product(it: dict) -> tuple[str, str]:
    """What an item without a pinned filament is matched by."""
    return it["vendor"].lower(), it["name"].lower()


class Stock:
    """What `mutations._write_items` asks for the spools of one save: each is made under its number, or is there already,
    and the spools of one line have one filament, the one the line was begun with."""

    def __init__(self, sm, rec: dict, marks: list[dict]):
        self._inventory, self._rec = inventory_provider(sm), rec  # where the spools are made, and for which save
        self._there = {m["number"]: m["id"] for m in marks}  # the spools from before a stop
        self.made: list[tuple[int, dict, dict]] = []  # (number, the spool, the body it was made from)
        self.asked = False  # the last request for a spool failed without a clear refusal: the spool may be there
        self.unsure = False  # ... and it had no answer, so it may still arrive
        self._line = -1  # the place of the current line in the record's `placed`
        self._filament: dict = {}  # the filament of the current line
        self._no_more = False  # ... is gone: the line's spools that are there are told, and none is made

    def filament(self, it: dict) -> tuple[dict | None, bool]:
        """(the filament the next line uses, whether one of its spools is there already); None: no filament is decided."""
        first, self._line = len(self.made), self._line + 1
        there = next((self._there[n] for n in range(first, first + it["count"]) if n in self._there), None)
        known = self._rec["filaments"].get(str(self._line))
        found = None if known is None else self._find(known)
        self._no_more = known is not None and found is None
        if there is None:
            if self._no_more:
                raise FilamentGone()
            return found, False
        if found is None:
            found = self._inventory.get_spool(there)["filament"]
            if known is None:               # only the memory of a Hub that stopped knew it: the spool may have another now
                vendor = (found.get("vendor") or {}).get("name") or ""
                self._no_more = _product({"vendor": vendor, "name": found.get("name") or ""}) != _product(it)
        return found, True

    def _find(self, filament_id: int) -> dict | None:
        try:
            return self._inventory.get_filament(filament_id)
        except InventoryError as e:
            if e.status != 404:
                raise
            return None

    def use(self, filament: dict) -> None:
        """The current line gets this filament. A new one is stored before its first spool, for every line of the product."""
        self._filament = filament
        lines, placed = self._rec["filaments"], self._rec["placed"]
        if str(self._line) not in lines and not self._no_more:
            mine = _product(placed[self._line])
            lines.update({str(n): filament["id"] for n, it in enumerate(placed) if str(n) not in lines and _product(it) == mine})
            records.keep(self._rec)

    def create(self, body: dict) -> dict:
        number = len(self.made)
        if self._no_more and number not in self._there:
            raise FilamentGone()
        try:
            spool = self._ask(number, body)
        except InventoryError:
            if not self.unsure:
                raise
            spool = self._ask(number, body)         # no answer: the same number cannot be made twice
        self.asked = self.unsure = False
        if (spool.get("filament") or {}).get("id") != self._filament["id"]:
            spool = {**spool, "filament": self._filament}       # a person gave it another one since: the save is told as it was
        self.made.append((number, spool, body))
        return spool

    def _ask(self, number: int, body: dict) -> dict:
        try:
            return self._inventory.save_spool_once(body, save=self._rec["save"], number=number, digest=self._rec["digest"])
        except InventoryError as e:
            self.asked = not (_is_refused(e) or _never_arrived(e))
            self.unsure = self.unsure or bool(getattr(e, "unsure", False))
            raise

    def rows(self) -> list[dict]:
        """The spools as far as this process knows them, or as the inventory has them when a request is open."""
        rows = {r["number"]: r for r in _rows_of_made(self)}
        if self.asked or self.unsure:
            rows |= {r["number"]: r for r in _rows_of(self._inventory.saved_spools(self._rec["save"]))}
        return [rows[n] for n in sorted(rows)]


def _rows_of_made(stock: Stock) -> list[dict]:
    return _rows_of([{**spool, "number": n} for n, spool, _ in stock.made])


def _is_refused(e: Exception) -> bool:
    return isinstance(e, InventoryError) and e.status in DEFINITE_REFUSALS


def _never_arrived(e: Exception) -> bool:
    """The request did not reach the inventory's data: no connection, or a refusal raised before the request is looked at."""
    if datastore_mode.refusal_from(e) is not None:
        return True
    return isinstance(e, InventoryError) and ((e.status is None and not getattr(e, "unsure", False))
                                             or (e.status == 503 and e.body.get("code") == MAINTENANCE_CODE))


def _reason(e: Exception) -> str:
    if isinstance(e, FilamentGone):
        from ..station.page import say
        return say("save_filament_gone")
    refused = datastore_mode.refusal_from(e)
    if refused is not None:
        return datastore_mode.REASONS.get(refused.reason, refused.reason)
    if isinstance(e, records.DatabaseError):
        from ..station.page import say
        return say("save_db_refused")
    if isinstance(e, moved_store.Unreachable):
        from ..station.page import say
        return say("save_db_unanswered")
    if isinstance(e, OSError):
        return e.strerror or type(e).__name__
    if isinstance(e, InventoryError) and e.body.get("code") == MAINTENANCE_CODE:
        return str(e.body.get("message") or e)
    return getattr(e, "said", "") or str(e) or type(e).__name__


def _make(sm, rec: dict, marks: list[dict], known: tuple | None = None) -> None:
    """Make the spools that are missing, link the tag and store the result; the caller holds `_LOCK`. `marks`: the spools
    that are there. `known`: what `_plan` read just now. Raises SavePending when the inventory cannot say now, and after any
    other error, so that the keeper goes on. When nothing was made the save is off: AddFailed for a refusal, else what says
    that it may be sent again."""
    placed, result, stock = copy.deepcopy(rec["placed"]), AddResult(), Stock(sm, rec, marks)
    try:
        vendors, fils, exact = known or _known_again(sm, rec)
        mutations._write_items(sm, placed, vendors, fils, result, False, exact, once=stock)
    except Exception as e:  # noqa: BLE001 - whatever it is, the save ends or waits: it never keeps its tag unseen
        _stopped(rec, stock, marks, result, e)
    else:
        try:
            _link(sm, rec, stock, result)
        except Exception as e:  # noqa: BLE001 - the spool is there
            _wait(rec, _rows_of_made(stock), e)
    result.added, result.saved = _written(rec, stock)
    rec.update(rows=stock.rows(), events=_events(rec, stock), result=dataclasses.asdict(result), phase=records.MADE,
               outcome=rec["outcome"] or "saved", looks=0, why="")
    records.keep(rec)


def _known_again(sm, rec: dict) -> tuple[dict, dict, dict]:
    """What `_plan` had, read again after a stop."""
    vendors, products, fils = mutations._known_products(sm)
    by_id = {f["id"]: f for f in products}
    return vendors, fils, {int(i): by_id[fid] for i, fid in rec["exact"].items() if fid in by_id}


def _stopped(rec: dict, stock: Stock, marks: list[dict], result: AddResult, e: Exception) -> None:
    """The writing ended early. Returns when the save ends with the spools it has: the inventory refused the next one."""
    try:
        rows = stock.rows()
    except (InventoryError, datastore_mode.DatastoreRefused):
        _wait(rec, _rows_of(marks), e)          # nobody can say what the last request did
    if rows and (_is_refused(e) or isinstance(e, FilamentGone)):
        rec.update(outcome="partly", refusal=_reason(e))
        return
    if rows or marks or stock.unsure:           # without an answer the request may still arrive: the keeper looks later
        _wait(rec, rows or _rows_of(marks), e)
    try:
        records.remove(rec["key"])
    except records.CANNOT_STORE as why:         # it keeps its reservation until the keeper can remove it
        log.warning("the record of save %s, which made nothing, cannot be removed: %s", rec["key"][:12], why)
        look_again()
    if _is_refused(e) or isinstance(e, FilamentGone):
        raise AddFailed(f"the inventory refused: {_reason(e)}", result) from e
    raise (datastore_mode.refusal_from(e) or SaveUnavailable(reason=_reason(e))) from e


def _wait(rec: dict, rows: list[dict], e: Exception) -> None:
    """Leave the save to the keeper, or to its client's next try."""
    rec.update(rows=rows, why=_reason(e))
    records.keep(rec)
    look_again()
    log.warning("save %s waits with %d of %d spools: %s", rec["key"][:12], len(rows), rec["total"], e)
    raise (SavePending if rows else SaveUnknown)([r["id"] for r in rows], rec["total"]) from e


def _link(sm, rec: dict, stock: Stock, result: AddResult) -> None:
    """Link the save's tag to its spool, never by force. A tag that is linked there already is done."""
    if rec["tag"] != records.RESERVED:
        if rec["uid"] is not None:
            result.lines.append("tag not linked: it can only be linked when exactly one opened spool is added")
        return
    sid, uid = stock.made[0][1]["id"], rec["uid"]
    try:
        mutations._pkg_fn("link_tag", mutations.link_tag)(sm, sid, uid, force=False, dry=False,
                                                          keep_sealed=rec["keep_sealed"], _events=False, _save=rec["key"])
    except TagConflict as e:
        why = str(e)
    except InventoryError as e:
        if not _is_refused(e):
            raise
        why = _reason(e)
    except RuntimeError as e:                   # the inventory answered, and the tag is not on the spool
        why = str(e)
    else:
        rec["tag"] = "linked"
        result.lines.append(f"linked tag {uid} to spool {sid}")
        return
    rec["tag"], result.tag_refused = "refused", why
    result.lines.append(f"tag not linked: {why}")


def _written(rec: dict, stock: Stock) -> tuple[list[dict], list[dict]]:
    """The placed items that got a spool, and what the intake history keeps of them."""
    added, saved, left = [], [], list(stock.made)
    for it in rec["placed"]:
        mine, left = left[:it["count"]], left[it["count"]:]
        if mine:
            values = {k: v for k, v in it.items() if k not in ("_i", "duplicate_product")}
            added.append(values)
            saved.append({"values": values, "spool_ids": [spool["id"] for _, spool, _ in mine],
                          "filament_id": mine[0][2]["filament_id"]})
    return added, saved


def _events(rec: dict, stock: Stock) -> list[dict]:
    """The events of this save, with the facts as they were saved, whatever happened to the spools since."""
    found = []
    for number, spool, body in stock.made:
        place, grams = body["location"], min(body["remaining_weight"], body["initial_weight"])
        found.append(_event(rec, "spool.added", number, spool, after_location=place, after_grams=body["remaining_weight"]))
        if rec["tag"] == "linked" and not rec["keep_sealed"]:       # linking opened it
            found.append(_event(rec, "spool.opened", number, spool, before_location=place, after_location=place,
                                before_grams=grams, after_grams=grams, before_tag="", after_tag=rec["uid"],
                                before_first_used="", before_comment=body["comment"], took_tag_from=""))
    return found


def _event(rec: dict, kind: str, number: int, spool: dict, **values) -> dict:
    subject, data = event_sink.spool_event(kind, spool, spool["id"], **values)
    return {"kind": kind, "number": number, "subject": subject, "state": "due" if rec["audited"] else "off",
            "data": {**data, "batch": rec["batch"], "save": f"{rec['save']}:{number}"}}


def _answer(rec: dict) -> AddResult:
    if rec["outcome"] == "partly":
        raise SavePartly([r["id"] for r in rec["rows"]], rec["total"], reason=rec["refusal"])
    if rec["outcome"] == GIVEN_UP:
        raise SaveGivenUp([r["id"] for r in rec["rows"]], rec["total"])
    result = AddResult(**rec["result"])
    result.finishing = rec["phase"] != records.CLOSED or records.is_kept(rec["key"])
    return result


def _close(rec: dict, outcome: str) -> None:
    """Nothing is done for this save any more."""
    rec.update(phase=records.CLOSED, outcome=outcome, stamp=int(time.time()), placed=[], exact={}, events=[],
               result=rec["result"] or dataclasses.asdict(AddResult()))
    if not records.keep(rec):
        look_again()


# ---------------------------------------------------------------- after the lock

def finish(key: str, *, fresh: bool = False) -> dict | None:
    """Write what follows a save whose spools are there: the intake history, the product lines and the events. The record
    as it is then, `closed` when all is done. `fresh`: this process made the spools just now, so an event that is `due`
    was never written and needs no search."""
    rec = records.load(key)
    if rec is not None and rec["phase"] == records.CLOSED and records.is_kept(key):
        records.keep(rec)                           # only the disk was missing
    if rec is None or rec["phase"] != records.MADE:
        return rec
    if not rec["lined"]:
        _record_lines(rec["result"]["added"])       # before _FINISH: it may wait for a build, and may run twice
    with _FINISH:
        rec = records.load(key)
        if rec is None or rec["phase"] != records.MADE:
            return rec
        rec["lined"] = True
        failed = [why for why in (_write_history(rec), _publish(rec, fresh)) if why]
        done, rec["why"] = not failed, "; ".join(failed)
        if done:
            _close(rec, rec["outcome"])
        else:
            records.keep(rec)
    if not done or records.is_kept(key):
        look_again()
    return rec


def _write_history(rec: dict) -> str:
    """Why the history is not written, or nothing."""
    if rec["recorded"] == "done":
        return ""
    try:
        at = datetime.datetime.fromisoformat(rec["at"]).astimezone().isoformat(timespec="seconds")
        rec["result"]["history_id"] = intake_history.record_save(rec["result"]["saved"], save_key=rec["save"], at=at,
                                                                 **rec["history"])
    except datastore_mode.DatastoreRefused as e:
        log.warning("the intake history of save %s waits (%s). %s", rec["key"][:12], e.reason, e.action)
        return _unwritten("history", e)
    except Exception as e:  # noqa: BLE001 - the spools are there; the history is tried again
        log.exception("the intake history of save %s cannot be written now", rec["key"][:12])
        return _unwritten("history", e)
    rec["recorded"] = "done"
    return ""


def _unwritten(what: str, e: Exception | None = None) -> str:
    from ..station.page import say
    return say(f"save_{what}_waits") + (f" ({_reason(e)})" if e is not None else "")


def _publish(rec: dict, fresh: bool) -> str:
    """Write the events that are missing, in order, up to the first one that is not known to be stored: why that one is
    not, or nothing."""
    at = datetime.datetime.fromisoformat(rec["at"])
    since = (at - EARLIER).strftime("%Y-%m-%dT%H:%M:%SZ")
    for ev in rec["events"]:
        if ev["state"] in ("done", "off"):
            continue
        first, ev["state"] = fresh and ev["state"] == "due", "unsure"
        try:
            known = event_sink.emit_once(ev["kind"], ev["subject"], ev["data"], field="save", since_at=since, first=first,
                                         actor=rec["actor"], at=at)
        except datastore_mode.DatastoreRefused as e:
            log.warning("an event of save %s waits (%s). %s", rec["key"][:12], e.reason, e.action)
            return _unwritten("activity", e)
        except Exception as e:  # noqa: BLE001 - the spools are there; the event is tried again
            log.exception("an event of save %s cannot be written now", rec["key"][:12])
            return _unwritten("activity", e)
        if not known:
            return _unwritten("activity")
        ev["state"] = "done"
    return ""


# ---------------------------------------------------------------- what a stop or a failure left

def recover(sm) -> bool:
    """Finish the saves that are not finished, without their clients. True: something is left, try again later."""
    if demo.is_on():                        # the real records wait until the demo ends
        return bool(records.keys())
    again = False
    if datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG:     # the inventory keeps the stations' saves
        from . import save_intent
        again = save_intent.recover(sm)
    try:
        found = records.keys()
    except (OSError, datastore_mode.DatastoreRefused) as e:
        log.warning("the records of saves cannot be read now: %s", e)
        return True
    for key in found:
        why = ""
        try:
            if not _take_up(sm, key):
                continue
        except AddFailed as e:
            log.info("save %s made nothing and is off: %s", key[:12], e)
            continue
        except SavePending as e:            # its record has the reason
            log.warning("save %s waits: %s", key[:12], e)
        except (SaveError, InventoryError, OSError, datastore_mode.DatastoreRefused) as e:
            log.warning("save %s waits: %s", key[:12], e)
            why = _reason(e)
        except Exception as e:  # noqa: BLE001 - one save's trouble must not keep the others waiting
            log.exception("save %s could not be finished", key[:12])
            why = _reason(e)
        again = True
        try:
            with _LOCK, _FINISH:
                records.count_look(key, why)
        except (OSError, ValueError, datastore_mode.DatastoreRefused) as e:
            log.warning("the record of save %s cannot be read: %s", key[:12], e)
    return again


def tidy() -> None:
    """Remove the records that are old enough; what cannot be removed now is tried the next day."""
    if demo.is_on():
        return
    try:
        records.tidy()
    except (OSError, datastore_mode.DatastoreRefused) as e:
        log.warning("the records of saves cannot be tidied: %s", e)


def give_up(number: str) -> bool:
    """End an unfinished save for good, as a person asks in Checks: its spools stay as they are, nothing more is made or
    told, and its tag is free. `number`: the start of its key, as Checks gives it. False: there is no such save, or it got
    through meanwhile. The history and the activity of spools that are all made are dropped only when they still cannot be
    written now and Checks shows the save for that."""
    key = next((k for k in records.keys() if k.startswith(number)), None) if len(number) >= records.SHOWN else None
    if key is None:
        from . import save_intent     # it imports this module
        return save_intent.give_up(number)     # ENTERPRISE_PG: a station save's pending tag
    try:
        finish(key)
    except Exception as e:  # noqa: BLE001 - what cannot be finished is what a person gives up
        log.warning("save %s cannot be finished before it is given up: %s", key[:12], e)
    with _LOCK, _FINISH:
        rec = records.load(key)
        if rec is None or rec["phase"] == records.CLOSED or (rec["phase"] == records.MADE and rec["looks"] < records.LOOKS):
            return False
        _close(rec, GIVEN_UP if rec["phase"] == records.PLANNED else rec["outcome"])
    log.warning("save %s is given up with %d of %d spools", key[:12], len(rec["rows"]), rec["total"])
    return True


def _take_up(sm, key: str) -> bool:
    """Finish one save. True: something is left of it."""
    try:
        rec = records.load(key)
    except records.NewerRecord:
        return False
    except ValueError:
        records.set_aside(key)
        return False
    if rec is None or (rec["phase"] == records.CLOSED and not records.is_kept(key)):
        return False
    if rec["phase"] == records.CLOSED:
        return not records.keep(rec)
    if rec.get("theirs") and time.time() - rec["stamp"] < THEIRS_S:
        return False                        # the command line may still be at it; its repeat or a later start finishes it
    _require_marks(sm)
    with event_sink.held(), _LOCK:
        rec = records.load(key)             # as a client's retry left it meanwhile
        if rec is None or rec["phase"] == records.CLOSED:
            return records.is_kept(key)
        if rec["authority"] != client_authority(sm):
            log.warning("save %s is closed: the inventory was replaced", key[:12])
            _close(rec, "replaced")
            return records.is_kept(key)
        marks = inventory_provider(sm).saved_spools(rec["save"])
        if rec["phase"] == records.PLANNED:
            if _gone(rec, marks):
                log.warning("save %s is closed: spools of it are gone", key[:12])
                _close(rec, "lost")
                return records.is_kept(key)
            if not marks:
                log.info("save %s made nothing before it stopped; its tag is free again", key[:12])
                records.remove(key)
                return False
            _make(sm, rec, marks)
        elif gone := _gone(rec, marks):     # nothing is told about a spool that is not proven to be this save's
            rec.update(outcome="lost", recorded="done", lined=True,
                       events=[e for e in rec["events"] if e["number"] not in gone])
            records.keep(rec)
    rec = finish(key)
    return rec is not None and (rec["phase"] != records.CLOSED or records.is_kept(key))


_keeper: Keeper | None = None  # the running keeper of this process: it finishes what a request left


def look_again() -> None:
    """Something is left to finish: look at it in RETRY_S."""
    if _keeper is not None:
        _keeper.later()


class Keeper:
    """Finishes the Hub's unfinished saves at its start, and every RETRY_S while something is left. Removes old records at
    the start and every TIDY_S."""

    def __init__(self, sm):
        self._sm = sm  # the Hub's inventory
        self._lock = threading.Lock()  # guards the three below
        self._timer: threading.Timer | None = None  # the next look
        self._daily: threading.Timer | None = None  # the next removal of old records
        self._stopped = False  # the Hub is ending

    def start(self) -> None:
        global _keeper
        _keeper = self
        self.later(0)
        self._tidy_in(0)

    def stop(self) -> None:
        global _keeper
        if _keeper is self:
            _keeper = None
        with self._lock:
            self._stopped = True
            for timer in (self._timer, self._daily):
                if timer is not None:
                    timer.cancel()

    def _tidy_in(self, pause: float) -> None:
        with self._lock:
            if not self._stopped:
                self._daily = threading.Timer(pause, self._tidy)
                self._daily.daemon = True
                self._daily.start()

    def _tidy(self) -> None:
        try:
            tidy()
        except Exception:  # noqa: BLE001 - tomorrow may go better
            log.exception("the records of saves cannot be tidied")
        self._tidy_in(TIDY_S)

    def later(self, pause: float | None = None) -> None:
        with self._lock:
            if self._stopped or self._timer is not None:
                return
            self._timer = threading.Timer(RETRY_S if pause is None else pause, self._look)
            self._timer.daemon = True
            self._timer.start()

    def _look(self) -> None:
        with self._lock:
            self._timer = None
        try:
            again = recover(self._sm)
        except Exception:  # noqa: BLE001 - the next look may go better
            log.exception("the unfinished saves could not be taken up")
            again = True
        if again:
            self.later()
