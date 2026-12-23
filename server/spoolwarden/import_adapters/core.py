"""The shapes every import adapter uses (T03-9, T06-1).

An adapter only reads its source and yields `Row` and `Refused`. It never writes, creates a folder, takes a lock or
reads the clock, and two runs over the same source yield the same rows in the same order. The preflight and the half-done
check read the live folders, inside `anchored` (F47): no link is followed there. The conversion gives it the
copies taken with every writer stopped (T06 5.1, phases 2 to 4), never a live folder; the loader also compares the folders
before and after the whole import (`unchanged`). A source that is not there yields nothing. A record that cannot be imported is a `Refused` with its
place and a fixed reason: never dropped silently, never repaired, and neither holds a stored value or a secret."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO

from .. import config, safe_fs

SECRET_COLUMN = "secret"            # plaintext in a row of ops.sealed_secret; the loader seals it
MAX_FILE = 512 * 1024 * 1024        # no source file read here is larger
LINK_FOLDER = "a link instead of a folder"     # why a live folder's name is refused (F47): a link to a folder
LINK_FILE = "a link is not read"                # a link to a file, or to nothing
SECOND_NAME = "a file with a second name is not read"     # a hard link
OUTSIDE = "a name outside the source folders is not read"   # why such a name is refused
SCRATCH = "spoolwarden-read-"   # name prefix of the folder that holds a database's copy while it is read
DISK_TMP = Path("/var/tmp")     # on disk, unlike /tmp: takes the copy when the backups folder cannot
_TRIES = 3                      # opens of a file the Hub replaces between check and open; scratch folders made
_ROOTS: ContextVar[tuple[Path, ...]] = ContextVar("source_roots", default=())    # set by `anchored`, deepest first
_BACKUPS: ContextVar[Path | None] = ContextVar("source_backups", default=None)     # set by `anchored`: for the copies
_FOLDERS: ContextVar[dict[str, int] | None] = ContextVar("folders", default=None)     # `folders_kept`: name -> descriptor
_KEPT = 16                          # how many of them at most


@dataclass(frozen=True)
class Source:
    """Where the stores to import are."""
    etc: Path                       # settings folder
    state: Path                     # the Hub's state folder
    web: Path                       # the web unit's state folder
    inventory: Path                 # the native inventory's folder
    backups: Path | None = None     # where the follow queues lie; None: the installed place
    # the SIEM targets the policy configures (enterprise.siem.config._active_targets); None: rows for every target
    siem_targets: tuple[str, ...] | None = None

    @classmethod
    def installed(cls) -> "Source":
        paths = config.paths()
        return cls(paths.etc, paths.state, paths.web, Path("/var/lib/spoolwarden-inventory"), paths.backups)


@dataclass(frozen=True)
class Row:
    """One row for one table. `values` holds the key columns too; columns the database fills itself are left out."""
    table: str                      # "schema.table"
    key: tuple                      # what makes the row unique within the table
    values: dict                    # column -> None, bool, int, float, Decimal, str, bytes, datetime, dict or list

    def __repr__(self) -> str:      # values may hold secrets
        return f"Row({self.table}, {self.key!r})"


@dataclass(frozen=True)
class Refused:
    """A record that is not imported, for the import report."""
    code: str                       # store code
    place: str                      # file name and record id, never contents
    reason: str                     # fixed wording
    stops: bool = False             # the conversion must not go on: the Hub could replace what was not imported


@dataclass(frozen=True)
class Adapter:
    codes: tuple[str, ...]          # the store codes it reads
    version: int                    # raised whenever the rows it yields for the same source change
    tables: tuple[str, ...]         # targets, parents before children
    read: Callable[[Source], Iterator[Row | Refused]]     # the rows of one source
    control: tuple[str, ...] = ()   # tables of these whose seeded rows --abandon must keep


# the refusal of a damaged XML form beside a sound JSON form
TORN = "the XML form is damaged: the JSON form beside it was imported, as the program reads it"


class SourceChanged(Exception):
    """A source folder was written while it was being read: nothing of this run can be used."""


def _content(path: str, info: os.stat_result) -> str:
    """The digest of a regular file's bytes; of a link, its target; "" for anything else."""
    if stat.S_ISLNK(info.st_mode):
        return os.readlink(path)
    if not stat.S_ISREG(info.st_mode):
        return ""
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def fingerprint(source: "Source | None") -> str:
    """Name, size, write time, file number and content digest of everything under the source folders."""
    out = hashlib.sha256()
    roots = [] if source is None else [source.etc, source.state, source.web, source.inventory,
                                       source.backups or config.paths().backups]     # where the follow queues lie
    for root in roots:
        for folder, folders, files in os.walk(root):
            folders.sort()
            for name in sorted(files + folders):
                path = os.path.join(folder, name)
                try:
                    info = os.lstat(path)
                    # a folder's own time moves with what is listed below
                    seen = "folder" if name in folders else (
                        f"{info.st_size} {info.st_mtime_ns} {info.st_ino} {_content(path, info)}")
                except OSError:
                    seen = "gone"
                out.update(f"{path}\0{seen}\n".encode("utf-8", "surrogateescape"))
    return out.hexdigest()


