"""Intake history: the last N spool additions, their photos, what the AI read, and every later revision.

A record is made when a save succeeds (`record_save`, from the add paths: the API, the kit's phone web app, the intake
station, the CLI). A save that followed a label read names its `read_id`; the read's photos and result were set aside by
`stash_read` when the read succeeded (`pending/<read_id>`, kept PENDING_TTL), and move into the record.

    <state>/intake-history/<id>/record.xml    the record (below); a record.json from before is read, and moved once
    <state>/intake-history/<id>/photo<n>.jpg  the photos actually sent to the AI (n from 1)
    <state>/intake-history/pending/<read_id>/ a read not saved yet: read.xml + photo<n>.jpg

share.json (share_queue.py): the corrections of this record waiting on the reader, or why one was not queued.
record.xml: {id, at, source, device, state, read_id, read: {items, hint, engine} | null, weight, tag,
              saved: [{item, values, spool_ids, filament_id}], revisions: [...], proposals: {...}}

Revisions change Spoolman (`apply`) without ever editing a filament other spools share: identity fields (vendor, name,
material, colour) or any field of a shared filament re-link the record's spools to a filament with the new values
(found, else created); a filament only this record's spools use is edited in place. A filament left with no spools
is reported (`orphaned`), never deleted. The spools keep their tag, opened state, location and used weight. Every
revision can be undone, newest first (`undo`).

Photos are the owner's data: on this server only, in the backup with the rest of the state, sent only to the AI the
owner configured and only when the owner asks for a revision. The number kept is the setting `intake.history_keep`
(default KEEP_DEFAULT, 0 = keep none); the oldest go first, photos with their record."""
from __future__ import annotations

from spoolwarden.inventory_port import inventory_provider
from spoolwarden.inventory_client import InventoryError

import datetime
import hashlib
import io
import json
import logging
import re
import secrets
import shutil
import threading
import time
from pathlib import Path

from . import config, datastore_mode, demo, event_sink, moved_store, read_confidence, safe_fs, spool_reuse
from .pairing import _write_atomic, make_state_dir
from .profiles import lines as lines_mod, statexml

log = logging.getLogger(__name__)

HISTORY = "intake-history"
PENDING = "pending"
PENDING_TTL = 24 * 3600
KEEP_DEFAULT = 20
KEEP_MAX = 500
PROPOSAL_TTL = 3600
SOURCES = ("phone", "web", "station", "cli")
# The item fields a record keeps and a revision may change (the add's own item fields)
FIELDS = ("vendor", "name", "material", "color_hex", "net", "tare", "density", "nozzle", "bed", "nozzle_range",
          "bed_range", "price_per_kg", "line")
IDENTITY = ("vendor", "name", "material", "color_hex")
ID = re.compile(r"[0-9a-f]{12}")
READ_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# the answer for a record id the Hub does not have (never was, or pruned); the CLI names the id it was given
NO_RECORD = "That record is not in Recently added. Only the newest additions are kept."
_LOCK = threading.RLock()                   # the history folder: new records, pruning
_RECORD_LOCKS: dict[str, threading.Lock] = {}


def _record_lock(rid: str) -> threading.Lock:
    """One lock per record for a change (apply, undo, a proposal): a slow Spoolman holds only that record, never the
    list, a record's view or a photo (their files are written atomically, so a read needs no lock)."""
    if not isinstance(rid, str) or not ID.fullmatch(rid):
        raise HistoryError(404, "not_found", NO_RECORD)
    with _LOCK:
        return _RECORD_LOCKS.setdefault(rid, threading.Lock())


class HistoryError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


# ---------------------------------------------------------------- storage

def _root() -> Path:
    return demo.where(config.paths().state / HISTORY, HISTORY)


def keep(cfg: dict | None = None) -> int:
    v = ((cfg if cfg is not None else config.load()).get("intake") or {}).get("history_keep")
    if isinstance(v, bool) or not isinstance(v, int):
        return KEEP_DEFAULT
    return max(0, min(KEEP_MAX, v))


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _dir(rid: str) -> Path:
    if not isinstance(rid, str) or not ID.fullmatch(rid):
        raise HistoryError(404, "not_found", NO_RECORD)
    return _root() / rid


def _repo():
    """The intake tables (ENTERPRISE_PG), loaded when first used."""
    from .enterprise.store.repos import intake_state_a
    return intake_state_a


def _records_in_database() -> bool:
    return moved_store.in_database("S15")


def _pending_in_database() -> bool:
    return moved_store.in_database("S14")


class _StoredPhoto:
    """A photo in the database, used where the file's path is: `parent` is the folder its record would have."""

    def __init__(self, folder: Path, n: int) -> None:
        self.parent = folder  # names the record or the read set aside; nothing is there
        self.n = n  # photo number

    def read_bytes(self) -> bytes:
        with moved_store.reading() as tx:
            data = _repo().photo(tx, self.parent.name, self.n, set_aside=self.parent.parent.name == PENDING)
        if data is None:                    # pruned meanwhile
            raise FileNotFoundError(str(self))
        return data

    def __str__(self) -> str:
        return f"photo{self.n}.jpg (in the database)"


def _guard_record(folder: Path) -> Path:
    if _records_in_database():
        return folder                       # the store is the table: in_database has guarded it
    datastore_mode.guard_store("S15", folder.parent)
    datastore_mode.guard_store("S15", folder)
    return folder


def _guard_pending(folder: Path) -> Path:
    if _pending_in_database():
        return folder
    datastore_mode.guard_store("S14", folder.parent)
    datastore_mode.guard_store("S14", folder)
    datastore_mode.guard_store("S15", folder.parent.parent)
    return folder


