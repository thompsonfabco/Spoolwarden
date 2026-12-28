"""Sync storage (the PC sync's uploads), builds with last-good fallback, and the sync/profile state views.

State, all under `state/profiles/`:
  live/user/, live/system/   the PC sync's last good uploads (user filament folder, `system/BBL/filament`)
  live/orca/user/            Orca Slicer's user `filament/` folder (upload kind `orca_live`, Task 3)
  live/orca/system/          Orca's system presets (kind `orca_system`, ): `BBL/filament/**.json` from
                             `%APPDATA%\\OrcaSlicer\\system\\BBL\\filament\\` + `OrcaFilamentLibrary/index.json`
  live/meta.json             {owner, user_id, live_hash, live_at, system_hash, system_at, system_presets,
                             partial, orca_user_id, orca_live_hash, orca_live_at, orca_partial, orca_system_hash,
                             orca_system_at, orca_system_presets}; `partial` = a build whose install stopped
                             part-way on the PC (`PUT /api/sync/live?partial=<stamp>`), cleared by the
                             next install report; `orca_partial` the same for the Orca tree
  builds/<stamp>/            one build: BUILD.json (the manifest) + base/<name>.json|.info, and with the Orca
                             target (Task 6) a flat orca/<name>.json|.info tree; SLICER.json + held/ (each
                             preset new / same / update against the slicer, and the slicer's own copies:
                             profiles.updates; never sent to the PC)
  updates.json               {accepted: {base, orca}}: the updates the owner accepted (`presets accept-updates`)
  builds/*.tmp               a build or upload in progress; removed by the next build
  current.json               the last good build {stamp, created, live_hash, presets, problems} (+ orca_live_hash
                             with the Orca target)
  installed.json             the build the sync PC installed {stamp, at, device_id} (+ orca_stamp, orca_at: the
                             last build whose orca/ tree went in, and when; ) (+ written, orca_written:
                             the presets the PC wrote of those builds; the rest it kept, profiles.updates)
                             (+ hashes, orca_hashes: {folded name: hash of the values} of every preset the PC has
                             reported, over all builds: one the current build holds unchanged stays installed)
                             (+ also_written, orca_also_written: names reported after a report without names)
                             (+ install_ids: the last installation IDs, so a repeated delivery changes nothing).
                             A PC with Orca Slicer only has no stamp and at, only the orca_ keys
  deleted.json               {deleted_before: [preset names deleted in the app]} (+ orca_deleted_before)
  owner-edits.json           {stamp, inapp, notes} (+ orca_stamp, orca_inapp, orca_notes): the owner's in-app
                             record and note lines of the old PC's installed build, kept when the sync PC
                             changes until the new PC installs that build or a later one
  build-state.json           {last_attempt: {at, ok, error, wait?}, handled: {at, started}} (the builder's own record)
  pc-heartbeat.json          the sync PC's last heartbeat {device_id, at, outcome, waiting_since, app}:
                             sent while Bambu Studio (or Orca Slicer) stays open on the PC; status() shows the wait
  rebuild-request            written by `request_rebuild`; watched by filament-kit-build.path (PathModified).
                             The builder only ever READS it; what was handled is kept in build-state.json.
  restore-deleted            flag: the next build brings back presets deleted in the app (consumed by it)
  build.lock, live.lock,     cross-process locks (fcntl; thread locks only where fcntl is missing);
  state.lock                 state.lock guards the read-modify-write of build-state.json

In ENTERPRISE_PG `live/` (with meta.json) and `builds/` are rows of the profiles schema, not these folders: a build
is visible once its one transaction committed. Upload and build scratch stay local temporary files.

Uploads (Decision "sync uploads", Review Focus 1): the body is streamed into a temp file and refused with 413 as
soon as it passes the cap (MAX_LIVE / MAX_SYSTEM), before reading further. The zip is then checked entry by
entry before anything is extracted (at most MAX_ENTRIES entries, relative POSIX names only: no absolute path,
drive letter, backslash, `..`, empty or `.` part; no symlink; a directory entry must be empty; only `.json` and
`.info` files; no two names equal when casefolded; declared sizes within MAX_FILE / MAX_TOTAL), extracted inside
a temp dir while counting the real bytes, and every live `.json` must parse. A system `.json` that does not parse
(or is not an object) is kept and reported as a store problem by the builds. Only then is the live folder swapped
(under live.lock); a refused upload leaves the previous live folder as it was.

One sync PC (Decision): the first paired device that uploads becomes the owner; other devices get 409
`other_pc` until the owner is unpaired (it is then no longer in `pairing.devices()`). When the owner changes, the
old PC's installed.json, deleted.json and meta `partial` are dropped (the new PC starts like a first install), and
an installed.json written for another device than the owner is never read. An install report from a device that is
not the owner in meta.json starts from an empty record.

Builds (Decision "build trigger and retention"): `run_build` holds build.lock, builds into builds/<stamp>.tmp,
renames it, saves the lines, writes deleted.json and then current.json. The installed build (and the partial one,
if any) is the in-app edit snapshot; its BUILD.json `inapp` is the record of edits that last. Any exception leaves current.json (the
last good build) untouched. With no system presets uploaded yet (but see
`_orca_only`) it ends cleanly with `waiting: True`. So it does
(WAIT_LIVE) when the install the PC reported is newer than its last live upload: the live folder then
predates the install and would read the old values as in-app edits. That wait leaves the rebuild request pending
(build-state `wait_live`); the next live upload renews the request, so the build runs on fresh live data. It runs
again (at most MAX_RUNS times in all) while the rebuild request is newer than the run's start. The newest KEEP
builds plus the installed one (and a partial one still named in meta.json) are kept.

The Orca target (Task 6, ) is on when config `slicer_printers` lists a printer or `presets_orca` is true
(an uploaded Orca store alone changes nothing); off, a build is byte for byte what it was before the
Orca target. On, the build also writes `orca/` (generate.OrcaTarget: the Orca live folder, the snapshot's
`orca/` tree, `orca_partial`, `orca_deleted_before`, the owner's Orca record), BUILD.json gains
`orca_live_hash`, `orca_system_hash`, `orca_user_id`, `orca_inapp`, `orca_deleted`, `orca_restored`,
`orca_stale` and a `target` on every preset row,
but only the Bambu Studio live folder is waited for. The Orca snapshot is the build whose orca/ tree the
PC installed (installed.json `orca_stamp`, from the install report's `trees`, ), not the last install:
a base/-only install leaves the Orca folder as it was. With no such build, or an Orca live folder not uploaded
since that Orca install (an Orca upload that keeps failing, ), the Orca live folder is stale: it is not
diffed, the Orca snapshot's record, restores and deletions are carried as they are
(generate.OrcaTarget.live_fresh). An Orca live upload
renews a waiting request like a Bambu Studio one. A new sync PC forgets the old one's Orca live upload.
"""
from __future__ import annotations

from spoolwarden.inventory_port import inventory_provider

import atexit
import hashlib
import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile
import zlib
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

try:
    import fcntl
except ImportError:  # Windows dev PC
    fcntl = None

from .. import config, datastore_mode, demo, moved_store, pairing
from .. import library as library_mod
from ..bridge import registry
from ..enterprise.store.errors import StoreError
from ..enterprise.store.repos import forms
from ..pairing import _write_atomic, make_state_dir, open_lock
from . import generate, inapp as inapp_mod, lines as lines_mod, statexml, store_tx, updates as updates_mod
from .bbl import Store
from .errors import ProfileError
from . import exports as slicer_exports
from .orca import OrcaStore

MAX_LIVE = 32 << 20
MAX_SYSTEM = 64 << 20
MAX_ENTRIES = 20_000
MAX_FILE = 4 << 20
MAX_TOTAL = 512 << 20
MAX_RUNS = 3
KEEP = 5
CHUNK = 64 * 1024
MAX_PART = 255                  # bytes in one path part of an upload entry
UPLOAD_TMP_AGE = 3600           # an upload temp dir older than this is left over from a crash
SUFFIXES = (".json", ".info")
STAMP_RE = re.compile(r"\d{8}-\d{6}(?:-[1-9]\d{0,5})?")
USER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
NO_SYSTEM = "no Bambu Studio system presets yet: install and pair the PC sync"


def _words(key: str) -> str:
    """The catalogue's English text of `key`."""
    strings = Path(__file__).resolve().parent.parent / "shared_static" / "strings.js"
    text = strings.read_text(encoding="utf-8")
    return json.loads(re.sub(r",\s*}$", "}", text[text.index("{"):text.rindex("}") + 1]))[key]


# the waiting answers kept as `wait` beside their text: the key the pages translate, whatever the words are
WAIT_KEYS = ("presets_wait_orca_off", "presets_wait_orca", "presets_wait_sync", "presets_wait_stale")
WAIT_STALE_KEY = "presets_wait_stale"       # the `wait` of any wait for a sync PC not heard from for STALE_SYNC_S
WAIT_STALE_UNNAMED_KEY = "presets_wait_stale_unnamed"      # the same wait for somebody who must not get the PC's name
WAIT_PC_BUILT_KEY = "presets_wait_pc_built"  # the `wait` with no sync PC left while a good build is in use
STALE_SYNC_S = 7 * 24 * 3600                # after this long without a sync the wait names the PC and since when
SLOT_NEEDS_STUDIO = _words("presets_slot_needs_studio")    # why a Bambu AMS slot has no preset on such a PC
WAIT_LIVE = "waiting for the PC's next sync"
WAIT_LIVE_KEY = "presets_wait_next_sync"   # the `wait` the views give a WAIT_LIVE attempt
OWNER_EDITS = "owner-edits.json"
# upload kind -> (folder under live/, size cap, every .json must parse, meta.json key prefix)
KINDS = {"live": ("user", MAX_LIVE, True, ""), "system": ("system", MAX_SYSTEM, False, ""),
         "orca_live": ("orca/user", MAX_LIVE, True, "orca_"), "orca_system": ("orca/system", MAX_SYSTEM, False, "orca_")}
_BAD_PART = re.compile(r'[<>:"|?*\x00-\x1f\x7f]')
_DRIVE = re.compile(r"[A-Za-z]:")


class OtherPc(ProfileError):
    def __init__(self, owner: str | None = None):
        super().__init__(409, "other_pc", "another PC is this server's sync PC; unpair it first "
                                          "(spoolwarden unpair <id>)", owner=owner)


class NotPaired(ProfileError):
    def __init__(self):
        super().__init__(403, "unpaired", "this PC is no longer paired; pair it again")


class BadZip(ProfileError):
    def __init__(self, message: str):
        super().__init__(400, "bad_zip", message)


class TooLarge(ProfileError):
    def __init__(self, message: str):
        super().__init__(413, "too_large", message)


def _not_found(what: str) -> ProfileError:
    return ProfileError(404, "not_found", what)


# ---------- ENTERPRISE_PG: live trees (C02) and builds (C04, M18) in PostgreSQL ----------
#
# The database is the only authority. The readers work on files, so what they read is first copied, digest checked,
# into a folder of this process alone under the temp dir; the copy is used only while its row stays as it was.

_LIVE_FILES = forms.Records("profiles.live_file", ("tree", "rel_path"))         # live trees, but the system one
_SYSTEM_FILES = forms.Records("profiles.live_system_file", ("rel_path",))       # live/system
_LIVE_META = forms.Records("profiles.live_meta", ("singleton",), json_columns=("body",), version="revision")  # meta
_BUILD = forms.Records("profiles.build", ("stamp",), json_columns=("manifest", "slicer"))  # one row for each build
_BUILD_FILES = forms.Records("profiles.build_file", ("stamp", "tree", "name"))  # a build's files
_BUILD_HELD = forms.Records("profiles.build_held", ("stamp", "tree", "name"))   # the slicer's held copies
_BUILD_DIRS = ("base", generate.ORCA, "exports")                                # build_file trees below the build
_copy_lock = threading.RLock()                                                  # one copy is made at a time
_copy_root: Path | None = None                                                  # this process's folder of copies
_copied: dict = {}                                                              # folder -> state of the copied row


def _scratch() -> Path:
    global _copy_root
    moved_store.release_shared()    # as in _pg_live
    with _copy_lock:
        if _copy_root is None or not _copy_root.is_dir():
            _copy_root = Path(tempfile.mkdtemp(prefix="spoolwarden-profiles-"))
            atexit.register(shutil.rmtree, _copy_root, True)
            _copied.clear()
        return _copy_root


def _checked(row: dict, where: str) -> bytes:
    """A stored file's bytes; StoreError when they do not match their digest."""
    data = bytes(row["content"])
    if hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise StoreError(f"stored file {where} is damaged")
    return data


def _copy_out(folder: Path, files: list[tuple[str, bytes]], dirs: list[str]) -> None:
    """Replace `folder` with exactly these files (relative POSIX paths) and folders."""
    for rel, _data in files:
        _safe_stored(rel)
    stage = Path(tempfile.mkdtemp(prefix="load-", dir=_scratch()))
    try:
        for d in dirs:
            stage.joinpath(*d.split("/")).mkdir(parents=True, exist_ok=True)
        for rel, data in files:
            dest = stage.joinpath(*rel.split("/"))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        _rmtree(folder)
        folder.parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage, folder)
    finally:
        _rmtree(stage)


def _safe_stored(rel: str) -> None:
    if "\\" in rel or any(part in ("", ".", "..") for part in rel.split("/")) or _DRIVE.match(rel):
        raise StoreError(f"stored file name {rel!r} is not a relative path")


