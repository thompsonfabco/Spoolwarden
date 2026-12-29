"""The freeze and the verified source snapshot of a conversion to PostgreSQL (T06-3, T06 plan 5.1 phases 2 and 4).

`freeze` stops every writer and keeps them out: MIGRATING in the record, the units stopped, the mapping and admission
locks held, no other process with anything open in a source folder, no half-done rename, save or print. When any of
that fails it puts the earlier mode back and starts what was running. `snapshot` then copies the sources, proves each
copy, dumps the database and writes a manifest last: a folder with a manifest is complete."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import tempfile
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path

from ... import datastore_mode as dm
from ... import datastore_status, hostlayout, safe_fs, work_admission
from ...import_adapters import core
from ...inventory import import_rows
from . import conversion_preflight
from . import conversion_files as files
from . import conversion_replay

MANIFEST = "snapshot.xml"                       # written last: without it the hashes are not complete
DUMP = "database.dump"                          # the database as it was before the conversion
FOLLOW_QUEUES = ("klipper-follow-queue.work", "klipper-follow-queue")   # all that is imported from the backups folder
_ROOTS = ("etc", "state", "web", "inventory")   # core.Source folders copied whole
_SQLITE = b"SQLite format 3\x00"                # the first bytes of a database file
_SIDECARS = ("-wal", "-shm", "-journal")        # beside a database: emptied by the checkpoint, not copied
START_TIMEOUT_S = hostlayout.UNIT_START_TIMEOUT_S   # wait for a unit start (D562)
_BLOCK = 1 << 20                                # bytes read at a time
_STOP_SIGNALS = ("SIGHUP", "SIGTERM", "SIGINT")  # a lost terminal or a kill: clean up before ending
_JOBS = (hostlayout.BACKUP_UNIT, hostlayout.BUILD_UNIT, hostlayout.DB_MAINT_UNIT, hostlayout.EGRESS_UNIT,
         hostlayout.LDAP_SYNC_UNIT, hostlayout.LIBRARY_UNIT, hostlayout.UPDATE_UNIT)    # started work, not stopped
RUN_FILE = "migration-run.xml"                  # the root-only run file, beside the mode record
WORK = Path("/var/lib/spoolwarden-conversion")  # a run's snapshot: <WORK>/<run id>, outside every source folder


class FreezeRefused(Exception):
    """Why the conversion stops here. `code` is a stable word, `message` what was found."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message     # for callers and the report


class Interrupted(BaseException):
    """A signal asked the process to end while the Hub was being frozen or copied."""


def _stop_signals() -> list:
    return [getattr(signal, name) for name in _STOP_SIGNALS if hasattr(signal, name)]


@contextmanager
def _handled(handler) -> Iterator[None]:
    """The stop signals go to `handler` for the block."""
    old = {number: signal.signal(number, handler) for number in _stop_signals()}
    try:
        yield
    finally:
        for number, was in old.items():
            signal.signal(number, was)


def _interrupt(number: int, _frame) -> None:
    for other in _stop_signals():
        signal.signal(other, signal.SIG_IGN)        # a second one must not cut the cleanup short
    raise Interrupted(signal.Signals(number).name)


def _systemctl(command: list[str]) -> None:
    try:
        subprocess.run(command, check=False, capture_output=True, timeout=START_TIMEOUT_S)
    except subprocess.TimeoutExpired:      # systemd goes on with it
        unit = command[-1]
        print(f"{unit} is still stopping." if "stop" in command else hostlayout.still_starting(unit), flush=True)


def _is_active(unit: str) -> bool:
    done = subprocess.run(["systemctl", "is-active", unit], check=False, capture_output=True, text=True, timeout=30)
    return done.stdout.strip() in ("active", "activating", "reloading", "deactivating")