def _old_form(data) -> bytes:
    """record.json as v0.6.2 wrote it: json.dumps(rec, indent=1), no newline."""
    return json.dumps(data, indent=1).encode("utf-8")


def _read_record(path: Path):
    """The record at `path` (given by its JSON name): record.xml, else record.json, moved to XML once. The record's
    own `version` counter is the root's `version`, so a record from before it keeps counting from 0."""
    if _records_in_database():
        with moved_store.reading() as tx:
            return _repo().record(tx, path.parent.name)
    _guard_record(path.parent)
    if not statexml.xml_path(path).exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = None
        if isinstance(old, dict):
            _guard_record(path.parent)
            statexml.migrate(path, {**old, "version": _version(old)}, mode=0o600, old_format=_old_form)
    _guard_record(path.parent)
    return statexml.read(path, keep_version=True, mode=0o600)


def _load(rid: str) -> dict:
    d = _dir(rid)
    rec = _read_record(d / "record.json")
    if not isinstance(rec, dict):
        raise HistoryError(404, "not_found", NO_RECORD)
    return rec


def _version(rec: dict) -> int:
    """Counts every change to `saved` or `revisions` (apply, split, Undo); a record from before it has 0."""
    v = rec.get("version")
    return v if isinstance(v, int) else 0


def _save(rec: dict, what: str | None = None) -> bool:
    """Store the record. In the database a `what` record.changed event goes in the same transaction (T05-4) and
    True is returned; False: the files, where the caller sends the event after the change, as before."""
    d = _guard_record(_dir(rec["id"]))
    if _records_in_database():
        with moved_store.transaction("S15") as tx:
            _repo().save_record(tx, {**rec, "version": _version(rec)}, time.time())
            if what is not None:
                event_sink.emit("record.changed", {"type": "hub"}, {"record": str(rec["id"]), "what": what})
        return True
    make_state_dir(d)
    _write_record(_guard_record(d), rec)
    return False


def _write_record(d: Path, rec: dict) -> None:
    out = {**rec, "version": _version(rec)}
    # one release: v0.6.2 lists and reads the records by record.json after a rollback
    statexml.write(d / "record.json", out, mode=0o600, old_format=_old_form)


def _photos(d: Path) -> list[Path]:
    if d.parent.name == PENDING:
        _guard_pending(d)
    else:
        _guard_record(d)
    set_aside = d.parent.name == PENDING
    if _pending_in_database() if set_aside else _records_in_database():
        with moved_store.reading() as tx:
            return [_StoredPhoto(d, n) for n in _repo().photo_numbers(tx, d.name, set_aside=set_aside)]
    return sorted(d.glob("photo*.jpg"), key=lambda p: int(p.stem[5:]) if p.stem[5:].isdigit() else 0)


def _ids_newest_first() -> list[str]:
    if _records_in_database():
        with moved_store.reading() as tx:
            return _repo().record_ids(tx)
    root = _root()
    datastore_mode.guard_store("S15", root)
    if not root.is_dir():
        return []
    out = []
    for d in root.iterdir():
        if ID.fullmatch(d.name) and _guard_record(d).is_dir() and statexml.exists(d / "record.json"):
            out.append((d.stat().st_mtime if not (d / "made").is_file() else float((d / "made").read_text() or 0),
                        d.name))
    return [rid for _, rid in sorted(out, reverse=True)]


def prune(cfg: dict | None = None) -> list[str]:
    """Delete the oldest records past the setting; returns the ids deleted."""
    if _records_in_database():
        return _prune_in_database(keep(cfg))
    datastore_mode.guard_store("S15", _root())
    n = keep(cfg)
    with _LOCK:
        gone = _ids_newest_first()[n:]
        # A record may contain a separately sealed share queue. Preflight the whole batch.
        from . import share_queue
        for rid in gone:
            share_queue._guard_path(rid)
        for rid in gone:
            share_queue._guard_path(rid)
            shutil.rmtree(_guard_record(_dir(rid)), ignore_errors=True)
            _RECORD_LOCKS.pop(rid, None)
        try:   # ENTERPRISE_PG: the rows of the records gone
            share_queue.forget(gone)
        except share_queue.moved_store.Unreachable as exc:
            log.warning("intake history: share state of deleted records kept until the next pruning: %s", exc)
    if gone:
        log.info("intake history: %d old record(s) deleted (keeping %d)", len(gone), n)
    return gone


def _prune_in_database(n: int) -> list[str]:
    """Records, photos and share state of the oldest go in one transaction."""
    from . import share_queue
    with _LOCK, moved_store.transaction("S15") as tx:
        gone = _repo().record_ids(tx)[n:]
        _repo().delete_records(tx, gone)
        for rid in gone:
            share_queue._TABLE.delete(tx, {"record_id": rid})
            _RECORD_LOCKS.pop(rid, None)
    if gone:
        log.info("intake history: %d old record(s) deleted (keeping %d)", len(gone), n)
    return gone


# ---------------------------------------------------------------- the read, set aside until it is saved

def _pending(read_id: str) -> Path:
    return _root() / PENDING / read_id


def _sweep_pending() -> None:
    if _pending_in_database():
        with moved_store.transaction("S14") as tx:
            _repo().sweep_pending(tx, time.time() - PENDING_TTL)
        return
    root = _root() / PENDING
    datastore_mode.guard_store("S14", root)
    datastore_mode.guard_store("S15", root.parent)
    if not root.is_dir():
        return
    cutoff = time.time() - PENDING_TTL
    for d in root.iterdir():
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(_guard_pending(d), ignore_errors=True)
        except OSError:
            pass