def _pg_live() -> Path:
    """The copy of the live trees and meta.json, made again when the meta row changed."""
    moved_store.release_shared()    # the lock's holder may be waiting for a connection
    with _copy_lock:
        folder = _scratch() / "live"
        with moved_store.read() as tx:
            row = _LIVE_META.get(tx, True)
            state = None if row is None else (row["revision"], row["updated_at"])
            if folder.is_dir() and folder in _copied and _copied[folder] == state:
                return folder
            files = [(f"{r['tree']}/{r['rel_path']}", _checked(r, f"live/{r['tree']}/{r['rel_path']}"))
                     for r in _LIVE_FILES.rows(tx)]
            files += [(f"system/{r['rel_path']}", _checked(r, f"live/system/{r['rel_path']}"))
                      for r in _SYSTEM_FILES.rows(tx)]
        meta = {} if row is None else row["body"]
        # an upload of no files still has its folder: it differs from no upload at all
        dirs = [sub for sub, _cap, _strict, prefix in KINDS.values()
                if meta.get(prefix + ("system_hash" if sub.endswith("system") else "live_hash"))]
        _copied.pop(folder, None)
        _copy_out(folder, files, dirs)
        if row is not None:
            statexml.write_plain(folder / "meta.json", meta)
        _copied[folder] = state
        return folder


def _put_meta(tx, meta: dict) -> None:
    _LIVE_META.put(tx, {"singleton": True, "body": meta, "updated_at": datetime.now(timezone.utc)})


def _tree_rows(root: Path):
    """(relative POSIX path, bytes, sha256) of every file under `root`."""
    for path in sorted(root.rglob("*")):
        if path.is_file():
            data = path.read_bytes()
            yield path.relative_to(root).as_posix(), data, hashlib.sha256(data).hexdigest()


def _store_live(sub: str, tree: Path, meta: dict) -> None:
    """One upload: its tree replaces the stored one and meta changes, in one transaction."""
    with store_tx.writing(*store_tx.LIVE) as tx:
        if sub == "system":
            _SYSTEM_FILES.delete(tx, {})
        else:
            _LIVE_FILES.delete(tx, {"tree": sub})
        for rel, data, sha in _tree_rows(tree):
            row = {"rel_path": rel, "content": data, "sha256": sha}
            if sub == "system":
                _SYSTEM_FILES.add(tx, row)
            else:
                _LIVE_FILES.add(tx, {"tree": sub, **row})
        _put_meta(tx, meta)


def _pg_build(stamp: str) -> Path:
    """The copy of build `stamp`; a folder that does not exist when no such build is stored."""
    moved_store.release_shared()    # the lock's holder may be waiting for a connection
    with _copy_lock:
        folder = _scratch() / "builds" / stamp
        with moved_store.read() as tx:
            row = _BUILD.get(tx, stamp)
            if row is None:
                _copied.pop(folder, None)
                _rmtree(folder)
                return folder
            if folder.is_dir() and folder in _copied and _copied[folder] == row["created_at"]:
                return folder
            files = [(f"{r['tree']}/{r['name']}" if r["tree"] else r["name"],
                      _checked(r, f"builds/{stamp}/{r['tree']}/{r['name']}"))
                     for r in _BUILD_FILES.rows(tx, {"stamp": stamp})]
            files += [(f"{updates_mod.HELD}/{r['tree']}/{r['name']}",
                       _checked(r, f"builds/{stamp}/held/{r['tree']}/{r['name']}"))
                      for r in _BUILD_HELD.rows(tx, {"stamp": stamp})]
            stored = {r["stamp"] for r in _BUILD.rows(tx)}
        _copied.pop(folder, None)
        _copy_out(folder, files, ["base", generate.ORCA] if row["has_orca"] else ["base"])
        _copied[folder] = row["created_at"]
        for old in folder.parent.iterdir():     # copies of builds since removed would stay until a restart
            if STAMP_RE.fullmatch(old.name) and old.name not in stored:     # never the builder's *.tmp work
                _copied.pop(old, None)
                _rmtree(old)
        return folder


def _store_build(stamp: str, folder: Path, manifest: dict) -> None:
    """Publish the finished build in `folder`: the row and every file in one transaction."""
    slicer = updates_mod.slicer(folder)
    with store_tx.writing(*store_tx.BUILDS) as tx:
        _BUILD.add(tx, {"stamp": stamp, "manifest": manifest, "slicer": slicer,
                        "has_orca": (folder / generate.ORCA).is_dir()})
        for rel, data, sha in _tree_rows(folder):
            parts = rel.split("/")
            row = {"stamp": stamp, "content": data, "sha256": sha}
            if len(parts) == 3 and parts[0] == updates_mod.HELD:
                _BUILD_HELD.add(tx, {**row, "tree": parts[1], "name": parts[2]})
            elif len(parts) == 1:
                _BUILD_FILES.add(tx, {**row, "tree": "", "name": rel})
            elif parts[0] in _BUILD_DIRS:
                _BUILD_FILES.add(tx, {**row, "tree": parts[0], "name": "/".join(parts[1:])})
            else:
                raise StoreError(f"build {stamp}: {rel} has no place in the database")


def _has_build(stamp: str) -> bool:
    if moved_store.in_database("C04"):
        with moved_store.read() as tx:
            return _BUILD.get(tx, stamp) is not None
    return _build_folder(stamp).exists()


# ---------- paths and small state files ----------

def _dir() -> Path:
    return demo.where(config.paths().state / "profiles", "profiles")


def _live() -> Path:
    if moved_store.in_database("C02"):
        return config.once("profiles.live", _pg_live)    # one Checks request asks it once (meta, owner, updates)
    folder = _dir() / "live"
    datastore_mode.guard_store("C02", folder)
    return folder


def _builds() -> Path:
    """The folder builds are assembled in; in the file modes also where they are kept."""
    if moved_store.in_database("C04"):
        return _scratch() / "builds"
    root = _dir() / "builds"
    datastore_mode.guard_store("C04", root)
    return root


def _build_folder(stamp: str) -> Path:
    if moved_store.in_database("C04") and STAMP_RE.fullmatch(stamp):
        return _pg_build(stamp)
    return updates_mod.guard_build(_builds() / stamp)


def _guard_live_store() -> None:
    """The live store's guard alone, without reading it."""
    updates_mod.guard("C02", _dir() / "live")


def _request_path() -> Path:
    return _flag("rebuild-request")


def _flag(name: str) -> Path:
    path = _dir() / name
    updates_mod.guard("C05", path)
    return path


# ENTERPRISE_PG: each state file of the profiles folder is a row of profiles.document (C03 C05 C06 C07 C08)
_DOCUMENT_OF = {OWNER_EDITS: ("C03", "owner_edits"), "current.json": ("C05", "current"),   # file name -> (code, row)
                "deleted.json": ("C05", "deleted"), "build-state.json": ("C05", "build_state"),
                "rebuild-request": ("C05", "rebuild_request"), "restore-deleted": ("C05", "restore_deleted"),
                "installed.json": ("C06", "installed"), "updates.json": ("C07", "updates"),
                "pc-heartbeat.json": ("C08", "pc_heartbeat")}


def _record(path: Path) -> str | None:
    """The profiles.document row that stands for state file `path` in ENTERPRISE_PG (its guard is that call); None:
    the file itself, as in HOME and LEGACY_SPLIT."""
    found = _DOCUMENT_OF.get(path.name)
    if found is None or path.parent != _dir() or not moved_store.in_database(found[0]):
        return None
    return found[1]


def _records_write(code: str = "C05"):
    """The write transaction a read-modify-write of the records runs in (ENTERPRISE_PG); nothing for the files,
    which the flock of the caller keeps apart."""
    return store_tx.writing(*store_tx.DOCUMENTS) if moved_store.in_database(code) else nullcontext()


def _drop_state(path: Path) -> None:
    """Remove state file `path` (its record in ENTERPRISE_PG)."""
    name = _record(path)
    if name is not None:
        store_tx.drop_document(name)
        return
    statexml.unlink(_guard_state(path))


def _state_exists(path: Path) -> bool:
    name = _record(path)
    if name is not None:
        return store_tx.document_row(name) is not None
    return statexml.exists(_guard_state(path))


def _change_key(path: Path):
    """What changes when state file `path` changes: its row's revision and time in ENTERPRISE_PG, else the file's
    stat. None when there is none."""
    name = _record(path)
    if name is not None:
        row = store_tx.document_row(name)
        return None if row is None else (row["revision"], row["updated_at"])
    if path.name == "meta.json" and moved_store.in_database("C02"):
        with store_tx.reading() as tx:
            row = _LIVE_META.get(tx, True)
        return None if row is None else (row["revision"], row["updated_at"])
    return _stat_key(_state_stat(path))


def _guard_state(path: Path) -> Path:
    """State XML and its old JSON mirror are one store, sealed beside the XML."""
    if path.name == "meta.json":
        updates_mod.guard("C02", path.parent)
    elif path.name in ("BUILD.json", updates_mod.SLICER):
        updates_mod.guard_build(path.parent)
    else:
        code = {OWNER_EDITS: "C03", "installed.json": "C06", "updates.json": "C07",
                HEARTBEAT: "C08"}.get(path.name, "C05")
        updates_mod.guard(code, statexml.xml_path(path))
    return path


def _guard_states(*names: str) -> None:
    for name in names:
        _guard_state(_dir() / name)


def guard_upload() -> None:
    """Check the upload, owner transition and possible rebuild before accepting any bytes."""
    _guard_live_store()
    _builds()
    _guard_states("installed.json", OWNER_EDITS, "deleted.json", "build-state.json")
    _request_path()


def _guard_build_outputs() -> None:
    _builds()
    _guard_live_store()
    lines_mod._path()
    _guard_states("build-state.json", "current.json", "deleted.json", "installed.json", OWNER_EDITS, "updates.json")
    _flag("restore-deleted")
    _request_path()


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _read_obj(path: Path) -> dict:
    data = _read_json(path)
    return data if isinstance(data, dict) else {}


def _state_obj(path: Path) -> dict:
    """A state file (named by its JSON name): its XML form, or its JSON form moved to XML. ENTERPRISE_PG: its record."""
    name = _record(path)
    if name is not None:
        return store_tx.document(name) or {}
    return statexml.read(_guard_state(path)) or {}


def _write_json(path: Path, obj) -> None:
    """Save a state file as XML; the JSON form of an older Hub stays as it was at the move."""
    if path.name == "meta.json" and moved_store.in_database("C02"):
        with store_tx.writing(*store_tx.LIVE) as tx:
            _put_meta(tx, obj)
        return
    name = _record(path)
    if name is not None:
        store_tx.put_document(name, obj)
        return
    statexml.write(_guard_state(path), obj)


def _state_stat(path: Path) -> Path:
    """The file a state file's change is seen on: its XML form when there is one."""
    xp = statexml.xml_path(_guard_state(path))
    return xp if xp.exists() else path


_thread_locks: dict[str, threading.RLock] = {}
_thread_locks_guard = threading.Lock()
_held = threading.local()


@contextmanager
def _locked(name: str):
    """Cross-process lock on `profiles/<name>` (re-entrant within a thread)."""
    def check():
        if name == "live.lock":
            _guard_live_store()
        elif name == "build.lock":
            _guard_build_outputs()
        else:
            updates_mod.guard("C05", _dir() / name)

    check()
    with _thread_locks_guard:
        lock = _thread_locks.setdefault(name, threading.RLock())
    with lock:
        depth = getattr(_held, name.replace(".", "_"), 0)
        if fcntl is None or depth:
            setattr(_held, name.replace(".", "_"), depth + 1)
            try:
                check()
                yield
            finally:
                setattr(_held, name.replace(".", "_"), depth)
            return
        check()
        make_state_dir(_dir())
        with open_lock(_dir() / name) as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            setattr(_held, name.replace(".", "_"), 1)
            try:
                check()
                yield
            finally:
                setattr(_held, name.replace(".", "_"), 0)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _meta() -> dict:
    return _state_obj(_live() / "meta.json")


def meta() -> dict:
    """A copy of the live upload's meta.json (owner, user_id, live/system hashes, times, system_presets), read under
    live.lock so it never sees a half-done upload."""
    with _locked("live.lock"):
        return dict(_meta())


# ---------- the uploaded system store (one definition for every caller) ----------

def _system_hash(meta: dict, kind: str = "system") -> str | None:
    """meta.json's `system_hash` (`orca_system_hash` for kind "orca_system"), but None when its folder is missing
    or holds no preset .json (a backup restored without it, final review I5): the PC then sees a mismatch and
    uploads its system presets again."""
    sub, _cap, _strict, prefix = KINDS[kind]
    h = meta.get(prefix + "system_hash")
    if not isinstance(h, str) or not h:
        return None
    folder = _live().joinpath(*sub.split("/"))     # outside the try: an unreachable database is not "no presets"
    try:
        has = any(p.suffix.casefold() == ".json" and p.is_file() for p in folder.rglob("*"))
    except OSError:
        has = False
    return h if has else None


_store_cache: dict = {}
_store_cache_lock = threading.Lock()


