"""What the Hub keeps about each save, so that it can finish one after a stop and answer a repeated one.

Responsibility: the files `<state>/intake-saves/<key>.xml`, or in ENTERPRISE_PG the rows of `intake.save_record`, which
hold the same bytes: reading, checking, storing, keeping in memory while the disk or the database refuses, setting a damaged
one aside, the tag a record reserves, and the ids of the saves whose records are gone. What a record means for the inventory is decided by the marks on the spools (`inventory_database.SAVE_MARK`) in `save_replay`.

How to extend in 2 steps:
1. Add the field in `save_replay`, where the record is made, and its kind to `_is_sound` below.
2. Raise VERSION when an older release would misread it: a newer record is left alone by this one.

Each file ends with the checksum of what is before it, so one wrong character makes it a damaged one. A damaged file is
set aside and shown in Checks; one that a newer release wrote stays where it is. Neither is acted on. Beside the record of a
save that reserves a tag there is an empty `<key>.tag` (a row says it in `reserved`), so that asking for a tag reads these
records only. Only the Hub process writes here. Another process that cannot read the records sees no reservations. A
database that does not answer raises an OSError, like a disk that does not."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

from .. import config, datastore_mode, demo, inventory_database, moved_store, pairing, safe_fs
from ..inventory_client import InventoryError
from ..inventory_identity import client_authority
from ..profiles import statexml
from .provider import inventory_provider

log = logging.getLogger(__name__)  # this module's logger
VERDICTS_MAX = 4096  # more judged records than this are forgotten together
_verdicts: dict[Path, tuple] = {}  # record file -> (its signature, verdict, the record if it waits), see `_judged`

VERSION = 1  # the record format this code reads and writes
TAG = "intake-save"  # the root element of a record
STORE = "I30"  # the records' code in the datastore guard
FOLDER = "intake-saves"  # their folder in the state directory
TABLE = "intake.save_record"  # their table in ENTERPRISE_PG
FILE = re.compile(r"([0-9a-f]{64})\.xml")  # a save's record
ASIDE_FILE = re.compile(FILE.pattern + r"\.unreadable(?:\.\d)?")  # a damaged one that was set aside
TAG_FILE = re.compile(r"([0-9a-f]{64})\.tag")  # says that the record beside it may reserve a tag
LEFT_FILE = re.compile(FILE.pattern + r"\.\w+\.tmp")  # what a stop in the middle of a write leaves
SUM = re.compile(rb"<!-- sha256 ([0-9a-f]{64}) -->\n\Z")  # a record's last line: the checksum of the rest
IMPORTED = "import"  # producer of a finished save's intent taken over from a record; its save id is the record's key
FINISHED = "finished.txt"  # the keys of the finished saves whose records are gone, one in a line, only added to
REMOVED_RECORD = "removed"  # how a conversion carries a save whose record was removed after KEEP_S
KEEP_S = 30 * 86400  # a finished record is kept this long; an unfinished one until it is finished
WRITE_S = 600  # a file that a write left behind is at least this old: a younger one may be in use
SHOWN = 12  # so much of a key names a save in Checks and in the log
LOOKS = 3  # after so many looks without success an unfinished save is shown in Checks
CANNOT_STORE = (OSError, datastore_mode.DatastoreRefused)  # a full disk, a folder without the right, a refusing mode

PLANNED = "planned"  # stored before anything was written; its spools may be there in part
MADE = "made"  # its spools are there and its tag is settled; history, product lines and events may be missing
CLOSED = "closed"  # nothing is left to do
PHASES = (PLANNED, MADE, CLOSED)  # in their order
RESERVED = "reserved"  # no other spool may take the save's tag
TAG_STATES = ("none", RESERVED, "linked", "refused")  # none: the save links no tag
EVENT_STATES = ("due", "unsure", "done", "off")  # unsure: perhaps written; off: not recorded by the settings, or not proven

_kept: dict[str, dict] = {}  # records that could not be stored, by key: the memory knows more than the disk
_guard = threading.Lock()  # guards _kept
_files = threading.Lock()  # held while a record's two files are written or removed; taken before _guard, never inside it


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def key_of(scope: str, save_id: str) -> str:
    return digest(["save", scope, save_id])


def folder() -> Path:
    return config.paths().state / FOLDER


def _path(key: str) -> Path:
    return folder() / f"{key}.xml"


def _tag_path(key: str) -> Path:
    return folder() / f"{key}.tag"


def _db() -> bool:
    """Whether the records are rows of the database here and now."""
    return moved_store.in_database(STORE)


class DatabaseError(OSError):
    """The database refused a request for the records. An OSError, so every caller takes it as a file it cannot read or
    write; `__cause__` is the store's own error."""


