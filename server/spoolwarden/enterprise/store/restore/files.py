"""What a database restore does outside the database (T08-2, plan DB-01-T08 5.2): the bootstrap and kept files of the
archive, the new machine, and the database kept from before.

The files are put back one by one, never by swapping a folder, and a seal is never written over or removed by them. The
caller holds the transition lock and has the services stopped. It calls `prepare` before the swap (nothing live
changes), `apply` after the swap and before the re-bind, `apply` also checking what it placed, `give_back` in an abandon
before the databases get their names back, `closing_lines` and then `finish` once bound or abandoned, before the journal
goes. What was changed or removed after a file was put in its place is newer and stays. `undo` is
`give_back` and `finish` in one, for a restore that stops before its swap. A certificate and its key are one item: placed, judged, kept and given back
together, and a working pair of the owner's is never written over. A version changed while the restore was held is kept
beside the file that replaces it, and so is a SQLite database with its log. Each may be called again after a stop: `prepare` starts its
folder anew; `apply` keeps a file's prior version, and says so on the disk, before it writes the file, and never takes
it a second time; `give_back` passes over what is back already; `finish` removes the state file first.

The archive (its member names included) is not trusted: it is verified as the file restore verifies it, no link is
followed on the way to a target, and owners and modes come from this program's tables."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import ssl
import stat
import tempfile
import urllib.parse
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
from . import bound_live, bound_run, marks, steps, swap, target
from . import verifier as db_verifier
from .journal import Journal, Refused

ARCHIVE = "archive.zip"            # in work_dir: the opened (decrypted) archive the dump came from
FOLDER = "restore-files"           # beside the journal, root only: staged files, prior versions and their state
STATE = "state.xml"                # in FOLDER: every file of the restore and how far it is
SKIPPED = "skipped.txt"            # in FOLDER: what `prepare` left out of the restore, said when it ends
MADE_MARKER = "made-split-marker"    # in FOLDER: the settings marker was not there before the bind
NO_LIST = "no-list"                   # in FOLDER: STATE is not written yet, or the folder is being removed
LOST_LIST = "lost-list"               # in FOLDER: what the owner is told at the end when the list was lost
CLOSING = "restore-closing.xml"    # beside the journal: the closing lines, kept until the journal goes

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
# what a file of the owner's own in the settings folder comes back with at most: only root writes there
_ETC_MOST = 0o644
_ETC_GROUPS = ("root", config.KIT_USER)    # the groups such a file may have; any other becomes root
_SETTINGS = ("config.xml", "config.json")    # written under the settings' save lock
_KEEP_LIVE = {(_STATE, "events/db-high.xml")}    # a high-water mark: one this host has is never lowered
HOST_CERT_FILES = ("cert.pem", "key.pem")        # host-bound certificate pair offered by --with-host-files (F48)
# every certificate and key the Hub loads together: its own, and the client pair of its health check
PAIRS = (HOST_CERT_FILES, ("enterprise/mtls_client.pem", "enterprise/mtls_client.key"))
_ASIDE = ".before-restore"           # the name beside a file of the version the restore replaced
_SQLITE = b"SQLite format 3\x00"     # how a SQLite database begins
_BELONGING = ("-wal", "-journal")    # beside a database: part of it, never listed or given back on their own
_SHARED = "-shm"                     # beside a database: an index SQLite builds again
_CERT_BLOCK = re.compile(rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)    # one of a chain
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


def _as_it_was(entry: dict[str, str]) -> perms.Perm:
    """What `entry` is written with: the program's tables, and for a file of the owner's own in the settings folder the
    group and mode the backup recorded, within `_ETC_GROUPS` and `_ETC_MOST`."""
    if "mode" not in entry:
        return _perm(entry["root"], entry["path"])
    group = entry["group"] if entry["group"] in _ETC_GROUPS else "root"
    return perms.Perm("root", group, int(entry["mode"]) & _ETC_MOST)


def _saving(entry: dict[str, str], path: Path):
    """The settings' save lock while `path` is written, for the settings files; nothing for any other file."""
    if entry["root"] == _ETC and entry["path"] in _SETTINGS:
        return config.editing(path.parent)
    return contextlib.nullcontext()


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


def _current(dir_fd: int | None, path: Path, then: str) -> str | None:
    """The digest of the live file; None when it is not there. A link, a second name or a folder is refused; `then` is
    what the owner does after moving a folder aside."""
    if dir_fd is not None:
        _no_folder(dir_fd, path, then)
    if dir_fd is None or conversion_files.look(dir_fd, path.name, path) is None:
        return None
    with conversion_files.read(dir_fd, path.name, path) as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _no_folder(dir_fd: int, path: Path, then: str) -> None:
    try:
        info = os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        raise Refused("files", f"there is a folder at {path}, where a file belongs: move it aside, then {then}")