@contextmanager
def unchanged(source: "Source | None") -> Iterator[None]:
    """SourceChanged when anything under the source folders differs after the block. The loader wraps the whole
    import in this, once."""
    before = fingerprint(source)
    yield
    if fingerprint(source) != before:
        raise SourceChanged("a source changed while it was read")


class Unreadable(Exception):
    """A source file that is there and cannot be used; the text is a fixed reason."""


class Linked(Unreadable):
    """A link, or a file with a second name, met in a live folder; `path` is its name."""

    def __init__(self, reason: str, path: str) -> None:
        super().__init__(reason)
        self.path = path            # the name that was refused


class CopyFailed(Exception):
    """The private copy of a database could not be made. Not Unreadable or OSError: no adapter may take it for a
    damaged record."""

    def __init__(self, path: Path, folder: Path, error: OSError) -> None:
        super().__init__(f"The copy of {path} made for reading could not be written in {folder} ({error.strerror})")
        full = error.errno in (errno.ENOSPC, errno.EDQUOT)      # the disk, not the store, is what is wrong
        self.advice = (f"free space on the disk that holds {folder}" if full else f"correct {folder}") + (
            ", then check again")


# ---- reading live folders (F47): inside `anchored` every name below a source folder is reached from that folder with
# safe_fs, one part at a time; outside it (the copies of a conversion, Windows) the plain path operations are used

@lru_cache(maxsize=8)
def _deepest_first(roots: tuple[Path, ...]) -> tuple[Path, ...]:
    """The source folders, the deepest first. Kept: every look at a file asks again (D654)."""
    return tuple(sorted({Path(os.path.abspath(r)) for r in roots}, key=lambda r: -len(r.parts)))


@contextmanager
def anchored(source: Source) -> Iterator[None]:
    """Follow no link below the folders of `source` while the block runs. Anything but a Source (a test's stand-in
    with no folders) leaves the block as it is."""
    if not isinstance(source, Source):
        yield
        return
    backups = source.backups or config.paths().backups
    roots = (source.etc, source.state, source.web, source.inventory, source.inventory.parent, backups)
    token = _ROOTS.set(_deepest_first(roots))
    kept = _BACKUPS.set(Path(backups))
    try:
        yield
    finally:
        _BACKUPS.reset(kept)
        _ROOTS.reset(token)


def _root_of(path: Path) -> Path | None:
    """The source folder `path` is reached from; None when it is read by its path (not anchored). Anchored:
    Unreadable for a path below none of the source folders."""
    roots = _ROOTS.get()
    if not roots or not safe_fs.supported():
        return None
    text = os.path.abspath(path)        # compared as text: a Path's `parents` cost more than the read (D654)
    for root in roots:
        top = str(root)
        if text == top or text.startswith(top.rstrip(os.sep) + os.sep):
            return root
    raise Unreadable(f"{path}: {OUTSIDE}")


def _unreadable(error: OSError, otherwise: str) -> Unreadable:
    """What a failed anchored step says: a link and a second name by name, anything else in the caller's words."""
    if isinstance(error, safe_fs.Refused):
        where = str(error.filename)
        if os.path.islink(where):
            return Linked(LINK_FOLDER if os.path.isdir(where) else LINK_FILE, where)
        if error.errno == errno.EMLINK:
            return Linked(SECOND_NAME, where)
        if error.errno == errno.EINVAL:
            return Unreadable("not a regular file")
    return Unreadable(otherwise)


