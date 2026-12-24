"""After the activation (T07-2, plan DB-01-T07 5.1 steps 5-7): the sealed sources move into a root-only archive, the
units start in order, and the Hub has to answer. PostgreSQL is the authority from the commit on: nothing here goes back.
Every step can be repeated. A file is copied, checked and only then removed, so it is always in at least one place; the
seal stays where the store was."""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import shlex
import shutil
import stat
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import NamedTuple

from ... import config, datastore_mode as dm, datastore_status, hostlayout, hub_ready, moonraker_takeover, safe_fs
from ...import_adapters import core
from . import conversion_files as files
from . import conversion_freeze as freezer
from . import conversion_seals

log = logging.getLogger("spoolwarden.conversion")   # the archive's removals are logged

# root's, outside every seal root and every backup root
ARCHIVE = Path("/var/lib/spoolwarden-authority-archive")
RETENTION_DAYS = 90         # how long an archive is kept
READY_SECONDS = 300.0       # how long the started Hub has to answer
POLL_SECONDS = 3.0          # between two looks
JOURNAL = "archive.xml"     # in the run's archive folder: its retention date and how far it is
FILES = "files.jsonl"       # beside it: one line for each file archived, with its digest
_BLOCK = 1 << 20            # bytes read at a time
_SPARE = 64 << 20           # bytes that stay free beside what the archive will take
_GOING = ".removing"        # an archive folder whose removal began: it has no date left to ask
RECORDS = "snapshot"        # in the run's archive folder: the snapshot files that are nowhere else
REMOVING = "removing"       # in RECORDS: the snapshot was proven redundant, its removal may be half done
_ORDER = (hostlayout.HUB_UNIT, hostlayout.INVENTORY_UNIT, hostlayout.MOONRAKER_INVENTORY_UNIT, hostlayout.WEB_UNIT,
          hostlayout.STATION_UNIT)      # then whatever else ran: the timers and paths


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(_BLOCK):
            digest.update(block)
    return digest.hexdigest()


def _refused(code: str, where: Path, info: os.stat_result, found: str, run: str) -> freezer.FreezeRefused:
    """The refusal of the way to the archive: what was found bad, its owner and mode, and the command that is right."""
    return freezer.FreezeRefused(code, f"{where} (owner uid {info.st_uid}, mode {stat.S_IMODE(info.st_mode):04o}): "
                                 f"{found}. Run `{run}`, then try again")


def _not_root(where: Path, info: os.stat_result) -> freezer.FreezeRefused:
    """A link or folder on a linked way that another than root owns or can write to."""
    name, link = shlex.quote(str(where)), stat.S_ISLNK(info.st_mode)
    run = f"sudo chown -h root {name}" if link else f"sudo chown root {name} && sudo chmod go-w {name}"
    found = ("a link on the way to the archive goes through this " +
             ("link, so it has to be root's" if link else "folder, so it has to be root's and closed to group and others"))
    return _refused("link", where, info, found, run)