@dataclass
class Frozen:
    lock: dm.TransitionLock             # the held transition lock
    active: tuple[str, ...]             # the units that ran before, in freeze order
    record: Path | None = None          # the mode record; None: the installed one
    run: Callable[[list[str]], None] = _systemctl       # how a unit is started again
    is_active: Callable[[str], bool] = _is_active       # whether it did start
    held: list = field(default_factory=list)            # open mapping and admission lock files

    def release(self) -> None:
        while self.held:
            self.held.pop().close()

    def undo(self) -> list[str]:
        """The earlier mode first, then only the units that ran; answers those that did not start. When the record
        cannot be written back nothing is started: it stays MIGRATING, which `datastore check-start` recovers."""
        self.release()
        dm.leave_migrating(self.lock, path=self.record)
        return self.start()

    def start(self) -> list[str]:
        """Start the units that ran; answers those that did not."""
        failed = []
        for unit in self.active:        # every one is tried, whatever an earlier one does
            try:
                self.run(["systemctl", "start", unit])
                if not self.is_active(unit):
                    failed.append(unit)
            except Exception:  # noqa: BLE001 - a unit that does not answer must not keep the others stopped
                failed.append(unit)
        return failed


def _give_up(frozen: Frozen, cause: BaseException) -> None:
    """Undo the freeze; when units did not start again say so together with why the run ended."""
    with _handled(signal.SIG_IGN):
        failed = frozen.undo()
    if failed:
        raise FreezeRefused("restart", f"these units did not start again, start them by hand: {', '.join(failed)}. "
                                       f"The conversion stopped because of: {cause}") from cause


def source_folders(source: core.Source) -> list[Path]:
    """The folders in which no other process may hold anything open."""
    return [p for p in (source.etc, source.state, source.web, source.inventory, source.backups) if p is not None]


def _lock_files(source: core.Source) -> Iterator[Path]:
    """In the order they are taken: the printers' mapping locks, then the admission locks (T02 A12-12)."""
    yield from sorted(source.state.glob("printers/*/mapping.lock"))
    yield work_admission.printer_lock()
    database = source.inventory / import_rows._DATABASE
    if database.exists():
        yield work_admission.inventory_lock(database)


def _holder(pid: int, proc_root: Path) -> str:
    try:
        return (proc_root / str(pid) / "comm").read_text(encoding="utf-8", errors="replace").strip() or "unnamed"
    except OSError:
        return "gone"


def _stop_holders(pids: list[int], proc_root: Path) -> str:
    """The command that stops the services `pids` run in ("" when none runs in one): a unit the owner made by the
    guide, such as the inventory's listener for printers on another host, is not among the ones the move stops."""
    units = set()
    for pid in pids:
        try:
            groups = (proc_root / str(pid) / "cgroup").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        units.update(re.findall(r"/system\.slice/(?:[^/\n]+/)*([A-Za-z0-9_@.-]+\.service)$", groups, re.MULTILINE))
    return f". Stop first: sudo systemctl stop {' '.join(sorted(units))}" if units else ""


def _unfinished(source: core.Source) -> list[str]:
    """What the preflight refuses as half-done, read again now that nothing writes, and prints that stopped before
    their amounts were known."""
    found = [f"{r.message} {r.action}" for r in conversion_preflight.unfinished_work(source)]
    try:
        with core.anchored(source):     # the live folders: no link is followed (F47)
            for adapter in import_rows.ADAPTERS:
                if "I27" in adapter.codes:
                    found += [f"{item.place}: {item.reason}" for item in adapter.read(source)
                              if isinstance(item, core.Refused) and item.code == "I27"
                              and item.reason.startswith("a print that stopped")]
    except core.Linked as e:
        found.append(f"{e.path} cannot be read: {e}.")
    except core.Unreadable as e:
        found.append(f"A source cannot be read: {e}.")
    except core.CopyFailed as e:
        found.append(f"{e}; {e.advice}.")
    return found


