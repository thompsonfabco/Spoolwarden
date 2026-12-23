"""What a database restore does outside the database (T08-2, plan DB-01-T08 5.2): the bootstrap and kept files of the
archive, the new machine, and the database kept from before.

The files are put back one by one, never by swapping a folder, and a seal is never written over or removed by them. The
caller holds the transition lock and has the services stopped. It calls `prepare` before the swap (nothing live
changes), `apply` after the swap and before the re-bind, `apply` also checking what it placed, `give_back` in an abandon
before the databases get their names back, and `finish` once bound or abandoned, before the journal goes. `undo` is
`give_back` and `finish` in one, for a restore that stops before its swap. Each may be called again after a stop: `prepare` starts its
folder anew; `apply` keeps a file's prior version, and says so on the disk, before it writes the file, and never takes
it a second time; `give_back` passes over what is back already; `finish` removes the state file first.

The archive (its member names included) is not trusted: it is verified as the file restore verifies it, no link is
followed on the way to a target, and owners and modes come from this program's tables."""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import stat
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from .... import backup_io as bio, config, datastore_mode as dm, hostlayout, perms, safe_fs
from ....backup import policy, restore_flow, verifier
from ....import_adapters import core
from .. import activation_archive, conninfo, conversion_files, conversion_freeze, conversion_seals, datastore_rebind
from ..render import rls_policies
from ..types import DumpManifest
from . import journal as restore_journal
from . import key_check
from . import load as restore_load
from . import bound_live, bound_run, steps, swap, target
from . import verifier as db_verifier
from .journal import Journal, Refused

ARCHIVE = "archive.zip"            # in work_dir: the opened (decrypted) archive the dump came from
FOLDER = "restore-files"           # beside the journal, root only: staged files, prior versions and their state
STATE = "state.xml"                # in FOLDER: every file of the restore and how far it is

_ETC, _STATE, _WEB, _STATION = (name for name, _ in policy.roots())    # the archive's names of the four roots
_TABLE_KEY = {_ETC: "etc", _STATE: "state"}    # the roots perms.TABLE knows, by the prefix of its keys
# (file, folder) where the table has no entry
_DEFAULT = {
    _ETC: (perms.Perm("root", "root", 0o600), perms.Perm("root", config.KIT_USER, 0o750)),
    _STATE: (perms.Perm(config.KIT_USER, config.KIT_USER, 0o600),
             perms.Perm(config.KIT_USER, config.KIT_USER, 0o750)),
    _WEB: (perms.Perm(config.WEB_USER, config.WEB_USER, 0o600),
           perms.Perm(config.WEB_USER, config.WEB_USER, 0o700)),
    _STATION: (perms.Perm("root", hostlayout.STATION_USER, 0o640),
               perms.Perm("root", hostlayout.STATION_USER, 0o750)),
}
_STATION_TOKEN = perms.Perm(hostlayout.STATION_USER, hostlayout.STATION_USER, 0o600)    # the station's own secret
_KEEP_LIVE = {(_STATE, "events/db-high.xml")}    # a high-water mark: one this host has is never lowered
HOST_CERT_FILES = ("cert.pem", "key.pem")        # host-bound certificate pair offered by --with-host-files (F48)
# said before a new-machine restore is confirmed and again when it ends: nothing live is there to narrow by
NEW_MACHINE_LINE = ("Accounts, devices, the inventory client list and phone notification subscriptions come back as the "
                    "backup had them: check them and remove again any you removed since that backup. Certificate pins of "
                    "paired devices, tag sources and readers come back as the backup had them too: check them.")


def is_new_machine(journal: Journal) -> bool:
    """Whether this restore began on a host that had no cutover id of its own."""
    return not journal.start_cutover_id


def _own_folder() -> Path:
    return restore_journal.path().parent / FOLDER


def _perm(root: str, rel: str, *, folder: bool = False) -> perms.Perm:
    """Owner, group and mode of `rel` below `root`, from the program's tables; never from the archive."""
    prefix = _TABLE_KEY.get(root)
    if prefix is not None:
        found = perms.lookup(f"{prefix}/{rel}" if rel else prefix)
        if found is not None:
            return found
    if not folder and root == _STATION and rel == "station_token":
        return _STATION_TOKEN
    return _DEFAULT[root][folder]