def in_database() -> bool:
    """Whether the records are rows of the database here and now, for what tells the person where they are."""
    return _db()


def _in_db(name: str, *args, write: bool = False):
    """One function of the records' table in a transaction of its own, so a record is committed before what follows it."""
    from ..enterprise.store.errors import PermissionDenied, StoreError, TransactionConflict
    from ..enterprise.store.repos import save_records as table

    try:
        with (moved_store.write(own=True) if write else moved_store.read()) as tx:
            return getattr(table, name)(tx, *args)
    except OSError:
        raise                               # a database that does not answer is one already
    except StoreError as e:
        # not a lost race, and not a reader without the right: a fault of the program or of the database's set-up
        if not isinstance(e, TransactionConflict) and (write or not isinstance(e, PermissionDenied)):
            log.error("the database refused %s of the records of saves", name, exc_info=True)
        raise DatabaseError(str(e)) from e


def _where(key: str) -> Path:
    """What Checks names a record by."""
    return Path(TABLE, key) if _db() else _path(key)


def render(rec: dict) -> bytes:
    """The record's file."""
    raw = statexml.dumps(TAG, rec)
    return raw + b"<!-- sha256 %s -->\n" % hashlib.sha256(raw).hexdigest().encode()


# ---------------------------------------------------------------- one record

def store(rec: dict) -> None:
    """Write the record so that it survives a power loss, or raise one of CANNOT_STORE."""
    if _db():
        _in_db("put", rec["key"], render(rec), _reservation(rec) is not None, write=True)
        with _guard:
            _kept.pop(rec["key"], None)
        return
    path = _path(rec["key"])
    datastore_mode.guard_store(STORE, path)
    raw = render(rec)
    new_folder = not path.parent.is_dir()
    pairing.make_state_dir(path.parent)
    datastore_mode.guard_store(STORE, path)
    with _files:     # the record and its .tag file change together: a remove between them would leave a stray .tag
        pairing._write_atomic(path, raw, 0o600, state_owned=True)
        if _reservation(rec) is not None:
            if not _tag_path(rec["key"]).exists():
                pairing._write_atomic(_tag_path(rec["key"]), b"", 0o600, state_owned=True)
        else:
            _tag_path(rec["key"]).unlink(missing_ok=True)
        if os.name == "nt":      # opens the record again: a remove that meets the open handle fails on Windows
            inventory_database.fsync_file(path)
    if os.name != "nt":
        safe_fs.fsync_dir(path.parent)
        if new_folder:
            safe_fs.fsync_dir(path.parent.parent)
    with _guard:
        _kept.pop(rec["key"], None)


def keep(rec: dict) -> bool:
    """Store the record of a save whose spools are there; what the disk refuses stays in memory. True: it is stored."""
    try:
        store(rec)
        return True
    except CANNOT_STORE as e:
        with _guard:
            new = rec["key"] not in _kept
            _kept[rec["key"]] = copy.deepcopy(rec)
        if new:
            log.warning("save %s of spools %s cannot be stored; it is kept in memory and tried again: %s", rec["key"][:12],
                        [r["id"] for r in rec["rows"]], e)
        return False


