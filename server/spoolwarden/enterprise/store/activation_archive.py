"""After the activation (T07-2, plan DB-01-T07 5.1 steps 5-7): the sealed sources move into a root-only archive, the
units start in order, and the Hub has to answer. PostgreSQL is the authority from the commit on: nothing here goes back.
Every step can be repeated. A file is copied, checked and only then removed, so it is always in at least one place; the
seal stays where the store was."""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import shutil
import ssl
import stat
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import NamedTuple

from ... import config, datastore_mode as dm, hostlayout, hub_ready, safe_fs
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
RECORDS = "snapshot"        # in the run's archive folder: the snapshot files that are nowhere else
REMOVING = "removing"       # in RECORDS: the snapshot was proven redundant, its removal may be half done
_ORDER = (hostlayout.HUB_UNIT, hostlayout.INVENTORY_UNIT, hostlayout.MOONRAKER_INVENTORY_UNIT, hostlayout.WEB_UNIT,
          hostlayout.STATION_UNIT)      # then whatever else ran: the timers and paths


def _sync_folder(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(_BLOCK):
            digest.update(block)
    return digest.hexdigest()


class _Journal:
    """The run's archive folder and what its journal says."""

    def __init__(self, folder: Path, cutover_id: str, today: date) -> None:
        self.folder = folder                    # <archive>/<cutover id>
        self.path = folder / JOURNAL
        self.lines: list[str] = []              # files archived and not yet written to the list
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


def _copy(dir_fd: int, source: Path, target: Path) -> str:
    """A read-only copy of one file, proven to be what was read; the digest."""
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = target.with_name(target.name + files.PENDING_SUFFIX)
    pending.unlink(missing_ok=True)
    digest = hashlib.sha256()
    # not files.read: the Hub links some of its own files under two names, and reading one of them changes nothing
    fd = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as handle, open(pending, "xb") as copy:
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
                if not os.path.lexists(journal.target(path)):
                    raise freezer.FreezeRefused("changed", f"{path} appeared while its store was archived: it stays")
                safe_fs.unlink_at(dfd, path.name)
        elif stat.S_ISREG(info.st_mode):
            journal.note(source=str(path), sha256=_copy(dfd, path, journal.target(path)))
        elif stat.S_ISLNK(info.st_mode):                    # the link itself, never what it names
            target = journal.target(path)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            os.symlink(os.readlink(path.name, dir_fd=dfd), target)
            journal.note(source=str(path), sha256="")
        files.sync(dfd)


def move_sources(live: core.Source, run: freezer.Conversion, archive: Path | None = None,
                 today: date | None = None) -> Path:
    """Every sealed store of the run into the archive; the run's archive folder is answered."""
    archive = archive or ARCHIVE
    folder = archive / run.cutover_id
    for part in (archive, folder):
        part.mkdir(mode=0o700, parents=True, exist_ok=True)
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
                raise freezer.FreezeRefused("seal", f"{store} has no seal of this run: it is not moved")
            parts = [store, *(store.with_name(store.name + suffix) for suffix in freezer._SIDECARS)]   # a database's
            for remove in (False, True):
                for part in parts:
                    _move(live, part, journal, remove)
                journal.commit()        # one write for the store, before anything of it is removed
    except safe_fs.Refused as exc:
        raise freezer.FreezeRefused("link", str(exc)) from exc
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


def _keep(path: Path, name: str, journal: _Journal) -> None:
    """One snapshot file into the archive's own folder for them, proven, on the disk and named in the journal."""
    target = journal.folder / RECORDS / name
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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
            if source is None or not _held(path, [journal.target(source), source]):
                _keep(path, name, journal)
    except (OSError, ET.ParseError, freezer.FreezeRefused, safe_fs.Refused) as exc:
        return f"{name} ({type(exc).__name__})"
    return ""


def drop_snapshot(snapshot: Path, kept: Path) -> str:
    """Remove the conversion's snapshot once everything in it is held elsewhere; the line for the owner."""
    marker = kept / RECORDS / REMOVING
    if not marker.exists():
        journal = _Journal(kept, kept.name, date.today())
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        failed = _account(snapshot, journal)
        if failed:
            return (f"The conversion's snapshot is kept in {snapshot}: this file could not be copied to the archive: "
                    f"{failed}. It holds secrets and the database as it was. When you no longer need it: sudo rm -rf "
                    f"-- {snapshot}")
        _sync_folder(kept)
        marker.touch(mode=0o600)
        _sync_folder(marker.parent)
    if snapshot.exists():
        shutil.rmtree(snapshot)
    return f"The conversion's snapshot is removed. What was only in it, the database dump among it, is in {kept}."


def expire(archive: Path | None = None, today: date | None = None) -> list[Path]:
    """Delete the finished archives whose retention date has passed. One whose journal or date cannot be read stays."""
    gone = []
    for folder in sorted((archive or ARCHIVE).glob("*")):
        try:
            listed = ET.parse(folder / JOURNAL).getroot()
            until = date.fromisoformat(listed.get("retain_until", ""))
        except (OSError, ET.ParseError, ValueError):
            continue
        if listed.get("finished") == "yes" and until < (today or date.today()):
            shutil.rmtree(folder)
            log.info("removed the archive %s, kept until %s", folder, until)
            gone.append(folder)
    return gone


def start_units(active: tuple[str, ...], run_units: Callable[[list[str]], None],
                is_active: Callable[[str], bool]) -> list[str]:
    """The boot check, then the units that ran, in the order their dependencies need; those that did not start."""
    order = [u for u in _ORDER if u in active] + [u for u in active if u not in _ORDER]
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
    url = f"https://127.0.0.1:{port or config.load()['port']}/api/ready"
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE      # this Hub's own certificate, on this host
    client = config.paths().etc / "enterprise" / "mtls_client.pem"
    try:
        if client.is_file():
            context.load_cert_chain(client, client.with_suffix(".key"))
        with urllib.request.urlopen(url, timeout=3, context=context) as answer:
            return [] if answer.status == 200 else [_NotReady(f"{url} answered {answer.status}")]
    except urllib.error.HTTPError as error:
        with error:
            try:
                why = json.load(error).get("reason", "")
            except (ValueError, AttributeError):
                why = ""
        return [_NotReady(f"{url} answered {error.code} {why}".rstrip())]
    except (OSError, ValueError, http.client.HTTPException) as error:
        return [_NotReady(f"{url} does not answer ({type(error).__name__})")]


def finish(live: core.Source | None = None, *, run_units: Callable[[list[str]], None] = freezer._systemctl,
           is_active: Callable[[str], bool] = freezer._is_active, failing: Callable[[], list] | None = None,
           archive: Path | None = None, ready_seconds: float = READY_SECONDS, clock=time.monotonic,
           sleep=time.sleep) -> list[str]:
    """Steps 5 to 7 for the activated run; lines for the owner. Nothing to do without a run file. Call it outside the
    conversion's locks: the units' own start checks take them. FreezeRefused("ready") when the Hub does not answer in
    time: the run file stays, so `--resume` tries again."""
    live = live or core.Source.installed()
    with dm.transition_lock():
        run = freezer.load_run()
        if run is None:
            return []
        state = dm.read_mode()
        cutover = state.record.cutover_id.replace("-", "") if state.record else ""
        if state.mode != dm.ENTERPRISE_PG or cutover != run.cutover_id.replace("-", ""):
            raise freezer.FreezeRefused("order", f"the record says {state.mode}, not this run's activation: nothing "
                                        "is moved or started")
        snapshot = run.source.state.parent
        kept = (archive or ARCHIVE) / run.cutover_id
        removing = (kept / RECORDS / REMOVING).exists()     # all moved, the removal was stopped
        listed = (kept / RECORDS if removing else snapshot) / conversion_seals.JOURNAL
        stores = [Path(item.get("path")) for item in ET.parse(listed).getroot().findall("seal")]
        if not removing:
            move_sources(live, run, archive)
    told = [f"The old files are in {kept}, read-only, for {RETENTION_DAYS} days."]
    failed = start_units(run.active, run_units, is_active)
    look = failing or (lambda: hub_ready.failing() or not_ready())
    deadline = clock() + ready_seconds
    bad = look()
    while bad and clock() < deadline:
        sleep(POLL_SECONDS)
        bad = look()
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
        told.append(drop_snapshot(snapshot, kept))
    freezer.run_file().unlink(missing_ok=True)
    return told


if __name__ == "__main__":      # the daily retention run
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    expire()