def system_store() -> Store | None:
    """The uploaded Bambu Studio system presets (`live/system/`, the PC sync's upload of its
    `system/BBL/filament` folder), or None when none are uploaded.

    A store is uploaded exactly when meta.json has a `system_hash` and the folder holds at least one preset
    (`_system_hash`). The
    store is cached by (folder, system_hash). A cache hit takes no lock (meta.json is replaced atomically), so an
    intake add never waits behind a build holding live.lock (final review I6). On a cache miss the raw files are
    read under live.lock (so an upload swap can't interleave) and parsed after it is released."""
    folder = _live() / "system"
    fast = (str(folder), _system_hash(_meta()))
    with _store_cache_lock:
        if fast[1] is not None and _store_cache.get("key") == fast:
            return _store_cache["store"]
    with _locked("live.lock"):
        h = _system_hash(_meta())
        key = (str(folder), h)
        with _store_cache_lock:
            if _store_cache.get("key") == key:
                return _store_cache["store"]
        files = Store.read(folder) if h else []
    store = Store.parse(files) if files else None
    if store is not None and not store.names():
        store = None
    with _store_cache_lock:
        _store_cache.update(key=key, store=store)
    return store


_orca_cache: dict = {}


def orca_store() -> OrcaStore | None:
    """The uploaded Orca system presets (`live/orca/system/`, ), or None when none are uploaded; cached
    and locked exactly as `system_store`."""
    folder = _live() / "orca" / "system"
    fast = (str(folder), _system_hash(_meta(), "orca_system"))
    with _store_cache_lock:
        if fast[1] is not None and _orca_cache.get("key") == fast:
            return _orca_cache["store"]
    with _locked("live.lock"):
        h = _system_hash(_meta(), "orca_system")
        key = (str(folder), h)
        with _store_cache_lock:
            if _orca_cache.get("key") == key:
                return _orca_cache["store"]
        raw = OrcaStore.read(folder) if h else None
    store = OrcaStore.parse(raw) if raw else None
    if store is not None and not store.names():
        store = None
    with _store_cache_lock:
        _orca_cache.update(key=key, store=store)
    return store


def _state() -> dict:
    return _state_obj(_dir() / "build-state.json")


def _set_state(**changes) -> None:
    """Read-modify-write of build-state.json under state.lock (builds and uploads both write it)."""
    _guard_states("build-state.json")
    with _locked("state.lock"), _records_write():
        st = _state()
        st.update(changes)
        _write_json(_dir() / "build-state.json", st)


def _installed() -> dict | None:
    """installed.json, or None; also None when it was written for another device than the sync PC (meta.json
    `owner`): another PC's snapshot would turn its presets into false deletions and edits (final review I4)."""
    d = _state_obj(_dir() / "installed.json")
    if not any(isinstance(d.get(key), str) and STAMP_RE.fullmatch(d[key]) for key in ("stamp", "orca_stamp")):
        return None
    return d if d.get("device_id") == _meta().get("owner") else None


def _written(installed: dict | None, key: str) -> list[str] | None:
    """installed.json `written` / `orca_written`: the presets the PC wrote of that build (None: an older PC sync's
    report, which wrote every preset)."""
    v = (installed or {}).get(key)
    return [n for n in v if isinstance(n, str)] if isinstance(v, list) else None


def _owner_record(stamp, orca_stamp=None) -> dict | None:
    """The owner's part of an installed build: its BUILD.json `inapp` record and, per preset, the note
    lines below MARK; the Orca part (`orca_inapp`, `orca_notes`) from the build whose orca/ tree was installed
    (`orca_stamp`). A slicer with no installed build, or whose build is gone, has no part; None when neither has."""
    trees = []
    for prefix, tree, value in (("", "base", stamp), ("orca_", generate.ORCA, orca_stamp)):
        if isinstance(value, str) and STAMP_RE.fullmatch(value):
            m = statexml.read(_build_folder(value) / "BUILD.json")
            if isinstance(m, dict):
                trees.append((prefix, tree, _build_folder(value), m))
    if not trees:
        return None
    out = {"stamp": trees[0][2].name}
    for prefix, tree, folder, m in trees:
        out[prefix + "stamp"] = folder.name
        rec = m.get(prefix + "inapp")
        if not isinstance(rec, dict):
            rec = {}
        rec = {n: v for n, v in rec.items() if isinstance(n, str) and isinstance(v, dict)}
        notes = {}
        base = folder / tree
        if base.is_dir():
            for f in sorted(base.iterdir()):
                updates_mod.guard_build(folder)
                if f.suffix.casefold() != ".json" or not f.is_file():
                    continue
                cfg = _read_json(f)
                if isinstance(cfg, dict):
                    mine = inapp_mod.user_notes(cfg, cfg)
                    if mine:
                        notes[f.stem] = mine
        out.update({prefix + "inapp": rec, prefix + "notes": notes})
    return out


OWNER_KEYS = {"base": ("inapp", "notes"), "orca": ("orca_inapp", "orca_notes")}    # owner-edits.json keys per tree


def _owner_edits() -> dict | None:
    d = _state_obj(_dir() / OWNER_EDITS)
    return d or None


def _kept_is_newer(kept: dict, tree: str, stamp) -> bool:
    """Whether owner-edits.json `kept` holds `tree`'s record of a later build than `stamp` (which then lacks it)."""
    mine = kept.get(_tree_key(tree, "stamp")) or kept.get("stamp")
    return (OWNER_KEYS[tree][0] in kept and isinstance(mine, str) and bool(STAMP_RE.fullmatch(mine))
            and isinstance(stamp, str) and _stamp_key(mine) > _stamp_key(stamp))


def _keep_owner_record(raw: dict) -> None:
    """Save the owner's part of the builds installed.json `raw` names to owner-edits.json, before that record goes.
    A record kept from a later build than the one `raw` names stays."""
    rec = _owner_record(raw.get("stamp"), raw.get("orca_stamp"))
    if rec is None:
        return
    kept = _owner_edits() or {}             # a slicer not installed yet: the owner's record kept so far (e.g.
    for tree, keys in OWNER_KEYS.items():   # seeded before the first install) still counts (B-I3)
        stamp_key = _tree_key(tree, "stamp")
        if keys[0] not in rec or _kept_is_newer(kept, tree, rec.get(stamp_key)):
            rec.update({k: kept[k] for k in (*keys, stamp_key) if kept.get(k) is not None})
    _write_json(_dir() / OWNER_EDITS, rec)


def _forget_old_pc(meta: dict, new_pc: str | None = None) -> None:
    """A new sync PC (the owner changes; also the same PC re-paired, which gets a new device id): the old PC's
    install snapshot (the basis for deletions and diffs), partial build and deletion record are dropped, so the new
    PC starts like a first install. The owner's in-app record and note lines of the installed build are theirs,
    not the PC's: they are kept in owner-edits.json and carried by the next builds until the new PC
    installs one. An installed.json that `new_pc` (the new sync PC) wrote itself, reporting before its first
    upload, stays. Called under live.lock before meta.json is written."""
    _guard_states(OWNER_EDITS, "installed.json", "deleted.json")
    raw = _state_obj(_dir() / "installed.json")
    reported = new_pc is not None and raw.get("device_id") == new_pc
    if not reported:
        _keep_owner_record(raw)
    for name in ("deleted.json",) if reported else ("installed.json", "deleted.json"):
        _drop_state(_dir() / name)
    meta.pop("partial", None)
    meta.pop("orca_partial", None)
    for key in ("no_studio", "orca_live_at", "orca_live_hash", "orca_user_id"):   # the old PC's Orca: never waited for (I1)
        meta.pop(key, None)