def is_kept(key: str) -> bool:
    with _guard:
        return key in _kept


def load(key: str) -> dict | None:
    """The save's record, or None without one. ValueError: damaged. NewerRecord: not this release's to judge."""
    with _guard:
        if key in _kept:
            return copy.deepcopy(_kept[key])
    if _db():
        raw = _in_db("record", key)
        return None if raw is None else _parse(raw, key)
    path = _path(key)
    datastore_mode.guard_store(STORE, path, read=True)
    try:
        raw = safe_fs.read_bytes(path)
    except FileNotFoundError:
        return None
    return _parse(raw, key)


class NewerRecord(ValueError):
    """A newer release wrote the record."""


def _parse(raw: bytes, key: str) -> dict:
    found = SUM.search(raw)
    body = raw if found is None else raw[:found.start()]
    rec = statexml.loads(body, TAG, keep_version=True)
    if type(rec.get("version")) is int and rec["version"] > VERSION:
        raise NewerRecord("this save's record is from a newer release")
    if found is None or hashlib.sha256(body).hexdigest().encode() != found[1] or not _is_sound(rec) or rec["key"] != key:
        raise ValueError("this save's record is damaged")
    return rec


def _is_sound(rec) -> bool:
    """The record has everything `save_replay` reads, each of its kind."""
    texts = ("key", "save", "authority", "digest", "at", "batch", "refusal", "outcome", "why")
    return (isinstance(rec, dict) and rec.get("version") == VERSION and rec.get("phase") in PHASES
            and all(isinstance(rec.get(k), str) for k in texts) and rec.get("tag") in TAG_STATES
            and (rec.get("uid") is None or isinstance(rec["uid"], str)) and isinstance(rec.get("actor"), dict)
            and all(type(rec.get(k)) is int for k in ("total", "stamp", "looks")) and type(rec.get("keep_sealed")) is bool
            and all(type(rec.get(k)) is bool for k in ("lined", "audited")) and isinstance(rec.get("exact"), dict)
            and isinstance(rec.get("filaments"), dict) and all(type(f) is int for f in rec["filaments"].values())
            and (rec.get("history") is None or isinstance(rec["history"], dict)) and rec.get("recorded") in ("due", "done")
            and (rec["phase"] == PLANNED or isinstance(rec.get("result"), dict))
            and _all(rec.get("placed"), lambda it: isinstance(it, dict) and type(it.get("_i")) is int and type(it.get("count")) is int)
            and _all(rec.get("rows"), lambda r: isinstance(r, dict) and all(type(r.get(k)) is int for k in ("number", "id"))
                     and isinstance(r.get("registered"), str))
            and _all(rec.get("events"), lambda e: isinstance(e, dict) and e.get("state") in EVENT_STATES
                     and type(e.get("number")) is int and isinstance(e.get("kind"), str)
                     and isinstance(e.get("subject"), dict) and isinstance(e.get("data"), dict)))


def _all(values, sound) -> bool:
    return isinstance(values, list) and all(sound(v) for v in values)


def remove(key: str) -> None:
    """Forget a save that made nothing. OSError when the record cannot go: it keeps its reservation until it can."""
    db, path = _db(), _path(key)
    if not db:
        datastore_mode.guard_store(STORE, path)
    with _guard:
        _kept.pop(key, None)
    if db:
        _in_db("delete", key, write=True)
    elif path.parent.is_dir():
        with _files:
            path.unlink(missing_ok=True)
            _tag_path(key).unlink(missing_ok=True)
        safe_fs.fsync_dir(path.parent)


def forget_left(key: str) -> bool:
    """Remove what a failed first write of the record may have left, so that a save that wrote nothing is no record.
    False: it cannot be removed now."""
    try:
        if _db():
            _in_db("delete", key, write=True)
            return True
        with _files:
            _path(key).unlink(missing_ok=True)
            _tag_path(key).unlink(missing_ok=True)
    except CANNOT_STORE as e:
        log.warning("the record of save %s, which wrote nothing, cannot be removed: %s", key[:12], e)
        return False
    return True


