"""The corrections waiting to be shared ("Share corrections"): the Hub's thin pass-through to the local reader's queue
(local_reader.feedback_*), one set of functions for the setup page, the phone app's API and the phone web app. The queue
lives in the reader; the Hub keeps nothing, and the upload is the reader's own (the Send job, `spoolwarden local-intake
corrections send`, only asks the reader to do it: the Hub names no address and makes no new outbound connection).

    waiting(cfg)          {opt_in, endpoint_configured, count, bytes, bundle_mb, capabilities, entries, not_queued}
                          each entry also has `record` (the Recently added record it was made from) and `photos`
                          (that record's photo count); a record that is gone: no `record`, `photos` 0; `review` is the
                          code of the whole list as it is now (review_code)
    retry(rid)            queue a record's correction again (it was shown as not queued): its new state
    remove(cfg, id)       {ok, removed: id}
    remove_all(cfg)       {ok, removed: n}
    photo(cfg, id, n, digest)  the bytes of one queued photo (n from 1), only while they are the ones the list named by
                          `digest`, so the page shows what a send carries
    package(cfg[, review])  the zip of the corrections waiting (bytes) and the name to save it as; with `review` only while
                          the list is still the one with that code
    reviewed(cfg, ids, review)  the corrections waiting with these ids, if they are still the ones reviewed
    send(cfg, selection)  asks the reader to send exactly these and waits for the result; {ok, sent}
    leave_pending(ids, review), take_pending()   the reviewed selection on its way from the page to the job

What was reviewed is named by `review_code`: a hash over each correction's id, revision, values and note, the digests of
its photos and the reader's digest of it all. Anything added later is not in it and stays waiting.

Store refusals propagate as DatastoreRefused. Other failures use CorrectionsError(status, code, text): the text is the Hub's words (shown as they are), the codes are
no_reader | no_feedback | unreachable | unauthorized | feedback_disabled | empty | not_found | too_large |
upload_failed | conflict | reader_error | sharing_off | changed | too_old | send_running | unknown | no_review |
photo_gone, and the page's route adds too_many."""
from __future__ import annotations

import hashlib
import json
import time

from . import demo, local_reader, modules, moved_store

NO_READER = ("The Label Reader: On this Hub is not on, so there are no corrections waiting. Turn it on in Features "
             "first.")
NO_FEEDBACK = ("This Label Reader is too old to keep corrections for sharing. Update it, then try again.")
UNREACHABLE = "The reader does not answer, so the corrections waiting cannot be reached. They are kept."
FEEDBACK_OFF = "Share corrections is switched off in the reader. Switch it on first."
EMPTY = "No corrections are waiting."
NOT_FOUND = "That correction is not waiting any more."
TOO_LARGE = "The corrections waiting are too big to make one package. Remove some, then try again."
UPLOAD_FAILED = "The reader could not send the corrections. They are still waiting; try again later."
SHARING_OFF = "Share corrections is off, so nothing was sent. The corrections waiting are kept."  # refusal of a send
CHANGED = ("The corrections waiting have changed since you looked at them. Nothing was sent. Look at the list again, then "
           "send.")  # refusal of a send or a package whose list is out of date
TOO_OLD = ("This Label Reader is too old to send only the corrections you looked at, so nothing was sent. Update it, then "
           "try again.")  # refusal of a send through a reader without digests or the reviewed send
SEND_RUNNING = "The reader is already sending corrections. Wait until it has finished."  # a second send meanwhile
UNKNOWN = ("The result is unknown: the recipient may already have these corrections. Sending them again can deliver them "
           "twice.")  # the page knows this sentence by its first words
NO_REVIEW = "Look at the corrections waiting first, then send them from that list. Nothing was sent."  # nothing named
PHOTO_GONE = ("A photo waiting to be sent cannot be read, so nothing was sent. Remove that correction, then send the "
              "others.")  # refusal of a send with a photo nobody can look at
SEND_MAX = 500  # corrections the page sends at once: the helper's request holds no more ids (helper/ops_system.py)
TOO_MANY = (f"The page sends at most {SEND_MAX} corrections at once, and more are waiting. Nothing was sent. Remove some, or "
            "send them all with the command: sudo spoolwarden label-reader corrections send")  # refusal of such a send
PENDING = "corrections-send.xml"  # in the settings folder, root only: what the page reviewed, until the job takes it
PENDING_MAX_AGE = 15 * 60  # seconds after which a selection whose job never ran is not sent any more
UNAUTHORIZED = "The reader did not accept the Hub's token. Set the token again in Settings > Label Reader."

# the client's error kinds, in the Hub's refusal style: (status, code, text); None keeps the reader's own sentence
_MAP = {"unreachable": (503, "unreachable", UNREACHABLE), "unauthorized": (502, "unauthorized", UNAUTHORIZED),
        "feedback_disabled": (409, "feedback_disabled", FEEDBACK_OFF), "empty": (409, "empty", EMPTY),
        "not_found": (404, "not_found", NOT_FOUND), "too_large": (413, "too_large", TOO_LARGE),
        "upload_failed": (502, "upload_failed", UPLOAD_FAILED),
        "selection_changed": (409, "changed", CHANGED), "too_old": (409, "too_old", TOO_OLD),
        "send_running": (409, "send_running", SEND_RUNNING), "unknown": (502, "unknown", UNKNOWN),
        "conflict": (409, "conflict", "The reader already has this correction.")}