def _shown(path: object) -> str:
    """A name as it can be printed: what is no text, or would move the cursor, is written as an escape."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in str(path))


def _packed(name: str) -> str:
    """A name for an XML list, which holds neither bytes that are no text nor most control characters."""
    return urllib.parse.quote(os.fsencode(name))


def _unpacked(packed: str) -> str:
    return os.fsdecode(urllib.parse.unquote_to_bytes(packed))


def _then(word: str) -> str:
    return f"run `sudo spoolwarden restore {word}`"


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


def note_lost_list(said: str) -> None:
    conversion_seals._write(_own_folder() / LOST_LIST, said.encode("utf-8"), 0o600)


def _load() -> list[dict[str, str]] | None:
    """The state of the files; None before `prepare` and after `finish`. A list that is gone while its files are there
    is lost, and refused as a damaged one."""
    path = _own_folder() / STATE
    try:
        return [dict(e.attrib) for e in ET.parse(path).getroot()]
    except FileNotFoundError:
        folder = _own_folder()
        if not (folder / NO_LIST).exists() and any(
                (folder / name).is_dir() and any((folder / name).iterdir()) for name in ("staged", "prior")):
            raise Refused("files", f"{path} is lost, so no file is changed") from None
        return None
    except (OSError, ET.ParseError) as exc:
        raise Refused("files", f"{path} cannot be read, so no file is changed") from exc


def _clear() -> None:
    folder = _own_folder()
    if not folder.exists():
        return
    (folder / NO_LIST).touch()      # first: a half-removed folder is read as none
    (folder / STATE).unlink(missing_ok=True)
    for name in ("staged", "prior"):
        if (folder / name).is_dir():
            shutil.rmtree(folder / name)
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
    if restore_journal.load() is not None and any(e["prior"] in ("absent", "present") for e in _load() or []):
        raise Refused("files", "files were changed by an unfinished restore: resume or abandon it")
    archive = work_dir / ARCHIVE
    try:
        found = verifier.verify(archive, with_host_files=with_host_files)
        if found.enterprise_db is None or found.enterprise_db.sha256 != manifest.sha256:
            raise Refused("archive", "the archive is not the one the database is restored from")
        _clear()
        forget_closing()
        folder = _own_folder()
        for made in (folder, folder / "staged", folder / "prior"):
            made.mkdir(mode=0o700)
        (folder / NO_LIST).touch()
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
                # refuses a link or a folder where the file goes; what was there: a later version is the owner's
                seen = _digest_at(item.root, item.path, "restore again") or ""
                entry = {"root": item.root, "path": item.path, "sha256": bio.sha256_file(staged), "prior": "",
                         "seen": seen}
                if item.root == _ETC and perms.lookup(f"{_TABLE_KEY[_ETC]}/{item.path}") is None:
                    entry.update(group=item.group, mode=str(item.mode))
                entries.append(entry)
        _leave_out_bad_pairs(entries)
        _save(entries)
        (folder / NO_LIST).unlink()
    except Refused:
        _clear()
        raise
    except (policy.BackupError, bio.SqliteError, ValueError, *bio.RESTORE_ERRORS) as exc:
        _clear()
        raise Refused("files", f"the files of the archive cannot be restored, so nothing is changed: {exc}") from exc


def _owner(uid: int, gid: int) -> tuple[int, int] | None:
    return (uid, gid) if _as_root() else None


def _is_pair(entry: dict[str, str]) -> bool:
    return entry["root"] == _ETC and any(entry["path"] in names for names in PAIRS)


def _pairs(entries: list[dict[str, str]]) -> list[dict[str, tuple[int, dict[str, str]]]]:
    """For each pair the restore holds both halves of: name -> (number, entry), the certificate first."""
    held = {e["path"]: (number, e) for number, e in enumerate(entries) if _is_pair(e)}
    return [{name: held[name] for name in names} for names in PAIRS if all(name in held for name in names)]


def _paired(entries: list[dict[str, str]]) -> set[int]:
    """The numbers of the files that go as one half of a pair."""
    return {number for pair in _pairs(entries) for number, _entry in pair.values()}


def _live_pair(names: tuple[str, ...] = HOST_CERT_FILES) -> tuple[Path, Path]:
    cert, key = (dict(policy.roots())[_ETC] / name for name in names)
    return cert, key


def _keep_prior(number: int, entry: dict[str, str], dir_fd: int, path: Path) -> None:
    """Note what was there before the restore, and keep a copy of it. The caller saves."""
    info = conversion_files.look(dir_fd, path.name, path)
    if info is None:
        entry["prior"] = "absent"
    elif (entry["root"], entry["path"]) in _KEEP_LIVE:
        entry["prior"] = "kept"
    else:
        with conversion_files.read(dir_fd, path.name, path) as handle:
            data = handle.read()
        conversion_seals._write(_own_folder() / "prior" / str(number), data, 0o600)
        entry.update(prior="present", prior_sha256=hashlib.sha256(data).hexdigest(), prior_uid=str(info.st_uid),
                     prior_gid=str(info.st_gid), prior_mode=str(info.st_mode & 0o7777))


def _place(number: int, entry: dict[str, str], dir_fd: int, path: Path) -> None:
    perm = _as_it_was(entry)
    with _saving(entry, path), open(_own_folder() / "staged" / str(number), "rb") as data:
        conversion_files.write(dir_fd, path.name, data, path, mode=perm.mode, owner=_owner(*perms.ids(perm)))


def _is_database(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(len(_SQLITE)) == _SQLITE
    except FileNotFoundError:
        return False


def _there(dir_fd: int, path: Path, name: str) -> bool:
    return conversion_files.look(dir_fd, name, path.with_name(name)) is not None     # a planted link is refused


def _free_tail(dir_fd: int, path: Path) -> str:
    """An ending under which neither the file nor a log of it replaces anything."""
    number, tail = 1, _ASIDE
    while any(_there(dir_fd, path, path.name + tail + suffix) for suffix in ("", *_BELONGING, _SHARED)):
        number += 1
        tail = f"{_ASIDE}-{number}"
    return tail


def _move_beside(dir_fd: int, path: Path, source: str, target: str) -> None:
    """One log or index under its other name; nothing when it is not there."""
    if _there(dir_fd, path, source):
        os.rename(source, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        conversion_files.sync(dir_fd)


def _set_aside(entries: list[dict[str, str]], number: int, dir_fd: int, path: Path) -> None:
    """Before a file is written over: a version changed while the restore was held, and a database with a log, are kept
    beside it. The log goes with them, as the database put there would be damaged by it."""
    entry = entries[number]
    found = _current(dir_fd, path, _then("--resume"))
    if found is None and entry.get("seen"):
        entry["gone"] = "yes"
    present = entry["prior"] == "present"
    changed = present and "seen" in entry and entry["prior_sha256"] not in (entry["seen"], entry["sha256"])
    logs: list[str] = []    # the endings of what SQLite keeps beside the database
    if not entry.get("parted") and (_is_database(_own_folder() / "staged" / str(number))
                                    or _is_database(_own_folder() / "prior" / str(number))):
        carried = {e["path"] for e in entries if e["root"] == entry["root"]}    # files of the backup, not logs
        logs = [suffix for suffix in (*_BELONGING, _SHARED)
                if entry["path"] + suffix not in carried and _there(dir_fd, path, path.name + suffix)]
    if changed or logs:
        if not entry.get("aside"):
            entry["aside"] = _free_tail(dir_fd, path)
            _save(entries)
        kept = path.name + entry["aside"]
        if present:
            with open(_own_folder() / "prior" / str(number), "rb") as data:
                conversion_files.write(dir_fd, kept, data, path.with_name(kept), mode=int(entry["prior_mode"]),
                                       owner=_owner(int(entry["prior_uid"]), int(entry["prior_gid"])))
        for suffix in logs:
            _move_beside(dir_fd, path, path.name + suffix, kept + suffix)
    entry["parted"] = "yes"     # from here a log beside the file is that of the file put there
    _save(entries)


def _written_since(dir_fd: int | None, path: Path, entry: dict[str, str]) -> bool:
    """Whether the database the restore put there has a log with content: it was written to since."""
    if dir_fd is None or not entry.get("parted") or not _is_database(path):
        return False
    for suffix in _BELONGING:
        info = conversion_files.look(dir_fd, path.name + suffix, path.with_name(path.name + suffix))
        if info is not None and info.st_size:
            return True
    return False


def _take_back(dir_fd: int | None, path: Path, entry: dict[str, str]) -> None:
    """Once the file is as it was before the restore, its log returns to it and the copy kept beside it goes."""
    if dir_fd is None or not entry.get("aside") or _current(dir_fd, path, _then("--abandon")) != entry.get("prior_sha256"):
        return
    kept = path.name + entry["aside"]
    left = False    # a log of its own stays aside, as another one is there by now
    for suffix in (_SHARED, *_BELONGING):
        if not _there(dir_fd, path, kept + suffix):
            continue
        if _there(dir_fd, path, path.name + suffix):
            left = True
        else:
            _move_beside(dir_fd, path, kept + suffix, path.name + suffix)
    if not left and _current(dir_fd, path.with_name(kept), _then("--abandon")) == entry.get("prior_sha256"):
        if entry["prior"] == "present":
            safe_fs.unlink_at(dir_fd, kept)
            conversion_files.sync(dir_fd)


def _pair_digests(names: tuple[str, ...], then: str) -> dict[str, str | None]:
    return {name: _digest_at(_ETC, name, then) for name in names}


def _not_ours(pair: dict[str, tuple[int, dict[str, str]]], found: dict[str, str | None], *, placed: str) -> bool:
    """Whether a half is something the restore neither put there nor found there. A half that is gone is the owner's
    doing only once the restore placed the pair."""
    gone = () if placed else (None,)
    return any(found[name] not in (e["sha256"], e.get("prior_sha256"), *gone) for name, (_, e) in pair.items())


def _apply_pair(entries: list[dict[str, str]]) -> None:
    """Both halves or none. A working pair that the owner put there stays; so does anything of the owner's that does not
    work, which the check after this names."""
    then = _then("--resume")
    for pair in _pairs(entries):
        if any(e["prior"] == "kept" for _, e in pair.values()) or all(
                e.get("placed") == "restored" for _, e in pair.values()):
            continue
        names = tuple(pair)
        with _beside(_ETC, names[0], make=True) as (dir_fd, cert):
            halves = [(number, entry, cert.with_name(Path(name).name)) for name, (number, entry) in pair.items()]
            for _, _, path in halves:
                _no_folder(dir_fd, path, then)
            if not all(entry["prior"] for _, entry, _ in halves):
                for number, entry, path in halves:
                    _keep_prior(number, entry, dir_fd, path)
                _save(entries)      # one write for both
            found = _pair_digests(names, then)
            theirs = (any(found[name] != (e.get("seen") or None) for name, (_, e) in pair.items())    # changed since
                      and any(found[name] != e["sha256"] for name, (_, e) in pair.items())    # it began, not the
                      and not _pair_fault(*_live_pair(names)))                                # backup's
            if theirs or _not_ours(pair, found, placed=""):
                for _, _, path in halves:
                    _drop_pending(dir_fd, path)
            else:
                for number, _entry, path in halves:
                    _set_aside(entries, number, dir_fd, path)
                    _place(number, _entry, dir_fd, path)
            for _, entry, _ in halves:
                entry["placed"] = "restored"
            _save(entries)


def apply(journal: Journal, *, bound: bool = False) -> None:
    """Put the staged files in place, each with its prior version kept, and note for each that it is in place. `bound`:
    the database's mark says so. On a new
    machine the stores are sealed and the empty ones archived first, so that no restored file is taken along. Nothing
    once the re-bind began: this had ended by then, and the Hub may have run on the restored files since. Either way
    `check_restored` then passes, or this refuses."""
    if journal.phase == "rebound" or bound:
        if not journal.done:      # done: it passed before the journal said so
            check_restored(bound=bound)
        return
    then = _then("--resume")
    try:
        entries = _load()
        if entries is None:
            raise Refused("files", "the files of this restore were not staged")
        if is_new_machine(journal):
            _seal_new(journal)
        paired = _paired(entries)
        for number, entry in enumerate(entries):
            target = dict(policy.roots())[entry["root"]] / entry["path"]
            if not entry["prior"] and any(dm.is_sealed(place) for place in dm._with_parents(target)):
                entry["prior"] = "kept"     # nothing is written beside or below a seal
                _save(entries)
            if _never(entry["root"], entry["path"]):     # staged by a release that still did: the live one stays
                _put_back(number, entry)
                _save(entries)
                continue
            if number in paired or entry["prior"] == "kept" or entry.get("placed") == "restored":
                continue
            with _beside(entry["root"], entry["path"], make=True) as (dir_fd, path):
                _no_folder(dir_fd, path, then)
                if not entry["prior"]:
                    _keep_prior(number, entry, dir_fd, path)
                    _save(entries)
                if entry["prior"] == "kept":
                    continue
                if _current(dir_fd, path, then) in (None, entry["sha256"], entry.get("prior_sha256")):
                    _set_aside(entries, number, dir_fd, path)
                    _place(number, entry, dir_fd, path)
                else:       # changed since its prior copy was taken: newer than both
                    _drop_pending(dir_fd, path)
                entry["placed"] = "restored"
                _save(entries)
        _apply_pair(entries)
        check_restored()
    except OSError as exc:
        raise Refused("files", f"a file could not be restored: {exc}") from exc


def _as_before(dir_fd: int | None, path: Path, entry: dict[str, str]) -> bool:
    """Whether a begun file is as it was before the restore: there or not, content, mode and, for root, owner."""
    if dir_fd is None:
        return entry["prior"] == "absent"
    if _current(dir_fd, path, _then("--abandon")) != entry.get("prior_sha256"):
        return False
    if entry["prior"] == "absent":
        return True
    info = conversion_files.look(dir_fd, path.name, path)
    return (stat.S_IMODE(info.st_mode) == int(entry["prior_mode"])
            and (not _as_root() or (info.st_uid, info.st_gid) == (int(entry["prior_uid"]), int(entry["prior_gid"]))))


def _drop_pending(dir_fd: int, path: Path) -> None:
    """No half-written copy of the backup's is left beside `path`."""
    pending = conversion_files.pending_name(path.name)
    if conversion_files.look(dir_fd, pending, path.with_name(pending)) is not None:     # a planted link is refused
        safe_fs.unlink_at(dir_fd, pending)
        conversion_files.sync(dir_fd)