def _as_root() -> bool:
    return getattr(os, "geteuid", lambda: -1)() == 0


def _give(dir_fd: int, root: str, rel: str, where: Path) -> None:
    """A folder this restore made gets its owner and mode."""
    perm = _perm(root, rel, folder=True)
    fd = safe_fs.reopen_dir(dir_fd, where)
    try:
        if _as_root():
            os.fchown(fd, *perms.ids(perm))
        os.fchmod(fd, perm.mode)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _beside(root: str, rel: str, *, make: bool) -> Iterator[tuple[int | None, Path]]:
    """(descriptor of its folder, path) of the file `rel` of the archive root `root`, reached without following a link.
    The descriptor is None when the folder is not there and `make` is False."""
    base = dict(policy.roots())[root]
    parts = rel.split("/")[:-1]
    made = make and not os.path.lexists(base)
    allowed = conversion_files.owners(core.Source.installed())
    try:
        fd = safe_fs.open_dir(base, *parts, create=make, allowed=allowed,
                              on_made=lambda new, where: _give(new, root, where.relative_to(base).as_posix(), where))
    except FileNotFoundError:
        if make:
            raise
        fd = None
    try:
        if made:
            top = safe_fs.open_dir(base, allowed=allowed)
            try:
                _give(top, root, "", base)
            finally:
                os.close(top)
        yield fd, base / rel
    finally:
        if fd is not None:
            os.close(fd)


def _current(dir_fd: int | None, path: Path) -> str | None:
    """The digest of the live file; None when it is not there. A link, a second name or a folder is refused."""
    if dir_fd is None or conversion_files.look(dir_fd, path.name, path) is None:
        return None
    with conversion_files.read(dir_fd, path.name, path) as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _never(root: str, rel: str) -> bool:
    """Files no restore writes: seals (a database restore leaves them as they are), locks, half-written files, what
    arms the test fault and database.xml: the live one says where the database is, for resume and abandon too."""
    parts = rel.split("/")
    return (any(part.endswith(dm.SEAL_SUFFIX) for part in parts)
            or parts[-1].endswith((".lock", conversion_files.PENDING_SUFFIX))
            or (root == _ETC and rel in ("job_run", "enterprise/database.xml", restore_flow.FAULT_FILE)))


def _listed(zf) -> set[tuple[str, str]] | None:
    """(root, path) of every file in <bootstrap-files> and <kept-files>; None for an archive without the lists."""
    with bio.member(zf, "manifest.xml") as src:
        root = bio.parse_xml(src.read())
    lists = [root.find("bootstrap-files"), root.find("kept-files")]
    if any(found is None for found in lists):
        return None
    return {(e.get("root"), e.get("path")) for found in lists for e in found.findall("file")}


def _save(entries: list[dict[str, str]]) -> None:
    root = ET.Element("restore-files")
    for entry in entries:
        ET.SubElement(root, "file", entry)
    conversion_seals._write(_own_folder() / STATE, ET.tostring(root, encoding="utf-8", xml_declaration=True), 0o600)


def _load() -> list[dict[str, str]] | None:
    """The state of the files; None before `prepare` and after `finish`."""
    path = _own_folder() / STATE
    try:
        return [dict(e.attrib) for e in ET.parse(path).getroot()]
    except FileNotFoundError:
        return None
    except (OSError, ET.ParseError) as exc:
        raise Refused("files", f"{path} cannot be read, so no file is changed") from exc


def _clear() -> None:
    folder = _own_folder()
    (folder / STATE).unlink(missing_ok=True)    # first: a half-removed folder is read as none
    if folder.exists():
        shutil.rmtree(folder)


def require_host_files(archive: Path, found: verifier.Manifest) -> None:
    """Refuse --with-host-files unless cert.pem and key.pem are both among the files and both in the bootstrap or kept
    list, so both are put back. Asked before the services are stopped, and again when the files are staged."""
    with bio.open_zip(archive) as zf:
        listed = _listed(zf) or set()
    present = {(item.root, item.path) for item in found.files}
    missing = [name for name in HOST_CERT_FILES if (_ETC, name) not in present or (_ETC, name) not in listed]
    if missing:
        raise Refused("host_files", f"--with-host-files: the backup is missing {', '.join(missing)}. "
                      "Nothing was changed.")


