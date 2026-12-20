"""What the Hub keeps about each save, so that it can finish one after a stop and answer a repeated one.

Responsibility: the files `<state>/intake-saves/<key>.xml`: reading, checking, storing, keeping in memory while the disk
refuses, setting a damaged one aside, and the tag a record reserves. What a record means for the inventory is decided by
the marks on the spools (`inventory_database.SAVE_MARK`) in `save_replay`, never by the record alone.

How to extend in 2 steps:
1. Add the field in `save_replay`, where the record is made, and its kind to `_is_sound` below.
2. Raise VERSION when an older release would misread it: a newer record is left alone by this one.

A damaged file is set aside and shown in Checks; one that a newer release wrote stays where it is. Neither is acted on.
Only the Hub process writes here. Another process that cannot read the folder sees no reservations."""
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

from .. import config, datastore_mode, demo, inventory_database, pairing, safe_fs
from ..inventory_identity import client_authority
from ..profiles import statexml

log = logging.getLogger(__name__)  # this module's logger

VERSION = 1  # the record format this code reads and writes
TAG = "intake-save"  # the root element of a record
STORE = "I29"  # the records' code in the datastore guard
FOLDER = "intake-saves"  # their folder in the state directory
FILE = re.compile(r"([0-9a-f]{64})\.xml")  # a save's record
ASIDE_FILE = re.compile(FILE.pattern + r"\.unreadable(?:\.\d)?")  # a damaged one that was set aside
LEFT_FILE = re.compile(FILE.pattern + r"\.\w+\.tmp")  # what a stop in the middle of a write leaves
KEEP_S = 30 * 86400  # a finished record is kept this long; an unfinished one until it is finished
CANNOT_STORE = (OSError, datastore_mode.DatastoreRefused)  # a full disk, a folder without the right, a refusing mode

PLANNED = "planned"  # stored before anything was written; its spools may be there in part
MADE = "made"  # its spools are there and its tag is settled; history, product lines and events may be missing
CLOSED = "closed"  # nothing is left to do
PHASES = (PLANNED, MADE, CLOSED)  # in their order
RESERVED = "reserved"  # no other spool may take the save's tag
TAG_STATES = ("none", RESERVED, "linked", "refused")  # none: the save links no tag
EVENT_STATES = ("due", "unsure", "done", "off")  # unsure: perhaps written; off: not recorded by the settings, or not proven

_kept: dict[str, dict] = {}  # records that could not be stored, by key: the memory knows more than the disk
_seen: dict[str, tuple] = {}  # (file identity, the tag it reserves with its inventory) by key, so a look reads only new files
_guard = threading.Lock()  # guards _kept and _seen


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def key_of(scope: str, save_id: str) -> str:
    return digest(["save", scope, save_id])


def folder() -> Path:
    return config.paths().state / FOLDER


def _path(key: str) -> Path:
    return folder() / f"{key}.xml"


# ---------------------------------------------------------------- one record

def store(rec: dict) -> None:
    """Write the record so that it survives a power loss, or raise one of CANNOT_STORE."""
    path = _path(rec["key"])
    datastore_mode.guard_store(STORE, path)
    raw = statexml.dumps(TAG, rec)
    new_folder = not path.parent.is_dir()
    pairing.make_state_dir(path.parent)
    datastore_mode.guard_store(STORE, path)
    pairing._write_atomic(path, raw, 0o600, state_owned=True)
    if os.name == "nt":
        inventory_database.fsync_file(path)
    else:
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
    path = _path(key)
    datastore_mode.guard_store(STORE, path)
    try:
        raw = safe_fs.read_bytes(path)
    except FileNotFoundError:
        return None
    return _parse(raw, key)


class NewerRecord(ValueError):
    """A newer release wrote the record."""


def _parse(raw: bytes, key: str) -> dict:
    rec = statexml.loads(raw, TAG, keep_version=True)
    if type(rec.get("version")) is int and rec["version"] > VERSION:
        raise NewerRecord("this save's record is from a newer release")
    if not _is_sound(rec) or rec["key"] != key:
        raise ValueError("this save's record is damaged")
    return rec