def _restore_prior(number: int, entry: dict[str, str], dir_fd: int | None, path: Path) -> None:
    """The file as it was before the restore, and seen to be so."""
    if not _as_before(dir_fd, path, entry):
        with _saving(entry, path):
            if entry["prior"] == "absent":
                safe_fs.unlink_at(dir_fd, path.name)
                conversion_files.sync(dir_fd)
            else:
                with open(_own_folder() / "prior" / str(number), "rb") as data:
                    conversion_files.write(dir_fd, path.name, data, path, mode=int(entry["prior_mode"]),
                                           owner=_owner(int(entry["prior_uid"]), int(entry["prior_gid"])))
    if not _as_before(dir_fd, path, entry):
        raise Refused("mixed", f"{path} is not as it was before the restore, so the restore is not abandoned yet: run "
                      "`sudo spoolwarden restore --abandon` again")


def _put_back(number: int, entry: dict[str, str]) -> None:
    """One begun file as it was, noted as given back. A file changed or removed since it was put in its place, by the
    restore or by an abandon, is newer and stays."""
    if entry["prior"] not in ("absent", "present"):
        return
    placed = entry.get("placed", "")     # "restored", "given" (back, by an abandon) or neither yet
    with _beside(entry["root"], entry["path"], make=entry["prior"] == "present" and not placed) as (dir_fd, path):
        if dir_fd is not None:
            _drop_pending(dir_fd, path)
        if placed != "given":
            found = _current(dir_fd, path, _then("--abandon"))
            if placed:
                newer = found != entry["sha256"]
            else:       # a stop before the note: gone is put back, other content is not the restore's
                newer = found not in (None, entry["sha256"], entry.get("prior_sha256"))
            if not newer and not (found != entry.get("prior_sha256") and _written_since(dir_fd, path, entry)):
                _restore_prior(number, entry, dir_fd, path)
        _take_back(dir_fd, path, entry)
    entry["placed"] = "given"