def stash_read(read_id: str, images: list[bytes], result: dict, hint: str = "", tag: str | None = None) -> None:
    """Keep successful reads until a save names them. Only a datastore refusal propagates."""
    try:
        if keep() == 0 or not isinstance(read_id, str) or not READ_ID.fullmatch(read_id):
            return
        d = _guard_pending(_pending(read_id))
        with _LOCK:
            _guard_pending(d)
            _sweep_pending()
            _guard_pending(d)
            in_db = _pending_in_database()
            if not in_db:
                make_state_dir(d)
                for i, data in enumerate(images, 1):
                    _write_atomic(_guard_pending(d) / f"photo{i}.jpg", data, 0o600, state_owned=True)
            body = {"items": [{k: it.get(k) for k in (*FIELDS, "count", "sealed", "match", "confidence",
                                                      "confidence_levels", "confidence_filled")}
                              for it in (result.get("items") or []) if isinstance(it, dict)],
                    "hint": hint or "", "tag": tag, "engine": result.get("engine"),
                    "confidence_rated": result.get("confidence_rated")}
            if in_db:
                with moved_store.transaction("S14") as tx:
                    _repo().stash(tx, read_id, body, images, time.time())
                return
            # one release: v0.6.2 reads read.json when a save names the read, as it wrote it: json.dumps(body), no indent
            statexml.write(_guard_pending(d) / "read.json", body, mode=0o600, old_format={})
    except datastore_mode.DatastoreRefused:
        raise
    except Exception:  # noqa: BLE001 - history is a convenience; the read itself succeeded
        log.exception("intake history: cannot keep read %s", read_id)


# ---------------------------------------------------------------- a save becomes a record

def record_save(saved: list[dict], *, source: str, device: str | None = None, read_id: str | None = None,
                tag: str | None = None, weight: float | None = None, save_key: str | None = None,
                at: str | None = None) -> str | None:
    """A record for a save that wrote spools. `saved`: [{values: <the item as added>, spool_ids, filament_id}] in the
    add's order (inventory.AddResult.saved). None when retention is 0 or nothing was written. Datastore refusals propagate.
    `save_key`: the save has one record under a fixed id, however often this is asked; its errors propagate, so that the
    caller asks again. `at`: when the spools were saved, if not now."""
    try:
        saved = [s for s in saved if isinstance(s, dict) and s.get("spool_ids")]
        if not saved or keep() == 0:
            return None
        rid = secrets.token_hex(6) if save_key is None else _fixed_id(save_key)
        d = _guard_record(_dir(rid))
        from . import share_queue
        share_queue._guard_path(rid)
        p = _guard_pending(_pending(read_id)) if isinstance(read_id, str) and READ_ID.fullmatch(read_id) else None
        if _records_in_database():
            made = _publish_in_database(rid, None if p is None else read_id, saved, source=source, device=device,
                                        tag=tag, weight=weight, save_key=save_key, at=at)
            if made is not None:
                log.info("intake history: record %s (%s, %d spool(s))", rid, made["source"],
                         sum(len(s["spool_ids"]) for s in made["saved"]))
            _follow_up(rid)
            return rid
        with _LOCK:
            share_queue._guard_path(rid)
            if p is not None and not _guard_pending(p).is_dir():
                p = None
            if save_key is not None and d.is_dir():
                _complete(d, save_key)
                _follow_up(rid)
                return rid
            # Keep partial photos private. A refusal must never remove an existing record or its seal.
            stage = d.with_name(".record-" + (secrets.token_urlsafe(16) if save_key is None else rid))
            if save_key is not None:
                safe_fs.rmtree(stage)           # a stop left it; only this save uses the name
            if stage.exists():
                raise FileExistsError(stage)
            make_state_dir(stage)
            try:
                read = None
                if p is not None:
                    for i, ph in enumerate(_photos(p), 1):
                        # Keep the originals until the record has been published.
                        share_queue._guard_path(rid)
                        _guard_pending(p)
                        data = ph.read_bytes()
                        share_queue._guard_path(rid)
                        _write_atomic(stage / f"photo{i}.jpg", data, 0o600, state_owned=True)
                    read = statexml.read(_guard_pending(p) / "read.json", mode=0o600)
                rec = _new_record(rid, saved, read_id, read, source=source, device=device, tag=tag,
                                  weight=weight, save_key=save_key, at=at)
                share_queue._guard_path(rid)
                _write_record(stage, rec)
                if p is not None:
                    _guard_pending(p)
                share_queue._guard_path(rid)
                safe_fs.rename(stage, d)
            except BaseException:
                safe_fs.rmtree(stage)
                raise
            # The marker dates publication in the final folder. Keep the pending originals until it succeeds.
            share_queue._guard_path(rid)
            _write_atomic(d / "made", str(time.time()).encode("utf-8"), 0o644, state_owned=True)
            if p is not None:
                shutil.rmtree(_guard_pending(p), ignore_errors=True)
        log.info("intake history: record %s (%s, %d spool(s))", rid, rec["source"],
                 sum(len(s["spool_ids"]) for s in rec["saved"]))
        _follow_up(rid)
        return rid
    except datastore_mode.DatastoreRefused:
        raise
    except Exception:  # noqa: BLE001 - the spools were written; a missing record must not fail the save
        if save_key is not None:
            raise
        log.exception("intake history: cannot record a save")
        return None