def set_aside(key: str) -> None:
    """Move a damaged record out of the way, so that the marks alone decide. OSError when it cannot be moved."""
    from ..bridge.usage import _set_aside
    if _db():
        _in_db("set_aside", key, write=True)
        log.warning("the record of save %s is damaged; kept aside in its row", key[:12])
        return
    path = _path(key)
    aside = _set_aside(path, STORE)
    if aside is None:
        raise OSError(f"cannot keep the damaged {path.name} aside")
    safe_fs.fsync_dir(path.parent)
    log.warning("the record of save %s is damaged; kept aside as %s", key[:12], aside.name)


def count_look(key: str, why: str) -> None:
    """A look could not finish the save because of `why`. The caller holds both locks of `save_replay`. Nothing is written
    any more once Checks shows the save with this reason."""
    rec = load(key)
    if rec is None or rec["phase"] == CLOSED or (rec["looks"] >= LOOKS and why in ("", rec["why"])):
        return
    rec.update(looks=min(rec["looks"] + 1, LOOKS), why=why or rec["why"])
    keep(rec)


# ---------------------------------------------------------------- the saves whose records are gone

def is_finished(key: str) -> bool:
    """The save was finished, and its record was removed after KEEP_S."""
    if _db():
        return _in_db("finished", key)
    path = folder() / FINISHED
    datastore_mode.guard_store(STORE, path)
    try:
        return key.encode() in safe_fs.read_bytes(path).split()
    except FileNotFoundError:
        return False