def freeze(lock: dm.TransitionLock, source: core.Source, *, record: Path | None = None,
           run: Callable[[list[str]], None] = _systemctl, is_active: Callable[[str], bool] = _is_active,
           proc_root: Path = Path("/proc"), note: Callable[[tuple[str, ...]], None] | None = None,
           resumed: Conversion | None = None) -> Frozen:
    """Freeze the Hub for the conversion, or FreezeRefused with everything as it was before. `note` is told which units
    run, before anything changes. A `resumed` run keeps the units it noted, and a failure leaves the Hub frozen: rows
    of the run may be in the database, so only resume or abandon go on from there."""
    units = dm.freeze_units()
    active = tuple(unit for unit in units if is_active(unit)) if resumed is None else resumed.active
    if note is not None:
        note(active)
    frozen = Frozen(lock, active, record, run, is_active)
    try:
        if resumed is None:
            dm.enter_migrating(lock, path=record)
        elif dm.read_mode().mode != dm.MIGRATING:       # the boot check had left RECOVERY_REQUIRED
            dm.enter_migrating(lock, path=record, resume_of=resumed.earlier)
        still = dm.stop_units(units, run, is_active)
        if still:
            raise FreezeRefused("unit", "still running after the stop: " + ", ".join(still))
        busy = [unit for unit in _JOBS if is_active(unit)]
        if busy:
            raise FreezeRefused("job", "a job is running, try again when it has ended: " + ", ".join(busy))
        for path in _lock_files(source):
            try:
                frozen.held.append(work_admission.acquire(path, True))
            except work_admission.WorkBusy:
                raise FreezeRefused("admission", f"work is going on: {path} is held") from None
        holders = dm.open_handles_inside(source_folders(source), proc_root)     # other processes only
        if holders:
            raise FreezeRefused("holder", "; ".join(
                f"process {pid} ({_holder(pid, proc_root)}) holds {path}" for pid, path in holders)
                + _stop_holders([pid for pid, _path in holders], proc_root))
        unfinished = _unfinished(source)
        if unfinished:
            raise FreezeRefused("unfinished", " ".join(unfinished))
    except BaseException as exc:
        if resumed is None:
            _give_up(frozen, exc)
        else:
            frozen.release()
        raise
    return frozen


# ---------------------------------------------------------------- the snapshot

def _walk(source: core.Source) -> Iterator[tuple[str, Path, os.stat_result]]:
    """(name in the snapshot, path, lstat) of everything that is copied, in a fixed order, folders before content."""
    def one(name: str, path: Path, info: os.stat_result):
        # seals are the run's own, written after the snapshot; a pending name is a write of root's that did not end
        if not path.name.endswith((dm.SEAL_SUFFIX, files.PENDING_SUFFIX)):
            yield name, path, info

    for root_name in _ROOTS:
        root = getattr(source, root_name)
        if not root.is_dir():
            continue
        for path, info in files.walk(source, root):
            yield from one(f"{root_name}/{path.relative_to(root).as_posix()}", path, info)
    for name in FOLLOW_QUEUES:
        if source.backups is not None and (info := files.stat_of(source, source.backups / name)) is not None:
            yield from one(f"backups/{name}", source.backups / name, info)
    yield from _staged(source)


def _staged(source: core.Source) -> Iterator[tuple[str, Path, os.stat_result]]:
    """The folders of interrupted inventory imports (I15), which lie beside the inventory folder: their report, and the
    database whose presence says that the import did not finish. In the snapshot they lie beside its inventory too."""
    for stage in sorted(source.inventory.parent.glob(import_rows._STAGE + "*")):
        if stage.name.endswith(import_rows._SEALED) or (found := files.stat_of(source, stage)) is None:
            continue
        yield stage.name, stage, found
        if stat.S_ISDIR(found.st_mode):
            for name in (import_rows._PENDING_REPORT, import_rows._DATABASE):
                if (info := files.stat_of(source, stage / name)) is not None:
                    yield f"{stage.name}/{name}", stage / name, info