def _new_record(rid: str, saved: list[dict], read_id: str | None, read: dict | None, *, source: str,
                device: str | None, tag: str | None, weight: float | None, save_key: str | None,
                at: str | None) -> dict:
    """The record of a save; `read`: what was set aside for `read_id`, or None."""
    registered = {k: v for s in saved for k, v in (s.get("registered") or {}).items()}  # tells each spool from a later one
    return {**({"registered": registered} if registered else {}),"id": rid, "at": at or _now(), "source": source if source in SOURCES else "phone",
            "device": (device or "")[:80], "state": "detected", "read_id": read_id if read else None,
            "read": ({"items": read.get("items") or [], "hint": read.get("hint") or "",
                      "engine": read.get("engine"),
                      "confidence_rated": read.get("confidence_rated")} if read else None),
            "weight": weight if isinstance(weight, (int, float)) and not isinstance(weight, bool) else None,
            "tag": tag or (read or {}).get("tag") or None,
            "saved": [{"item": i, "values": {k: s["values"].get(k) for k in FIELDS},
                       "spool_ids": [int(x) for x in s["spool_ids"]], "filament_id": s.get("filament_id")}
                      for i, s in enumerate(saved)],
            "revisions": [], "proposals": {}, **({} if save_key is None else {"save": save_key})}


def _publish_in_database(rid: str, read_id: str | None, saved: list[dict], *, save_key: str | None,
                         **facts) -> dict | None:
    """The record, its photos and the end of the read set aside, in one transaction. None: an earlier try of this
    save made the record."""
    with _LOCK, moved_store.transaction("S15") as tx:
        if save_key is not None:
            earlier = _repo().record(tx, rid)
            if earlier is not None:
                if earlier.get("save") != save_key:
                    raise ValueError(f"the history record {rid} belongs to another save")
                return None
        kept = None if read_id is None else _repo().pending(tx, read_id, lock=True)
        read, images = kept if kept is not None else (None, [])
        rec = {**_new_record(rid, saved, read_id, read, save_key=save_key, **facts), "version": 0}
        _repo().publish(tx, rec, images, time.time())
        if kept is not None:
            _repo().drop_pending(tx, read_id)
    return rec


def _fixed_id(save_key: str) -> str:
    return hashlib.sha256(f"history:{save_key}".encode()).hexdigest()[:12]


def _complete(d: Path, save_key: str) -> None:
    """Finish the record an earlier try of this save made: its marker. The read it was made from goes with PENDING_TTL."""
    try:
        owner = _load(d.name).get("save")
    except HistoryError:            # damaged since: there is no second one for the save
        return
    if owner != save_key:
        raise ValueError(f"the history record {d.name} belongs to another save")
    if not (d / "made").exists():
        _write_atomic(d / "made", str(time.time()).encode("utf-8"), 0o644, state_owned=True)


def _follow_up(rid: str) -> None:
    _after_save("retention", prune)
    _after_save("sharing", _share, rid)   # a field changed before Add: Share corrections (after the save)


def _after_save(operation, fn, *args):
    """The inventory and its history are already committed. Keep follow-up refusals independent."""
    try:
        fn(*args)
    except datastore_mode.DatastoreRefused as exc:
        log.warning("intake history: saved but %s refused (%s). %s", operation, exc.reason, exc.action)
    except moved_store.Unreachable as exc:
        log.warning("intake history: saved but %s failed: %s", operation, exc)


def _share(rid: str) -> None:
    """Queue the correction in the background when sharing applies and the store allows it."""
    from . import share_queue
    share_queue.schedule(rid)


# ---------------------------------------------------------------- reading

def _summary(rec: dict) -> dict:
    d = _dir(rec["id"])
    spools = []
    for s in rec.get("saved") or []:
        v = s.get("values") or {}
        for sid in s.get("spool_ids") or []:
            spools.append({"spool_id": sid, "filament_id": s.get("filament_id"), "vendor": v.get("vendor"),
                           "name": v.get("name"), "material": v.get("material"), "color_hex": v.get("color_hex")})
    from . import share_queue
    return {"id": rec["id"], "at": rec.get("at"), "source": rec.get("source"), "state": rec.get("state"),
            "share": share_queue.state(rec["id"]), "photos": len(_photos(d)), "undoable": any(not r.get("undone") for r in rec.get("revisions") or []),
            "spools": spools, **_read_facts(rec)}


def _read_facts(rec: dict) -> dict:
    """`confidence` (read_confidence.summary of the stored read; None for a record typed by hand or kept before
    confidence was stored) and `engine` ({reader, model, tier} or None)."""
    read = rec.get("read") if isinstance(rec.get("read"), dict) else {}
    items = [it for it in read.get("items") or [] if isinstance(it, dict)]
    eng = read.get("engine") if isinstance(read.get("engine"), dict) else None
    # a record kept before the flag: only a reader that is not the Cloud was rated (its "high" was a number's)
    rated = read.get("confidence_rated")
    if not isinstance(rated, bool):
        rated = bool(eng) and eng.get("reader") != "cloud"
    lv = [it.get("confidence_levels") for it in items]
    if not rated:                       # a Cloud "high" was never measured
        lv = [{k: (None if v == "high" else v) for k, v in x.items()} if isinstance(x, dict) else x for x in lv]
    return {"confidence": read_confidence.summary(lv), "confidence_rated": rated if read else None, "engine": eng}


def _size() -> int:
    if _records_in_database():
        with moved_store.reading() as tx:
            return _repo().photo_bytes(tx)
    total = 0
    root = _root()
    datastore_mode.guard_store("S15", root)
    for p in root.glob("*/photo*.jpg") if root.is_dir() else []:
        _guard_record(p.parent)
        try:
            total += p.stat().st_size
        except OSError:                 # pruned meanwhile
            pass
    return total