def _put_back_pair(entries: list[dict[str, str]]) -> None:
    """Both halves as they were, or both left as they are because a half is the owner's."""
    then = _then("--abandon")
    for pair in _pairs(entries):
        if not all(e["prior"] in ("absent", "present") for _, e in pair.values()):
            continue
        names = tuple(pair)
        placed = {e.get("placed", "") for _, e in pair.values()}
        make = placed == {""} and any(e["prior"] == "present" for _, e in pair.values())
        with _beside(_ETC, names[0], make=make) as (dir_fd, cert):
            halves = [(number, entry, cert.with_name(Path(name).name)) for name, (number, entry) in pair.items()]
            if dir_fd is not None:
                for _, _, path in halves:
                    _drop_pending(dir_fd, path)
            if placed != {"given"} and not _not_ours(pair, _pair_digests(names, then), placed="".join(placed)):
                for number, entry, path in halves:
                    _restore_prior(number, entry, dir_fd, path)
            for _, entry, path in halves:
                _take_back(dir_fd, path, entry)
        for _, entry, _ in halves:
            entry["placed"] = "given"


def give_back(journal: Journal) -> None:
    """Every file as it was before the restore, unless it is newer, and on a new machine this restore's seals gone. The
    staged files and the prior copies stay until `finish`."""
    try:
        entries = _load() or []
        paired = _paired(entries)
        for number, entry in enumerate(entries):
            if number not in paired:
                _put_back(number, entry)
                _save(entries)
        _put_back_pair(entries)
        if entries:
            _save(entries)
        if is_new_machine(journal):
            if (_own_folder() / MADE_MARKER).exists():
                (config.paths().etc / config.SPLIT_MARKER).unlink(missing_ok=True)
            _unseal_new(journal)
    except OSError as exc:
        raise Refused("files", f"a file could not be given back: {exc}") from exc


def _digest_at(root: str, rel: str, then: str) -> str | None:
    with _beside(root, rel, make=False) as (dir_fd, path):
        return _current(dir_fd, path, then)


def _load_pair(cert: Path, key: Path) -> str:
    """Why this library does not take `cert` with `key`: "" when it does. Never prompts."""
    asked: list[bool] = []      # filled when the key wants a password

    def password() -> bytes:
        asked.append(True)
        return b""

    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password=password)
    except (OSError, ValueError) as exc:      # ssl.SSLError is an OSError
        return "ENCRYPTED" if asked else str(getattr(exc, "reason", None) or type(exc).__name__)
    return ""


def _fits_a_later_certificate(cert: Path, key: Path) -> bool:
    """Whether the key belongs to a certificate of the file that is not its first."""
    fd, name = tempfile.mkstemp(dir=_own_folder() if _own_folder().is_dir() else None, suffix=".pem")
    os.close(fd)
    one = Path(name)    # one certificate of the chain
    try:
        for block in _CERT_BLOCK.findall(cert.read_bytes())[1:]:
            one.write_bytes(block + b"\n")
            if not _load_pair(one, key):
                return True
        return False
    finally:
        one.unlink(missing_ok=True)


def _pair_fault(cert: Path, key: Path) -> str:
    """What is wrong with the certificate and its key, in words for the owner; "" when the Hub can use them."""
    missing = [str(path) for path in (cert, key) if not os.path.isfile(path)]
    if missing:
        return f"{' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} missing"
    why = _load_pair(cert, key)
    if not why:
        return ""
    if why == "ENCRYPTED":
        return f"the key {key} is encrypted with a password, which the Hub cannot enter"
    if "TOO_SMALL" in why or "TOO_WEAK" in why:
        return f"the certificate {cert} or its key {key} is too weak for this system's TLS library"
    if _fits_a_later_certificate(cert, key):
        return f"the certificate file {cert} does not start with the Hub's own certificate: put that one first"
    if why == "KEY_VALUES_MISMATCH":
        return f"the key {key} does not belong to the certificate {cert}"
    return f"the certificate {cert} and the key {key} cannot be loaded ({why})"


def _leave_out_bad_pairs(entries: list[dict[str, str]]) -> None:
    """A pair of the backup that the Hub could not use is not restored; the data is, and the owner is told."""
    lines: list[str] = []
    for pair in _pairs(entries):
        names = tuple(pair)
        cert, key = (_own_folder() / "staged" / str(pair[name][0]) for name in names)
        fault = _pair_fault(cert, key)
        if not fault:
            continue
        fault = fault.replace(str(cert), names[0]).replace(str(key), names[1])
        own = all(os.path.isfile(path) for path in _live_pair(names))
        lines.append(f"Warning: the certificate and key in the backup are not restored, because {fault}. This Hub "
                     + ("keeps its own pair." if own else "has no pair of its own and goes on without one from the "
                        "backup."))
        for _number, entry in pair.values():
            entry["prior"] = "kept"     # nothing of the restore or an abandon touches it
    if lines:
        conversion_seals._write(_own_folder() / SKIPPED, "\n".join(lines).encode("utf-8"), 0o600)