def prepare(journal: Journal, manifest: DumpManifest, work_dir: Path, *, with_host_files: bool = False) -> None:
    """Verify the archive, check every place a file goes to and stage the files. Nothing live changes."""
    if not safe_fs.supported():
        raise Refused("files", "the files of a database restore are put back on a Linux Hub only")
    if restore_journal.load() is not None and any(e["prior"] for e in _load() or []):
        raise Refused("files", "files were changed by an unfinished restore: resume or abandon it")
    archive = work_dir / ARCHIVE
    try:
        found = verifier.verify(archive, with_host_files=with_host_files)
        if found.enterprise_db is None or found.enterprise_db.sha256 != manifest.sha256:
            raise Refused("archive", "the archive is not the one the database is restored from")
        _clear()
        folder = _own_folder()
        for made in (folder, folder / "staged", folder / "prior"):
            made.mkdir(mode=0o700)
        entries: list[dict[str, str]] = []
        with bio.open_zip(archive) as zf:
            listed = _listed(zf)
            if listed is None:
                raise Refused("archive", "the archive does not list its bootstrap and kept files")
            if with_host_files:
                require_host_files(archive, found)
            for item in found.files:
                if (item.root, item.path) not in listed or _never(item.root, item.path):
                    continue
                staged = folder / "staged" / str(len(entries))
                bio.extract_member(zf, f"files/{item.root}/{item.path}", staged)
                if item.root == _STATE and item.path == policy.WEBHOOK_DB:
                    bio.disarm_restored_webhooks(staged)
                bio.sync_file(staged)
                with _beside(item.root, item.path, make=False) as (dir_fd, path):
                    _current(dir_fd, path)      # refuses a link or a folder where the file goes
                entries.append({"root": item.root, "path": item.path, "sha256": bio.sha256_file(staged), "prior": ""})
        _save(entries)
    except Refused:
        _clear()
        raise
    except (policy.BackupError, bio.SqliteError, ValueError, *bio.RESTORE_ERRORS) as exc:
        _clear()
        raise Refused("files", f"the files of the archive cannot be restored, so nothing is changed: {exc}") from exc


def _unchanged_by_others(entries: list[dict[str, str]]) -> None:
    """Every file already begun holds what it held before or what the archive holds, or was moved aside: anything else
    is not discarded."""
    for entry in entries:
        if entry["prior"] not in ("absent", "present"):
            continue
        with _beside(entry["root"], entry["path"], make=False) as (dir_fd, path):
            found = _current(dir_fd, path)
            if found is None and entry["prior"] == "present":
                continue        # moved aside, as the refusal below asks
            if found not in (entry["sha256"], entry.get("prior_sha256")):
                raise Refused("foreign", f"{path} was changed during the restore, so no file is written: move it "
                              "aside, then run this again")


def _owner(uid: int, gid: int) -> tuple[int, int] | None:
    return (uid, gid) if _as_root() else None