def list_records(ai: bool) -> dict:
    recs = []
    for rid in _ids_newest_first():
        try:
            recs.append(_summary(_load(rid)))
        except moved_store.Unreachable:
            raise                           # never a shorter list
        except (HistoryError, OSError):
            continue
    size = _size()
    return {"keep": keep(), "count": len(recs), "photo_bytes": size, "ai": bool(ai), "records": recs}


def newest_spool() -> tuple[int, str] | None:
    """(spool id, time saved) of the newest saved record that made a spool, or None."""
    for rid in _ids_newest_first():
        try:
            rec = _load(rid)
            spools = _summary(rec)["spools"]
        except moved_store.Unreachable:
            raise
        except (HistoryError, OSError):
            continue
        if spools:
            return spools[0]["spool_id"], rec.get("at")
    return None


def get(rid: str) -> dict:
    rec = _load(rid)
    out = _summary(rec)
    out.update({k: rec.get(k) for k in ("read", "weight", "tag", "device")})
    # an item whose spools all moved to a split-off item (a change to some of them) is not shown
    out["saved"] = [{"item": s["item"], "values": s["values"], "spool_ids": s["spool_ids"],
                     "filament_id": s.get("filament_id")} for s in rec.get("saved") or [] if s.get("spool_ids")]
    out["revisions"] = rec.get("revisions") or []
    return out


THUMB_MAX_BYTES = 256 * 1024
THUMB_MAX_EDGE = 240
PHOTO_CACHE = "private, max-age=300"


def photo(rid: str, n: int) -> bytes:
    ps = _photos(_dir(rid))
    if not isinstance(n, int) or not 1 <= n <= len(ps):
        raise HistoryError(404, "not_found", "no such photo")
    _guard_record(ps[n - 1].parent)
    return ps[n - 1].read_bytes()


def photo_thumb(rid: str, n: int, *, max_bytes: int = THUMB_MAX_BYTES, max_edge: int = THUMB_MAX_EDGE) -> bytes:
    """Return a bounded JPEG thumbnail for a stored label photo, enforcing max_bytes."""
    raw = photo(rid, n)
    if not raw.startswith(b"\xff\xd8\xff"):
        raise HistoryError(415, "bad_image", "not a JPEG image")
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode != "RGB":
                im = im.convert("RGB")
            im.thumbnail((max_edge, max_edge))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=78, optimize=True)
            data = buf.getvalue()
    except Exception:  # noqa: BLE001 - Pillow is optional and tests may store minimal JPEG bytes
        data = raw
    if len(data) > max_bytes:
        raise HistoryError(413, "too_large", f"thumbnail exceeds {max_bytes} bytes")
    return data


def photo_headers(data: bytes, *, thumb: bool = False) -> dict[str, str]:
    """Cache and content headers for history photo/thumbnail responses."""
    return {
        "Cache-Control": PHOTO_CACHE,
        "Content-Length": str(len(data)),
        "ETag": f'"{hashlib.sha256(data).hexdigest()[:16]}"',
        "X-Content-Type-Options": "nosniff",
    }


def photo_paths(rid: str) -> list[str]:
    return [str(p) for p in _photos(_dir(rid))]


# ---------------------------------------------------------------- values

_HEX = re.compile(r"[0-9A-F]{6}(?:[0-9A-F]{2})?")
_TEMP_RANGE = {"nozzle": (1, 500), "bed": (1, 200)}


def _check_values(values: dict) -> dict:
    if not isinstance(values, dict) or not values:
        raise HistoryError(400, "bad_request", "give at least one field to change")
    bad = sorted(set(values) - set(FIELDS))
    if bad:
        raise HistoryError(400, "bad_request", "unknown field: " + ", ".join(bad) + " (fields: " + ", ".join(FIELDS) + ")")
    out = {}
    for k, v in values.items():
        if k in ("vendor", "name", "material"):
            if not isinstance(v, str) or not v.strip() or len(v) > 100 or not v.isprintable():
                raise HistoryError(400, "bad_request", f"{k} must be text (1-100 characters)")
            v = v.strip()
        elif k in ("line", "nozzle_range", "bed_range"):
            if v is not None and (not isinstance(v, str) or len(v) > 100 or not v.isprintable()):
                raise HistoryError(400, "bad_request", f"{k} must be text (at most 100 characters)")
            problem = lines_mod.text_problem(v) if k == "line" and v else None      # no `@`, as an add refuses it
            if problem:
                raise HistoryError(400, "bad_request", f"line {problem}")
            v = (v or "").strip() or None
        elif k == "color_hex":
            if v is not None:
                v = str(v).lstrip("#").upper()
                if not _HEX.fullmatch(v):
                    raise HistoryError(400, "bad_request", "color_hex must be 6 or 8 hex digits")
        elif k in _TEMP_RANGE:
            lo, hi = _TEMP_RANGE[k]
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi):
                raise HistoryError(400, "bad_request", f"{k} must be a whole number between {lo} and {hi} degrees")
        else:   # net tare density price_per_kg
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0):
                raise HistoryError(400, "bad_request", f"{k} must be a positive number")
        out[k] = v
    return out


# Spoolman filament fields for the item fields (the rest: extra.line, the ranges, the price from net)
_FIL = {"name": "name", "material": "material", "color_hex": "color_hex", "net": "weight", "tare": "spool_weight",
        "density": "density", "nozzle": "settings_extruder_temp", "bed": "settings_bed_temp"}