class CorrectionsError(Exception):
    def __init__(self, status: int, code: str, text: str, **extra):
        super().__init__(text)
        self.status, self.code, self.extra = status, code, extra


def _wrap(e: local_reader.LocalReaderError) -> CorrectionsError:
    status, code, text = _MAP.get(e.code) or (502, "reader_error", f"The reader refused: {e}")
    return CorrectionsError(status, code, text)


def _ready(cfg: dict) -> dict:
    """The reader's capabilities when it is on, answers and has the correction queue: else the refusal that says which."""
    if demo.is_on():
        raise CorrectionsError(409, demo.NOT_IN_DEMO_CODE, demo.NOT_IN_DEMO)
    if "local_intake" not in modules.enabled(cfg):
        raise CorrectionsError(409, "no_reader", NO_READER)
    from .share_corrections import check_health_refusal
    h = local_reader.health(cfg)
    check_health_refusal(h)
    if h["api_version"] is None:
        raise CorrectionsError(503, "unreachable", UNREACHABLE)
    if not h["capabilities"]["feedback"]:
        raise CorrectionsError(409, "no_feedback", NO_FEEDBACK)
    return h["capabilities"]


def waiting(cfg: dict) -> dict:
    caps = _ready(cfg)
    try:
        out = local_reader.feedback_list(cfg)
    except local_reader.LocalReaderError as e:
        raise _wrap(e) from None
    return {**out, "entries": _with_records(out["entries"]), "bytes": round(out["bundle_mb"] * 1048576),
            "capabilities": caps, "not_queued": not_queued(), "review": review_code(out["entries"]),
            "send_max": SEND_MAX}


def review_code(entries: list[dict]) -> str | None:
    """The code of exactly these corrections, as reviewed: their values, notes and photos; None when a reader is too old to
    say what they hold."""
    if not all(isinstance(e.get("id"), str) and isinstance(e.get("revision"), int) and isinstance(e.get("digest"), str)
               and isinstance(e.get("photo_digests"), list) for e in entries):
        return None
    shown = ("id", "revision", "digest", "photo_digests", "predicted", "corrected", "note")
    lines = sorted(json.dumps([e.get(k) for k in shown], sort_keys=True) + "\n" for e in entries)
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()[:32]


def sharing_on() -> None:
    """Refuse when Share corrections is off now (read again: it may have been switched off since the list was shown)."""
    from . import config, share_corrections
    if not share_corrections.saved(config.load()):
        raise CorrectionsError(409, "sharing_off", SHARING_OFF)


def reviewed(cfg: dict, ids, review) -> list[dict]:
    """The corrections waiting named by `ids`, only while `review` is still their code."""
    entries = waiting(cfg)["entries"]
    sharing_on()
    if not entries:
        raise CorrectionsError(409, "empty", EMPTY)
    if not isinstance(ids, list) or not ids or not isinstance(review, str) or not review:
        raise CorrectionsError(409, "no_review", NO_REVIEW)
    if review_code(entries) is None:
        raise CorrectionsError(409, "too_old", TOO_OLD)
    chosen = [e for e in entries if e["id"] in ids]
    if len(chosen) != len(ids) or review_code(chosen) != review:
        raise CorrectionsError(409, "changed", CHANGED)
    if not all(all(e["photo_digests"]) for e in chosen):
        raise CorrectionsError(409, "photo_gone", PHOTO_GONE)
    return chosen


def photo(cfg: dict, eid: str, number: int, digest: str | None) -> bytes:
    """The queued photo `number` (from 1) of a correction waiting, if its bytes are the ones `digest` names."""
    _ready(cfg)
    try:
        data = local_reader.feedback_image(cfg, eid, number - 1)
    except local_reader.LocalReaderError as e:
        raise _wrap(e) from None
    if hashlib.sha256(data).hexdigest() != digest:
        raise CorrectionsError(409, "changed", CHANGED)
    return data


def _pending_path():
    from . import config
    return config.paths().etc / PENDING


def leave_pending(ids: list[str], review: str) -> None:
    from .profiles import statexml
    statexml.write(_pending_path(), {"at": int(time.time()), "review": review, "ids": list(ids)}, mode=0o600,
                   state_owned=False, keep_old_form=False)


def drop_pending() -> None:
    from . import safe_fs
    safe_fs.unlink(_pending_path(), missing_ok=True)


def take_pending() -> tuple[list[str], str]:
    """(ids, review code) the page left, once: the file is deleted first, so no later send can find it."""
    from .profiles import statexml
    got = statexml.read(_pending_path(), mode=0o600, state_owned=False, keep_old_form=False)
    drop_pending()
    if not isinstance(got, dict) or not 0 <= time.time() - (got.get("at") or 0) <= PENDING_MAX_AGE:
        raise CorrectionsError(409, "no_review", NO_REVIEW)
    return [str(i) for i in got.get("ids") or []], str(got.get("review") or "")