def apply(journal: Journal) -> None:
    """Put the staged files in place, each with its prior version kept. On a new machine the stores are sealed and the
    empty ones archived first, so that no restored file is taken along. Nothing once the re-bind began: this had ended
    by then, and the Hub may have run on the restored files since. Either way `check_restored` then passes, or this
    refuses."""
    if journal.phase == "rebound":
        if not journal.done:      # done: it passed before the journal said so
            check_restored()
        return
    try:
        entries = _load()
        if entries is None:
            raise Refused("files", "the files of this restore were not staged")
        if is_new_machine(journal):
            _seal_new(journal)
        _unchanged_by_others(entries)
        folder = _own_folder()
        for number, entry in enumerate(entries):
            target = dict(policy.roots())[entry["root"]] / entry["path"]
            if not entry["prior"] and any(dm.is_sealed(place) for place in dm._with_parents(target)):
                entry["prior"] = "kept"     # nothing is written beside or below a seal
                _save(entries)
            if _never(entry["root"], entry["path"]):     # staged by a release that still did: the live one stays
                _put_back(number, entry)
                continue
            if entry["prior"] == "kept":
                continue
            perm = _perm(entry["root"], entry["path"])
            with _beside(entry["root"], entry["path"], make=True) as (dir_fd, path):
                if not entry["prior"]:
                    info = conversion_files.look(dir_fd, path.name, path)
                    if info is None:
                        entry["prior"] = "absent"
                    elif (entry["root"], entry["path"]) in _KEEP_LIVE:
                        entry["prior"] = "kept"
                    else:
                        with conversion_files.read(dir_fd, path.name, path) as handle:
                            data = handle.read()
                        conversion_seals._write(folder / "prior" / str(number), data, 0o600)
                        entry.update(prior="present", prior_sha256=hashlib.sha256(data).hexdigest(),
                                     prior_uid=str(info.st_uid), prior_gid=str(info.st_gid),
                                     prior_mode=str(info.st_mode & 0o7777))
                    _save(entries)
                if entry["prior"] == "kept":
                    continue
                with open(folder / "staged" / str(number), "rb") as data:
                    conversion_files.write(dir_fd, path.name, data, path, mode=perm.mode,
                                           owner=_owner(*perms.ids(perm)))
        check_restored()
    except OSError as exc:
        raise Refused("files", f"a file could not be restored: {exc}") from exc


def _as_before(dir_fd: int | None, path: Path, entry: dict[str, str]) -> bool:
    """Whether a begun file is as it was before the restore: there or not, content, mode and, for root, owner."""
    if dir_fd is None:
        return entry["prior"] == "absent"
    if _current(dir_fd, path) != entry.get("prior_sha256"):
        return False
    if entry["prior"] == "absent":
        return True
    info = conversion_files.look(dir_fd, path.name, path)
    return (stat.S_IMODE(info.st_mode) == int(entry["prior_mode"])
            and (not _as_root() or (info.st_uid, info.st_gid) == (int(entry["prior_uid"]), int(entry["prior_gid"]))))


def _put_back(number: int, entry: dict[str, str]) -> None:
    """One begun file as it was, and no half-written copy of the backup's left beside it."""
    if entry["prior"] not in ("absent", "present"):
        return
    with _beside(entry["root"], entry["path"], make=entry["prior"] == "present") as (dir_fd, path):
        if dir_fd is None:
            return
        pending = conversion_files.pending_name(path.name)
        if conversion_files.look(dir_fd, pending, path.with_name(pending)) is not None:     # a planted link is refused
            safe_fs.unlink_at(dir_fd, pending)
            conversion_files.sync(dir_fd)
        if _as_before(dir_fd, path, entry):
            return
        if entry["prior"] == "absent":
            safe_fs.unlink_at(dir_fd, path.name)
            conversion_files.sync(dir_fd)
            return
        with open(_own_folder() / "prior" / str(number), "rb") as data:
            conversion_files.write(dir_fd, path.name, data, path, mode=int(entry["prior_mode"]),
                                   owner=_owner(int(entry["prior_uid"]), int(entry["prior_gid"])))


def give_back(journal: Journal) -> None:
    """Every file as it was before the restore, checked, and on a new machine this restore's seals gone. The staged
    files and the prior copies stay until `finish`."""
    try:
        entries = _load()
        if entries is not None:
            _unchanged_by_others(entries)
            for number, entry in enumerate(entries):
                _put_back(number, entry)
            for entry in entries:
                if entry["prior"] not in ("absent", "present"):
                    continue
                with _beside(entry["root"], entry["path"], make=False) as (dir_fd, path):
                    if not _as_before(dir_fd, path, entry):
                        raise Refused("mixed", f"{path} is not as it was before the restore, so the restore is not "
                                      "abandoned yet: run `sudo spoolwarden restore --abandon` again")
        if is_new_machine(journal):
            _unseal_new(journal)
    except OSError as exc:
        raise Refused("files", f"a file could not be given back: {exc}") from exc