def _trusted(folder: Path) -> Path:
    """`folder` with the links on its way followed (D634). A link counts only where it is root's and nobody else can
    change it or where it leads: every folder on both ways is root's and closed to others, the one it ends in too.
    FreezeRefused otherwise, each time (D670), and also for what is not a folder and for a link to a missing place.
    Without a link on the way only what is not a folder is refused."""
    if os.name == "nt":
        return folder
    mine = safe_fs.owners()
    at = Path("/")
    chain = [os.lstat(at)]                                  # one for each folder from / down to `at`
    holders = mine | {chain[0].st_uid}      # in a user namespace the real root, owner of /, shows as another number
    todo = list(Path(os.path.abspath(folder)).parts[1:])    # still to walk
    own = len(todo)                                         # how many at the end of `todo` are `folder`'s own parts
    followed = 0                                            # links followed so far
    first = link = at                                       # the first and the last link followed

    def check(way: Path) -> None:
        """Every folder of `chain` (the ones on `way`) is root's and lets nobody else replace the next one."""
        for depth, (above, entry) in enumerate(zip(chain, chain[1:]), 1):
            if above.st_uid not in holders:
                raise _not_root(Path(*way.parts[:depth]), above)
            if not above.st_mode & 0o022:
                continue
            if not above.st_mode & stat.S_ISVTX:
                raise _not_root(Path(*way.parts[:depth]), above)
            if entry.st_uid not in holders:     # in a sticky folder only the entry's owner can replace it
                raise _not_root(Path(*way.parts[:depth + 1]), entry)

    missing = None      # where a link leads and nothing is
    while todo:
        part = todo.pop(0)
        if part == "..":
            if len(chain) > 1:
                at, chain = at.parent, chain[:-1]
            continue
        try:
            info = os.lstat(at / part)
        except (FileNotFoundError, NotADirectoryError):      # missing, or a file where a folder was looked for
            at = at.joinpath(part, *todo)
            if followed and len(todo) >= own:                # the missing part is named by a link
                missing = Path(os.path.normpath(Path(*at.parts[:len(at.parts) - own])))
            break
        if not stat.S_ISLNK(info.st_mode):
            at, chain = at / part, [*chain, info]
            continue
        link, followed, own = at / part, followed + 1, min(own, len(todo))
        if followed == 1:
            first = link
        if info.st_uid not in mine:
            raise _not_root(link, info)
        chain.append(info)
        check(link)
        chain.pop()
        if followed > 40:
            raise _refused("link", first, os.lstat(first), "a link on the way to the archive that leads through more "
                           "than 40 links, or in a circle", f"sudo rm {shlex.quote(str(first))}")
        target = Path(os.readlink(link))
        if target.is_absolute():
            at, chain = Path("/"), chain[:1]
            todo[:0] = target.parts[1:]
        else:
            todo[:0] = target.parts
    end = chain[-1]     # the last thing that exists: what is made or removed next lies in it
    last = Path(*at.parts[:len(chain)])
    if followed:
        check(last)
        if stat.S_ISDIR(end.st_mode) and (end.st_uid not in holders or end.st_mode & 0o022):
            raise _not_root(last, end)
    if not stat.S_ISDIR(end.st_mode):
        name = shlex.quote(str(last))
        raise _refused("archive", last, end, "not a folder, where the archive needs one",
                       f"sudo mv --backup=numbered -T {name} {shlex.quote(f'{last}.aside')} && "
                       f"sudo install -d -m 700 {name}")
    if missing is not None:
        raise _refused("archive", link, os.lstat(link), f"a link on the way to the archive that leads to {missing}, "
                       "which is not there; if a disk belongs there, mount it instead of running the command",
                       f"sudo install -d -m 700 {shlex.quote(str(missing))}")
    return at


def _sync_folder(folder: Path) -> None:
    """The folder on the disk. safe_fs refuses a folder that is itself a link, so a trusted one is followed first."""
    safe_fs.fsync_dir(_trusted(folder))


def _make(folder: Path) -> None:
    """The folder, root only, and every folder above it that was missing, each on the disk in its parent."""
    missing = []
    while not folder.exists():
        missing.append(folder)
        folder = folder.parent
    if not folder.is_dir():     # a file, or a link to one
        raise NotADirectoryError(errno.ENOTDIR, "not a folder", str(folder))
    for made in reversed(missing):
        made.mkdir(mode=0o700, exist_ok=True)
        _sync_folder(made.parent)