@contextmanager
def _held(root: Path, folder: Path) -> Iterator[int]:
    """A descriptor of `folder`, walked from `root`."""
    kept, name = _FOLDERS.get(), os.path.abspath(folder)
    fd = None if kept is None else kept.get(name)
    if fd is None:
        fd = safe_fs.open_dir(root, *filter(None, name[len(str(root)):].split(os.sep)))
        if kept is not None:
            if len(kept) >= _KEPT:                  # the oldest one: its folder has been read
                os.close(kept.pop(next(iter(kept))))
            kept[name] = fd
    try:
        yield fd
    finally:
        if kept is None:
            os.close(fd)


@contextmanager
def folders_kept() -> Iterator[None]:
    """For a look that changes nothing (the Hub's Checks, D654): a folder walked and checked once is read again through
    the same descriptor, not walked from its source folder for every file."""
    kept: dict[str, int] = {}
    token = _FOLDERS.set(kept)
    try:
        yield
    finally:
        _FOLDERS.reset(token)
        for fd in kept.values():
            os.close(fd)


@contextmanager
def held(folder: Path) -> Iterator[int]:
    """A search descriptor of the anchored folder `folder`, walked from its source folder. OSError when it is not one."""
    with _held(_root_of(folder), folder) as fd:
        yield fd


def open_binary(path: Path) -> BinaryIO:
    """The file open for reading, a link not followed. Anchored: Unreadable for anything but a plain file."""
    root = _root_of(path)
    if root is None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        return os.fdopen(os.open(path, flags), "rb")
    for left in reversed(range(_TRIES)):
        try:
            with _held(root, path.parent) as folder:
                return os.fdopen(safe_fs.open_file(folder, path.name, os.O_RDONLY, where=os.path.abspath(path)), "rb")
        except FileNotFoundError:
            raise
        except OSError as e:
            # ELOOP for a name that is no link: it was replaced while it was opened, as the running Hub does
            replaced = isinstance(e, safe_fs.Refused) and e.errno == errno.ELOOP and not os.path.islink(e.filename)
            if not (replaced and left):
                raise _unreadable(e, "cannot be opened") from None