def _note_finished(keys_: list[str]) -> None:
    if _db():
        _in_db("finish", keys_, write=True)     # the rows stay, without their records
        return
    path = folder() / FINISHED
    datastore_mode.guard_store(STORE, path)
    fd = safe_fs.open_path(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as fh:         # the first line end closes a line that a stop cut off
        fh.write(("\n" + "\n".join(keys_) + "\n").encode())
        fh.flush()
        os.fsync(fh.fileno())
    safe_fs.fsync_dir(path.parent)


# ---------------------------------------------------------------- all of them

def _names(pattern: re.Pattern) -> list[str]:
    try:
        return sorted(n for n in os.listdir(folder()) if pattern.fullmatch(n))
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return []


def keys() -> list[str]:
    """Every save with a record, stored or in memory."""
    with _guard:
        kept = set(_kept)
    stored = _in_db("keys") if _db() else (FILE.fullmatch(n)[1] for n in _names(FILE))
    return sorted(kept.union(stored))


def tidy(now: float | None = None) -> None:
    """Remove what a stop left of unfinished writes, and the finished records that are old enough once their keys are noted;
    set the damaged ones aside. It needs no lock: a finished record is final, and a file that may be in use is left."""
    now = now or time.time()
    left = [] if _db() else [*_names(LEFT_FILE),
                             *(n for n in _names(TAG_FILE) if not _path(TAG_FILE.fullmatch(n)[1]).exists())]
    for name in left:
        path = folder() / name
        datastore_mode.guard_store(STORE, path)
        try:
            if path.stat().st_mtime < now - WRITE_S:
                path.unlink()
        except FileNotFoundError:
            continue                        # its write ended meanwhile
    old = []
    for key in keys():
        try:
            rec = load(key)
            if rec is not None and rec["phase"] == CLOSED and rec["stamp"] < now - KEEP_S and not is_kept(key):
                old.append(key)
        except NewerRecord:
            continue
        except ValueError:
            set_aside(key)
    if old:
        _note_finished(old)
        for key in old:
            remove(key)


def _judged(key: str) -> tuple[str, dict | None]:
    """("damaged", "newer" or "", the record) of one save. Of a record only what `problems` needs is given: the record
    itself when its save waits for a person, else None. A file that stays as it was is not parsed again. The caller has
    guarded the records' folder."""
    signature = path = None
    if not _db() and not is_kept(key):
        path = _path(key)
        if datastore_mode.is_sealed(path):      # a seal on this one record, which the folder's guard does not see
            datastore_mode.guard_store(STORE, path, read=True)
        signature = safe_fs.settled_signature(path)
        hit = _verdicts.get(path)
        if hit is not None and hit[0] == signature:
            return hit[1], copy.deepcopy(hit[2])
    try:
        rec = load(key)
        state = ""
    except NewerRecord:
        state, rec = "newer", None
    except ValueError:
        state, rec = "damaged", None
    if rec is not None and not (rec["phase"] != CLOSED and rec["looks"] >= LOOKS):
        rec = None
    if signature is not None:
        if len(_verdicts) >= VERDICTS_MAX:
            _verdicts.clear()
        _verdicts[path] = (signature, state, copy.deepcopy(rec))
    return state, rec


def problems() -> tuple[list[Path], list[Path], int, list[dict]]:
    """(damaged records, set aside or not yet; records of a newer release; saves that are only in memory; unfinished ones
    that LOOKS looks could not finish) for Checks."""
    aside = ([Path(TABLE, f"{k}.unreadable") for k in _in_db("asides")] if _db()
             else [folder() / n for n in _names(ASIDE_FILE)])
    found = {"damaged": aside, "newer": [], "": []}
    waiting = []
    guarded = _db()     # rows of the database have no folder
    for key in keys():
        if not guarded and not is_kept(key):
            datastore_mode.guard_store(STORE, folder(), read=True)     # once for all the records of this look
            guarded = True
        state, rec = _judged(key)
        found[state].append(_where(key))
        if rec is not None:
            waiting.append(rec)
    with _guard:
        kept = len(_kept)
    return found["damaged"], found["newer"], kept, waiting


# ---------------------------------------------------------------- the tags they reserve

def holder(sm, uid: str) -> str | None:
    """The key of the unfinished save that still has to link the tag `uid` in this client's inventory, or None. The caller
    holds `_LOCK`. Where no records can be (another inventory, the demo) there are none. In the Enterprise database the
    inventory keeps the pending tags of stations too (`save_intent`), and either that does not answer raises."""
    sm = getattr(sm, "client", sm)          # a provider around the client
    if getattr(sm, "inventory_backend_key", None) != "native" or demo.is_on():
        return None
    if datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG:
        intent = inventory_provider(sm).save_intent(uid=uid)
        if intent is not None:
            return key_of(intent["producer"], intent["save_id"])
    try:
        names = _reserving()
        if not names:
            return None
        wanted = (client_authority(sm), uid)
        return next((key for key in sorted(names) if _reserves(key) == wanted), None)
    except OSError as e:
        raise InventoryError(f"the records of saves cannot be read: {e}", status=503) from e


def _reserving() -> set[str]:
    """The saves that may reserve a tag."""
    with _guard:
        names = set(_kept)
    if not _db():
        return names | {TAG_FILE.fullmatch(n)[1] for n in _names(TAG_FILE)}
    try:
        return names.union(_in_db("reserved"))
    except DatabaseError as e:
        from ..enterprise.store.errors import PermissionDenied
        if not isinstance(e.__cause__, PermissionDenied):   # a process without the right sees no reservations, as with the files
            raise
        return names


def _reserves(key: str) -> tuple | None:
    """(inventory, tag) that the save reserves. A record that cannot be judged reserves nothing."""
    try:
        rec = load(key)
    except (PermissionError, ValueError):
        return None
    return None if rec is None else _reservation(rec)


def _reservation(rec: dict) -> tuple | None:
    return (rec["authority"], rec["uid"]) if rec["phase"] == PLANNED and rec["tag"] == RESERVED else None