def _is_database(live: core.Source, path: Path, info: os.stat_result) -> bool:
    """Whether it is copied as a database. A staged one is not: it may be half written, and is only asked to exist."""
    if not stat.S_ISREG(info.st_mode) or path.parent.name.startswith(import_rows._STAGE):
        return False
    with files.source(live, path) as (handle, _info):
        return handle.read(len(_SQLITE)) == _SQLITE


def _sidecar(live: core.Source, path: Path) -> bool:
    """A write-ahead log, its index or a journal of a database that is there."""
    name = path.name
    for suffix in _SIDECARS:
        if name.endswith(suffix):
            base = path.with_name(name[:-len(suffix)])
            info = files.stat_of(live, base)
            return info is not None and _is_database(live, base, info)
    return False


def _sha(path: Path) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _source_sha(live: core.Source, path: Path) -> str:
    with files.source(live, path) as (handle, _info):
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _checkpoint(live: core.Source, path: Path, scratch: Path) -> None:
    """Move a database's write-ahead log or unfinished journal into the file, so that the file's own digest stands for
    the data. SQLite never opens the source: it works on a private copy in `scratch`, which then takes the file's place
    through the checked folder."""
    pending = []
    for suffix in ("-wal", "-journal"):
        info = files.stat_of(live, path.with_name(path.name + suffix))
        if info is not None and info.st_size:
            pending.append(suffix)
    if not pending:
        return
    with conversion_replay.stage(live, path, [path.name + s for s in pending], scratch) as own:
        private = own.path / "db"
        _digest, _copy, _size = _copy_file(live, path, private, own.admit)
        for suffix in pending:
            _copy_file(live, path.with_name(path.name + suffix), private.with_name(private.name + suffix), own.admit)
        replayed = None         # the database as the child of the folder's owner left it
        if own.who is None:
            with closing(sqlite3.connect(private)) as db:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                db.execute("PRAGMA schema_version")         # a read plays back an unfinished journal
        else:
            replayed = own.checkpoint(private)
        with files.source(live, path) as (_handle, info):
            mode, owner = stat.S_IMODE(info.st_mode), (info.st_uid, info.st_gid)
        with files.folder(live, path.parent) as dfd, replayed or open(private, "rb") as data:
            files.write(dfd, path.name, data, path, mode=mode, owner=owner)
            for suffix in _SIDECARS:        # after the file holds their content
                safe_fs.unlink_at(dfd, path.name + suffix)
            files.sync(dfd)


def _logical(db: sqlite3.Connection) -> str:
    out = hashlib.sha256()
    for line in db.iterdump():
        out.update(line.encode("utf-8", "surrogatepass") + b"\n")
    return out.hexdigest()


def _copy_database(live: core.Source, path: Path, target: Path) -> tuple[str, str, int]:
    """Copy with SQLite's backup API from a private copy of the file, prove the content equal, and answer the source's
    digest, the copy's and the source's size."""
    with tempfile.TemporaryDirectory(dir=target.parent) as own:
        private = Path(own) / "db"
        was, _same, size = _copy_file(live, path, private)
        with closing(sqlite3.connect(private.as_uri() + "?mode=ro&immutable=1", uri=True)) as old, \
                closing(sqlite3.connect(target)) as new:
            old.backup(new)
            if _logical(old) != _logical(new):
                raise FreezeRefused("copy", f"the copy of {path} does not hold the same data")
    return was, _sha(target), size


def _copy_file(live: core.Source, path: Path, target: Path,
               admit: Callable[[os.stat_result, Path], None] | None = None) -> tuple[str, str, int]:
    """(source digest, copy digest, size), the digests equal or refused. No link is followed. `admit` may refuse the
    file by its status, before any of it is copied."""
    digest = hashlib.sha256()
    with files.source(live, path) as (old, info):
        if admit is not None:
            admit(info, path)
        with open(target, "xb") as new:
            while block := old.read(_BLOCK):
                digest.update(block)
                new.write(block)
            new.flush()
            os.fsync(new.fileno())
    copy = _sha(target)
    if copy != digest.hexdigest():
        raise FreezeRefused("copy", f"the copy of {path} differs from the file")
    return digest.hexdigest(), copy, info.st_size