def _keep_beside(copies: dict[str, Path], suffix: str) -> list[str]:
    """The pair this side would have put in place, beside the one that stays, under names that replace nothing."""
    written: list[str] = []
    number = 1      # both halves get the same one
    base = dict(policy.roots())[_ETC]
    while True:
        tail = f".{suffix}" if number == 1 else f".{suffix}-{number}"
        places = {name: base / (name + tail) for name in copies}
        if all(not os.path.lexists(place) or place.is_file() and not place.is_symlink()
               and place.read_bytes() == copies[name].read_bytes() for name, place in places.items()):
            break
        number += 1
    with _beside(_ETC, next(iter(copies)), make=True) as (dir_fd, _path):
        for name, place in places.items():
            perm = _perm(_ETC, name)
            with open(copies[name], "rb") as data:
                conversion_files.write(dir_fd, place.name, data, place, mode=perm.mode, owner=_owner(*perms.ids(perm)))
            written.append(str(place))
    return written


def _judge_pairs(entries: list[dict[str, str]], *, abandoned: bool, keep: bool = False) -> list[str]:
    """Each pair the restore touched, judged as a pair: no line where it is the pair this side should have, a line for
    the owner when another working pair is there, or none at all; refused when what is there cannot be used. With `keep`,
    this side's pair is written beside the one that stays."""
    lines = (_judge_pair(pair, abandoned=abandoned, keep=keep) for pair in _pairs(entries))
    return [line for line in lines if line]


def _judge_pair(pair: dict[str, tuple[int, dict[str, str]]], *, abandoned: bool, keep: bool) -> str | None:
    if not any(e["prior"] in ("absent", "present") for _, e in pair.values()):
        return None
    word = "--abandon" if abandoned else "--resume"
    side = "prior_sha256" if abandoned else "sha256"     # the digest each file of this side has
    names = tuple(pair)
    found = _pair_digests(names, _then(word))
    if all(e["prior"] in ("absent", "present") and found[name] == e.get(side) for name, (_, e) in pair.items()):
        return None
    cert, key = _live_pair(names)
    wanted = "the pair from before the restore" if abandoned else "the backup's pair"
    if all(digest is None for digest in found.values()):
        return f"{cert} and {key} are removed: they stay removed."
    fault = _pair_fault(cert, key)
    folder = _own_folder() / ("prior" if abandoned else "staged")
    copies = {name: folder / str(number) for name, (number, _e) in pair.items()}
    if not all(path.is_file() for path in copies.values()):
        copies = {}
    if not fault:
        line = f"{cert} and {key} belong together but are not {wanted}: they are kept as they are."
        if keep and copies:
            line += f" {wanted[0].upper()}{wanted[1:]} is beside them: {', '.join(_keep_beside(copies, 'before-restore' if abandoned else 'from-backup'))}."
        return line
    where = (f" (copies of {wanted}: {copies[names[0]]} for the certificate, {copies[names[1]]} for the key)"
             if copies else "")
    raise Refused("mixed", f"{fault}, so the restore is not {'abandoned' if abandoned else 'finished'} yet: put a "
                  f"certificate and its own key at {cert} and {key}{where}, or remove both, then {_then(word)}")


def check_restored(*, bound: bool = False) -> None:
    """Every file was put in its place and the certificate pair can be used. Before the restore is bound a file not
    noted as restored refuses; once bound only the pair is asked. Nothing once `finish` took the state."""
    try:
        entries = _load() or []
        behind = [str(dict(policy.roots())[e["root"]] / e["path"]) for e in entries      # not of the restored side
                  if e["prior"] != "kept" and not _never(e["root"], e["path"]) and e.get("placed") != "restored"]
        if behind and not bound:
            raise Refused("mixed", f"not restored: {', '.join(behind)}. The restore is not finished: run `sudo "
                          "spoolwarden restore --abandon`, then restore again")
        _judge_pairs(entries, abandoned=False)
    except OSError as exc:
        raise Refused("files", f"a restored file could not be checked: {exc}") from exc


def _closing_path() -> Path:
    return restore_journal.path().parent / CLOSING


def forget_closing() -> None:
    """With the journal: the kept closing lines go."""
    _closing_path().unlink(missing_ok=True)


def closing_lines(journal: Journal, *, abandoned: bool) -> list[str]:
    """What the owner is told at the end, asked before `finish`: every file that is not what the resume (or the abandon)
    put in its place, and the certificate pair. Refused while the pair cannot be used. They are kept until the journal
    goes, so that a run after a stop says them too."""
    placed, side = ("given", "prior_sha256") if abandoned else ("restored", "sha256")
    then = _then("--abandon" if abandoned else "--resume")
    changed: list[str] = []
    removed: list[str] = []
    try:
        entries = _load()
        if entries is None:     # `finish` ran already
            return _kept_closing(abandoned)
        pairs = _judge_pairs(entries, abandoned=abandoned, keep=True)
        paired = _paired(entries)
        beside: list[str] = []      # the versions that were replaced and are kept
        brought: list[str] = []     # removed while the restore was held
        archived_away = _held_paths() if is_new_machine(journal) else set()    # this program took those itself
        for number, entry in enumerate(entries):
            target = dict(policy.roots())[entry["root"]] / entry["path"]
            if entry.get("aside"):
                kept = (target.with_name(target.name + entry["aside"] + suffix)
                        for suffix in ("", *_BELONGING, _SHARED))
                beside += [_shown(place) for place in kept if os.path.lexists(place)]
            if entry.get("gone") and not abandoned and str(target) not in archived_away:
                brought.append(_shown(target))
            if number in paired or entry.get("placed") != placed or _never(entry["root"], entry["path"]):
                continue
            found = _digest_at(entry["root"], entry["path"], then)
            if found != entry.get(side):
                (removed if found is None else changed).append(_shown(target))
        stores = _held_newer(journal) if abandoned and is_new_machine(journal) else []
        lines = list(pairs)
        skipped = _own_folder() / SKIPPED
        lost = _own_folder() / LOST_LIST
        if lost.is_file():
            lines.append(lost.read_text(encoding="utf-8"))
        if not abandoned and skipped.is_file():
            lines.append(skipped.read_text(encoding="utf-8"))
        if changed:
            lines.append(f"Changed after it was put in place, so kept as it is now: {', '.join(changed)}.")
        if removed:
            lines.append(f"Removed after it was put in place, so not brought back: {', '.join(removed)}.")
        if beside:
            lines.append(f"Replaced, and the version that was there is kept beside it: {', '.join(beside)}.")
        if brought:
            lines.append(f"Removed while the restore was held, and brought back from the backup: {', '.join(brought)}.")
        lines += stores
        conversion_seals._write(_closing_path(), json.dumps(
            {"abandoned": abandoned, "pairs": [list(pair) for pair in _pairs(entries)], "lines": lines}).encode("utf-8"),
            0o600)
    except OSError as exc:
        raise Refused("files", f"a file could not be checked: {exc}") from exc
    return lines