def _filament_patch(values: dict, changed: list[str]) -> dict:
    body: dict = {}
    for k in changed:
        if k in _FIL:
            if k in ("net", "density") and values.get(k) is None:
                continue    # a cleared amount keeps the filament's own: a null density stops usage by length (422)
            body[_FIL[k]] = values.get(k)
    extra = {}
    for k in ("line", "nozzle_range", "bed_range"):
        if k in changed:
            extra[k] = json.dumps(values.get(k) or "")
    if extra:
        body["extra"] = extra
    if ("price_per_kg" in changed or "net" in changed) and values.get("price_per_kg") and values.get("net"):
        body["price"] = round(values["price_per_kg"] * values["net"] / 1000, 2)
    return body


def _spools_on(sm, fid: int) -> list[int]:
    return [s["id"] for s in inventory_provider(sm).list_spools(archived=True)
            if ((s.get("filament") or {}).get("id")) == fid]


def _vendor(sm, name: str, tare, *, rid: str | None = None) -> dict:
    for v in inventory_provider(sm).list_vendors():
        if (v.get("name") or "").lower() == name.lower():
            return v
    if rid is not None:
        from . import share_queue
        share_queue._guard_path(rid)
    return inventory_provider(sm).create_vendor({"name": name, **({"empty_spool_weight": tare} if tare else {})})


def _find_filament(sm, values: dict, not_id: int | None = None) -> dict | None:
    """A filament with these identity values other than `not_id` (the spools' current one)."""
    want = (values["vendor"].lower(), values["name"].lower(), (values.get("material") or "").lower(),
            (values.get("color_hex") or "").upper())
    for f in inventory_provider(sm).list_filaments():
        if f.get("id") == not_id:
            continue
        have = (((f.get("vendor") or {}).get("name") or "").lower(), (f.get("name") or "").lower(),
                (f.get("material") or "").lower(), (f.get("color_hex") or "").upper())
        if have == want:
            return f
    return None


def _new_filament(sm, values: dict, rid: str) -> dict:
    from .inventory import _new_filament as make
    it = {"name": values["name"], "material": values.get("material") or "PLA",
          "density": values.get("density") or 1.24, "net": values.get("net") or 1000, "tare": values.get("tare") or 0,
          "color_hex": values.get("color_hex"), "nozzle": values.get("nozzle"), "bed": values.get("bed"),
          "nozzle_range": values.get("nozzle_range"), "bed_range": values.get("bed_range"),
          "price_per_kg": values.get("price_per_kg"), "line": values.get("line"),
          "note": "corrected in the intake history"}
    from . import share_queue
    vendor = _vendor(sm, values["vendor"], values.get("tare"), rid=rid)
    share_queue._guard_path(rid)
    return make(sm, it, vendor, False)


def _rebuild(changed: list[str]) -> None:
    try:
        from .profiles import builds
        builds.request_rebuild("intake history revision")
    except datastore_mode.DatastoreRefused:
        raise
    except Exception:  # noqa: BLE001 - the spools are right; presets follow at the next build
        log.exception("intake history: cannot request a preset build")


# ---------------------------------------------------------------- revising

def _item(rec: dict, item) -> dict:
    saved = rec.get("saved") or []
    if item is None:
        item = next((x["item"] for x in saved if x.get("spool_ids")), 0)
    if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item < len(saved) \
            or not saved[item].get("spool_ids"):
        raise HistoryError(400, "bad_request", "no such item in this record")
    return saved[item]


def revise(sm, rid: str, note: str, item=None, *, client=None, ai_on: bool = True, charge=None) -> dict:
    """Ask the label reader again with the record's photos, its saved values and the owner's note; writes nothing
    but the proposal (kept PROPOSAL_TTL), which `apply(proposal=...)` accepts. The reader setting decides who
    answers (`intake._call`): the local reader through its revise call, Claude through the prompt below; `charge`
    takes the daily cap only for Claude. A record with no photo can only be revised by Claude."""
    from . import config, intake
    if not ai_on:
        raise HistoryError(409, "ai_off", "label reading (ai_intake or local_intake) is off on this server: edit "
                                          "the values by hand")
    if not isinstance(note, str) or not note.strip() or len(note) > 500:
        raise HistoryError(400, "bad_request", "write what is wrong (at most 500 characters)")
    with _record_lock(rid):             # the record and its version are read together: a write after this is stale
        rec = _load(rid)
        it = _item(rec, item)
        ver = _version(rec)
    images = []
    for p in _photos(_dir(rid)):
        _guard_record(p.parent)
        images.append(p.read_bytes())
    hint = (f"Correction from the owner: {note.strip()}\nThe values saved from the first reading of this spool "
            f"were: {json.dumps(it['values'])}\nRead the photos again with the correction and give this one item "
            "with every value that follows from it corrected (temperatures, density, spool weight, line).")
    readers = intake.reader_order(config.load()) or ["cloud"]
    if not images:
        readers = [r for r in readers if r != "local"]
        if not readers:
            raise HistoryError(409, "no_photo", "this record has no photo, and the local reader needs one: edit the "
                                                "values by hand")
    out = intake._call(sm, images, hint, None, client, readers=readers, charge=charge,
                       revise=(dict(it["values"]), note.strip()))
    got = (out.get("items") or [None])[0]
    if not isinstance(got, dict):
        raise HistoryError(502, "api_error", "the AI gave no item back; try again")
    before = dict(it["values"])
    after = dict(before)
    for k in FIELDS:                    # a field the AI left out (or emptied) keeps its value
        if got.get(k) not in (None, ""):
            after[k] = got[k]
    try:                                # the proposal passes the same checks as an edit by hand
        diff = {k: after[k] for k in FIELDS if after.get(k) != before.get(k)}
        after.update(_check_values(diff) if diff else {})
    except HistoryError as e:
        raise HistoryError(502, "api_error", f"the AI's answer was not usable ({e}); try again or edit by hand") from None
    changes = [k for k in FIELDS if after.get(k) != before.get(k)]
    pid = "p-" + secrets.token_hex(3)
    with _record_lock(rid):
        rec = _load(rid)
        props = {k: v for k, v in (rec.get("proposals") or {}).items()
                 if isinstance(v, dict) and v.get("t", 0) > time.time() - PROPOSAL_TTL}
        props[pid] = {"t": time.time(), "item": it["item"], "after": after, "note": note.strip(), "ver": ver}
        rec["proposals"] = props
        _save(rec)
    return {"proposal": pid, "item": it["item"], "before": before, "after": after, "changes": changes,
            "no_photo": not images, "reader": out.get("reader"), "confidence": out.get("confidence"),
            "engine": out.get("engine"),
            "note": out.get("note")}