def lstat(path: Path) -> os.stat_result | None:
    """lstat of `path`; None when it is not there. Anchored: Linked when a folder on the way is a link."""
    root = _root_of(path)
    try:
        if root is None or Path(os.path.abspath(path)) == root:
            return os.lstat(path)
        with _held(root, path.parent) as folder:
            return os.stat(path.name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except safe_fs.Refused as e:
        raise _unreadable(e, "cannot be opened") from None


def exists(path: Path) -> bool:
    return lstat(path) is not None


def is_link(path: Path) -> bool:
    info = lstat(path)
    return info is not None and stat.S_ISLNK(info.st_mode)


def is_dir(path: Path) -> bool:
    """A folder itself, not a link to one."""
    info = lstat(path)
    return info is not None and stat.S_ISDIR(info.st_mode)


def is_file(path: Path) -> bool:
    """A regular file itself, not a link to one."""
    info = lstat(path)
    return info is not None and stat.S_ISREG(info.st_mode)


def mtime(path: Path) -> float:
    info = lstat(path)
    if info is None:
        raise FileNotFoundError(errno.ENOENT, "No such file", str(path))
    return info.st_mtime


def journal_beside(path: Path, suffixes: tuple[str, ...]) -> bool:
    """Whether a journal with content stands beside the database `path`. Anchored: Linked for a link in its place."""
    for suffix in suffixes:
        side = path.with_name(path.name + suffix)
        info = lstat(side)
        if info is None:
            continue
        if stat.S_ISLNK(info.st_mode) and _root_of(side) is not None:
            raise Linked(LINK_FILE, str(side))
        if info.st_size:
            return True
    return False


def _folder_lock(folder: Path, *, wait: bool) -> int | None:
    """A descriptor that holds the lock of this user's scratch folder `folder`, or None."""
    import fcntl
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        if os.fstat(fd).st_uid == os.geteuid():
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def _sweep(parent: Path) -> None:
    """Remove the copies a killed run left in `parent`: this user's, and locked by no one."""
    try:
        names = os.listdir(parent)
    except OSError:
        return
    for name in names:
        if name.startswith(SCRATCH) and (fd := _folder_lock(parent / name, wait=False)) is not None:
            shutil.rmtree(parent / name, ignore_errors=True)
            os.close(fd)


@contextmanager
def scratch(path: Path, backups: Path | None = None) -> Iterator[Path]:
    """A locked private folder for the copy of `path`, where backups put theirs, never a folder in memory.
    CopyFailed when `_TRIES` new folders could not be locked: the disk gives them another owner or has no locks."""
    backups = backups or _BACKUPS.get()
    # os.path: False, not PermissionError, below a folder that is closed to this user
    usable = backups is not None and os.path.isdir(backups) and os.access(backups, os.W_OK | os.X_OK)
    parent = backups if usable else DISK_TMP
    _sweep(parent)
    for _ in range(_TRIES):
        try:
            folder = Path(tempfile.mkdtemp(prefix=SCRATCH, dir=parent))
        except OSError as e:
            raise CopyFailed(path, parent, e) from None
        fd = _folder_lock(folder, wait=True)
        if fd is not None:
            if folder.is_dir():
                break
            os.close(fd)                    # a sweep took it before it was locked
        with suppress(OSError):
            os.rmdir(folder)
    else:
        raise CopyFailed(path, parent, OSError(errno.ENOLCK, "a new folder there cannot be locked as this user's own"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        os.close(fd)


class _Reading:
    """A source being copied: a read error is the source's, not the copy's."""

    def __init__(self, handle: BinaryIO, path: Path) -> None:
        self.handle = handle        # the source, open for reading
        self.path = path            # its name, for the refusal

    def read(self, size: int = -1) -> bytes:
        try:
            return self.handle.read(size)
        except OSError as e:
            raise Unreadable(f"{self.path} could not be read ({e.strerror})") from None


@contextmanager
def database_file(path: Path) -> Iterator[Path]:
    """The path to give SQLite, which opens by name. Anchored: a private copy of the bytes read without following a
    link, removed afterwards."""
    if _root_of(path) is None:
        yield path.resolve()
        return
    with scratch(path) as folder, open_binary(path) as source:
        copy = folder / path.name
        try:
            with open(copy, "xb") as out:
                shutil.copyfileobj(_Reading(source, path), out)
        except OSError as e:
            raise CopyFailed(path, folder.parent, e) from None
        yield copy


def tree(top: Path, skip: str | None = None) -> Iterator[tuple[Path, os.stat_result]]:
    """(path, lstat) of `top` when it is a file, else of every name below it that is not a folder; no link below it is
    entered, the folder `skip` neither, and a name gone meanwhile is left out. OSError when a folder cannot be listed;
    anchored, Linked when a link stands in place of a folder."""
    first = lstat(top)
    if first is None:
        return
    if stat.S_ISREG(first.st_mode):
        yield top, first
        return
    pending = [top]
    while pending:
        folder = pending.pop()
        root = _root_of(folder)
        found: list[tuple[Path, os.stat_result]] = []
        try:
            if root is None:
                for name in os.listdir(folder):
                    try:
                        found.append((folder / name, os.lstat(folder / name)))
                    except FileNotFoundError:
                        continue
            else:
                with _held(root, folder) as held:
                    fd = safe_fs.reopen_dir(held, folder)
                    try:
                        for name in os.listdir(fd):
                            try:
                                found.append((folder / name, os.stat(name, dir_fd=fd, follow_symlinks=False)))
                            except FileNotFoundError:
                                continue
                    finally:
                        os.close(fd)
        except FileNotFoundError:
            continue
        except safe_fs.Refused as e:
            refused = _unreadable(e, "cannot be listed")
            if isinstance(refused, Linked):
                raise refused from None
            raise
        except NotADirectoryError:
            continue
        for path, info in found:
            if not stat.S_ISDIR(info.st_mode):
                yield path, info
            elif skip is None or os.path.abspath(path) != skip:
                pending.append(path)


def read_bytes(path: Path, cap: int = MAX_FILE) -> bytes | None:
    """The bytes of a regular file, links not followed; None when it is not there."""
    if _root_of(path) is not None:
        try:
            handle = open_binary(path)
        except FileNotFoundError:
            return None
        with handle:        # no buffer of `cap` bytes is made for a small file
            size = min(cap, os.fstat(handle.fileno()).st_size)
            data = handle.read(size + 1)
            if len(data) > size:                # it grew since
                data += handle.read(cap + 1 - len(data))
        if len(data) > cap:
            raise Unreadable("too large")
        return data
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return None
    except OSError:
        raise Unreadable("cannot be opened") from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode) or path.is_symlink():
            raise Unreadable("not a regular file")
        data = handle.read(cap + 1)
    if len(data) > cap:
        raise Unreadable("too large")
    return data


def read_json(path: Path, cap: int = MAX_FILE):
    """The parsed JSON file, or None when it is not there."""
    data = read_bytes(path, cap)
    if data is None:
        return None
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Unreadable("not valid JSON") from None


def entries(folder: Path) -> list[Path]:
    """The names in `folder`, sorted; empty when it is not there. A link in its place is refused."""
    root = _root_of(folder)
    if root is not None:
        try:
            with _held(root, folder) as held:
                fd = safe_fs.reopen_dir(held, folder)
                try:
                    return [folder / name for name in sorted(os.listdir(fd))]
                finally:
                    os.close(fd)
        except FileNotFoundError:
            return []
        except OSError as e:
            raise _unreadable(e, "cannot be listed") from None
    if folder.is_symlink():
        raise Unreadable(LINK_FOLDER)
    try:
        return sorted(folder.iterdir(), key=lambda p: p.name)
    except FileNotFoundError:
        return []
    except OSError:
        raise Unreadable("cannot be listed") from None


def _canonical(value):
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, (float, Decimal)):
        return int(value) if value == int(value) else {"f": repr(float(value))}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"b": hashlib.sha256(bytes(value)).hexdigest()}
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("a time without a zone")
        return {"t": value.astimezone(timezone.utc).isoformat()}
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    raise TypeError(f"a {type(value).__name__} has no canonical form")