def _is_sound(rec) -> bool:
    """The record has everything `save_replay` reads, each of its kind."""
    texts = ("key", "save", "authority", "digest", "at", "batch", "refusal", "outcome")
    return (isinstance(rec, dict) and rec.get("version") == VERSION and rec.get("phase") in PHASES
            and all(isinstance(rec.get(k), str) for k in texts) and rec.get("tag") in TAG_STATES
            and (rec.get("uid") is None or isinstance(rec["uid"], str)) and isinstance(rec.get("actor"), dict)
            and all(type(rec.get(k)) is int for k in ("total", "stamp")) and type(rec.get("keep_sealed")) is bool
            and all(type(rec.get(k)) is bool for k in ("lined", "audited")) and isinstance(rec.get("exact"), dict)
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
    """Forget a save that made nothing. OSError when the file cannot go: it keeps its reservation until it can."""
    path = _path(key)
    datastore_mode.guard_store(STORE, path)
    with _guard:
        _kept.pop(key, None)
    if path.parent.is_dir():
        path.unlink(missing_ok=True)
        safe_fs.fsync_dir(path.parent)


def forget_left(key: str) -> None:
    """Remove what a failed first write of the record may have left, so that a save that wrote nothing is no record."""
    try:
        _path(key).unlink(missing_ok=True)
    except OSError as e:
        log.warning("the record of save %s, which wrote nothing, cannot be removed: %s", key[:12], e)


def set_aside(key: str) -> None:
    """Move a damaged record out of the way, so that the marks alone decide. OSError when it cannot be moved."""
    from ..bridge.usage import _set_aside
    path = _path(key)
    aside = _set_aside(path, STORE)
    if aside is None:
        raise OSError(f"cannot keep the damaged {path.name} aside")
    safe_fs.fsync_dir(path.parent)
    log.warning("the record of save %s is damaged; kept aside as %s", key[:12], aside.name)


# ---------------------------------------------------------------- all of them

def _names(pattern: re.Pattern) -> list[str]:
    try:
        return sorted(n for n in os.listdir(folder()) if pattern.fullmatch(n))
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return []


def keys() -> list[str]:
    """Every save with a record, on disk or in memory."""
    with _guard:
        kept = set(_kept)
    return sorted({FILE.fullmatch(n)[1] for n in _names(FILE)} | kept)


def has_files() -> bool:
    return bool(_names(FILE) or _names(LEFT_FILE))


def tidy(now: float | None = None) -> None:
    """Remove what a stop left of unfinished writes and the finished records that are old enough, and set the damaged ones
    aside. The caller holds the inventory's `_LOCK`."""
    for name in _names(LEFT_FILE):
        datastore_mode.guard_store(STORE, folder() / name)
        (folder() / name).unlink(missing_ok=True)
    oldest = (now or time.time()) - KEEP_S
    for key in keys():
        try:
            rec = load(key)
            if rec is not None and rec["phase"] == CLOSED and rec["stamp"] < oldest and not is_kept(key):
                remove(key)
        except NewerRecord:
            continue
        except ValueError:
            set_aside(key)


def _file_state(key: str) -> str:
    """"damaged", "newer" or "" for one file."""
    path = _path(key)
    datastore_mode.guard_store(STORE, path)
    try:
        _parse(safe_fs.read_bytes(path), key)
    except FileNotFoundError:
        return ""
    except NewerRecord:
        return "newer"
    except ValueError:
        return "damaged"
    return ""


def problems() -> tuple[list[Path], list[Path], int]:
    """(damaged records, set aside or not yet; records of a newer release; saves that are only in memory) for Checks."""
    found = {"damaged": [folder() / n for n in _names(ASIDE_FILE)], "newer": [], "": []}
    for name in _names(FILE):
        found[_file_state(FILE.fullmatch(name)[1])].append(folder() / name)
    with _guard:
        kept = len(_kept)
    return found["damaged"], found["newer"], kept


# ---------------------------------------------------------------- the tags they reserve

def holder(sm, uid: str) -> str | None:
    """The key of the unfinished save that still has to link the tag `uid` in this client's inventory, or None. The caller
    holds `_LOCK`. Where no records can be (another inventory, the demo, the Enterprise database) there are none."""
    sm = getattr(sm, "client", sm)          # a provider around the client
    if getattr(sm, "inventory_backend_key", None) != "native" or demo.is_on() or not (names := keys()):
        return None
    if datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG:
        return None
    wanted = (client_authority(sm), uid)
    return next((key for key in names if _reserves(key) == wanted), None)


def _reserves(key: str) -> tuple | None:
    """(inventory, tag) that the save reserves. A record that cannot be judged reserves nothing."""
    with _guard:
        kept, seen = _kept.get(key), _seen.get(key)
    if kept is not None:
        return _reservation(kept)
    try:
        st = _path(key).stat()
        now = (st.st_mtime_ns, st.st_size, st.st_ino)
        if seen is None or seen[0] != now:
            rec = load(key)
            seen = (now, None if rec is None else _reservation(rec))
            with _guard:
                _seen[key] = seen
        return seen[1]
    except (FileNotFoundError, PermissionError, ValueError):
        return None


def _reservation(rec: dict) -> tuple | None:
    return (rec["authority"], rec["uid"]) if rec["phase"] == PLANNED and rec["tag"] == RESERVED else None