def _rmtree(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    elif path.exists() or path.is_symlink():
        try:
            path.unlink()
        except OSError:
            pass


# ---------- tree hash ----------

def tree_hash(root: Path) -> str:
    """The contract hash (must equal pc-sync `treehash.tree_hash`): every file under root whose suffix casefolds
    to .json/.info, as a relative POSIX path, sorted as strings; h.update(path utf-8 + b"\\0" + sha256(content))."""
    root = Path(root)
    h = hashlib.sha256()
    if not root.is_dir():
        return h.hexdigest()
    files = sorted((p.relative_to(root).as_posix(), p) for p in root.rglob("*")
                   if p.suffix.casefold() in SUFFIXES and p.is_file())
    for rel, path in files:
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


# ---------- the sync PC ----------

def owner() -> str | None:
    """The sync PC's device id: the first paired device that uploaded, while it is still paired."""
    o = _meta().get("owner")
    if not isinstance(o, str) or not o:
        return None
    return o if o in {d["id"] for d in pairing.devices()} else None


def check_owner(device_id: str, *, paired: bool = False) -> None:
    """Raise OtherPc when another paired device is the sync PC. `paired`: also refuse (403 unpaired) a sender that is
    no longer paired, for the writes under a lock: an owner that was unpaired during its upload reads as no owner."""
    if paired and device_id not in {d["id"] for d in pairing.devices()}:
        raise ProfileError(403, "unpaired", "this PC is no longer paired; pair it again")
    o = owner()
    if o is not None and o != device_id:
        raise OtherPc(o)


def _still_paired(tx, device_id: str) -> None:
    """ENTERPRISE_PG: refuse (NotPaired) unless `device_id` itself is still paired, read in `tx`, the transaction
    that makes the change. `check_owner` lets an owner that is no longer paired pass (`owner()` is then None), so a PC
    unpaired during its upload or install report would otherwise be stored as the sync PC again (T05-3)."""
    if pairing.paired_in(tx, device_id) is None:
        raise NotPaired()


# ---------- uploads ----------

def _check_part(name: str, part: str) -> None:
    if part in ("", ".", ".."):
        raise BadZip(f"entry {name!r}: empty, '.' and '..' path parts are not allowed")
    if _BAD_PART.search(part):
        raise BadZip(f"entry {name!r}: characters a file name cannot hold")
    if len(part.encode("utf-8")) > MAX_PART:
        raise BadZip(f"entry {name!r}: a path part is over {MAX_PART} bytes")
    if part[-1] in " .":
        raise BadZip(f"entry {name!r}: a path part ends with a space or a dot")


def _safe_rel(name: str) -> str:
    if not name or len(name) > 512:
        raise BadZip("an entry has an empty or overlong name")
    if "\\" in name:
        raise BadZip(f"entry {name!r}: backslashes are not allowed")
    if name.startswith("/"):
        raise BadZip(f"entry {name!r}: absolute paths are not allowed")
    if _DRIVE.match(name):
        raise BadZip(f"entry {name!r}: drive letters are not allowed")
    parts = name.split("/")
    for part in parts:
        _check_part(name, part)
    leaf = parts[-1]
    stem, dot, suffix = leaf.rpartition(".")
    if not dot or not stem or "." + suffix.casefold() not in SUFFIXES:
        raise BadZip(f"entry {name!r}: only .json and .info files are accepted")
    return name


def _receive(src: BinaryIO, dest: Path, cap: int) -> int:
    """Copy `src` into `dest`, refusing (TooLarge) as soon as more than `cap` bytes arrived."""
    total = 0
    with open(dest, "wb") as fh:
        while True:
            chunk = src.read(min(CHUNK, cap + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise TooLarge(f"the upload is over {cap >> 20} MiB")
            fh.write(chunk)
    return total


def _extract(zpath: Path, tree: Path, *, strict_json: bool = True) -> int:
    """Check every entry, then extract into `tree` counting the real bytes; returns the number of .json files
    holding a JSON object. With strict_json a .json that does not parse refuses the zip; without it (the system
    presets) the file is kept and left for the store to report."""
    try:
        _builds()
        updates_mod.guard("C04", tree)
        zf = zipfile.ZipFile(zpath)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError, EOFError) as e:
        raise BadZip(f"not a readable zip ({e.__class__.__name__})") from None
    with zf:
        try:
            infos = zf.infolist()
            if len(infos) > MAX_ENTRIES:
                raise BadZip(f"{len(infos)} entries (at most {MAX_ENTRIES})")
            plan, seen, declared = [], set(), 0
            for info in infos:
                raw = info.orig_filename        # as stored: zipfile turns "\\" into "/" on Windows
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise BadZip(f"entry {raw!r}: symlinks are not allowed")
                if raw.endswith("/"):
                    if info.file_size or info.compress_size:
                        raise BadZip(f"entry {raw!r}: a directory entry with a payload")
                    _safe_dir(raw)
                    continue
                rel = _safe_rel(raw)
                key = rel.casefold()
                if key in seen:
                    raise BadZip(f"entry {rel!r} appears twice (names are compared case-insensitively)")
                seen.add(key)
                if info.file_size > MAX_FILE:
                    raise BadZip(f"entry {rel!r} is over {MAX_FILE >> 20} MiB")
                declared += info.file_size
                if declared > MAX_TOTAL:
                    raise BadZip(f"over {MAX_TOTAL >> 20} MiB uncompressed")
                plan.append((info, rel))
            _builds()
            updates_mod.guard("C04", tree)
            tree.mkdir(parents=True)
            written, jsons = 0, 0
            for info, rel in plan:
                dest = tree.joinpath(*rel.split("/"))
                _builds()
                updates_mod.guard("C04", tree)
                dest.parent.mkdir(parents=True, exist_ok=True)
                n = 0
                with zf.open(info) as r, open(dest, "xb") as w:
                    while True:
                        chunk = r.read(CHUNK)
                        if not chunk:
                            break
                        n += len(chunk)
                        written += len(chunk)
                        if n > MAX_FILE or written > MAX_TOTAL:
                            raise BadZip(f"entry {rel!r}: more data than declared or over the limits")
                        w.write(chunk)
                if rel.casefold().endswith(".json"):
                    try:
                        data = json.loads(dest.read_bytes().decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        if strict_json:
                            raise BadZip(f"entry {rel!r} is not valid JSON") from None
                        continue
                    if isinstance(data, dict) or strict_json:
                        jsons += 1
            return jsons
        except BadZip:
            raise
        except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, EOFError,
                zlib.error, ValueError, FileExistsError, IsADirectoryError, NotADirectoryError,
                PermissionError, FileNotFoundError) as e:
            # names that collide on disk (a file where a directory is needed, ...); ENOSPC and other I/O
            # failures stay errors of the server (500)
            raise BadZip(f"the zip cannot be extracted ({e.__class__.__name__})") from None


def _safe_dir(name: str) -> None:
    body = name.rstrip("/")
    if not body or "\\" in body or body.startswith("/") or _DRIVE.match(body):
        raise BadZip(f"entry {name!r}: not a safe relative directory")
    for part in body.split("/"):
        _check_part(name, part)


def sweep_uploads(now: float | None = None) -> None:
    """Remove `profiles/upload-*.tmp` dirs older than UPLOAD_TMP_AGE (left by a crash mid-upload); a younger one
    may belong to an upload in progress."""
    now = time.time() if now is None else now
    try:
        _builds()
        found = list(_dir().glob("upload-*.tmp"))
    except OSError:
        return
    for p in found:
        try:
            old = now - p.stat().st_mtime > UPLOAD_TMP_AGE
        except OSError:
            continue
        if old:
            _builds()
            updates_mod.guard("C04", p)
            _rmtree(p)


def _orca_presets(tree: Path) -> int:
    """The presets in an extracted `orca_system` upload: the store's BBL names plus its library index rows."""
    store = OrcaStore.load(tree)
    return len(store.bbl.names()) + len(store.library)


def _has_json(folder: Path) -> bool:
    return any(f.suffix.casefold() == ".json" and f.is_file() for f in folder.rglob("*"))


def _old_pc_files() -> dict[Path, bytes | None]:
    """Keep both representations of the three small records reset during an owner change. ENTERPRISE_PG: nothing;
    they change in the upload's transaction, which a refusal rolls back."""
    saved = {}
    if moved_store.in_database("C06"):
        return saved
    for name in (OWNER_EDITS, "installed.json", "deleted.json"):
        path = _dir() / name
        for part in (statexml.xml_path(path), path, statexml._sha_path(path)):
            _guard_state(path)
            try:
                saved[part] = statexml._read_regular(part)
            except FileNotFoundError:
                saved[part] = None
    return saved


def _restore_pc_files(saved: dict[Path, bytes | None]) -> None:
    """Undo only the changes made before a refused metadata publication under live.lock."""
    for path, prior in saved.items():
        try:
            current = statexml._read_regular(path)
        except FileNotFoundError:
            current = None
        if current != prior:
            if prior is None:
                statexml._unlink(path, missing_ok=True)
            else:
                _write_atomic(path, prior, 0o644, state_owned=True)


def store_upload(kind: str, src: BinaryIO, *, device_id: str, user_id: str | None = None,
                 partial: str | None = None, fresh: bool = False) -> str:
    """Store a PC sync upload and return its tree hash. Claims the sync owner. Kinds (KINDS):
      live         Bambu Studio's user filament folder        -> live/user/
      system       Bambu Studio's `system/BBL/filament`       -> live/system/
      orca_live    Orca Slicer's user `filament/` folder      -> live/orca/user/
      orca_system  `BBL/filament/**.json` + `OrcaFilamentLibrary/index.json` -> live/orca/system/
    `user_id` (the slicer's user folder id) is kept for the two live kinds. `partial` (live kinds only) names the
    build whose install stopped part-way in this live folder (meta `orca_partial` for orca_live). `fresh` (kind live only): the PC's Bambu Studio folder changed (stable <-> Beta), so this live
    folder is that folder's first sync: the install snapshot, deletions and partial build are forgotten exactly as for
    a new sync PC (`_forget_old_pc`; the owner's in-app record is kept). Raises OtherPc, BadZip or TooLarge; then
    nothing changed."""
    if kind not in KINDS:
        raise ValueError(f"unknown upload kind {kind!r}")
    sub, cap, strict, prefix = KINDS[kind]
    is_live = kind in ("live", "orca_live")
    if user_id is not None and not USER_ID.fullmatch(user_id):
        raise ProfileError(400, "bad_request", "user_id may only have letters, digits, - and _ (at most 64)")
    if fresh and kind != "live":
        raise ProfileError(400, "bad_request", "fresh is for Bambu Studio live uploads only")
    if partial is not None and (kind not in ("live", "orca_live") or not isinstance(partial, str)
                                or not STAMP_RE.fullmatch(partial)):
        raise ProfileError(400, "bad_request", "partial must be a build stamp (live uploads only)")
    guard_upload()
    check_owner(device_id)                      # refuse before reading the body
    make_state_dir(_dir())
    sweep_uploads()
    guard_upload()
    tmp = Path(tempfile.mkdtemp(prefix=f"upload-{kind}-", suffix=".tmp", dir=_dir()))
    try:
        zpath = tmp / "upload.zip"
        _receive(src, zpath, cap)
        tree = tmp / "tree"
        jsons = _extract(zpath, tree, strict_json=strict)
        if kind == "orca_system":               # presets = BBL preset files + library index rows (fix M2)
            jsons = _orca_presets(tree)
        if not is_live and not jsons:           # FA-053: a half-written slicer folder must not replace the good store
            raise ProfileError(400, "bad_request", "the system upload has no presets; the stored ones are kept")
        h = tree_hash(tree)
        with _locked("live.lock"):
            check_owner(device_id, paired=True)
            guard_upload()
            database = moved_store.in_database("C02")
            if not database:
                make_state_dir(_live())
                dest = _live().joinpath(*sub.split("/"))
                if dest.parent != _live():
                    make_state_dir(dest.parent)
            old = tmp / "old"
            meta = _meta()
            if kind == "orca_system":       # a PC that cannot read BBL.opc (PC Sync 0.8.2) sends the library list alone
                stored = _live() / "orca" / "system" / "BBL"
                if not _has_json(tree / "BBL") and _has_json(stored):      # the stored Bambu presets stay
                    shutil.copytree(stored, tree / "BBL", dirs_exist_ok=True)
                    h, jsons = tree_hash(tree), _orca_presets(tree)
            changing_pc = meta.get("owner") != device_id and (
                meta.get("owner") or _state_exists(_dir() / "installed.json"))
            if changing_pc or fresh:
                installed = _state_obj(_dir() / "installed.json")
                for key in ("stamp", "orca_stamp"):
                    stamp = installed.get(key)
                    if isinstance(stamp, str) and STAMP_RE.fullmatch(stamp):
                        _build_folder(stamp)
            saved = _old_pc_files() if changing_pc or fresh else {}
            if not database:
                if dest.exists():
                    guard_upload()
                    os.replace(dest, old)
                try:
                    guard_upload()
                    os.replace(tree, dest)
                except BaseException:
                    if old.exists() and not dest.exists():
                        os.replace(old, dest)
                    raise
            try:
                # ENTERPRISE_PG: the old PC's records and the new tree and meta change in one transaction
                with store_tx.writing(*store_tx.DOCUMENTS, *store_tx.LIVE) if database else nullcontext() as tx:
                    now = time.time()
                    if changing_pc or fresh:
                        _forget_old_pc(meta, None if fresh else device_id)
                    meta["owner"] = device_id
                    renew = False
                    if is_live:
                        if user_id is not None:
                            meta[prefix + "user_id"] = user_id
                        if partial is not None:
                            meta[prefix + "partial"] = partial
                        meta.update({prefix + "live_hash": h, prefix + "live_at": now})
                        # build-step: a build waits for a live folder newer than the install (Bambu Studio's or Orca's)
                        renew = bool(_state().get("wait_live"))
                    else:
                        meta.update({prefix + "system_hash": h, prefix + "system_at": now, prefix + "system_presets": jsons})
                    if database:
                        _store_live(sub, tree, meta)
                        _still_paired(tx, device_id)    # last, so an unpairing waits for this commit only
                    else:
                        _write_json(_live() / "meta.json", meta)
            except datastore_mode.DatastoreRefused:
                # The live metadata still names the previous tree. Put it back before releasing the lock.
                if not database:
                    os.replace(dest, tree)
                    if old.exists():
                        os.replace(old, dest)
                _restore_pc_files(saved)
                raise
            except StoreError:              # the transaction rolled back: tree and meta are still the previous ones
                _restore_pc_files(saved)
                raise
        if renew:                               # a build waited for this upload
            _set_state(wait_live=False)
            if kind == "orca_live":             # each hash under its own name
                request_rebuild("Orca live upload after an install", meta.get("live_hash"), orca_live_hash=h)
            else:
                request_rebuild("live upload after an install", h, orca_live_hash=meta.get("orca_live_hash"))
        return h
    finally:
        _rmtree(tmp)


# ---------- rebuild requests ----------

def request_rebuild(reason: str, live_hash: str | None = None, *, orca_live_hash: str | None = None,
                    device_id: str | None = None) -> None:
    """Ask for a build: (re)write `profiles/rebuild-request`, which filament-kit-build.path watches. The hashes
    are the PC's live folders the request was made from (Bambu Studio, Orca: ). ENTERPRISE_PG: the request is the
    record `rebuild_request`; the file is then only touched, empty, to wake the path unit (_wake_builder). A request
    of the sync PC (`device_id`) is refused with NotPaired when that PC is no longer paired, read in the write."""
    _request_path()
    make_state_dir(_dir())
    if device_id is not None and not live_hash:
        _note_no_studio(device_id)
    data = {"at": time.time(), "reason": str(reason), "live_hash": live_hash, "orca_live_hash": orca_live_hash}
    if _record(_request_path()) is not None:
        with store_tx.writing(*store_tx.DOCUMENTS) as tx:
            store_tx.put_document("rebuild_request", data)
            if device_id is not None:
                _still_paired(tx, device_id)    # last, so an unpairing waits for this commit only
        _wake_builder()
        return
    _write_atomic(_request_path(), (json.dumps(data) + "\n").encode("utf-8"), 0o644, state_owned=True)


def _wake_builder() -> None:
    """ENTERPRISE_PG: rewrite `profiles/rebuild-request` empty so the path unit watching it starts the build service.
    It holds nothing and is never read: the request is its record. Not written in a transaction that is still open:
    the build it starts must see the committed request."""
    _write_atomic(_dir() / "rebuild-request", b"", 0o644, state_owned=True)


_woken_at: float | None = None   # the request's time when this process last woke a build for it


def wake_pending(again: bool = False) -> None:
    """ENTERPRISE_PG: start a build for a recorded request that no build has handled: a stop between the two, or a
    database that stopped under the build. The Hub asks at its start and in its 5-minute round: a request is woken once,
    and once more (`again`) when the database is back after an outage."""
    global _woken_at
    if not moved_store.in_database("C05"):
        return
    req = _pending_request()
    if req is None or (not again and req["at"] == _woken_at):
        return
    _wake_builder()
    _woken_at = req["at"]


def request_waiting() -> bool:
    """ENTERPRISE_PG: a recorded request waits for a build, so the Hub wakes one for it (wake_pending)."""
    return moved_store.in_database("C05") and _pending_request() is not None


def _request() -> dict | None:
    """The rebuild request as read (never changed here): {at, live_hash, orca_live_hash}; `at` is the later of its own time and
    the file's mtime, so a bare `touch` counts too. ENTERPRISE_PG: the record, whose `at` is the request's time."""
    path = _request_path()
    if _record(path) is not None:
        data = store_tx.document("rebuild_request")
        if data is None:
            return None
        mtime = 0.0
    else:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        data = _read_obj(path)
    at = data.get("at")
    at = float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0
    lh, olh = data.get("live_hash"), data.get("orca_live_hash")
    return {"at": max(at, mtime), "live_hash": lh if isinstance(lh, str) else None,
            "orca_live_hash": olh if isinstance(olh, str) else None}


def _pending_request() -> dict | None:
    req = _request()
    if req is None:
        return None
    handled = _state().get("handled")
    started = handled.get("started") if isinstance(handled, dict) else None
    if isinstance(started, (int, float)) and req["at"] <= started:
        return None
    return req


def restore_deleted_next() -> None:
    """The next build brings back the presets deleted in the app (the flag is consumed by a good build)."""
    _request_path()  # A refused rebuild must not leave a restore flag for a later build.
    _flag("restore-deleted")
    if _record(_flag("restore-deleted")) is not None:
        store_tx.put_document("restore_deleted", {"at": time.time()})
        return
    make_state_dir(_dir())
    _write_atomic(_flag("restore-deleted"), b"1\n", 0o644, state_owned=True)


# ---------- builds ----------

def _stamp_key(name: str):
    base, _, n = name[:15], name[15:16], name[16:]
    return base, int(n) if n else 1


def _new_stamp(now: float) -> str:
    base = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
    cur = (_state_obj(_dir() / "current.json")).get("stamp")
    n = 1
    while True:
        s = base if n == 1 else f"{base}-{n}"
        if not _has_build(s) and not (_builds() / f"{s}.tmp").exists() and s != cur:
            return s
        n += 1


def _guard_removal(folder: Path) -> None:
    """Retention must not remove a sealed held copy along with its enclosing build."""
    updates_mod.guard_build(folder)
    held = folder / updates_mod.HELD
    updates_mod.guard("M18", held)
    for tree in updates_mod.TREES:
        updates_mod.guard("M18", held / tree)
        for seal in (held / tree).glob(f"*{datastore_mode.SEAL_SUFFIX}"):
            updates_mod.guard("M18", seal.with_name(seal.name.removesuffix(datastore_mode.SEAL_SUFFIX)))


def _remove_build(folder: Path) -> None:
    _guard_removal(folder)
    if moved_store.in_database("C04") and STAMP_RE.fullmatch(folder.name):
        with moved_store.write() as tx:
            _BUILD.delete(tx, {"stamp": folder.name})     # its files and held copies go with it (cascade)
    _rmtree(updates_mod.guard_build(folder))


def _retired_builds(incoming: str | None = None) -> list[Path]:
    """Plan retention for the prospective or already published current stamp."""
    root = _builds()
    if moved_store.in_database("C04"):
        with moved_store.read() as tx:
            dirs = [row["stamp"] for row in _BUILD.rows(tx)]
    else:
        dirs = [p.name for p in root.iterdir() if p.is_dir() and STAMP_RE.fullmatch(p.name)]
    if incoming is not None:
        dirs.append(incoming)
    dirs.sort(key=_stamp_key)
    keep = set(dirs[-KEEP:])
    inst = _installed()
    if inst:
        for key in ("stamp", "orca_stamp"):       # the Bambu Studio and the Orca snapshot
            if isinstance(inst.get(key), str):
                keep.add(inst[key])
    if incoming is not None:
        keep.add(incoming)
    elif cur := current():
        keep.add(cur["stamp"])
    for key in ("partial", "orca_partial"):
        part = _meta().get(key)
        if isinstance(part, str):
            keep.add(part)
    return [root / name for name in dirs if name not in keep]


def _prune() -> None:
    for folder in _retired_builds():
        _remove_build(folder)


def _filament_map(manifest: dict) -> dict[str, str]:
    out = {}
    for lid, row in sorted(manifest.get("lines", {}).items()):
        for i in row.get("inventory_ids", row.get("spoolman_ids", [])):
            out.setdefault(str(i), lid)
    return dict(sorted(out.items(), key=lambda kv: int(kv[0])))


def _orca_config() -> dict | None:
    """The Orca printers asked for in config: {"bambu": presets_orca, "slicer": slicer_printers, "nozzles":
    presets_orca_nozzles}, or None when neither printer key is set (then the build is Bambu Studio only, ). An unreadable config is taken as no Orca printers: it never stops the Bambu Studio build."""
    try:
        cfg = config.load()
    except moved_store.Unreachable:
        raise                           # an outage is not "no Orca printers"
    except (OSError, ValueError):
        return None
    slicer = cfg.get("slicer_printers")
    slicer = slicer if isinstance(slicer, list) else ([slicer] if slicer else [])
    bambu = cfg.get("presets_orca") is True
    return {"bambu": bambu, "slicer": slicer, "nozzles": cfg.get("presets_orca_nozzles")} \
        if bambu or slicer else None


def _still_accepted(build_dir: Path, rows: dict, tree: str, name: str, h: str) -> bool:
    """The build still lists an update for `name` (matched folded, as is_accepted) with the accepted values."""
    key = updates_mod.fold(name)
    for n, row in rows.items():
        if updates_mod.fold(n) == key and isinstance(row, dict) and row.get("status") == "update":
            return updates_mod.preset_hash(build_dir / tree / f"{n}.json") == h
    return False


def _prune_accepted(build_dir: Path) -> None:
    """An accepted update stays accepted only while the new build lists an update for that preset with exactly the
    values the owner accepted (the same hash); otherwise (no longer an update, or other values) it is dropped and
    the preset is pending again, so an acceptance never covers values the owner did not see."""
    _guard_states("updates.json")
    updates_mod.guard_build(build_dir)
    with _locked("state.lock"), _records_write("C07"):
        acc = updates_mod.accepted(_dir())
        if not any(acc.values()):
            return
        rows = updates_mod.slicer(build_dir)
        keep = {t: {n: h for n, h in acc.get(t, {}).items() if _still_accepted(build_dir, rows.get(t, {}), t, n, h)}
                for t in updates_mod.TREES}
        if keep != acc:
            updates_mod.save_accepted(_dir(), keep, _write_json)


def _predates_install(installed: dict | None, live_at) -> bool:
    """The PC reported an install after its last upload of this live folder."""
    return bool(installed) and isinstance(live_at, (int, float)) and isinstance(installed.get("at"), (int, float)) \
        and installed["at"] > live_at


def _build_orca_target(
    root: Path, meta: dict, installed: dict | None, models: list[str],
    orca_printers: dict | None, ostore, orca_live, ostamp: str | None, orca_fresh: bool,
    osnap_view: Path,
):
    updates_mod.guard("C04", root)
    if orca_printers is None:
        return None
    want = orca_printers or {}
    oprinters, oproblems = generate.orca_printers(
        models if want.get("bambu") else [], want.get("slicer", []), bambu_nozzles=want.get("nozzles"),
    )
    opart = meta.get("orca_partial")
    obefore = _state_obj(_dir() / "deleted.json").get("orca_deleted_before")
    osnap = _build_folder(ostamp) if ostamp is not None else None
    if osnap is not None:
        osnap = updates_mod.view(osnap, generate.ORCA, _written(installed, "orca_written"), osnap_view)
    oe = _owner_edits()
    if osnap is not None and not _kept_is_newer(oe or {}, generate.ORCA, ostamp):
        oe = None
    return generate.OrcaTarget(
        store=ostore, printers=oprinters, problems=oproblems, live=orca_live, snapshot=osnap,
        partial=(_build_folder(opart) if isinstance(opart, str) and STAMP_RE.fullmatch(opart)
                 and statexml.exists(_build_folder(opart) / "BUILD.json") and opart != ostamp else None),
        deleted_before={n for n in obefore if isinstance(n, str)} if isinstance(obefore, list) else set(),
        owner_edits={"inapp": oe.get("orca_inapp"), "notes": oe.get("orca_notes")} if oe else None,
        user_id=str(meta.get("orca_user_id") or ""), live_fresh=orca_fresh,
    )


def is_waiting(row: dict) -> bool:
    """Whether the build attempt `row` only waits for the PC, which is not a failure."""
    return row.get("wait") in WAIT_KEYS or row.get("error") == NO_SYSTEM


def _orca_only(meta: dict) -> bool:
    """The sync PC uploaded Orca's system presets and has no Bambu Studio: the build is made from Orca Slicer's
    presets alone."""
    return _without_studio(meta) and _system_hash(meta, "orca_system") is not None


def _without_studio(meta: dict) -> bool:
    """The sync PC found no Bambu Studio: it asked for a build without naming a Bambu Studio folder (`no_studio`,
    _note_no_studio) and never sent anything of Bambu Studio's. Orca uploads alone say nothing about it: PC Sync
    sends them too when Bambu Studio's folder cannot be read."""
    return meta.get("no_studio") is True and not meta.get("live_hash") and not meta.get("system_hash")


def without_studio() -> bool:
    """`_without_studio` of the stored upload."""
    return _without_studio(_meta())


def _waiting(meta: dict) -> dict:
    """{error, wait?}: why a build has nothing to build from, for this PC and this configuration."""
    if _without_studio(meta):
        key = "presets_wait_orca_off" if _orca_config() is None else "presets_wait_orca"
    elif (meta.get("orca_live_hash") or meta.get("orca_system_hash")) \
            and not (meta.get("live_hash") or meta.get("system_hash")):
        key = "presets_wait_sync"       # a paired PC part-way through its uploads, or one Bambu folder unread
    else:
        return {"error": NO_SYSTEM}
    return {"error": _words(key), "wait": key}


def _note_no_studio(device_id: str) -> None:
    """A rebuild request of the sync PC that names no Bambu Studio folder: it found none. Kept in meta.json; a Bambu
    Studio upload later outweighs it. ENTERPRISE_PG: refused (NotPaired) with nothing written for a PC that is no
    longer paired."""
    database = moved_store.in_database("C02")
    with _locked("live.lock"), store_tx.writing(*store_tx.LIVE) if database else nullcontext() as tx:
        meta = _meta()
        if meta.get("live_hash") or meta.get("system_hash") or meta.get("no_studio"):
            return
        _guard_live_store()
        make_state_dir(_live())
        _write_json(_live() / "meta.json", {**meta, "no_studio": True})
        if database:
            _still_paired(tx, device_id)


def _snapshot_live_inputs(
    root: Path, now: float, orca_printers: dict | None, live_copy: Path, orca_copy: Path,
) -> tuple[dict | None, dict]:
    with _locked("live.lock"):
        meta = _meta()
        store = Store.load(_live() / "system")
        store.bases()
        if not store.names() and not _orca_only(meta):
            why = _waiting(meta)
            _set_state(last_attempt={"at": now, "ok": False, **why})
            return {"stamp": None, "ok": False, "error": why["error"], "problems": [], "waiting": True}, {}
        user = _live() / "user"
        live = None
        if user.is_dir():
            _guard_live_store()
            updates_mod.guard_build(live_copy)
            shutil.copytree(user, live_copy)
            live = generate.Live(live_copy, str(meta.get("user_id") or ""))
        installed = _installed()
        part = meta.get("partial")
        orca_on = orca_printers is not None
        ostore = orca_store() if orca_on else None
        orca_live = None
        ouser = _live() / "orca" / "user"
        if orca_on and ouser.is_dir() and meta.get("orca_live_hash"):
            _guard_live_store()
            updates_mod.guard_build(orca_copy)
            shutil.copytree(ouser, orca_copy)
            orca_live = generate.Live(orca_copy, str(meta.get("orca_user_id") or ""), sub="")
        ostamp = (installed or {}).get("orca_stamp")
        ostamp = (
            ostamp if isinstance(ostamp, str) and STAMP_RE.fullmatch(ostamp)
            and statexml.exists(_build_folder(ostamp) / "BUILD.json") else None
        )
        olive_at, oat = meta.get("orca_live_at"), (installed or {}).get("orca_at")
        orca_fresh = ostamp is not None and isinstance(olive_at, (int, float)) \
            and isinstance(oat, (int, float)) and olive_at > oat
        if _predates_install(installed, meta.get("live_at")):
            _set_state(last_attempt={"at": now, "ok": False, "error": WAIT_LIVE}, wait_live=True)
            return {
                "stamp": None, "ok": False, "error": WAIT_LIVE, "problems": [],
                "waiting": True, "keep_request": True,
            }, {}
        return None, {
            "meta": meta, "store": store, "live": live, "installed": installed, "part": part,
            "ostore": ostore, "orca_live": orca_live, "ostamp": ostamp, "orca_fresh": orca_fresh,
        }


@contextmanager
def _published_cleanup(label: str):
    """A refused follow-up cannot turn a published current.json into a failed build."""
    try:
        yield
    except datastore_mode.DatastoreRefused as exc:
        logging.getLogger(__name__).warning("profile build %s deferred: %s, %s", label, exc.reason, exc.action)
    except moved_store.Unreachable as exc:
        logging.getLogger(__name__).warning("profile build %s deferred: %s", label, exc)


def _build_once(sm, now: float) -> dict:
    _guard_build_outputs()
    root = _builds()
    make_state_dir(root)
    for p in root.glob("*.tmp"):
        _remove_build(p)
    sweep_uploads()
    _guard_build_outputs()
    stamp = _new_stamp(now)
    updates_mod.guard_build(root / stamp)
    _set_state(last_attempt={"at": now, "ok": None, "error": None})
    tmp = root / f"{stamp}.tmp"
    live_copy = root / f"{stamp}.live.tmp"
    orca_copy = root / f"{stamp}.orca-live.tmp"
    snap_view, osnap_view = root / f"{stamp}.snap.tmp", root / f"{stamp}.orca-snap.tmp"
    final = root / stamp
    try:
        orca_printers = _orca_config()
        early, ctx = _snapshot_live_inputs(root, now, orca_printers, live_copy, orca_copy)
        if early is not None:
            return early
        meta, store, live = ctx["meta"], ctx["store"], ctx["live"]
        installed, part = ctx["installed"], ctx["part"]
        ostore, orca_live, ostamp, orca_fresh = ctx["ostore"], ctx["orca_live"], ctx["ostamp"], ctx["orca_fresh"]
        lib = library_mod.load()
        filaments = inventory_provider(sm).list_filaments()
        if not isinstance(filaments, list):
            raise ValueError("Spoolman returned no filament list")
        models = [p.model for p in registry.load().values() if p.model]
        base_stamp = (installed or {}).get("stamp")         # None: no Bambu Studio install reported
        snapshot = _build_folder(base_stamp) if base_stamp else None
        if snapshot is not None and not snapshot.is_dir():
            snapshot = None
        if snapshot is not None:
            snapshot = updates_mod.view(snapshot, "base", _written(installed, "written"), snap_view)
        partial = (
            _build_folder(part) if isinstance(part, str) and STAMP_RE.fullmatch(part)
            and statexml.exists(_build_folder(part) / "BUILD.json") and part != (installed or {}).get("stamp") else None
        )
        owner_edits = _owner_edits()
        if snapshot is not None and not _kept_is_newer(owner_edits or {}, "base", base_stamp):
            owner_edits = None
        before = _state_obj(_dir() / "deleted.json").get("deleted_before")
        deleted_before = {n for n in before if isinstance(n, str)} if isinstance(before, list) else set()
        restore_flag = _flag("restore-deleted")
        restore_row = None                      # ENTERPRISE_PG: the restore record as read, consumed only as such
        if _record(restore_flag) is not None:
            restore_row = store_tx.document_row("restore_deleted")
            restore = restore_row is not None
        else:
            restore = restore_flag.exists()
        orca = _build_orca_target(
            root, meta, installed, models, orca_printers, ostore, orca_live, ostamp, orca_fresh, osnap_view,
        )
        with lines_mod.locked():
            ls = lines_mod.load()
            _guard_build_outputs()
            updates_mod.guard_build(tmp)
            manifest, new_lines = generate.build_all(
                filaments=filaments, models=models, store=store, library=lib, lines=ls, live=live,
                snapshot=snapshot, deleted_before=deleted_before, restore_deleted=restore, out_dir=tmp, now=now,
                partial=partial, owner_edits=owner_edits, orca=orca,
            )
            sproblems = list(store.problems)
            if orca is not None and ostore is not None and orca.printers:
                sproblems += [f"Orca Slicer system presets: {p}" for p in ostore.problems]
            problems = sproblems + [p for p in manifest.get("problems", []) if p not in sproblems]
            updates_mod.guard_build(tmp)
            problems += slicer_exports.generate_all(tmp, filaments, models, slicer_exports.configured_registry(), stamp=stamp)
            manifest.update(
                stamp=stamp, created=now, live_hash=meta.get("live_hash"),
                system_hash=meta.get("system_hash"), user_id=meta.get("user_id"),
                problems=problems, filaments=_filament_map(manifest),
            )
            if orca is not None:
                manifest.update(
                    orca_live_hash=meta.get("orca_live_hash"),
                    orca_system_hash=_system_hash(meta, "orca_system"),
                    orca_user_id=meta.get("orca_user_id"),
                )
            # Keep provenance with the retained build, outside the archived family manifest read by legacy clients.
            lineage = {}
            for row in manifest["presets"]:
                if "lineage" in row:
                    target = row.get("target", generate.BAMBU_STUDIO)
                    lineage.setdefault(target, {})[row["name"]] = row.pop("lineage")
            if lineage:
                updates_mod.guard_build(tmp)
                statexml.write_plain(tmp / "lineage.json", lineage)
            updates_mod.guard_build(tmp)
            with open(tmp / "BUILD.json", "w", encoding="utf-8", newline="\n") as fh:
                json.dump(manifest, fh, indent=2, ensure_ascii=False)
            updates_mod.guard_build(tmp)
            statexml.write_plain(tmp / "BUILD.json", manifest)
            updates_mod.record(
                tmp, live_copy if live is not None else None,
                orca_copy if orca_live is not None else None, orca is not None,
            )
            for retired in _retired_builds(stamp):
                _guard_removal(retired)
            _guard_build_outputs()
            updates_mod.guard_build(tmp)
            deleted = {"deleted_before": manifest.get("deleted", [])}
            cur = {
                "stamp": stamp, "created": now, "live_hash": meta.get("live_hash"),
                "presets": len(bambu_rows(manifest)), "problems": len(problems),
            }
            if orca is not None:
                deleted["orca_deleted_before"] = manifest.get("orca_deleted", [])
                cur["orca_live_hash"] = meta.get("orca_live_hash")
                cur["orca_presets"] = len(manifest.get("presets", [])) - cur["presets"]
            database = moved_store.in_database("C04")
            # ENTERPRISE_PG: the build, its lines, `deleted`, `current` and the used restore record in one transaction
            with store_tx.writing(*store_tx.ORDER) if database else nullcontext():
                if database:
                    _store_build(stamp, tmp, manifest)
                else:
                    os.replace(tmp, final)
                lines_mod.save(new_lines)
                if database:
                    _write_json(_dir() / "deleted.json", deleted)
                    _write_json(_dir() / "current.json", cur)
                    if restore_row is not None:
                        store_tx.drop_document("restore_deleted", restore_row)
        if not database:
            _guard_build_outputs()
            _write_json(_dir() / "deleted.json", deleted)
            _write_json(_dir() / "current.json", cur)
        with _published_cleanup("acceptance cleanup"):
            _prune_accepted(_build_folder(stamp))
        if restore and not database:
            with _published_cleanup("restore flag cleanup"):
                _flag("restore-deleted")
                restore_flag.unlink(missing_ok=True)
        with _published_cleanup("status update"):
            _set_state(last_attempt={"at": now, "ok": True, "error": None, "stamp": stamp})
        with _published_cleanup("retention"):
            try:
                _prune()
            except OSError:
                pass
        return {"stamp": stamp, "ok": True, "error": None, "problems": problems}
    except datastore_mode.DatastoreRefused:
        # No status write or removal of a published build after a refusal.
        raise
    except Exception as e:
        refused = datastore_mode.refusal_from(e)
        if refused is not None:
            raise refused from e
        error = f"{e.__class__.__name__}: {e}"
        if _has_build(stamp) and (current() or {}).get("stamp") != stamp:
            _remove_build(final)
        _set_state(last_attempt={"at": now, "ok": False, "error": error})
        return {"stamp": None, "ok": False, "error": error, "problems": []}
    finally:
        # Only this invocation's private scratch is cleaned on a refused build.
        _rmtree(tmp)
        _rmtree(live_copy)
        _rmtree(orca_copy)
        _rmtree(snap_view)
        _rmtree(osnap_view)


def run_build(sm, *, now: float | None = None) -> dict:
    """Build every preset (see the module docstring); returns {stamp, ok, error, problems} of the last run, plus
    `waiting: True` when no system presets were uploaded yet, or the PC's live folder predates its reported
    install (WAIT_LIVE; a clean end, not a crash)."""
    with _locked("build.lock"):
        result: dict = {}
        for _ in range(MAX_RUNS):
            started = time.time()
            result = _build_once(sm, now if now is not None else started)
            if result.pop("keep_request", False):
                break                           # the request stays pending until fresh live data
            try:
                _set_state(handled={"started": started})
                if result.get("waiting"):
                    break
                req = _request()
            except datastore_mode.DatastoreRefused as exc:
                if not result.get("stamp"):
                    raise
                logging.getLogger(__name__).warning("profile build request deferred: %s, %s", exc.reason, exc.action)
                break
            if req is None or req["at"] <= started:
                break
        return result


# ---------- reading builds ----------

def current() -> dict | None:
    """The last good build {stamp, created, live_hash, presets, problems}, or None."""
    c = _state_obj(_dir() / "current.json")
    s = c.get("stamp")
    if not (isinstance(s, str) and STAMP_RE.fullmatch(s) and statexml.exists(_build_folder(s) / "BUILD.json")):
        return None
    return c


def manifest(stamp: str) -> dict | None:
    if not (isinstance(stamp, str) and STAMP_RE.fullmatch(stamp)):
        return None
    m = statexml.read(_build_folder(stamp) / "BUILD.json")
    return m if isinstance(m, dict) else None


def bambu_rows(manifest: dict | None) -> list[dict]:
    """A build's Bambu Studio preset rows (a row without `target` predates the Orca target): what preset counts
    count (fix M2); Orca rows are counted apart."""
    rows = (manifest or {}).get("presets")
    return [p for p in rows if isinstance(p, dict) and p.get("target", generate.BAMBU_STUDIO)
            == generate.BAMBU_STUDIO] if isinstance(rows, list) else []


def export_state() -> dict:
    cur = current()
    stamp = cur.get("stamp") if cur else None
    folder = _build_folder(stamp) if isinstance(stamp, str) and STAMP_RE.fullmatch(stamp) else None
    return {"stamp": stamp, "exports": slicer_exports.available(folder, slicer_exports.configured_registry())}


def preset_lineage(target, name=None):
    """Read the current target's actual generated manifest and owner installation report. A preset is installed when
    the PC reported one of the same name with the same values, from this build or an earlier one, and this build did
    not find the slicer without it or with other values (SLICER.json; the PC writing it since outdates that)."""
    cur = current()
    stamp = (cur or {}).get("stamp")
    rows = []
    if stamp and target in (generate.BAMBU_STUDIO, generate.ORCA):
        installed = _installed() or {}
        tree = "base" if target == generate.BAMBU_STUDIO else generate.ORCA
        submitted = installed.get("device_id") and installed.get("device_id") == owner()
        proven = _installed_hashes(installed, tree) if submitted else {}
        lineage = (statexml.read(_build_folder(stamp) / "lineage.json") or {}).get(target, {}) if name else {}
        found = updates_mod.slicer(_build_folder(stamp)).get(tree, {}) if proven else {}
        since: set[str] = set()                     # folded names the PC reported as written from this build
        if proven and installed.get(_tree_key(tree, "stamp")) == stamp:
            names = _written(installed, _tree_key(tree, "written"))
            since = set(proven) if names is None else {updates_mod.fold(n) for n in names + (
                _written(installed, _tree_key(tree, "also_written")) or [])}
        for row in (manifest(stamp) or {}).get("presets", []):
            if row.get("target", generate.BAMBU_STUDIO) != target:
                continue
            if name and name != row["name"]:
                continue
            had = proven.get(updates_mod.fold(row["name"]))
            same = had is not None and had == updates_mod.preset_hash(_build_folder(stamp) / tree / f"{row['name']}.json")
            other = (found.get(row["name"]) or {}).get("status") in ("new", "update")
            state = "installed" if same and (not other or updates_mod.fold(row["name"]) in since) else "unconfirmed"
            rows.append({"name": row["name"], "state": state, **({"lineage": lineage.get(name, row.get("lineage"))} if name else {})})
    elif stamp:
        folder = _build_folder(stamp)                # outside the try: an unreachable database is not "no export"
        try:
            adapter = slicer_exports.configured_registry().get(target)
            raw, _ = slicer_exports._read(folder, adapter)
            doc = json.loads(raw)
        except (KeyError, TypeError, ValueError, OSError):
            doc = {}
        for item in doc.get("files", []):
            if not name or item["name"] == name:
                rows.append({"name": item["name"], "state": "local_receipt",
                             **({"lineage": item.get("lineage")} if name else {})})
    return {"build_id": stamp, "target": target, "presets": rows}


def export_zip(stamp: str, target: str, version: int, device_id: str) -> bytes:
    check_owner(device_id)
    if version != slicer_exports.VERSION:
        raise ProfileError(400, "bad_request", "unsupported slicer export version")
    if not isinstance(stamp, str) or not STAMP_RE.fullmatch(stamp):
        raise _not_found("unknown build")
    folder = _build_folder(stamp)
    if not statexml.exists(folder / "BUILD.json"):
        raise _not_found("unknown build")
    return slicer_exports.archive(folder, target, slicer_exports.configured_registry())


def build_zip(stamp: str, fmt: str = "json") -> bytes:
    """`BUILD.json` (`BUILD.xml` for `fmt="xml"`, which a Slicer Sync that reads both asks for: ) +
    `base/<name>.json|.info` (+ the flat `orca/<name>.json|.info` tree) of a kept build; ProfileError 404 for an
    unknown stamp. The manifest is the one form on disk made into the other when the wanted form is not there, so a
    Slicer Sync of either age installs from a Hub of either age."""
    if not (isinstance(stamp, str) and STAMP_RE.fullmatch(stamp)):
        raise _not_found(f"no build {stamp!r}")
    folder = _build_folder(stamp)
    if not statexml.exists(folder / "BUILD.json"):
        raise _not_found(f"no build {stamp!r}")
    manifest_bytes = (statexml.xml_bytes if fmt == "xml" else statexml.json_bytes)(folder / "BUILD.json")
    if manifest_bytes is None:
        raise _not_found(f"no build {stamp!r}")
    files = [("BUILD.xml" if fmt == "xml" else "BUILD.json", manifest_bytes)]
    for tree in ("base", generate.ORCA):
        base = folder / tree
        if base.is_dir():
            for p in sorted(base.iterdir()):
                if p.is_file() and p.suffix.casefold() in SUFFIXES:
                    updates_mod.guard_build(folder)
                    files.append((f"{tree}/{p.name}", p.read_bytes()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 0      # the same bytes on Windows and Linux (Python stamps its own OS otherwise)
            zf.writestr(info, data)
    return buf.getvalue()


TREES = ("base", "orca")


MAX_WRITTEN = MAX_ENTRIES // 2     # names per tree in one install report: a slicer folder of that many presets (.json + .info) can be uploaded


def _check_written(written) -> dict | None:
    if written is None:
        return None
    if not (isinstance(written, dict) and all(t in TREES for t in written)
            and all(isinstance(v, list) and len(v) <= MAX_WRITTEN and all(isinstance(n, str) and 0 < len(n) <= 255
                                                                        for n in v) for v in written.values())):
        raise ProfileError(400, "bad_request", "written must be {\"base\": [names], \"orca\": [names]}")
    return written


def _union(prev, new: list[str]) -> list[str]:
    seen = {n.casefold() for n in new}
    return sorted(set(new) | {n for n in (prev if isinstance(prev, list) else []) if isinstance(n, str)
                              and n.casefold() not in seen})


INSTALL_ID = re.compile(r"[A-Za-z0-9-]{8,64}")     # the PC's random ID of one installation
MAX_INSTALL_IDS = 16           # installation IDs kept in installed.json, newest last


def _tree_key(tree: str, key: str) -> str:
    """The installed.json key of one tree: `stamp` for base, `orca_stamp` for orca, and so on."""
    return key if tree == "base" else f"{tree}_{key}"


def _tree_record(prev: dict, tree: str, stamp: str, at: float, names: list[str] | None) -> dict:
    """One tree's part of installed.json after a report of build `stamp`. `names`: what the PC wrote (None: an older
    PC sync's report, which wrote every preset). Names of the same build are summed. After a report without names the
    complete list stays unknown (no `written`); names reported for that build are kept apart (`also_written`)."""
    stamp_key, written_key, also_key = (_tree_key(tree, key) for key in ("stamp", "written", "also_written"))
    out = {stamp_key: stamp, _tree_key(tree, "at"): at}
    same = prev.get(stamp_key) == stamp
    known = _union(prev.get(written_key), _written(prev, also_key) or []) if same else []
    if names is not None and not (same and written_key not in prev):
        out[written_key] = _union(known, names)
    elif known or names:
        out[also_key] = _union(known, names or [])
    return out


def _preset_hashes(stamp: str, tree: str) -> dict[str, str]:
    """{folded name: hash of its values} of one tree of build `stamp` ({} when the build is gone)."""
    if not statexml.exists(_build_folder(stamp) / "BUILD.json"):
        return {}
    return {updates_mod.fold(f.stem): updates_mod.preset_hash(f)
            for f in (_build_folder(stamp) / tree).glob("*.json")}


def _installed_hashes(rec: dict, tree: str) -> dict[str, str]:
    """{folded name: hash} of the presets installed.json `rec` proves the PC installed, each with the values it has
    there, over all its reports. A record from before the hashes: what its build holds of the reported names."""
    kept = rec.get(_tree_key(tree, "hashes"))
    if isinstance(kept, dict):
        return kept
    stamp = rec.get(_tree_key(tree, "stamp"))
    if not (isinstance(stamp, str) and STAMP_RE.fullmatch(stamp)):
        return {}
    built = _preset_hashes(stamp, tree)
    written = _written(rec, _tree_key(tree, "written"))
    if written is None:                 # an older PC sync's report: every preset
        return built
    done = {updates_mod.fold(n) for n in written + (_written(rec, _tree_key(tree, "also_written")) or [])}
    return {n: h for n, h in built.items() if n in done}


def _hash_record(prev: dict, tree: str, stamp: str, names: list[str] | None) -> dict[str, str]:
    """installed.json `hashes` after a report of build `stamp` with `names` written (None: every preset); a preset
    the build no longer has is forgotten."""
    built = _preset_hashes(stamp, tree)
    done = built if names is None else {updates_mod.fold(n) for n in names}
    out = {n: h for n, h in _installed_hashes(prev, tree).items() if n in built}
    out.update((n, h) for n, h in built.items() if n in done)
    return out


def _settled(stamp: str, trees: list[str], written: dict) -> dict | None:
    """The owner's approvals without those this report of the current build carries out: the same preset with the
    values the owner accepted. None when nothing changes."""
    accepted = updates_mod.accepted(_dir())
    folder, changed = _build_folder(stamp), False
    for tree in trees:
        done = {updates_mod.fold(name) for name in written.get(tree, [])}
        left = {name: value for name, value in accepted.get(tree, {}).items() if updates_mod.fold(name) not in done
                or updates_mod.preset_hash(folder / tree / f"{name}.json") != value}
        changed = changed or left != accepted.get(tree, {})
        accepted[tree] = left
    return accepted if changed else None


def _end_partials(meta: dict, trees: list[str], stamp: str, is_current: bool) -> bool:
    """Drop the interrupted installs (meta `partial`, `orca_partial`) that a finished install of `stamp` ends: only
    in the slicers it went into, and not a later interrupted build. An Orca one whose build has no Orca presets
    means nothing and goes too. True when `meta` changed."""
    changed = False
    for tree in TREES:
        key = _tree_key(tree, "partial")
        part = meta.get(key)
        if part is None:
            continue
        valid = isinstance(part, str) and STAMP_RE.fullmatch(part)
        if tree in trees:
            ended = is_current or not valid or _stamp_key(part) <= _stamp_key(stamp)
        else:
            ended = tree != "base" and not (valid and (_build_folder(part) / tree).is_dir())
        if ended:
            meta.pop(key)
            changed = True
    return changed


def record_installed(stamp: str, device_id: str, trees: list[str] | None = None, written: dict | None = None,
                     install_id: str | None = None) -> dict | None:
    """The sync PC installed build `stamp`. `trees` = what went in: "base" (Bambu Studio), "orca" (Orca Slicer) or
    both; None (an older PC sync) = ["base"]. Only those trees change: their stamp and time, `written` = the presets
    the PC wrote (it keeps the rest, profiles.updates; summed over installs of the same build), the owner's approvals
    it carries out (a report of the current build only), their interrupted install and the owner edits kept for them.
    A tree that holds a newer build is not moved back by a late report of an older one. `install_id` = the PC's ID of
    this installation: a repeated delivery of a known one changes nothing (absent: an older PC sync).
    The installed view {stamp, at}. OtherPc for another device, 404 for an unknown stamp, 400 for a bad ID, bad trees
    or written, or when the build has no presets for any of the trees."""
    trees = ["base"] if trees is None else trees
    if not (isinstance(trees, list) and trees and all(t in TREES for t in trees)):
        raise ProfileError(400, "bad_request", "trees must name \"base\", \"orca\" or both")
    written = _check_written(written)
    if install_id is not None and not (isinstance(install_id, str) and INSTALL_ID.fullmatch(install_id)):
        raise ProfileError(400, "bad_request", "install_id must be 8 to 64 letters, digits or hyphens")
    def guard_install():
        _guard_live_store()
        _guard_states("installed.json", OWNER_EDITS)
        if written and any(written.values()):
            _guard_states("updates.json")
        if isinstance(stamp, str) and STAMP_RE.fullmatch(stamp):
            _build_folder(stamp)

    guard_install()
    # ENTERPRISE_PG: installed, updates, meta and owner edits change in one transaction (read under its locks)
    database = moved_store.in_database("C06")
    with _locked("live.lock"), _locked("state.lock"), \
            store_tx.writing(*store_tx.DOCUMENTS, *store_tx.LIVE) if database else nullcontext() as tx:
        check_owner(device_id, paired=not database)
        if database:
            _still_paired(tx, device_id)
        # only the reporting PC's own record counts, also before its first upload: nothing of another PC's install does
        raw = _state_obj(_dir() / "installed.json")
        prev = raw if raw.get("device_id") == device_id else {}
        seen = [i for i in prev.get("install_ids") or [] if isinstance(i, str)]
        if install_id is not None and install_id in seen:
            return _installed_view()
        if not (isinstance(stamp, str) and STAMP_RE.fullmatch(stamp)
                and statexml.exists(_build_folder(stamp) / "BUILD.json")):
            raise _not_found(f"no build {stamp!r}")
        # B-M4: "orca" counts only for a build with an orca/ tree (else it would become an empty Orca snapshot)
        trees = [t for t in TREES if t in trees and (t == "base" or (_build_folder(stamp) / t).is_dir())]
        if not trees:
            raise ProfileError(400, "bad_request", f"build {stamp} has no Orca Slicer presets")
        is_current = (current() or {}).get("stamp") == stamp
        trees = [t for t in trees if is_current or not isinstance(prev.get(_tree_key(t, "stamp")), str)
                 or _stamp_key(stamp) >= _stamp_key(prev[_tree_key(t, "stamp")])]      # late: already past this build
        at = time.time()
        rec = {key: value for key, value in prev.items()
               if key not in {_tree_key(t, name) for t in trees for name in ("stamp", "at", "written", "also_written", "hashes")}}
        rec["device_id"] = device_id
        for tree in trees:
            names = None if written is None else written.get(tree, [])
            rec.update(_tree_record(prev, tree, stamp, at, names))
            rec[_tree_key(tree, "hashes")] = _hash_record(prev, tree, stamp, names)
        if install_id is not None:
            rec["install_ids"] = [*seen, install_id][-MAX_INSTALL_IDS:]
        settled = _settled(stamp, trees, written) if is_current and written and any(written.values()) else None
        guard_install()
        if raw.get("device_id") != device_id:   # another PC's record is replaced: the owner's part of it stays
            _keep_owner_record(raw)
        _write_json(_dir() / "installed.json", rec)
        if settled is not None:                 # written now: no longer waiting for the PC
            updates_mod.save_accepted(_dir(), settled, _write_json)
        meta = _meta()
        if _end_partials(meta, trees, stamp, is_current):
            _write_json(_live() / "meta.json", meta)
        if trees:
            kept = _owner_edits() or {}
            left = {k: kept[k] for t in TREES if t not in trees or _kept_is_newer(kept, t, stamp)
                    for k in (*OWNER_KEYS[t], _tree_key(t, "stamp")) if k in kept}
            if any(k in left for keys in OWNER_KEYS.values() for k in keys):
                # a tree that did not go in, or went in as an older build: the owner's record of it still counts
                _write_json(_dir() / OWNER_EDITS, {"stamp": kept.get("stamp"), **left})
            else:                               # the installed build's own record carries them from now on
                _drop_state(_dir() / OWNER_EDITS)
        return _installed_view()


def _build_view() -> dict | None:
    c = current()
    if c is None:
        return None
    view = {"stamp": c["stamp"], "live_hash": c.get("live_hash"), "created": c.get("created"),
            "presets": int(c.get("presets") or 0), "problems": int(c.get("problems") or 0)}
    if "orca_live_hash" in c:                   # a build with the Orca target (pc-sync compares it, )
        view["orca_live_hash"] = c["orca_live_hash"]
    return view


def _current_wait(row: dict | None) -> dict | None:
    """`row` with a waiting answer worded for the upload, configuration and sync PC of now. With the sync PC unpaired
    it is the set-up wait (its own words while a build is in use); with a sync PC not heard from for STALE_SYNC_S it names that PC (`wait_pc`) and its last
    sync (`wait_since`, ISO). `error` keeps its words for the readers that know no `wait`."""
    if not isinstance(row, dict) or not (row.get("error") == WAIT_LIVE or is_waiting(row)):
        return row
    meta, o = _meta(), owner()
    if o is None and meta.get("owner"):     # no PC left to wait for
        return {**row, "error": NO_SYSTEM, "wait": WAIT_PC_BUILT_KEY if current() else "presets_wait_pc"}
    if row.get("error") == WAIT_LIVE:
        row = {**row, "wait": WAIT_LIVE_KEY}
    else:
        row = {**{k: v for k, v in row.items() if k != "wait"}, **_waiting(meta)}
    last = None if o is None else _last_sync(o, meta)
    if last is None or time.time() - last <= STALE_SYNC_S:
        return row
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last))
    return {**row, "wait": WAIT_STALE_KEY, "wait_pc": pairing.device_name(o) or o, "wait_since": since}


def _last_sync(device_id: str, meta: dict) -> float | None:
    """When the sync PC was last heard from: its last upload or install report, or its last request (a PC uploads
    only what changed, so an old upload alone says nothing)."""
    inst = _installed() or {}
    times = [meta.get(k) for k in ("live_at", "system_at", "orca_live_at", "orca_system_at")]
    times += [inst.get("at"), inst.get("orca_at")]
    times += [d.get("last_seen") for d in pairing.devices() if d.get("id") == device_id]
    return max((t for t in times if isinstance(t, (int, float)) and not isinstance(t, bool)), default=None)


def stale_wait_text(row: dict | None, *, named: bool = True) -> str | None:
    """The English words of a WAIT_STALE_KEY wait with the local date of the PC's last sync, else None; `named` False
    leaves the PC's name out."""
    if not isinstance(row, dict) or row.get("wait") != WAIT_STALE_KEY:
        return None
    since = datetime.fromisoformat(row["wait_since"].replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
    if not named:
        return _words(WAIT_STALE_UNNAMED_KEY).replace("{date}", since)
    return _words(WAIT_STALE_KEY).replace("{date}", since).replace("{pc}", row["wait_pc"])


def _attempt_view() -> dict | None:
    la = _state().get("last_attempt")
    if not isinstance(la, dict):
        return None
    return _current_wait({k: la.get(k) for k in ("at", "ok", "error", "wait") if k != "wait" or k in la})


def _installed_trees() -> dict[str, dict | None]:
    """Per tree the installed build {stamp, at}, None for a slicer with no reported install."""
    inst = _installed() or {}
    out = {}
    for tree in TREES:
        stamp = inst.get(_tree_key(tree, "stamp"))
        out[tree] = {"stamp": stamp, "at": inst.get(_tree_key(tree, "at"))} if isinstance(stamp, str) else None
    return out


def _installed_view() -> dict | None:
    """One {stamp, at} for both slicers (older clients and the status pages read it): the current build when a slicer
    holds it, else the latest install; Bambu Studio's of two equal ones."""
    rows = [row for row in _installed_trees().values() if row is not None]
    stamp = (current() or {}).get("stamp")
    return max(rows, key=lambda row: (row["stamp"] == stamp, _seconds(row["at"])), default=None)


def _seconds(value) -> float:
    """A stored time as a number, 0.0 for anything else."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _stat_key(path: Path):
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


_items_cache: tuple | None = None    # (key, (stamp, items, new))


def _update_items() -> tuple[str | None, list[dict], int]:
    """(the current build's stamp, its pending updates, how many of its presets are new to the slicers).
    Every PC sync and status view asks; the answer only moves with the pointer, the PC's report, the owner's
    acceptances or the build's own files, so it is kept while those stay as they were (a build folder is never
    changed once it is the current one, and it names its stamp)."""
    global _items_cache
    d = _dir()
    stamp = _state_obj(d / "current.json").get("stamp")
    folder = _build_folder(stamp) if isinstance(stamp, str) and STAMP_RE.fullmatch(stamp) else None
    key = (str(d), stamp) + tuple(_change_key(f) for f in (
        d / "current.json", _live() / "meta.json", d / "installed.json", d / "updates.json",
        *((folder / "BUILD.json", folder / updates_mod.SLICER) if folder else ())))
    cached = _items_cache
    if cached is not None and cached[0] == key:
        return deepcopy(cached[1])
    result = _compute_update_items()
    _items_cache = (key, deepcopy(result))
    return result


def _compute_update_items() -> tuple[str | None, list[dict], int]:
    c = current()
    if c is None:
        return None, [], 0
    stamp = c["stamp"]
    inst = _installed() or {}
    written = {}
    for tree in TREES:          # what is known to be written (after a report without names only the later names)
        names = [_written(inst, _tree_key(tree, key)) for key in ("written", "also_written")]
        known = [n for part in names for n in part or []] if any(part is not None for part in names) else None
        written[tree] = known if inst.get(_tree_key(tree, "stamp")) == stamp else None
    folder = _build_folder(stamp)
    items = updates_mod.pending(folder, manifest(stamp) or {}, written, updates_mod.accepted(_dir()))
    return stamp, items, updates_mod.new_count(folder, written)


def updates_view() -> dict:
    """`GET /api/profiles/updates`: the presets in the slicers whose generated values differ, not written yet
    {stamp, count, lines, accepted, new, updates: [{name, target, line_id, keys, accepted, file?}], yours: [names
    that differ from your own preset of that name in Bambu Studio's filament/ folder: never written over]}."""
    stamp, items, new = _update_items()
    mine = updates_mod.yours(_build_folder(stamp)) if stamp else []
    return {"stamp": stamp, **updates_mod.summary(items), "new": new, "updates": items, "yours": mine}


class UpdatesChanged(Exception):
    """A new build came after the list the owner was shown: what they would accept is not what they saw."""


def apply_updates(*, line_id: str | None = None, all_: bool = False, dry_run: bool = False,
                  only: set[str] | None = None, expect_stamp: str | None = None) -> dict:
    """Accept the pending updates of one line (`line_id`) or all of them (`only`: just these preset names): the next
    PC sync writes them over the existing presets. Each acceptance holds the hash of the values accepted (see
    _prune_accepted). {stamp, chosen: [update rows], dry_run}; with dry_run nothing is saved. ValueError when
    neither or both of line_id / all_ are given; UpdatesChanged when `expect_stamp` is not the current build, checked
    under the lock that saves."""
    if bool(line_id) == bool(all_):
        raise ValueError("give --line <id> or --all")
    # The state lock creates a file. Refuse sealed inputs before taking it.
    _guard_states("updates.json", "current.json", "installed.json")
    _guard_live_store()
    _builds()
    current()
    with _locked("state.lock"), _records_write("C07"):
        stamp, items, _new = _update_items()
        if expect_stamp is not None and stamp != expect_stamp:
            raise UpdatesChanged(stamp)
        chosen = [u for u in items if (all_ or u["line_id"] == line_id) and (only is None or u["name"] in only)]
        if chosen and not dry_run:
            acc = updates_mod.accepted(_dir())
            for u in chosen:
                tree = updates_mod.tree_of(u["target"])
                h = updates_mod.preset_hash(_build_folder(stamp) / tree / f"{u['name']}.json")
                if h is not None:
                    acc.setdefault(tree, {})[u["name"]] = h
            updates_mod.save_accepted(_dir(), acc, _write_json)
    return {"stamp": stamp, "chosen": chosen, "dry_run": dry_run}


def _accepted_view() -> dict | None:
    """The accepted updates the PC sync writes, for the current build: {stamp, base: [...], orca: [...]}."""
    stamp, items, _new = _update_items()
    if stamp is None:
        return None
    out = {"stamp": stamp, "base": [], generate.ORCA: []}
    for u in items:
        if u["accepted"]:
            out[updates_mod.tree_of(u["target"])].append(u["name"])
    return out


def state_view(device_id: str) -> dict:
    """`GET /api/sync/state`."""
    meta = _meta()
    req = _pending_request()
    pc = owner()
    held = meta if pc else {}      # no sync PC: no hashes, so that the next PC sync uploads and becomes it
    return {"owner": pc, "you": device_id, "user_id": meta.get("user_id"),
            "accepted_updates": _accepted_view(),
            "live_hash": held.get("live_hash"), "system_hash": _system_hash(held),
            "orca_live_hash": held.get("orca_live_hash"), "orca_system_hash": _system_hash(held, "orca_system"),
            "orca_target": _orca_config() is not None,     # B-I2: pc-sync syncs Orca only when true
            # no sync PC, so no hash, but presets are stored: a PC that cannot read its own must not replace them
            **({"orca_system_stored": True} if not pc and _system_hash(meta, "orca_system") else {}),
            **({"without_studio": True} if _without_studio(meta) else {}),    # the build holds no Bambu Studio preset
            "build": _build_view(),
            "last_attempt": _attempt_view(), "installed": _installed_view(), "installed_trees": _installed_trees(),
            "rebuild_requested": {"at": req["at"], "live_hash": req["live_hash"],
                                  "orca_live_hash": req["orca_live_hash"]} if req else None}


# ---------- the PC sync's heartbeat ----------

HEARTBEAT = "pc-heartbeat.json"
HEARTBEAT_APPS = ("Bambu Studio", "Orca Slicer")
WAITING = "studio_running"


def record_heartbeat(device_id: str, outcome: str, waiting_since: float | None, app: str | None) -> dict:
    """Keep the sync PC's last heartbeat {device_id, at, outcome, waiting_since, app, stamp} (pc-heartbeat.json): sent
    while a run ends `studio_running` (at most one an hour), and once when that wait is over. No live data. `stamp`
    is the build that was current then (None: none), so an install of an older build does not end a failure. Raises
    OtherPc for another device than the sync PC, checked again under live.lock (an upload changes the sync PC under
    it): a replaced PC's late heartbeat never replaces the new PC's."""
    _guard_states(HEARTBEAT)
    check_owner(device_id)
    rec = {"device_id": device_id, "at": time.time(), "outcome": outcome, "waiting_since": waiting_since, "app": app,
           "stamp": (current() or {}).get("stamp")}
    database = _record(_dir() / HEARTBEAT) is not None
    with _locked("live.lock"), store_tx.writing(*store_tx.DOCUMENTS) if database else nullcontext() as tx:
        check_owner(device_id)
        if database:
            _still_paired(tx, device_id)
        _guard_states(HEARTBEAT)
        _write_json(_dir() / HEARTBEAT, rec)
    return rec


def _pc_waiting(device_id: str | None, meta: dict) -> dict | None:
    """{since, app, at} while the sync PC's last heartbeat says it waits for a slicer to close: the heartbeat is the
    sync PC's own and no upload or install report came after it."""
    hb = _state_obj(_dir() / HEARTBEAT)
    if hb.get("outcome") != WAITING or hb.get("device_id") != device_id:
        return None
    at = hb.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return None
    inst = _installed() or {}
    later = [t for t in (meta.get("live_at"), meta.get("system_at"), meta.get("orca_live_at"),
                         meta.get("orca_system_at"), inst.get("at"), inst.get("orca_at"))
             if isinstance(t, (int, float)) and not isinstance(t, bool)]
    if any(t > at for t in later):
        return None
    since = hb.get("waiting_since")
    return {"since": since if isinstance(since, (int, float)) and not isinstance(since, bool) else at,
            "app": hb.get("app") if hb.get("app") in HEARTBEAT_APPS else "Bambu Studio", "at": at}


EMPTY_BUILD = "empty_build"  # the class of a current build with no preset at all (the PC sync's refusal code too)

# The heartbeat outcome a failed run sends, and the words for it: the PC sends a class only, because its detail can hold a
# path with the Bambu Studio user folder.
PC_FAILURES = {"error_no_studio": "the PC sync can't find a Bambu Studio folder: open Bambu Studio once on that PC",
               "error_server": "the PC sync's last run was refused by this server: see its log on the PC",
               "error_crash": "the PC sync's last run stopped on an error: see its log on the PC",
               # RTA-X0158: the Hub's own class (the PC refuses such a build on every run); a PC may send it too
               EMPTY_BUILD: "the current build has no presets for the slicers on the sync PC, so it installs "
                            "nothing: add a printer, or turn Orca Slicer presets on, then build again; "
                            "sudo spoolwarden presets status shows why"}


def _empty_build() -> dict | None:
    """{class, text, at: None} while the current build holds no preset for the slicers the sync PC installs, else
    None. Orca Slicer presets count only while the Orca target is configured (the PC installs the Orca tree only
    then) and the sync PC uploaded its Orca Slicer folder (a PC without Orca Slicer installs Bambu Studio presets
    only). `at` is None: the Hub saw no run, it knows the build."""
    c = current()
    if c is None:
        return None
    orca = int(c.get("orca_presets") or 0) if _orca_config() is not None and _meta().get("orca_live_hash") else 0
    if int(c.get("presets") or 0) or orca:
        return None
    return {"class": EMPTY_BUILD, "text": PC_FAILURES[EMPTY_BUILD], "at": None}


def _pc_failure(device_id: str | None) -> dict | None:
    """The sync PC's own reported failure; else the Hub's flag for a current build with no preset (RTA-X0158). An
    install report made after the failure ends it too (its own heartbeat may be lost), whatever build is current
    later; an install of a build older than the one current at the failure does not."""
    hb = _state_obj(_dir() / HEARTBEAT)
    text = PC_FAILURES.get(hb.get("outcome"))
    at = hb.get("at")
    if text is None or hb.get("device_id") != device_id or not isinstance(at, (int, float)) or isinstance(at, bool):
        return _empty_build()
    was = hb.get("stamp")
    if any(_seconds(row["at"]) > at and (not isinstance(was, str) or _stamp_key(row["stamp"]) >= _stamp_key(was))
           for row in _installed_trees().values() if row is not None):
        return _empty_build()
    return {"class": hb["outcome"], "text": text, "at": at}


def pc_waiting_text(pc: dict | None) -> str | None:
    """"PC sync waiting for Bambu Studio to close since <local date>" from status() `pc`, else None (one text for
    `spoolwarden status`, `profiles status` and the phone / MCP preset status)."""
    w = (pc or {}).get("waiting") if isinstance(pc, dict) else None
    if not isinstance(w, dict):
        return None
    since = w.get("since")
    if isinstance(since, (int, float)) and not isinstance(since, bool):
        since = time.strftime("%Y-%m-%d %H:%M", time.localtime(since))
    return f"PC sync waiting for {w.get('app') or 'Bambu Studio'} to close since {since or 'unknown'}"


def _pc_view(o: str | None, meta: dict, ups: list) -> dict | None:
    """status() `pc`: the sync PC and, while it waits for a slicer to close, `waiting` {since, app, at}. Only the
    registered sync PC's heartbeat counts: before any PC has synced, a heartbeat is kept but not shown."""
    if o is None:
        return None
    out = {"device_id": o, "last_upload": max(ups) if ups else None}
    wait = _pc_waiting(o, meta)
    if wait is not None:
        out["waiting"] = wait
    failure = _pc_failure(o)
    if failure is not None:
        out["failure"] = failure
    return out


def status() -> dict:
    """`GET /api/profiles/status` without the library part (the API adds it)."""
    with moved_store.shared():    # many small reads and no write
        return _status()


def _status() -> dict:
    meta = _meta()    # first: it ends the shared checkout, and the reads below then share the next one
    try:
        n_lines = len(lines_mod.load())
    except lines_mod.LineStoreError:
        n_lines = 0
    c = current()
    m = manifest(c["stamp"]) if c else None
    m = m or {}
    o = owner()
    ups = [t for t in (meta.get("live_at"), meta.get("system_at"), meta.get("orca_live_at"),
                       meta.get("orca_system_at")) if isinstance(t, (int, float))]
    rows = m.get("presets") if isinstance(m.get("presets"), list) else []
    # C-I5: the Orca count (None: the build has no Orca target) and the Orca presets to delete in Orca Slicer
    orca_presets = len([p for p in rows if isinstance(p, dict) and p.get("target") == generate.ORCA])         if "orca_live_hash" in m else None
    _stamp, items, new = _update_items()
    # the Hub page looks for the no-Bambu-presets line among the problems shown, so it goes first
    problems = sorted(m.get("problems", []), key=lambda p: p != generate.ORCA_NO_BAMBU)
    return {"lines": n_lines, "presets": len(bambu_rows(m)), "orca_presets": orca_presets, "build": _build_view(),
            "updates": {**updates_mod.summary(items), "new": new,
                        "yours": len(updates_mod.yours(_build_folder(_stamp))) if _stamp else 0},
            "last_attempt": _attempt_view(), "installed": _installed_view(),
            "pc": _pc_view(o, meta, ups),
            "stale": list(m.get("stale", [])), "orca_stale": list(m.get("orca_stale", [])),
            "problems": problems[:20]}