def _line(row: Row) -> str:
    """The hash of one row as its digest sees it: no stored value, clear secrets among them, is kept."""
    text = json.dumps([row.table, _canonical(list(row.key)), _canonical(row.values)], sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _sum(lines: Iterable[str]) -> str:
    out = hashlib.sha256()
    for line in sorted(lines):
        out.update(line.encode("ascii") + b"\n")
    return out.hexdigest()


def digest(rows: Iterable[Row]) -> str:
    """SHA-256 over the rows in a fixed order: the same for the rows of the source and those read from the target."""
    return _sum(map(_line, rows))


@dataclass
class Result:
    rows: list[Row] = field(default_factory=list)             # what to import; empty when a sink took them
    refused: list[Refused] = field(default_factory=list)      # for the report
    lines: list[str] = field(default_factory=list, repr=False)  # one hash per row, what the digest is made of

    @property
    def digest(self) -> str:
        return _sum(self.lines)


def run(adapter: Adapter, source: Source, sink: Callable[[Row], None] | None = None) -> Result:
    """All of one adapter's rows. A second row with a key already seen, or one outside its tables, is refused.

    With a `sink` each row is handed to it as it is read and not kept, so artifact and build bytes are held one row
    at a time."""
    result, seen = Result(), set()
    keep = result.rows.append if sink is None else sink
    number = 0                      # place of the row among those read: keys can name a person or a host
    for item in adapter.read(source):
        if isinstance(item, Refused):
            result.refused.append(item)
            continue
        number += 1
        place = f"{item.table} row {number}"
        if item.table not in adapter.tables:
            result.refused.append(Refused(adapter.codes[0], place, "a table the adapter does not name"))
        elif (item.table, repr(item.key)) in seen:
            result.refused.append(Refused(adapter.codes[0], place, "a second record with this key"))
        else:
            seen.add((item.table, repr(item.key)))
            result.lines.append(_line(item))
            keep(item)
    return result