def _changed_fields(rev: dict) -> set:
    return {c["field"] for c in rev.get("changes") or []}


def _refuse_reused(sm, rec: dict, spool_ids: list) -> None:
    """Before any write of a change or an undo: a number may belong to another spool by now."""
    for s in spool_ids:
        try:
            spool = inventory_provider(sm).get_spool(s)
        except InventoryError as e:
            if e.status != 404:
                raise
            continue
        if spool_reuse.other_than_saved(rec, spool):
            raise HistoryError(409, "spool_changed", f"spool {s} is not the spool of this entry: its number was "
                                                     "given to another spool since; nothing was changed")


def apply(sm, rid: str, *, proposal: str | None = None, item=None, values: dict | None = None,
          spool_ids: list | None = None, device: str | None = None) -> dict:
    """Write a change to the record's spools in Spoolman (see the module docstring) and add it as a revision. A change
    to some of an item's spools splits them into an item of their own, so the record says what each spool is."""
    if proposal is not None and not isinstance(proposal, str):
        raise HistoryError(400, "bad_request", "proposal must be the id a revision gave")
    from . import share_queue
    with _record_lock(rid):
        share_queue._guard_path(rid)
        rec = _load(rid)
        by, note = "hand", ""
        if proposal is not None:
            p = (rec.get("proposals") or {}).get(proposal)
            if not isinstance(p, dict) or p.get("t", 0) < time.time() - PROPOSAL_TTL:
                raise HistoryError(404, "not_found", "no such proposal (they last an hour): revise again")
            if p.get("ver") != _version(rec):
                raise HistoryError(409, "stale", "the record changed since this proposal: revise again")
            it = _item(rec, p["item"])
            diff = {k: v for k, v in p["after"].items() if k in FIELDS and v != it["values"].get(k)}
            new = {**it["values"], **(_check_values(diff) if diff else {})}
            by, note = "ai", p.get("note") or ""
        else:
            it = _item(rec, item)
            new = {**it["values"], **_check_values(values or {})}
        old = dict(it["values"])
        changed = [k for k in FIELDS if new.get(k) != old.get(k)]
        if not changed:
            raise HistoryError(400, "bad_request", "nothing to change: the values are the same")
        if any(not new.get(k) for k in ("vendor", "name")):
            raise HistoryError(400, "bad_request", "vendor and name are needed")
        targets = list(it["spool_ids"])
        if spool_ids is not None:
            if (not isinstance(spool_ids, list) or not spool_ids
                    or any(isinstance(s, bool) or s not in targets for s in spool_ids)):
                raise HistoryError(400, "bad_request", f"spool_ids must be some of {targets}")
            targets = [s for s in it["spool_ids"] if s in spool_ids]
        _refuse_reused(sm, rec, targets)
        spools = {s: inventory_provider(sm).get_spool(s) for s in targets}
        fids = {((sp.get("filament") or {}).get("id")) for sp in spools.values()}
        if len(fids) != 1 or None in fids:
            raise HistoryError(409, "stale", "these spools no longer share one filament: edit them one at a time")
        (fid,) = fids
        users = _spools_on(sm, fid)
        shared = any(u not in targets for u in users)
        rev = {"n": len(rec.get("revisions") or []) + 1, "at": _now(), "by": by, "device": (device or "")[:80],
               "note": note, "item": it["item"], "spool_ids": targets, "state_before": rec.get("state"),
               "values_before": old, "split_from": None,
               "spool_weights": {str(s): sp.get("spool_weight") for s, sp in spools.items()},
               "changes": [],
               "filaments": {"from": fid, "to": fid, "created": False, "edited": {}, "orphaned": []},
               "undone": False}
        if shared or any(k in IDENTITY for k in changed):
            # a new identity joins the filament that has it (its values win, as on an add); the same identity on a
            # shared filament gets its own copy with the new values, so the other spools keep theirs
            f = _find_filament(sm, new, fid) if any(k in IDENTITY for k in changed) else None
            share_queue._guard_path(rid)
            created = f is None
            if created:
                f = _new_filament(sm, new, rid)
            for s in targets:
                patch = {"filament_id": f["id"]}
                if "tare" in changed and new.get("tare"):
                    patch["spool_weight"] = new["tare"]
                inventory_provider(sm).update_spool(s, patch)
            rev["filaments"].update(to=f["id"], created=created)
            if not created:                 # the existing filament's values are the spools' values now
                for k, fk in _FIL.items():
                    if f.get(fk) is not None and k != "name":
                        new[k] = f[fk]
            if not _spools_on(sm, fid):
                rev["filaments"]["orphaned"] = [fid]
        else:
            body = _filament_patch(new, changed)
            cur = inventory_provider(sm).get_filament(fid)
            rev["filaments"]["edited"] = {k: (cur.get("extra") or {}) if k == "extra" else cur.get(k) for k in body}
            share_queue._guard_path(rid)
            if body:
                inventory_provider(sm).update_filament(fid, body)
            if "tare" in changed and new.get("tare"):
                for s in targets:
                    inventory_provider(sm).update_spool(s, {"spool_weight": new["tare"]})
        rev["changes"] = [{"spool_id": s, "field": k, "old": old.get(k), "new": new.get(k)}
                          for s in targets for k in FIELDS if new.get(k) != old.get(k)]
        if len(targets) < len(it["spool_ids"]):         # some of the item's spools: they become an item of their own
            part = {"item": len(rec["saved"]), "values": new, "spool_ids": targets,
                    "filament_id": rev["filaments"]["to"]}
            it["spool_ids"] = [s for s in it["spool_ids"] if s not in targets]
            rec["saved"].append(part)
            rev["split_from"], rev["item"] = it["item"], part["item"]
        else:
            it["values"] = new
            it["filament_id"] = rev["filaments"]["to"]
        rec.setdefault("revisions", []).append(rev)
        rec["state"] = "revised_ai" if by == "ai" else "edited"
        rec["proposals"] = {}
        rec["version"] = _version(rec) + 1
        sent = _save(rec, "revised")    # True: the event went in with the record
        log.info("intake history: record %s revision %d by %s (%s; filament %s -> %s%s)", rid, rev["n"], by,
                 ",".join(changed), fid, rev["filaments"]["to"],
                 f"; {len(targets)} of {len(targets) + len(it['spool_ids'])} spools" if rev["split_from"] is not None
                 else "")
    _after_save("preset build", _rebuild, changed)
    _after_save("sharing", _share, rid)
    if not sent:
        _after_save("event", event_sink.emit, "record.changed", {"type": "hub"},
                    {"record": str(rid), "what": "revised"})
    return get(rid)