def check_restored() -> None:
    """Before a restore is bound: no file is still, or again, as it was before. Nothing once `finish` took the state."""
    try:
        entries = _load()
        behind = []     # the files that are of the side from before
        for entry in entries or []:
            if entry["prior"] == "kept" or _never(entry["root"], entry["path"]):
                continue
            with _beside(entry["root"], entry["path"], make=False) as (dir_fd, path):
                found = _current(dir_fd, path)
            if not entry["prior"] or found != entry["sha256"] and found == entry.get("prior_sha256"):
                behind.append(str(path))
    except OSError as exc:
        raise Refused("files", f"a restored file could not be checked: {exc}") from exc
    if behind:
        raise Refused("mixed", f"not restored: {', '.join(behind)}. The restore is not finished: run `sudo spoolwarden "
                      "restore --abandon`, then restore again")


def undo(journal: Journal) -> None:
    """`give_back`, and nothing of the restore's files left."""
    give_back(journal)
    finish(journal)


def finish(journal: Journal) -> None:
    """The restore is bound or abandoned, and that was checked: the staged files and the prior versions go."""
    try:
        _clear()
    except OSError as exc:
        raise Refused("files", f"the copies of the restore could not be removed: {exc}") from exc


# ---------------------------------------------------------------- the new machine

def _cutover(journal: Journal) -> str:
    """The archive's cutover id, which names a folder and is written into seals: a UUID or nothing."""
    try:
        uuid.UUID(journal.archive_cutover_id)
    except ValueError as exc:
        raise Refused("archive", "the archive names no usable cutover id") from exc
    return journal.archive_cutover_id


def _sealed_stores() -> list[Path]:
    listing = _own_folder() / conversion_seals.JOURNAL
    return [Path(e.get("path")) for e in ET.parse(listing).getroot().findall("seal")] if listing.exists() else []


def _held(live: core.Source, stores: list[Path]) -> list[dict[str, str]]:
    """Every folder, file and link of the stores before they are archived, with owner, mode and content: the archive
    keeps no owner and no mode, and an abandon puts back exactly this."""
    held: list[dict[str, str]] = []
    todo = [store.with_name(store.name + suffix) for store in stores for suffix in ("", *conversion_freeze._SIDECARS)]
    while todo:
        path = todo.pop()
        if not os.path.isdir(path.parent):
            continue
        with conversion_files.folder(live, path.parent) as dfd:
            try:
                info = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            entry = {"path": str(path), "uid": str(info.st_uid), "gid": str(info.st_gid),
                     "mode": str(stat.S_IMODE(info.st_mode))}
            if stat.S_ISDIR(info.st_mode):
                with conversion_files.folder(live, path) as inner:
                    listing = safe_fs.reopen_dir(inner, path)
                    try:
                        todo += [path / name for name in os.listdir(listing) if not name.endswith(dm.SEAL_SUFFIX)]
                    finally:
                        os.close(listing)
                entry["kind"] = "folder"
            elif stat.S_ISLNK(info.st_mode):
                entry.update(kind="link", link=os.readlink(path.name, dir_fd=dfd))
            elif stat.S_ISREG(info.st_mode):
                with activation_archive._regular(dfd, path) as handle:
                    entry.update(kind="file", sha256=hashlib.file_digest(handle, "sha256").hexdigest())
            else:
                continue        # `move_sources` leaves it where it is
        held.append(entry)
    return held