def _entry(live: core.Source, name: str, path: Path, info: os.stat_result, folder: Path) -> ET.Element:
    """Copy one thing into the snapshot and describe it."""
    target = folder / name
    entry = ET.Element("entry", name=name, source=str(path), mode=str(stat.S_IMODE(info.st_mode)),
                       uid=str(info.st_uid), gid=str(info.st_gid), mtime_ns=str(info.st_mtime_ns))
    if stat.S_ISLNK(info.st_mode):
        entry.set("kind", "link")
        entry.set("target", files.link_target(live, path))     # recorded, never followed
        target.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(entry.get("target"), target)     # so that the import refuses and names it, as on the live folders
    elif stat.S_ISDIR(info.st_mode):
        entry.set("kind", "folder")
        target.mkdir(parents=True, exist_ok=True)
    elif stat.S_ISREG(info.st_mode):
        target.parent.mkdir(parents=True, exist_ok=True)
        kind = "database" if _is_database(live, path, info) else "file"
        was, copy, size = (_copy_database if kind == "database" else _copy_file)(live, path, target)
        entry.set("kind", kind)
        entry.set("sha256", was)
        entry.set("copy_sha256", copy)
        entry.set("size", str(size))                # of the file that was read, after the checkpoint
    else:
        entry.set("kind", "other")                  # a socket or pipe holds no data
    return entry


def _set_time(target: Path, when: int) -> None:
    """The source's time on the copy: the import takes times from files and folders."""
    if not os.path.lexists(target):
        return                                      # a socket or pipe has no copy
    if not target.is_symlink():
        os.utime(target, ns=(when, when))
    elif os.utime in os.supports_follow_symlinks:
        os.utime(target, ns=(when, when), follow_symlinks=False)


def snapshot_source(folder: Path) -> core.Source:
    """The snapshot as the import adapters read it."""
    return core.Source(*(folder / name for name in _ROOTS), folder / "backups")