class _Journal:
    """The run's archive folder and what its journal says."""

    def __init__(self, folder: Path, cutover_id: str, today: date) -> None:
        self.folder = folder                    # <archive>/<cutover id>
        self.path = folder / JOURNAL
        self.lines: list[str] = []              # files archived and not yet written to the list
        self.copied: set[str] = set()           # sources this process copied: only those are removed
        if self.path.exists():
            self.root = ET.parse(self.path).getroot()
        else:
            self.root = ET.Element("archive", cutover_id=cutover_id,
                                   retain_until=(today + timedelta(days=RETENTION_DAYS)).isoformat())

    def note(self, **entry: str) -> None:
        """One archived file, for the list; `commit` writes it."""
        self.lines.append(json.dumps(entry) + "\n")

    def commit(self) -> None:
        """The noted files are in the list and on the disk. Appended, so a large store costs one write."""
        with os.fdopen(os.open(self.folder / FILES, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w",
                       encoding="ascii") as handle:
            handle.writelines(self.lines)
            handle.flush()
            os.fsync(handle.fileno())
        self.lines = []
        _sync_folder(self.folder)

    def mark(self, name: str) -> None:
        """A step is complete; the journal is on the disk on return."""
        self.root.set(name, "yes")
        self.save()

    def save(self) -> None:
        """Write the journal whole."""
        pending = self.path.with_name(self.path.name + ".tmp")
        with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
            ET.ElementTree(self.root).write(handle, encoding="utf-8", xml_declaration=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(pending, self.path)
        _sync_folder(self.folder)

    def target(self, source: Path) -> Path:
        return self.folder / "files" / source.relative_to(source.anchor)


def _regular(dir_fd: int, path: Path):
    """The open regular file `path.name` in the checked folder `dir_fd`. A link or anything else put there after it was
    looked at is refused; O_NONBLOCK keeps a pipe from holding root up."""
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            raise
        raise safe_fs.Refused(errno.ELOOP, f"{path}: a link; root does not act through it", str(path)) from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise safe_fs.Refused(errno.EINVAL, f"{path}: not a regular file; root does not act through it", str(path))
    return os.fdopen(fd, "rb")


def _copy(dir_fd: int, source: Path, target: Path) -> str:
    """A read-only copy of one file, proven to be what was read; the digest."""
    _make(target.parent)
    digest = hashlib.sha256()
    # a short name of its own: the file's name may have no room left, and no source can have this one
    handle_fd, pending_path = tempfile.mkstemp(prefix=".copy-", suffix=files.PENDING_SUFFIX, dir=target.parent)
    pending = Path(pending_path)
    # not files.read: the Hub links some of its own files under two names, and reading one of them changes nothing
    with _regular(dir_fd, source) as handle, os.fdopen(handle_fd, "wb") as copy:
        while block := handle.read(_BLOCK):
            digest.update(block)
            copy.write(block)
        copy.flush()
        os.fchmod(copy.fileno(), 0o400)
        os.fsync(copy.fileno())
    if _digest(pending) != digest.hexdigest():
        pending.unlink()
        raise freezer.FreezeRefused("copy", f"the archived copy of {source} does not match: the source is left there")
    os.replace(pending, target)
    _sync_folder(target.parent)
    return digest.hexdigest()


def _later(name: str, number: int) -> str:
    """The name of a later file of the same name; a long one is cut and told apart by the whole name's digest."""
    suffix = f".later-{number}"
    raw = os.fsencode(name)
    if len(raw) + len(suffix) > 255:
        suffix = "." + hashlib.sha256(raw).hexdigest()[:16] + suffix
        name = os.fsdecode(raw[:255 - len(suffix)])     # a cut character stays bytes, which a name may hold
    return name + suffix


def _free(target: Path, digest: str) -> Path:
    """Where a file goes that is to lie at `target`: an archived file is never replaced by another."""
    place, number = target, 0
    while os.path.lexists(place) and (place.is_symlink() or _digest(place) != digest):
        number += 1
        place = target.with_name(_later(target.name, number))
    return place


def _move(live: core.Source, path: Path, journal: _Journal, remove: bool) -> None:
    """One file, link or folder. First pass: copy it into the archive. Second (`remove`): take the source away, after
    the list names it. Nothing when it is gone already."""
    if not os.path.isdir(path.parent):
        return
    with files.folder(live, path.parent) as dfd:
        try:
            info = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if stat.S_ISDIR(info.st_mode):
            with files.folder(live, path) as inner:
                listing = safe_fs.reopen_dir(inner, path)
                try:
                    names = sorted(os.listdir(listing))
                finally:
                    os.close(listing)
            for name in names:
                if not name.endswith(dm.SEAL_SUFFIX):       # a seal stays
                    _move(live, path / name, journal, remove)
            if not remove:
                return
            try:
                os.rmdir(path.name, dir_fd=dfd)
            except OSError:
                pass        # it holds a seal, or something that is no file
        elif remove:
            if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                if str(path) not in journal.copied:
                    raise freezer.FreezeRefused("changed", f"{path} appeared while its store was archived: it stays")
                safe_fs.unlink_at(dfd, path.name)
        elif stat.S_ISREG(info.st_mode):
            with _regular(dfd, path) as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            target = _free(journal.target(path), digest)
            journal.note(source=str(path), sha256=_copy(dfd, path, target), archived=str(target))
            journal.copied.add(str(path))
        elif stat.S_ISLNK(info.st_mode):                    # the link itself, never what it names
            target = journal.target(path)
            _make(target.parent)
            link = os.readlink(path.name, dir_fd=dfd)
            if not (target.is_symlink() and os.readlink(target) == link):
                target = _free(target, "")
                os.symlink(link, target)
                _sync_folder(target.parent)
            journal.note(source=str(path), sha256="", archived=str(target))
            journal.copied.add(str(path))
        files.sync(dfd)


def move_sources(live: core.Source, run: freezer.Conversion, archive: Path | None = None,
                 today: date | None = None) -> Path:
    """Every sealed store of the run into the archive; the run's archive folder is answered."""
    archive = archive or ARCHIVE
    _trusted(archive)
    folder = archive / run.cutover_id
    _trusted(folder)
    _make(folder)
    for part in (archive, folder):
        os.chmod(part, 0o700)
    journal = _Journal(folder, run.cutover_id, today or date.today())
    if journal.root.get("moved") == "yes":
        return folder       # the Hub has run since: what lies in a store's folder now is its own
    journal.save()          # the retention date is set once
    sealed = ET.parse(run.source.state.parent / conversion_seals.JOURNAL).getroot()
    try:
        for item in sealed.findall("seal"):
            store = Path(item.get("path"))
            if not dm.is_sealed(store) or dm.read_seal(store) != run.cutover_id:
                if not os.path.lexists(store):
                    continue        # nothing is left to move
                raise freezer.FreezeRefused("seal", f"{store} has no seal of this run, so it is not moved: move it out "
                                            "of the way, then `sudo spoolwarden datastore migrate --resume`")
            parts = [store, *(store.with_name(store.name + suffix) for suffix in freezer._SIDECARS)]   # a database's
            for remove in (False, True):
                for part in parts:
                    _move(live, part, journal, remove)
                journal.commit()        # one write for the store, before anything of it is removed
    except safe_fs.Refused as exc:
        raise freezer.FreezeRefused("link", str(exc)) from exc
    for item in sealed.findall("seal"):
        ET.SubElement(journal.root, "store", path=item.get("path"))
    journal.mark("moved")
    return folder


def _held(path: Path, places: list[Path]) -> bool:
    """One of the places holds what the snapshot's file holds."""
    for place in places:
        try:
            if path.is_symlink():
                if place.is_symlink() and os.readlink(place) == os.readlink(path):
                    return True
            elif not place.is_symlink() and place.is_file() and _digest(place) == _digest(path):
                return True
        except OSError:
            continue        # this place proves nothing; the file is copied
    return False


def _is(path: Path, digest: str | None) -> bool:
    try:
        return bool(digest) and not path.is_symlink() and _digest(path) == digest
    except OSError:
        return False


def _keep(path: Path, name: str, journal: _Journal) -> None:
    """One snapshot file into the archive's own folder for them, proven, on the disk and named in the journal."""
    target = journal.folder / RECORDS / name
    _make(target.parent)
    if path.is_symlink():
        target.unlink(missing_ok=True)
        os.symlink(os.readlink(path), target)
        _sync_folder(target.parent)
        digest = ""
    else:
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            digest = _copy(fd, path, target)
        finally:
            os.close(fd)
    journal.note(copy=name, sha256=digest)
    journal.commit()


def _account(snapshot: Path, journal: _Journal) -> str:
    """Every file of the snapshot is in the archive, in its own place still, or copied now (D494). The first that
    cannot be accounted for is answered; "" when none."""
    name = freezer.MANIFEST
    try:
        listing = ET.parse(snapshot / name).getroot()
        entries = {e.get("name"): e for e in listing.findall("entry")}
        for path in sorted(snapshot.rglob("*")):
            if path.is_dir() and not path.is_symlink():
                continue
            name = path.relative_to(snapshot).as_posix()
            entry = entries.get(name)
            source = Path(entry.get("source")) if entry is not None else None
            if source is not None and entry.get("kind") == "database" \
                    and _is(journal.target(source), entry.get("sha256")):
                continue        # the archived original is the database this copy was taken from (D494)
            if source is None or not _held(path, [journal.target(source), source]):
                _keep(path, name, journal)
    except (OSError, ET.ParseError, freezer.FreezeRefused, safe_fs.Refused) as exc:
        return f"{name} ({type(exc).__name__})"
    return ""


def drop_snapshot(snapshot: Path, kept: Path) -> tuple[bool, str]:
    """Remove the conversion's snapshot once everything in it is held elsewhere: whether it is gone, and the line for
    the owner."""
    marker = kept / RECORDS / REMOVING
    if snapshot.exists() and not marker.exists():
        _make(marker.parent)
        failed = _account(snapshot, _Journal(kept, kept.name, date.today()))
        if failed:
            return False, (f"The conversion's snapshot is kept in {snapshot}: this file could not be copied to the "
                           f"archive: {failed}. It holds secrets and the database as it was. `sudo spoolwarden "
                           f"datastore migrate --resume` tries again; if you no longer need it, `sudo rm -rf -- "
                           f"{snapshot}` and then --resume.")
        _sync_folder(kept)
        marker.touch(mode=0o600)
        _sync_folder(marker.parent)
    if snapshot.exists():
        shutil.rmtree(snapshot)
    return True, f"The conversion's snapshot is removed. What was only in it, the database dump among it, is in {kept}."


def expire(archive: Path | None = None, today: date | None = None) -> list[Path]:
    """Delete the finished archives whose retention date has passed. One whose journal or date cannot be read stays."""
    gone = []
    _trusted(archive or ARCHIVE)
    for folder in sorted((archive or ARCHIVE).glob("*")):
        if folder.name.endswith(_GOING):        # a removal that was stopped
            shutil.rmtree(folder)
            gone.append(folder)
            continue
        try:
            listed = ET.parse(folder / JOURNAL).getroot()
            until = date.fromisoformat(listed.get("retain_until", ""))
        except (OSError, ET.ParseError, ValueError):
            continue
        if listed.get("finished") == "yes" and until < (today or date.today()):
            going = folder.rename(folder.with_name(folder.name + _GOING))
            _sync_folder(folder.parent)
            shutil.rmtree(going)
            log.info("removed the archive %s, kept until %s", folder, until)
            gone.append(folder)
    return gone


def check_archivable(live: core.Source, seals: tuple[dict[str, str], ...], snapshot: Path,
                     archive: Path | None = None) -> None:
    """D496, before the commit: the archive's place can be made, every file the move will read can be read, and there
    is room. FreezeRefused("archive") otherwise, while abandon is still possible."""
    archive = archive or ARCHIVE
    _trusted(archive)
    try:
        _make(archive)
        need = sum(p.lstat().st_size for p in snapshot.rglob("*") if not p.is_dir())
        todo = [Path(item["path"]) for item in seals]
        while todo:
            path = todo.pop()
            with files.folder(live, path.parent) as dfd:
                try:
                    info = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    with files.folder(live, path) as inner:
                        listing = safe_fs.reopen_dir(inner, path)
                        try:
                            todo += [path / name for name in os.listdir(listing) if not name.endswith(dm.SEAL_SUFFIX)]
                        finally:
                            os.close(listing)
                elif stat.S_ISREG(info.st_mode):
                    _regular(dfd, path).close()
                    need += info.st_size
        free = shutil.disk_usage(archive).free
    except (OSError, safe_fs.Refused) as exc:
        raise freezer.FreezeRefused("archive", f"the old files could not be archived after the activation, so nothing "
                                    f"is activated: {exc}") from exc
    if free < need + _SPARE:
        raise freezer.FreezeRefused("archive", f"the archive in {archive} needs {(need + _SPARE) >> 20} MiB and "
                                    f"{free >> 20} MiB are free, so nothing is activated: free the space, then `sudo "
                                    "spoolwarden datastore migrate --resume`")


def activate(handover) -> None:
    """The activation, after the check that what follows it can be done."""
    from . import activation

    check_archivable(core.Source.installed(), handover.seals, handover.run.source.state.parent)
    record_run(handover.run)
    activation.activate(handover)


def start_units(active: tuple[str, ...], run_units: Callable[[list[str]], None],
                is_active: Callable[[str], bool]) -> list[str]:
    """The boot check, then the units that ran, in the order their dependencies need; those that did not start. The
    printer listener is not among them: `_start_listener` brings it up."""
    order = [u for u in _ORDER if u in active] + [u for u in active if u not in _ORDER]
    order = [u for u in order if u != moonraker_takeover.UNIT]
    failed = []
    for unit in (hostlayout.DATASTORE_CHECK_UNIT, *order):
        try:
            run_units(["systemctl", "restart" if unit == hostlayout.DATASTORE_CHECK_UNIT else "start", unit])
        except Exception:  # noqa: BLE001 - every unit is tried, the failed ones are named
            failed.append(unit)
            continue
        if unit != hostlayout.DATASTORE_CHECK_UNIT and not is_active(unit):
            failed.append(unit)
    return failed


class _NotReady(NamedTuple):
    text: str       # why the Hub does not count as ready


def not_ready(port: int | None = None) -> list[_NotReady]:
    """Plan 5.1.6: /api/ready has to answer 200. Its reason when it does not."""
    from ...apply import executor   # the program's loopback readiness client

    why = executor.https_local_refusal(f"https://127.0.0.1:{port or config.load()['port']}/api/ready")
    return [_NotReady(why)] if why else []


def _start_listener() -> None:
    """Rewrite the listener's unit setting from the database's lists and start it; returns when it answers. Its setting
    from before names the client list's file as a credential, and that file is in the archive now."""
    from ... import inventory_api_clients

    moonraker_takeover.sync_clients(config.load(), inventory_api_clients.load())


def _from_journal(folder: Path, cutover: str) -> freezer.Conversion:
    """The activated run as the archive's journal kept it, for a run file that is lost."""
    root = _Journal(folder, cutover, date.today()).root
    run_id, snapshot, units = root.get("run_id"), root.get("snapshot"), root.get("units")
    if not run_id or not snapshot or units is None:
        raise freezer.FreezeRefused("run_lost", "the Hub is on PostgreSQL, but neither a run file nor the archive's "
                                    f"journal in {folder} says what is left: see that the units run (`sudo spoolwarden "
                                    "modules apply`), and look for the old files and the conversion's snapshot in "
                                    f"their folders and in {freezer.WORK}")
    source = replace(freezer.snapshot_source(Path(snapshot)), siem_targets=())
    return freezer.Conversion(run_id, cutover, dm.LEGACY_SPLIT, source, active=tuple(units.split()))


def record_run(run: freezer.Conversion, archive: Path | None = None) -> None:
    """Before the commit: what finishing needs, kept beside the archive too."""
    _trusted(archive or ARCHIVE)
    folder = (archive or ARCHIVE) / run.cutover_id
    _trusted(folder)
    _make(folder)
    journal = _Journal(folder, run.cutover_id, date.today())
    journal.root.set("run_id", run.run_id)
    journal.root.set("snapshot", str(run.source.state.parent))
    journal.root.set("units", " ".join(run.active))
    journal.save()


def forget(cutover_id: str, archive: Path | None = None) -> None:
    """Remove the archive folder of a run that never activated: it holds the run's journal and nothing else."""
    folder = (archive or ARCHIVE) / cutover_id
    if folder.is_dir() and not {p.name for p in folder.iterdir()} - {JOURNAL, JOURNAL + ".tmp"}:
        shutil.rmtree(folder)


def _move_activated(live: core.Source, run_units, is_active, archive: Path | None,
                    work: Path) -> tuple[freezer.Conversion | None, list[str]]:
    """Step 5 under the caller's transition lock: the activated run and the stores it sealed, all moved; or no run and
    the line that says why there is nothing to do."""
    _trusted(archive or ARCHIVE)
    run = freezer.load_run()
    state = dm.read_mode()
    cutover = state.record.cutover_id.replace("-", "") if state.record else ""
    if run is None:
        if state.mode != dm.ENTERPRISE_PG or not cutover:
            return None, []
        folder = (archive or ARCHIVE) / cutover
        journal = _Journal(folder, cutover, date.today()).root
        snapshot = journal.get("snapshot")
        # no journal: it has aged out, or this Hub never converted; then only a snapshot could be left to see to
        left = Path(snapshot).is_dir() if snapshot else any(p.is_dir() for p in work.glob("*"))
        if not left and (journal.get("finished") == "yes" or snapshot is None):
            datastore_status.settle()
            return None, ["The conversion is complete: nothing is left to move or start."]
        run = _from_journal(folder, cutover)
    if state.mode != dm.ENTERPRISE_PG or cutover != run.cutover_id.replace("-", ""):
        raise freezer.FreezeRefused("order", f"the record says {state.mode}, not this run's activation: nothing is "
                                    "moved or started")
    kept = (archive or ARCHIVE) / run.cutover_id
    _trusted(kept)      # the run's own folder, before a unit stops
    datastore_status.publish("archive", run=run.run_id, record=run.record)
    if _Journal(kept, run.cutover_id, date.today()).root.get("moved") != "yes":
        for unit in run.active:     # one started by a reboot would write into the folders being moved
            run_units(["systemctl", "stop", unit])
            if is_active(unit):
                raise freezer.FreezeRefused("units", f"{unit} did not stop, so nothing is moved: stop it, then "
                                            "`sudo spoolwarden datastore migrate --resume`")
        move_sources(live, run, archive)
    return run, [item.get("path") for item in _Journal(kept, run.cutover_id, date.today()).root.findall("store")]


def archive_sources(lock: dm.TransitionLock, live: core.Source | None = None, *,
                    run_units: Callable[[list[str]], None] = freezer._systemctl,
                    is_active: Callable[[str], bool] = freezer._is_active, archive: Path | None = None) -> list[str]:
    """Step 5 alone, for a caller that holds the transition lock and starts the units itself (T07-8). It starts nothing,
    waits for nothing and keeps the snapshot and the run file: `finish` ends the run once the lock is free."""
    if lock.fd < 0:
        raise freezer.FreezeRefused("lock", "the transition lock was released before the archive step: nothing is moved")
    run, _stores = _move_activated(live or core.Source.installed(), run_units, is_active, archive, freezer.WORK)
    if run is None:
        return _stores
    return [f"The old files are in {(archive or ARCHIVE) / run.cutover_id}, read-only, for {RETENTION_DAYS} days."]


def finish(live: core.Source | None = None, *, run_units: Callable[[list[str]], None] = freezer._systemctl,
           is_active: Callable[[str], bool] = freezer._is_active, failing: Callable[[], list] | None = None,
           archive: Path | None = None, ready_seconds: float = READY_SECONDS, clock=time.monotonic,
           sleep=time.sleep, listener: Callable[[], None] = _start_listener,
           work: Path = freezer.WORK) -> list[str]:
    """Steps 5 to 7 for the activated run; lines for the owner. Without a run file the archive's journal says what is
    left. Call it with none of the
    conversion's locks held: the units' own start checks take them. FreezeRefused("ready") when the Hub is late in
    answering: the run file stays, so `--resume` tries again."""
    with datastore_status.running():        # to the end of the wait for the Hub, outside the transition lock
        return _finished(live, run_units, is_active, failing, archive, ready_seconds, clock, sleep, listener, work)


def _finished(live, run_units, is_active, failing, archive, ready_seconds, clock, sleep, listener, work) -> list[str]:
    live = live or core.Source.installed()
    with dm.transition_lock():
        run, found = _move_activated(live, run_units, is_active, archive, work)
    if run is None:
        return found
    snapshot, kept = run.source.state.parent, (archive or ARCHIVE) / run.cutover_id
    stores = [Path(path) for path in found]
    told = [f"The old files are in {kept}, read-only, for {RETENTION_DAYS} days."]
    failed = start_units(run.active, run_units, is_active)
    if moonraker_takeover.UNIT in run.active:
        try:
            listener()
        except Exception as exc:  # noqa: BLE001 - reported with the rest; --resume tries again
            failed.append(f"{moonraker_takeover.UNIT} ({type(exc).__name__}: {exc})")
    asked = failing or (lambda: hub_ready.failing() or not_ready())

    def look() -> list:
        try:
            return asked()
        except Exception as exc:  # noqa: BLE001 - a database away for a moment: ask again until the time is up
            return [_NotReady(f"the readiness check failed ({type(exc).__name__})")]

    deadline = clock() + ready_seconds
    bad = look()
    while bad and clock() < deadline:
        sleep(POLL_SECONDS)
        bad = look()
    # on before, so on now: a unit that fell over while the Hub was coming up counts too
    failed += [u for u in run.active if u != moonraker_takeover.UNIT and not is_active(u) and u not in failed]
    if failed or bad:
        why = [f"unit {u} did not start" for u in failed] + [row.text for row in bad]
        raise freezer.FreezeRefused("ready", "the Hub is on PostgreSQL, which stays the authority, but it is not ready: "
                                    + "; ".join(why) + ". See `sudo spoolwarden datastore show`, then `sudo "
                                    "spoolwarden datastore migrate --resume`")
    opened = dm.open_handles_inside(stores)
    if opened:
        told.append("A process has an old, sealed path open: " + ", ".join(f"{pid} {path}" for pid, path in opened))
    with dm.transition_lock():
        journal = _Journal(kept, run.cutover_id, date.today())
        journal.mark("finished")        # every source is in; only now may retention remove it
        datastore_status.publish("finished", run=run.run_id, record=run.record)
        gone, line = drop_snapshot(snapshot, kept)
        told.append(line)
    if gone:
        freezer.run_file().unlink(missing_ok=True)      # else --resume comes back to the snapshot
    return told


if __name__ == "__main__":      # the daily retention run
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    expire()