def undo(sm, rid: str, revision) -> dict:
    """Undo the newest revision that is not undone yet. A filament the revision edited in place that other spools use
    by now is not edited back: these spools get a copy with the earlier values (the module's rule for a shared
    filament). The spool weight is put back only when the revision changed it."""
    from . import share_queue
    with _record_lock(rid):
        share_queue._guard_path(rid)
        rec = _load(rid)
        live = [r for r in rec.get("revisions") or [] if not r.get("undone")]
        if not live:
            raise HistoryError(409, "not_latest", "nothing to undo")
        rev = live[-1]
        if revision is not None and revision != rev["n"]:
            raise HistoryError(409, "not_latest", f"only the newest revision ({rev['n']}) can be undone")
        fl = rev["filaments"]
        tare = "tare" in _changed_fields(rev)
        weights = rev.get("spool_weights") or {}
        targets = rev["spool_ids"]
        _refuse_reused(sm, rec, targets)

        def put_weight(patch: dict, s) -> dict:
            if tare and weights.get(str(s)) is not None:
                patch["spool_weight"] = weights[str(s)]
            elif tare and rev["values_before"].get("tare"):
                patch["spool_weight"] = rev["values_before"]["tare"]
            return patch
        share_queue._guard_path(rid)
        if fl["to"] != fl["from"]:
            for s in targets:
                inventory_provider(sm).update_spool(s, put_weight({"filament_id": fl["from"]}, s))
            if not _spools_on(sm, fl["to"]):
                fl["orphaned_by_undo"] = [fl["to"]]
        elif fl.get("edited"):
            others = [u for u in _spools_on(sm, fl["from"]) if u not in targets]
            share_queue._guard_path(rid)
            if others:                  # shared by now: a copy with the earlier values for these spools only
                f = _new_filament(sm, rev["values_before"], rid)
                for s in targets:
                    inventory_provider(sm).update_spool(s, put_weight({"filament_id": f["id"]}, s))
                fl["undo_to"] = f["id"]
            else:
                inventory_provider(sm).update_filament(fl['from'], fl["edited"])
                for s in targets:
                    p = put_weight({}, s)
                    if p:
                        inventory_provider(sm).update_spool(s, p)
        back_to = fl.get("undo_to") or fl["from"]
        if rev.get("split_from") is not None:           # the split-off spools go back to the item they came from
            src = rec["saved"][rev["split_from"]]
            part = rec["saved"][rev["item"]]
            if back_to == src.get("filament_id"):
                src["spool_ids"] = src["spool_ids"] + part["spool_ids"]
                part["spool_ids"] = []
            else:                       # on a copy of the filament now: an item of their own, with the earlier values
                part["values"], part["filament_id"] = dict(rev["values_before"]), back_to
        else:
            it = rec["saved"][rev["item"]]
            it["values"] = dict(rev["values_before"])
            it["filament_id"] = back_to
        rev["undone"] = True
        rec["state"] = rev.get("state_before") or "detected"
        rec["proposals"] = {}
        rec["version"] = _version(rec) + 1
        sent = _save(rec, "undone")     # True: the event went in with the record
        log.info("intake history: record %s revision %d undone", rid, rev["n"])
    _after_save("preset build", _rebuild, [])
    _after_save("sharing", _share, rid)
    if not sent:
        _after_save("event", event_sink.emit, "record.changed", {"type": "hub"},
                    {"record": str(rid), "what": "undone"})
    return get(rid)