def _kept_closing(abandoned: bool) -> list[str]:
    """The closing lines of the run that removed the copies, and one more look at the pair."""
    try:
        kept = json.loads(_closing_path().read_bytes())
    except (FileNotFoundError, ValueError):
        return []
    if kept["abandoned"] != abandoned:
        return []
    lines = kept["lines"]
    for names in kept["pairs"]:
        live = _live_pair(tuple(names))
        fault = _pair_fault(*live) if any(os.path.lexists(path) for path in live) else ""
        if fault:
            lines = [*lines, f"Warning: {fault}: put a certificate and its own key there, or remove both."]
    return lines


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


def _held_paths() -> set[str]:
    """The files and folders of the stores as they were listed before they were archived."""
    listing = _own_folder() / conversion_seals.JOURNAL
    if not listing.exists():
        return set()
    return {_unpacked(e.get("path")) for e in ET.parse(listing).getroot().findall("held")}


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
        if not os.path.isdir(path.parent) or _part_of_a_database(path):
            continue
        with conversion_files.folder(live, path.parent) as dfd:
            try:
                info = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            entry = {"path": _packed(str(path)), "uid": str(info.st_uid), "gid": str(info.st_gid),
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
                entry.update(kind="link", link=_packed(os.readlink(path.name, dir_fd=dfd)))
            elif stat.S_ISREG(info.st_mode):
                with activation_archive._regular(dfd, path) as handle:
                    entry.update(kind="file", sha256=hashlib.file_digest(handle, "sha256").hexdigest())
            else:
                continue        # `move_sources` leaves it where it is
        held.append(entry)
    return held


def _part_of_a_database(path: Path) -> bool:
    """A write-ahead log, its index or a journal of a database that is there."""
    return any(path.name.endswith(suffix) and os.path.isfile(path.with_name(path.name.removesuffix(suffix)))
               for suffix in (*_BELONGING, _SHARED))


def _copies(cutover: str) -> list[tuple[str, str, Path]]:
    """(source, digest, place) of every copy the archive's list names, oldest first."""
    listing = activation_archive.ARCHIVE / cutover / activation_archive.FILES
    held: list[tuple[str, str, Path]] = []
    with contextlib.suppress(FileNotFoundError):
        for line in listing.read_text(encoding="ascii").splitlines():
            with contextlib.suppress(ValueError):      # a line half written at a stop: nothing of it was removed
                item = json.loads(line)
                if item.get("sha256"):
                    held.append((item.get("source"), item["sha256"], Path(item["archived"])))
    return held


def _whole(digest: str, copy: Path) -> bool:
    return copy.is_file() and bio.sha256_file(copy) == digest


def _archived(cutover: str, path: Path, digest: str | None = None) -> tuple[int, Path] | None:
    """(its line in the list, place) of the last copy of `path` that is as it was listed. Where the list names none and
    `digest` is given, the archive's own place for it with that content. None otherwise."""
    for number, (source, found, copy) in reversed(list(enumerate(_copies(cutover)))):
        if source == str(path) and _whole(found, copy):
            return number, copy
    place = activation_archive.ARCHIVE / cutover / "files" / path.relative_to(path.anchor)
    return (-1, place) if digest is not None and _whole(digest, place) else None


def _write_from(dfd: int, path: Path, copy: Path, mode: int, owner: tuple[int, int] | None) -> None:
    with open(copy, "rb") as data:
        conversion_files.write(dfd, path.name, data, path, mode=mode, owner=owner)


def _save_listing(root: ET.Element) -> None:
    conversion_seals._write(_own_folder() / conversion_seals.JOURNAL,
                            ET.tostring(root, encoding="utf-8", xml_declaration=True), 0o600)


def _give_back(live: core.Source, cutover: str) -> None:
    """Put back what `move_sources` took away, from the archive folder, and note each: every file in the last version
    that was archived, a database with the log that was archived with it. Nothing that is there is written over: a file
    with other content is newer, and the older one stays in the archive folder. What is noted is not looked at again. A
    file that neither its place nor the archive has is noted as gone."""
    root = ET.parse(_own_folder() / conversion_seals.JOURNAL).getroot()
    for item in sorted(root.findall("held"),
                       key=lambda e: Path(_unpacked(e.get("path"))).parts):     # a folder before its files
        if item.get("given"):
            continue
        path, kind = Path(_unpacked(item.get("path"))), item.get("kind")
        owner, mode = _owner(int(item.get("uid")), int(item.get("gid"))), int(item.get("mode"))
        if not os.path.isdir(path.parent) and kind == "file":
            if _archived(cutover, path, item.get("sha256")) is None:
                item.set("given", "gone")      # its folder went with it
                _save_listing(root)
                continue
            raise Refused("files", f"the folder {_shown(path.parent)} is gone, so {_shown(path.name)} cannot be given "
                          f"back: make the folder again (`sudo mkdir` with that path), then {_then('--abandon')}")
        with conversion_files.folder(live, path.parent) as dfd:
            try:
                info = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            foreign = Refused("foreign", f"{_shown(path)} was changed during the restore, so the seals stay: move it "
                              f"aside, then {_then('--abandon')}")
            given = "yes"      # or "gone"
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
                link = _unpacked(item.get("link"))
                if info is None:
                    os.symlink(link, path.name, dir_fd=dfd)
                    if owner is not None:
                        os.chown(path.name, *owner, dir_fd=dfd, follow_symlinks=False)
                elif not stat.S_ISLNK(info.st_mode) or os.readlink(path.name, dir_fd=dfd) != link:
                    raise foreign
            elif info is not None:
                if not stat.S_ISREG(info.st_mode):
                    raise foreign
            else:
                last = _archived(cutover, path, item.get("sha256"))
                if last is None:
                    given = "gone"
                else:
                    logs: list[str] = []    # the digests of the logs that go with this version
                    for suffix in _BELONGING:    # before the database, so that a stop in between does them again
                        beside = path.with_name(path.name + suffix)
                        part = _archived(cutover, beside)
                        # one listed before the database's copy is the log of an earlier version
                        if part is not None and part[0] > last[0]:
                            logs.append(bio.sha256_file(part[1]))
                            if not os.path.lexists(beside):
                                _write_from(dfd, beside, part[1], mode, owner)
                    item.set("given_sha256", bio.sha256_file(last[1]))
                    item.set("given_logs", " ".join(logs))
                    _write_from(dfd, path, last[1], mode, owner)
            conversion_files.sync(dfd)
        item.set("given", given)
        _save_listing(root)


def _other_copies(cutover: str, folder: str, items: list[ET.Element]) -> list[str]:
    """Where the versions of the given-back store files lie that were archived and are not the ones in place. `folder` is
    the archive folder's name of now."""
    had: dict[str, set[str]] = {}    # source -> the digests that need no naming
    for item in items:
        path = Path(_unpacked(item.get("path")))
        had[str(path)] = {item.get("given_sha256") or item.get("sha256")}
        for suffix in _BELONGING:
            had[str(path.with_name(path.name + suffix))] = set((item.get("given_logs") or "").split())
    found: list[str] = []
    for source, digest, copy in _copies(folder):
        if source not in had or digest in had[source]:
            continue
        place = activation_archive.ARCHIVE / folder / copy.relative_to(activation_archive.ARCHIVE / cutover)
        if _whole(digest, place) and not _whole(digest, Path(source)) and _shown(place) not in found:
            found.append(_shown(place))
    return found


def _held_newer(journal: Journal) -> list[str]:
    """The closing lines for store files that are no longer what an abandon gave back, and for other versions of them."""
    listing = _own_folder() / conversion_seals.JOURNAL
    if not listing.exists():
        return []
    root = ET.parse(listing).getroot()
    files = [item for item in root.findall("held") if item.get("kind") == "file" and item.get("given") != "gone"]
    gone = [_shown(_unpacked(item.get("path"))) for item in root.findall("held")
            if item.get("given") == "gone"]    # said by name, once
    lines = [f"Gone, and neither its place nor the archive has it, so not brought back: {', '.join(gone)}."] if gone else []
    differing: list[str] = []
    for item in files:
        path = Path(_unpacked(item.get("path")))
        wanted = item.get("given_sha256") or item.get("sha256")
        if item.get("given") == "yes" and (not path.is_file() or bio.sha256_file(path) != wanted):
            differing.append(_shown(path))
    folder = root.get("renamed") or _cutover(journal)
    others = _other_copies(_cutover(journal), folder, files)
    if differing:
        lines.append(f"Changed or removed after it was given back, so left as it is now: {', '.join(differing)}. What "
                     f"the restore had moved away is still in {activation_archive.ARCHIVE / folder}.")
    if others:
        lines.append(f"Other versions that were archived are kept at: {', '.join(others)}.")
    return lines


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
    name of its own, so that a later try archives anew; the name is noted before the rename."""
    if not _sealed_stores():
        return
    cutover, live = _cutover(journal), core.Source.installed()
    listing = _own_folder() / conversion_seals.JOURNAL
    _give_back(live, cutover)      # what is noted as given is passed over
    conversion_seals.remove(cutover, live)
    root = ET.parse(listing).getroot()
    if not root.get("renamed"):
        root.set("renamed", f"{cutover}.abandoned-{uuid.uuid4().hex[:8]}")
        _save_listing(root)
    moved = activation_archive.ARCHIVE / cutover
    if moved.is_dir():
        os.replace(moved, moved.with_name(root.get("renamed")))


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


def _ask_archive() -> None:
    """The activation archive's own question, before the database swap: its stores go there later."""
    live = core.Source.installed()
    seals = tuple({"path": str(path)} for _name, path in conversion_seals.places(live))
    try:
        activation_archive.check_archivable(live, seals, _own_folder() / "nothing")
    except conversion_freeze.FreezeRefused as exc:
        why = str(exc.__cause__) if exc.__cause__ else exc.message.split(", so nothing is activated")[0]
        raise Refused("archive", f"the Hub's own stores could not be archived, so nothing was changed: {why}") from exc


def restore_new(connect: bound_run.Connect, dump_file: Path, manifest: DumpManifest, work_dir: Path, *,
                with_host_files: bool = False) -> list[str]:
    """`bound_run.start` for a new machine: the same steps to a proven scratch database, then the swap, the seals, the files
    and the first record of this installation. `bound_run.abandon` takes it back."""
    from . import lost_key      # root's restore only: it loads the policy and MFA modules

    with dm.transition_lock():
        bound_run._none_unfinished()
        state = dm.read_mode()
        _admit_new(manifest, state)
        bound_run._services_stopped()
        _ask_archive()
        live = conninfo.load_config().dbname
        journal = Journal(manifest.sha256, str(manifest.cutover_id), state.record.mode, "", state.record.generation,
                          live, f"{live}_restore", f"{live}_before_restore", host_files=with_host_files,
                          restore_id=uuid.uuid4().hex)
        _cutover(journal)
        with contextlib.closing(connect(live, False)) as current:
            if current.execute("SELECT 1 FROM sw_meta.datastore_singleton LIMIT 1").fetchone() is not None:
                raise Refused("data", "this Hub's database is bound already; nothing was changed")
        with contextlib.closing(connect(bound_run._ADMIN_DB, True)) as admin:
            bound_run._no_kept(admin, journal)
            if journal.scratch_db in swap.database_names(admin):     # not ours: it would be dropped
                raise Refused("databases", f"there is already a database {journal.scratch_db}: rename or drop it, then "
                              "restore again")
            if with_host_files:
                prepare(journal, manifest, work_dir, with_host_files=True)
            else:
                prepare(journal, manifest, work_dir)
            journal = restore_journal.completed(journal)
            try:
                marks.put(admin, live, marks.Mark(journal.restore_id, marks.KEPT, marks.LOADED))
                journal = restore_journal.intend(journal, "scratch-created")
                swap.create_scratch(admin, journal.scratch_db, journal.restore_id)
                with contextlib.closing(connect(journal.scratch_db, False)) as scratch:
                    swap.lock_down_scratch(scratch)
                    scratch.commit()
                    journal = restore_journal.completed(journal)
                    journal = restore_journal.intend(journal, "loaded")
                    restore_load.load(scratch, dump_file, manifest, work_dir)      # proves what it loaded
                    key_check.check_key_opens(scratch, manifest)
                    journal = restore_journal.completed(journal)
                    journal = restore_journal.intend(journal, "target-verified")
                    found = scratch.execute("SELECT epoch FROM sw_meta.datastore_singleton").fetchone()
                    journal = replace(journal, target_epoch=found[0] if found else -1)
                    scratch.commit()    # else what follows is savepoints of the reading's transaction, never committed
                    lines = [NEW_MACHINE_LINE,
                             *target.make_inert(scratch, work_dir / "artifacts", new_machine=True).lines()]
                    with scratch.transaction(), scratch.cursor() as cur:
                        db_verifier.verify_audit_chain(cur)
                        lines += lost_key.codes_lost(cur)     # as the superuser: every account
                        restore_load._as_owner(cur)     # as the superuser every policy reads as different
                        bound_live.raise_reader_counter(cur, 1, steps.ID_GAP)     # the source Hub's later numbers
                        rls_policies.check_rls_gate(scratch)        # privileges and row security as this release has them
                bound_run._notes().write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
                marks.put(admin, journal.scratch_db, marks.Mark(journal.restore_id, marks.SCRATCH, marks.LOADED))
                journal = restore_journal.completed(journal)
                bound_run._services_stopped()       # again, before the swap
            except BaseException:
                swap.abandon(admin, journal, bound=False)
                marks.put(admin, live, None)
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
    restore_journal.hold(journal)       # on the disk before the first rename (D617)
    if not (journal.phase == "rebound" and journal.done):
        if journal.phase in ("target-verified", "rename-live", "rename-scratch"):
            journal = swap.swap(admin, journal)
        if journal.phase == "swapped" and not journal.done:    # stopped between its two journal writes
            journal = restore_journal.completed(journal)
        swap.open_database(admin, journal.live_db)      # a stop may have left it closed, whatever the phase says
        bound = marks.is_bound(admin, journal.live_db, journal.restore_id)
        if not bound:
            bound_run._proven_swapped(admin, journal)
        apply(journal, bound=bound)
        journal = restore_journal.intend(journal, "rebound")
        if bound:
            bound_run._record_bound(connect, journal)
        else:       # the mark does not say bound, so it is bound, whatever the record says (D739)
            _bind_new(connect, journal)
        bound_live.fence(connect, journal.live_db, new_machine=True)    # as on the same Hub: a new admission epoch and the recovery hold
        journal = restore_journal.completed(journal)
    bound_run._proven_bound(journal, admin)
    newer = closing_lines(journal, abandoned=False)
    finish(journal)
    notes = bound_run._notes()
    lines = notes.read_text(encoding="utf-8").splitlines() if notes.exists() else []
    restore_journal.release(dm.ENTERPRISE_PG)       # every check has passed
    from ....plugins.print_management import service as print_management

    unapproved = print_management.approve_restored()    # the settings are read from the restored database
    marks.put(admin, journal.live_db, marks.Mark(journal.restore_id, marks.LIVE, marks.DONE))
    bound_run._forget()
    from . import lost_key      # root's restore only: it loads the policy and MFA modules

    lost_key.log_codes_lost(lines)
    return lines + newer + ([unapproved] if unapproved else []) + [
        f"The empty database of the install is kept as {journal.kept_db}."]


def _bind_new(connect: bound_run.Connect, journal: Journal) -> None:
    """The first record of this installation: the archive's cutover id, the row's generation, this cluster and a new
    epoch, still held in RECOVERY_REQUIRED. The database is marked bound in the transaction that raises its epoch; a stop
    before the record is written is taken up from the mark."""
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
            named = current is not None and current.cutover_id and plain(current.cutover_id) == plain(wanted)
            if current is None or current.cutover_id and not named \
                    or current.mode not in (dm.LEGACY_SPLIT, dm.RECOVERY_REQUIRED):
                raise Refused("binding", "the record changed meanwhile; nothing was bound")
            # Two above the dump's: the source Hub raised its own once more after the dump.
            steps = max(found + 2, (current.epoch or 0) + 1) - found
            cur.execute("SELECT max(sw_meta.raise_datastore_epoch()) FROM pg_catalog.generate_series(1, %s)", (steps,))
            epoch = cur.fetchone()[0]
            # before the commit that marks the database bound, so that a stop after it finds this done
            if not os.path.lexists(config.paths().etc / config.SPLIT_MARKER) and _own_folder().is_dir():
                conversion_seals._write(_own_folder() / MADE_MARKER, b"", 0o600)    # an abandon takes it away again
            bio.write_atomic(config.paths().etc / config.SPLIT_MARKER, b"split\n",
                             _perm(_ETC, config.SPLIT_MARKER).mode)
            cur.execute(marks.statement(journal.live_db, marks.Mark(journal.restore_id, marks.LIVE, marks.BOUND)))
        conn.commit()
    with dm.record_lock():
        dm.forget_cache()
        if dm.read_mode().record != current:
            raise Refused("binding", "the record changed meanwhile; nothing was bound")
        record = dm.transition(current, dm.RECOVERY_REQUIRED, cutover_id=wanted, database_name=journal.live_db,
                               system_identifier=system, epoch=epoch, reason=dm.RESTORE_INTERRUPTED,
                               earlier_mode=journal.start_mode)
        dm.write_record(replace(record, generation=generation))


# ---------------------------------------------------------------- the database from before

def drop_kept(connect: bound_run.Connect, confirm: Callable[[str], bool]) -> str | None:
    """Drop the database kept from before a finished restore, and only when `confirm`, shown its name, says yes. The
    name is answered; None when there is none."""
    with dm.transition_lock():
        record = dm.read_mode().record
        # on its files only a switch on asks for this: the marks alone then prove what is dropped (swap.drop_kept)
        if record is None or record.mode not in (dm.ENTERPRISE_PG, *dm.FILE_MODES):
            raise Refused("mode", "the old database is dropped only once the Hub runs on the restored one")
        live = conninfo.load_config().dbname if record.mode in dm.FILE_MODES else record.database_name
        name = f"{live}_before_restore"
        with contextlib.closing(connect(bound_run._ADMIN_DB, True)) as admin:
            if name not in swap.database_names(admin):
                return None
            if confirm(name) is not True:
                raise Refused("confirm", f"not confirmed: the database {name} is kept")
            swap.drop_kept(admin, live)
        return name