def _give_back(live: core.Source, cutover: str) -> None:
    """Put back what `move_sources` took away, from the archive folder, as `_held` recorded it. Nothing that is there is
    written over."""
    recorded = ET.parse(_own_folder() / conversion_seals.JOURNAL).getroot().findall("held")
    archived = activation_archive.ARCHIVE / cutover / "files"
    for item in sorted(recorded, key=lambda e: Path(e.get("path")).parts):     # a folder before what is in it
        path, kind = Path(item.get("path")), item.get("kind")
        owner, mode = _owner(int(item.get("uid")), int(item.get("gid"))), int(item.get("mode"))
        with conversion_files.folder(live, path.parent) as dfd:
            try:
                info = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            foreign = Refused("foreign", f"{path} was changed during the restore, so the seals stay: move it aside, "
                              "then run this again")
            if kind == "folder":
                if info is None:
                    os.mkdir(path.name, 0o700, dir_fd=dfd)
                elif not stat.S_ISDIR(info.st_mode):
                    raise foreign
                with conversion_files.folder(live, path) as inner:
                    fd = safe_fs.reopen_dir(inner, path)
                    try:
                        if owner is not None:
                            os.fchown(fd, *owner)
                        os.fchmod(fd, mode)
                    finally:
                        os.close(fd)
            elif kind == "link":
                if info is None:
                    os.symlink(item.get("link"), path.name, dir_fd=dfd)
                    if owner is not None:
                        os.chown(path.name, *owner, dir_fd=dfd, follow_symlinks=False)
                elif not stat.S_ISLNK(info.st_mode) or os.readlink(path.name, dir_fd=dfd) != item.get("link"):
                    raise foreign
            elif info is not None:
                if not stat.S_ISREG(info.st_mode):
                    raise foreign
                with activation_archive._regular(dfd, path) as handle:
                    if hashlib.file_digest(handle, "sha256").hexdigest() != item.get("sha256"):
                        raise foreign
            else:
                copy = archived / path.relative_to(path.anchor)
                if not copy.is_file() or bio.sha256_file(copy) != item.get("sha256"):
                    raise Refused("files", f"{path} is not in the archive folder as it was, so the seals stay")
                with open(copy, "rb") as data:
                    conversion_files.write(dfd, path.name, data, path, mode=mode, owner=owner)
            conversion_files.sync(dfd)


def _seal_new(journal: Journal) -> None:
    """A seal beside every store that moved to PostgreSQL, then the install's empty stores into the archive folder, as
    an activation does (T07 5.1.5). The list, with what the stores hold, is written once, before the first seal."""
    live, cutover = core.Source.installed(), _cutover(journal)
    listing = _own_folder() / conversion_seals.JOURNAL
    if not listing.exists():
        root = ET.Element("seals", version="1")
        places = [path for _name, path in conversion_seals.places(live)]
        for path in places:
            ET.SubElement(root, "seal", path=str(path))
        for item in _held(live, places):
            ET.SubElement(root, "held", item)
        conversion_seals._write(listing, ET.tostring(root, encoding="utf-8", xml_declaration=True), 0o600)
    stores = _sealed_stores()
    foreign = [str(s) for s in stores if dm.is_sealed(s) and dm.read_seal(s) != cutover]
    if foreign:
        raise Refused("seal", "another installation's seal is beside: " + ", ".join(foreign))
    try:
        for store in stores:
            if not dm.is_sealed(store):
                conversion_seals._put(live, dm.seal_path(store), (cutover + "\n").encode("ascii"))
        # move_sources reads the cutover id and, beside `source.state`, the list of seals
        moving = SimpleNamespace(cutover_id=cutover, source=SimpleNamespace(state=_own_folder() / "state"))
        activation_archive.move_sources(live, moving)
    except conversion_freeze.FreezeRefused as exc:
        raise Refused("seal", str(exc)) from exc


def _unseal_new(journal: Journal) -> None:
    """Give the install its archived stores back, then remove this restore's seals. The archive folder stays, under a
    name of its own, so that a later try archives anew."""
    if not _sealed_stores():
        return
    cutover, live = _cutover(journal), core.Source.installed()
    _give_back(live, cutover)
    conversion_seals.remove(cutover, live)
    moved = activation_archive.ARCHIVE / cutover
    if moved.is_dir():
        os.replace(moved, moved.with_name(f"{cutover}.abandoned-{uuid.uuid4().hex[:8]}"))


def _admit_new(manifest: DumpManifest, state: dm.ModeState) -> None:
    """A clean install with Enterprise set up and no activation (install.sh --restore), and nothing of anyone's on it."""
    from ....apply import executor

    record = state.record
    if record is None or state.mode != dm.LEGACY_SPLIT or record.cutover_id:
        raise Refused("mode", "this restores onto a new installation with the Enterprise database set up and not yet "
                      "activated; nothing was changed")
    if manifest.mode != dm.ENTERPRISE_PG or not manifest.cutover_id:
        raise Refused("archive", "the archive is not of a Hub on PostgreSQL; nothing was changed")
    if dm.find_seals() or conversion_freeze.load_run() is not None or executor._fresh_census() is None:
        raise Refused("data", "this Hub holds data of its own, so the archive of another one is not restored over it; "
                      "nothing was changed")