def snapshot(frozen: Frozen, source: core.Source, folder: Path, *, dump: Callable | None = None) -> Path:
    """Copy the frozen sources and the database into the new folder `folder`; answer the manifest. On any failure the
    folder is removed again, and the freeze is the caller's to undo."""
    if dump is None:
        from .restore.pg_dump_restore import dump_to_file as dump
    real = Path(os.path.realpath(folder))
    if any(real.is_relative_to(os.path.realpath(root)) for root in source_folders(source)):
        raise FreezeRefused("place", f"the snapshot folder {folder} lies inside a source folder")
    folder.mkdir(mode=0o700)        # it must be new: nothing of an earlier run is mixed in
    try:
        folders: list[tuple[Path, int]] = []        # (copy, source time): set after their content
        for root_name in (*_ROOTS, "backups"):
            top = getattr(source, root_name)
            if top is not None and top.is_dir():
                (folder / root_name).mkdir()
                folders.append((folder / root_name, top.stat().st_mtime_ns))
        # Listed before the checkpoints: they remove leftover journals and give a database a new time.
        items = list(_walk(source))
        for _name, path, info in items:
            if not _sidecar(source, path) and _is_database(source, path, info):
                _checkpoint(source, path, folder)
        root = ET.Element("snapshot", version="1")
        for name, path, info in items:
            if _sidecar(source, path):
                continue
            if any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in str(path)):
                raise FreezeRefused("name", f"a file name cannot be recorded: {str(path)!r}")
            root.append(_entry(source, name, path, info, folder))
            if stat.S_ISDIR(info.st_mode):
                folders.append((folder / name, info.st_mtime_ns))
            else:
                _set_time(folder / name, info.st_mtime_ns)
        for target, when in sorted(folders, key=lambda pair: len(pair[0].parts), reverse=True):
            _set_time(target, when)
        dump(folder / DUMP, holder=frozen.lock)
        ET.SubElement(root, "database", name=DUMP, sha256=_sha(folder / DUMP))
        moved = _differences(root, source)
        if moved:
            raise FreezeRefused("changed", "changed while it was copied: " + ", ".join(moved))
        pending = folder / (MANIFEST + ".tmp")
        with open(pending, "xb") as handle:
            ET.ElementTree(root).write(handle, encoding="utf-8", xml_declaration=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(pending, folder / MANIFEST)
    except safe_fs.Refused as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise FreezeRefused("link", str(exc)) from exc
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder / MANIFEST


def _differences(root: ET.Element, source: core.Source) -> list[str]:
    """Names added, gone or with other content than the manifest records."""
    recorded = {e.get("name"): e for e in root.findall("entry")}
    found, out = set(), []
    for name, path, info in _walk(source):
        if _sidecar(source, path):
            if path.name.endswith("-wal") and info.st_size:     # a write the database file does not hold yet
                out.append(name)
            continue
        found.add(name)
        entry = recorded.get(name)
        if entry is None:
            out.append(name)
        elif entry.get("sha256") is not None:
            if not stat.S_ISREG(info.st_mode) or _source_sha(source, path) != entry.get("sha256"):
                out.append(name)
        elif entry.get("kind") == "link":
            if not stat.S_ISLNK(info.st_mode) or files.link_target(source, path) != entry.get("target"):
                out.append(name)
    return sorted(out + [name for name in recorded if name not in found])


def changed(folder: Path, source: core.Source) -> list[str]:
    """What differs between the sources now and the snapshot in `folder`: empty before a run is resumed. OSError when
    the manifest is not there, which means the hashes were never complete."""
    return _differences(ET.parse(folder / MANIFEST).getroot(), source)


# ---------------------------------------------------------------- one conversion run

def run_file(record: Path | None = None) -> Path:
    return Path(record or dm.record_path()).parent / RUN_FILE


@dataclass
class Conversion:
    """A frozen Hub and its snapshot, for the import (T06-4). The record is MIGRATING and the lock is held."""
    run_id: str                         # this run: 32 hex, the key of sw_meta.migration_run
    cutover_id: str                     # reserved for the seals and the activation
    earlier: str                        # the mode the record had
    source: core.Source                 # the snapshot's copies; `siem_targets` is set on it
    hashes_complete: bool = False       # the snapshot and its manifest are there
    phase: str = "freeze"               # what the run file says
    active: tuple[str, ...] = ()        # the units that ran before: what resume and abandon start again
    record: Path | None = None          # the mode record; None: the installed one
    lock: dm.TransitionLock | None = None       # the held transition lock, for the hand-over to activation
    accepted: tuple[str, ...] = ()      # digests of the left-out records the owner was shown and accepted

    @property
    def siem_targets(self) -> tuple[str, ...]:
        return self.source.siem_targets

    def note_units(self, active: tuple[str, ...]) -> None:
        self.active = active
        self.set_phase(self.phase)

    def set_phase(self, phase: str) -> None:
        """Write the run file, then publish the status. It goes before the database commit of the phase."""
        self.phase = phase
        root = ET.Element("migration-run", version="1", run_id=self.run_id, cutover_id=self.cutover_id,
                          earlier_mode=self.earlier, phase=phase, hashes_complete=str(int(self.hashes_complete)),
                          snapshot=str(self.source.state.parent), units=" ".join(self.active),
                          siem_targets=" ".join(self.siem_targets), accepted=" ".join(self.accepted))
        path = run_file(self.record)
        pending = path.with_name(path.name + ".tmp")
        with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
            ET.ElementTree(root).write(handle, encoding="utf-8", xml_declaration=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(pending, path)
        if os.name != "nt":
            folder = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        datastore_status.publish(phase, run=self.run_id, record=self.record)


def load_run(record: Path | None = None) -> Conversion | None:
    """The unfinished run the run file describes; None when there is none. A damaged file is refused."""
    path = run_file(record)
    if not os.path.lexists(path):
        return None
    try:
        root = ET.parse(path).getroot()
        run_id, folder = root.attrib["run_id"], Path(root.attrib["snapshot"])
        if folder.name != run_id or root.attrib["earlier_mode"] != dm.LEGACY_SPLIT:
            raise ValueError("unexpected values")
        source = replace(snapshot_source(folder), siem_targets=tuple(root.attrib["siem_targets"].split()))
        return Conversion(run_id, root.attrib["cutover_id"], root.attrib["earlier_mode"], source,
                          hashes_complete=root.attrib["hashes_complete"] == "1", phase=root.attrib["phase"],
                          active=tuple(root.attrib["units"].split()), record=record,
                          accepted=tuple(root.attrib.get("accepted", "").split()))
    except (OSError, ET.ParseError, KeyError, ValueError) as exc:
        raise FreezeRefused("run_file", f"the run file {path} cannot be read ({type(exc).__name__}): move it away, "
                            "then `sudo systemctl restart spoolwarden-datastore-check` gives the earlier mode back") from exc


def _siem_targets() -> tuple[str, ...]:
    """The configured targets, read while the Hub still runs; a policy that cannot be read stops the run."""
    from ..policy.store import load_policy
    from ..siem.config import _active_targets

    return _active_targets(dict(load_policy().get("siem") or {}))


@contextmanager
def conversion(live: core.Source, *, work: Path = WORK, siem_targets: tuple[str, ...] | None = None,
               record: Path | None = None, dump: Callable | None = None, lock: dm.TransitionLock | None = None,
               backup_at: float | None = None, **freezing) -> Iterator[Conversion]:
    """Freeze, snapshot and yield the run for the import. A failure before the yield leaves the Hub as it was. After
    it the record stays MIGRATING and the units stay stopped, whatever happens in the block: the run is resumed or
    abandoned (T06-6). `lock`: the transition lock the caller holds already (a second take fails); it stays the
    caller's. `freezing` goes to `freeze`."""
    targets = _siem_targets() if siem_targets is None else siem_targets
    with (dm.transition_lock() if lock is None else nullcontext(lock)) as lock, datastore_status.running(record):
        if os.path.lexists(run_file(record)):
            raise FreezeRefused("run", f"an earlier conversion is not finished ({run_file(record)}): "
                                "`sudo spoolwarden datastore migrate --resume` or `--abandon`")
        mode = dm.read_mode().mode
        if mode != dm.LEGACY_SPLIT:     # read under the lock; only a split installation is converted
            raise FreezeRefused("mode", f"only a {dm.LEGACY_SPLIT} installation is converted, this one is {mode}")
        run_id = uuid.uuid4().hex
        folder = work / run_id
        run = Conversion(run_id, uuid.uuid4().hex, mode,
                         replace(snapshot_source(folder), siem_targets=targets), record=record)
        frozen = None
        with _handled(_interrupt):
            try:
                if backup_at is not None:       # under the lock: a run that is refused writes nothing
                    datastore_status.publish("", backup_at=backup_at, record=record)
                run.set_phase("freeze")         # before the record says MIGRATING
                frozen = freeze(lock, live, record=record, note=run.note_units, **freezing)
                work.mkdir(mode=0o700, parents=True, exist_ok=True)
                run.set_phase("snapshot")       # the copying starts
                snapshot(frozen, live, folder, dump=dump)
                run.hashes_complete, run.lock = True, lock
                run.set_phase("snapshot")
            except BaseException as exc:
                with _handled(signal.SIG_IGN):
                    try:
                        if frozen is not None:          # a freeze that failed has put everything back itself
                            _give_up(frozen, exc)       # raises when a unit stayed down, and names it
                    finally:
                        shutil.rmtree(folder, ignore_errors=True)
                        if dm.read_mode().mode != dm.MIGRATING:     # else it is what a recovery goes by
                            run_file(record).unlink(missing_ok=True)
                            datastore_status.publish("", record=record)     # no run is left to report
                raise
        try:
            yield run
        finally:
            frozen.release()