def _kept(d) -> bool:
    """The record's folder holds its record: `record.xml` or, from before the move, `record.json`.
    In the database: its row is there."""
    if moved_store.in_database("S15"):
        from . import intake_history
        try:
            intake_history._load(d.name)
        except intake_history.HistoryError:
            return False
        return True
    return (d / "record.xml").is_file() or (d / "record.json").is_file()


def _with_records(entries: list[dict]) -> list[dict]:
    """Each entry gets `record` and `photos`: the record the Hub queued it from, by the entry ids the share queue
    keeps (else by the reader's own key, `<record>` or `<record>.<n>`); a record that is gone leaves no `record`."""
    from . import intake_history, share_queue
    known = share_queue.entry_records()
    out = []
    for src in entries:
        e = {k: v for k, v in src.items() if k not in ("record", "photos")}
        e["photos"] = 0
        rid = known.get(str(src.get("id")))
        if rid is None and isinstance(src.get("record"), str):
            rid = src["record"].split(".")[0]
        try:
            kept = bool(rid) and _kept(intake_history._dir(rid))
            n = len(intake_history._photos(intake_history._dir(rid))) if kept else None
        except intake_history.HistoryError:
            n = None
        if n is not None:
            e["record"], e["photos"] = rid, n
        out.append(e)
    return out


def not_queued() -> list[dict]:
    """The records whose correction the reader did not take (share_queue "not_queued"), newest first: {record, at,
    name, reason}. They are not waiting, not counted, not in the package and not sent; each can be retried."""
    from . import intake_history, share_queue
    out = []
    try:
        for rid in intake_history._ids_newest_first():
            st = share_queue.state(rid)
            if st["state"] != "not_queued":
                continue
            try:
                rec = intake_history._summary(intake_history._load(rid))
            except (intake_history.HistoryError, OSError):
                continue
            sp = (rec.get("spools") or [{}])[0]
            out.append({"record": rid, "at": rec.get("at"), "name": " ".join(
                str(x) for x in (sp.get("vendor"), sp.get("name")) if x) or None, "reason": st["reason"]})
    except OSError:
        pass
    return out


def retry(rid: str) -> dict:
    """Queue a record's correction again, now; its new share state ({state, reason, entries})."""
    from . import intake_history, share_queue
    if demo.is_on():
        raise CorrectionsError(409, demo.NOT_IN_DEMO_CODE, demo.NOT_IN_DEMO)
    try:
        intake_history._load(rid)
    except intake_history.HistoryError:
        raise CorrectionsError(404, "not_found", "That record is no longer kept.") from None
    return share_queue.retry(rid)


def remove(cfg: dict, entry_id: str) -> dict:
    _ready(cfg)
    try:
        local_reader.feedback_delete(cfg, entry_id)
    except local_reader.LocalReaderError as e:
        raise _wrap(e) from None
    return {"ok": True, "removed": str(entry_id)}


def remove_all(cfg: dict) -> dict:
    """Every waiting correction, one by one; a failure part-way says how many went (`removed` in the refusal)."""
    _ready(cfg)
    try:
        ids = [str(e.get("id")) for e in local_reader.feedback_list(cfg)["entries"] if e.get("id") is not None]
    except local_reader.LocalReaderError as e:
        raise _wrap(e) from None
    done = 0
    for eid in ids:
        try:
            local_reader.feedback_delete(cfg, eid)
        except local_reader.LocalReaderError as e:
            if e.code == "not_found":           # taken out by another phone meanwhile: it is gone, as wanted
                done += 1
                continue
            err = _wrap(e)
            err.extra["removed"] = done
            raise err from None
        done += 1
    return {"ok": True, "removed": done}


def package(cfg: dict, review: str | None = None) -> tuple[bytes, str]:
    """(the zip, the file name to save it as): the corrections waiting as a send would pack them. With `review` the list
    is read before and after, so the file holds exactly the list with that code (an id is never used twice)."""
    def same() -> None:
        if review is not None and waiting(cfg)["review"] != review:
            raise CorrectionsError(409, "changed", CHANGED)
    _ready(cfg)
    try:
        same()
        data = local_reader.feedback_bundle(cfg)
        same()
    except local_reader.LocalReaderError as e:
        raise _wrap(e) from None
    return data, f"spoolwarden-corrections-{time.strftime('%Y-%m-%d')}.zip"


def send(cfg: dict, selection: list[dict]) -> dict:
    """Ask the reader to send exactly `selection` (from `reviewed`), to wherever it sends it itself. The reader checks
    every digest again and packs nothing else; returns when it has finished, with its own count."""
    _ready(cfg)
    if review_code(selection) is None:
        raise CorrectionsError(409, "too_old", TOO_OLD)
    sharing_on()
    try:
        out = local_reader.feedback_submit(cfg, selection)
    except local_reader.LocalReaderError as e:
        raise _wrap(e) from None
    return {"ok": True, "sent": out["submitted_count"]}