def restore_new(connect: bound_run.Connect, dump_file: Path, manifest: DumpManifest, work_dir: Path, *,
                with_host_files: bool = False) -> list[str]:
    """`bound_run.start` for a new machine: the same steps to a proven scratch database, then the swap, the seals, the files
    and the first record of this installation. `bound_run.abandon` takes it back."""
    with dm.transition_lock():
        if restore_journal.load() is not None:
            raise Refused("journal", "a restore is unfinished: `restore --resume` or `restore --abandon`")
        state = dm.read_mode()
        _admit_new(manifest, state)
        bound_run._services_stopped()
        live = conninfo.load_config().dbname
        journal = Journal(manifest.sha256, str(manifest.cutover_id), state.record.mode, "", state.record.generation,
                          live, f"{live}_restore", f"{live}_before_restore", host_files=with_host_files)
        _cutover(journal)
        with contextlib.closing(connect(live, False)) as current:
            if current.execute("SELECT 1 FROM sw_meta.datastore_singleton LIMIT 1").fetchone() is not None:
                raise Refused("data", "this Hub's database is bound already; nothing was changed")
        with contextlib.closing(connect(bound_run._ADMIN_DB, True)) as admin:
            if journal.kept_db in swap.database_names(admin):
                raise Refused("databases", f"the database {journal.kept_db} of an earlier restore is still there: drop "
                              "it, then restore again")
            if journal.scratch_db in swap.database_names(admin):     # not ours: it would be dropped
                raise Refused("databases", f"there is already a database {journal.scratch_db}: rename or drop it, then "
                              "restore again")
            if with_host_files:
                prepare(journal, manifest, work_dir, with_host_files=True)
            else:
                prepare(journal, manifest, work_dir)
            journal = restore_journal.completed(journal)
            try:
                journal = restore_journal.intend(journal, "scratch-created")
                swap.create_scratch(admin, journal.scratch_db)
                with contextlib.closing(connect(journal.scratch_db, False)) as scratch:
                    swap.lock_down_scratch(scratch)
                    scratch.commit()
                    journal = restore_journal.completed(journal)
                    journal = restore_journal.intend(journal, "loaded")
                    restore_load.load(scratch, dump_file, manifest, work_dir)      # proves what it loaded
                    key_check.check_key_opens(scratch, manifest)
                    journal = restore_journal.completed(journal)
                    journal = restore_journal.intend(journal, "target-verified")
                    lines = [NEW_MACHINE_LINE, *target.make_inert(scratch, work_dir / "artifacts").lines()]
                    with scratch.transaction(), scratch.cursor() as cur:
                        db_verifier.verify_audit_chain(cur)
                        restore_load._as_owner(cur)     # as the superuser every policy reads as different
                        bound_live.raise_reader_counter(cur, 1, steps.ID_GAP)     # the source Hub's later numbers
                        rls_policies.check_rls_gate(scratch)        # privileges and row security as this release has them
                bound_run._notes().write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
                journal = restore_journal.completed(journal)
                bound_run._services_stopped()       # again, before the swap
            except BaseException:
                swap.abandon(admin, journal, bound=False)
                undo(journal)
                bound_run._forget()
                raise
            return _forward_new(connect, admin, journal)


def resume_new(connect: bound_run.Connect, archive_sha256: str | None = None) -> list[str]:
    """`bound_run.resume` for a new machine: its record has no cutover id that could be re-bound."""
    with dm.transition_lock():
        journal = bound_run._unfinished()
        bound_run._not_abandoning(journal)
        if not is_new_machine(journal):
            raise Refused("mode", "this restore did not begin on a new machine")
        restore_journal.recheck(journal, archive_sha256, dm.read_mode())
        if journal.phase in ("verified", "scratch-created", "loaded") or (journal.phase == "target-verified"
                                                                          and not journal.done):
            raise Refused("load", "the restore stopped while loading, and a load is never continued: `restore "
                          "--abandon`, then restore again")
        with contextlib.closing(connect(bound_run._ADMIN_DB, True)) as admin:
            if journal.phase not in ("swapped", "rebound") \
                    and restore_journal.swap_state(journal, swap.database_names(admin)) == "before":
                raise Refused("stale", "the restore stopped before the Hub's database was replaced, and the Hub may "
                              "have written to it since: `restore --abandon`, then restore again")
            return _forward_new(connect, admin, journal)


def _forward_new(connect: bound_run.Connect, admin, journal: Journal) -> list[str]:
    if not (journal.phase == "rebound" and journal.done):
        if journal.phase in ("target-verified", "rename-live", "rename-scratch"):
            bound_run._services_stopped()
            journal = swap.swap(admin, journal)
        if journal.phase == "swapped" and not journal.done:    # stopped between its two journal writes
            journal = restore_journal.completed(journal)
        swap.open_database(admin, journal.live_db)      # a stop may have left it closed, whatever the phase says
        bound_run._proven_swapped(admin, journal)
        apply(journal)
        journal = restore_journal.intend(journal, "rebound")
        _bind_new(connect, journal)
        journal = restore_journal.completed(journal)
    bound_run._proven_bound(journal)
    finish(journal)
    notes = bound_run._notes()
    lines = notes.read_text(encoding="utf-8").splitlines() if notes.exists() else []
    bound_run._forget()
    return lines + [f"The empty database of the install is kept as {journal.kept_db}."]


def _bind_new(connect: bound_run.Connect, journal: Journal) -> None:
    """The first record of this installation: ENTERPRISE_PG with the archive's cutover id, the row's generation, this
    cluster and a new epoch. The database is committed before the record, so a stop in between is repeated."""
    def plain(cutover: str) -> str:
        return str(cutover).replace("-", "")

    wanted = _cutover(journal)
    with contextlib.closing(connect(journal.live_db, False)) as conn:
        with conn.cursor() as cur:
            system, cutover, generation, found = datastore_rebind._read(cur)
            if plain(cutover) != plain(wanted):
                raise Refused("binding", "the restored database holds another cutover row; nothing was bound")
            dm.forget_cache()
            current = dm.read_mode().record
            if current is not None and current.mode == dm.ENTERPRISE_PG and plain(current.cutover_id) == plain(wanted):
                return
            if current is None or current.cutover_id or current.mode not in (dm.LEGACY_SPLIT, dm.RECOVERY_REQUIRED):
                raise Refused("binding", "the record changed meanwhile; nothing was bound")
            # Two above the dump's: the source Hub raised its own once more after the dump.
            steps = max(found + 2, current.epoch + 1) - found
            cur.execute("SELECT max(sw_meta.raise_datastore_epoch()) FROM pg_catalog.generate_series(1, %s)", (steps,))
            epoch = cur.fetchone()[0]
        conn.commit()
    bio.write_atomic(config.paths().etc / config.SPLIT_MARKER, b"split\n", _perm(_ETC, config.SPLIT_MARKER).mode)
    with dm.record_lock():
        dm.forget_cache()
        if dm.read_mode().record != current:
            raise Refused("binding", "the record changed meanwhile; nothing was bound")
        record = dm.transition(current, dm.ENTERPRISE_PG, cutover_id=wanted, database_name=journal.live_db,
                               system_identifier=system, epoch=epoch)
        dm.write_record(replace(record, generation=generation))


# ---------------------------------------------------------------- the database from before

def drop_kept(connect: bound_run.Connect, confirm: Callable[[str], bool]) -> str | None:
    """Drop the database kept from before a finished restore, and only when `confirm`, shown its name, says yes. The
    name is answered; None when there is none."""
    with dm.transition_lock():
        record = dm.read_mode().record
        if record is None or record.mode != dm.ENTERPRISE_PG:
            raise Refused("mode", "the old database is dropped only once the Hub runs on the restored one")
        name = f"{record.database_name}_before_restore"
        with contextlib.closing(connect(bound_run._ADMIN_DB, True)) as admin:
            if name not in swap.database_names(admin):
                return None
            if confirm(name) is not True:
                raise Refused("confirm", f"not confirmed: the database {name} is kept")
            swap.drop_kept(admin, record.database_name)
        return name
