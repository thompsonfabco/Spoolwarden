"""The file system as backup.py reaches it: the one module the backup and restore code goes through (P1, by
construction: backup.py imports neither os, shutil, pathlib's file methods, zipfile, tarfile, sqlite3, tempfile, io,
an XML parser nor the builtin open; server/tests/test_enterprise_c2_f_backup.py holds it to that).

Every call that names a file is anchored on a descriptor: its folder is opened with safe_fs (walked from its trusted
root when it is below the state, web or settings folder, else opened itself without following a link), and the work
is done relative to that descriptor (dir_fd), never through a link and never on a file with a second name. Where
safe_fs is not supported (Windows, a dev machine) the same calls fall back to plain path operations; only the tests run
there. The objects this module hands back (a zip, a tar, a SQLite connection, file objects) are read and written as
streams by backup.py; their name-based methods (extract, extractall, write, add, open) are refused there by the test.
"""
from __future__ import annotations

import contextlib
import errno
import getpass
import gzip
import hashlib
import io
import logging
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Callable, Iterator

from defusedxml import ElementTree as SafeET

from . import backup_source
from . import backup_crypt, hostlayout, nofollow, safe_fs

CHUNK = 2**20
log = logging.getLogger(__name__)  # names what a dead backup run left and could not be removed
BINARY = getattr(os, "O_BINARY", 0)
StatResult = os.stat_result
BytesIO = io.BytesIO
SqliteError = sqlite3.Error
TarError = tarfile.TarError
BadZip = zipfile.BadZipFile
ZipFile = zipfile.ZipFile
ZipInfo = zipfile.ZipInfo
ZIP_DEFLATED = zipfile.ZIP_DEFLATED
ZIP_STORED = zipfile.ZIP_STORED  # for a member that is compressed already
TarInfo = tarfile.TarInfo
DIRTYPE, REGTYPE = tarfile.DIRTYPE, tarfile.REGTYPE
# What a damaged or crafted zip may raise while it is read: each one is a BackupError (F-112), never a crash.
DAMAGED = (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError,
           ValueError, KeyError, OverflowError, OSError)
# What a restore's extract may raise: the restore puts back what was there.
RESTORE_ERRORS = (OSError, zipfile.BadZipFile, KeyError, zlib.error, EOFError, NotImplementedError)

# > 0 while a wrapper acts by name on a file it has pinned by descriptor first, or one the administrator named (the
# run-time P1 test reads it)
_MARKED = [0]


@contextlib.contextmanager
def _marked() -> Iterator[None]:
    _MARKED[0] += 1
    try:
        yield
    finally:
        _MARKED[0] -= 1


# XML: building a manifest (no file), and parsing one from bytes with defusedxml (never a file name)
Element, SubElement, tostring, indent = ET.Element, ET.SubElement, ET.tostring, ET.indent


def parse_xml(data: bytes):
    return SafeET.fromstring(data)


# ---------------------------------------------------------------- the process


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name, default)


def is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def run(cmd: list[str]) -> int:
    from .enterprise.store.audit_spool import lent_fds
    fds = lent_fds()    # a restore's hold on the audit spools, for its own apply
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, check=False, **({"pass_fds": fds} if fds else {})).returncode


def lend_restore_hold():
    """For the restore's own apply: `run` hands the restore's hold on the audit spools to the command it starts."""
    from .enterprise.store.audit_spool import lend_restore_hold as lend
    return lend()


def unit_enabled(unit: str) -> str:
    """What `systemctl is-enabled` says of `unit` ("unknown" when it cannot say)."""
    try:
        r = subprocess.run(["systemctl", "is-enabled", unit], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=10, check=False)
        return (r.stdout.strip() or "unknown")[:40]
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def ask_hidden(prompt: str) -> str:
    return getpass.getpass(prompt)


# ---------------------------------------------------------------- owners (names, no file)


def names(st: os.stat_result) -> tuple[str, str]:
    try:
        import grp
        import pwd
    except ImportError:                 # Windows (tests): no owners to keep
        return "", ""
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)
    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group = str(st.st_gid)
    return owner, group


def id_name(ident: int, *, user: bool) -> str:
    """The user's (or group's) name of `ident` here, else the number."""
    try:
        import grp
        import pwd
        return pwd.getpwuid(ident).pw_name if user else grp.getgrgid(ident).gr_name
    except (ImportError, KeyError):
        return str(ident)


# ---------------------------------------------------------------- descriptors (no name)


def fstat(fd: int) -> os.stat_result:
    return os.fstat(fd)


def close(fd: int) -> None:
    os.close(fd)


def fdopen(fd: int, mode: str = "rb", **kw):
    return os.fdopen(fd, mode, **kw)


def listdir_fd(fd: int) -> list[str]:
    return os.listdir(fd)


def fchmod(fd: int, mode: int) -> None:
    os.fchmod(fd, mode)


def fchown(fd: int, uid: int, gid: int) -> None:
    os.fchown(fd, uid, gid)


def dup_rewound(fd: int) -> int:
    """A second descriptor of the open file `fd`, at its start."""
    out = os.dup(fd)
    os.lseek(out, 0, os.SEEK_SET)
    return out


def write_all(fh, data) -> None:
    """`data` into the open file object `fh`, flushed and synced. A file object without a descriptor (one in memory) or
    one the system cannot sync (a pipe or a socket: EINVAL) is only flushed; a sync that fails on a file is raised, since
    the data may then not be on the disk."""
    fh.write(data)
    fh.flush()
    try:
        fd = fh.fileno()
    except (AttributeError, ValueError, io.UnsupportedOperation):
        return
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno != errno.EINVAL:
            raise


def sync_folder_fd(dir_fd: int, where="") -> None:
    """fsync the folder `dir_fd` (a search-only descriptor is opened again for reading), so a new name or a rename in it
    survives a power cut."""
    fd = safe_fs.reopen_dir(dir_fd, where)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_file(path: Path) -> None:
    """fsync the file `path` (opened for reading through its folder's descriptor), so what was written to it is on the
    disk before it is renamed into place. Where there is no folder descriptor (Windows) the file is opened for writing
    instead: Windows flushes only a descriptor with write access and answers EBADF for a read-only one."""
    with _folder(path) as dfd:
        if dfd is None:
            fd = os.open(path, os.O_RDWR | BINARY)
        else:
            fd = open_read_at(dfd, Path(path).name, path)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def copy_stream(src, dst, *, hasher=None, limit: int | None = None) -> int:
    """`src` into `dst` (file objects), chunk by chunk; the bytes copied. `hasher` sees every chunk."""
    n = 0
    while chunk := src.read(CHUNK):
        n += len(chunk)
        if hasher is not None:
            hasher.update(chunk)
        dst.write(chunk)
        if limit is not None and n > limit:
            break
    return n


def xattrs_fd(fd: int) -> list[tuple[str, bytes]]:
    """(name, value) of every extended attribute of the open file `fd` (nothing where the system has none)."""
    if not hasattr(os, "listxattr"):
        return []
    try:
        listed = os.listxattr(fd)
    except OSError:
        return []
    out = []
    for n in listed:
        try:
            out.append((n, os.getxattr(fd, n)))
        except OSError:
            continue
    return out


def fds_on(st: os.stat_result) -> set[str] | None:
    """This process's descriptors (Linux) open on the file `st` saw, None where /proc does not say. By the file, not
    the number: a number freed (the listing's own) may be the next one SQLite gets."""
    try:
        listed = os.listdir("/proc/self/fd")
    except OSError:
        return None
    out = set()
    for n in listed:
        try:
            got = os.fstat(int(n))
        except (OSError, ValueError):
            continue
        if (got.st_dev, got.st_ino) == (st.st_dev, st.st_ino):
            out.add(n)
    return out


def open_read_at(dir_fd: int, name: str, where) -> int:
    """safe_fs.open_file for reading: a regular file with one name in `dir_fd`, never through a link."""
    return safe_fs.open_file(dir_fd, name, os.O_RDONLY, where=where)


def unlink_at(dir_fd: int, name: str) -> None:
    os.unlink(name, dir_fd=dir_fd)


# ---------------------------------------------------------------- names, anchored on their folder's descriptor


@contextlib.contextmanager
def _folder(path: Path, *, create: bool = False) -> Iterator[int | None]:
    """The descriptor of the folder `path` is in (safe_fs.open_dir_of: from its trusted root, no link followed);
    None where safe_fs is not supported (then the caller uses the plain path)."""
    if not safe_fs.supported():
        if create:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        yield None
        return
    dfd = safe_fs.open_dir_of(Path(path).parent, create=create)
    try:
        yield dfd
    finally:
        os.close(dfd)


def lstat(path: Path) -> os.stat_result | None:
    """What lstat sees at `path`, through its folder's descriptor (None when nothing is there, or its folder is not)."""
    if not safe_fs.supported():
        try:
            return os.lstat(path)
        except FileNotFoundError:
            return None
    try:
        dfd = safe_fs.open_dir_of(Path(path).parent)
    except FileNotFoundError:
        return None
    try:
        return nofollow.lstat_at(Path(path).name, dfd)
    finally:
        os.close(dfd)


def exists(path: Path) -> bool:
    return lstat(path) is not None


def is_file(path: Path) -> bool:
    st = lstat(path)
    return st is not None and stat.S_ISREG(st.st_mode)


def is_dir(path: Path) -> bool:
    st = lstat(path)
    return st is not None and stat.S_ISDIR(st.st_mode)


def folder_owner_mode(path: Path) -> tuple[int, int, int] | None:
    """(uid, gid, mode) of the folder `path` itself, never through a link (None when it is not a folder here)."""
    st = lstat(path)
    if st is None or not stat.S_ISDIR(st.st_mode):
        return None
    return st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)


def make_dirs(path: Path, mode: int = 0o777) -> None:
    """The folder `path` and the missing ones on its way (safe_fs.open_dir_of with create: each part walked without
    following a link)."""
    if not safe_fs.supported():
        Path(path).mkdir(mode=mode, parents=True, exist_ok=True)
        return
    made = lstat(path) is None
    os.close(safe_fs.open_dir_of(path, create=True))
    if made and mode != 0o777:          # a folder this call made gets `mode` (mkdir's own is cut by the umask)
        safe_fs.change(path, mode=mode)


def make_native_folder(folder: Path, run: Callable[[list[str]], int], ids: Callable) -> bool:
    """The inventory service's folder on a machine that has none yet (its unit and `features apply` would make it, and
    both come after the restore): its user (`ids` looks it up), then the folder, that user's and closed to everyone
    else. True when this call made the folder."""
    if not safe_fs.supported() or lstat(folder) is not None:
        return False
    user = hostlayout.INVENTORY_USER    # the inventory service's user and group
    if ids(user, user) is None and run(["useradd", "--system", "--user-group", "--no-create-home", "--home-dir",
                                        "/nonexistent", "--shell", "/usr/sbin/nologin", user]) != 0:
        raise OSError("the inventory service's user could not be made")
    make_dirs(folder, 0o700)
    found = ids(user, user)    # (user id, group id) the folder gets, and with it the database put into it
    if found is not None:
        safe_fs.change(folder, uid=found[0], gid=found[1])
    return True


def remove_made_folder(folder: Path) -> None:
    """Take away a folder a failed restore made; one with something of another's in it stays."""
    with contextlib.suppress(OSError):
        os.rmdir(folder)


def chmod_folder(path: Path, mode: int) -> None:
    """The mode of the folder `path`, through its own descriptor (safe_fs.change)."""
    if safe_fs.supported():
        safe_fs.change(path, mode=mode)
    else:
        os.chmod(path, mode)


def read_bytes(path: Path, max_bytes: int = 16 * 2**20) -> bytes:
    """The file `path` (FileNotFoundError when it is not there), a regular file with one name, through its folder's
    descriptor."""
    with _folder(path) as dfd:
        if dfd is None:
            with open(path, "rb") as fh:
                return fh.read(max_bytes)
        fd = open_read_at(dfd, Path(path).name, path)
    with os.fdopen(fd, "rb") as fh:
        return fh.read(max_bytes)


def read_named_file(path: Path, max_bytes: int = 64 * 1024) -> bytes:
    """A file the root administrator names on the command line (it may be anywhere, and a link they made)."""
    with _marked(), open(path, "rb") as fh:
        return fh.read(max_bytes)


def open_read(path: Path) -> int:
    """A read descriptor of the regular file `path`, through its folder's descriptor."""
    with _folder(path) as dfd:
        if dfd is None:
            return os.open(path, os.O_RDONLY | BINARY)
        return open_read_at(dfd, Path(path).name, path)


def open_scratch_read(path: Path):
    """A file object reading `path` (a file this process made in its own scratch folder)."""
    return os.fdopen(open_read(path), "rb")


def create_excl(path: Path, mode: int = 0o600):
    """A new file `path` (O_CREAT | O_EXCL, never through a link), as a binary file object for writing."""
    with _folder(path) as dfd:
        if dfd is None:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | BINARY, mode)
        else:
            fd = safe_fs.open_file(dfd, Path(path).name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode, where=path)
    return os.fdopen(fd, "wb")


def sync_handle(fh) -> None:
    """Flush and fsync the open file object `fh`, without opening its name again."""
    fh.flush()
    os.fsync(fh.fileno())


def file_replaced_text() -> str:
    """What a backup says when its file was replaced while it was written."""
    from .station.page import catalogue_text

    return catalogue_text("backup_file_replaced",
                          "The backup was not made: its file was replaced while it was being written. "
                          "The other file was left as it is.")


class WrittenFile:
    """The file a backup was written to, held open until it has its final name: while it is, no other file can get its
    inode. Where there are no folder descriptors (Windows, where an open file cannot be renamed) nothing is held."""

    def __init__(self) -> None:
        self.fd: int | None = None  # another descriptor of that file

    def hold(self, fd: int) -> None:
        """Keep the file open as `fd` open after `fd` is closed."""
        if safe_fs.supported():
            self.fd = os.dup(fd)

    def still_at(self, path: Path) -> bool:
        """The name `path` leads to the held file, and that file has one name (True where nothing is held)."""
        if self.fd is None:
            return True
        st, mine = lstat(path), os.fstat(self.fd)
        return st is not None and (st.st_dev, st.st_ino, st.st_nlink) == (mine.st_dev, mine.st_ino, 1)

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def open_trunc(path: Path):
    """The existing regular file `path` emptied and opened for writing (the nightly's mktemp file)."""
    with _folder(path) as dfd:
        if dfd is None:
            fd = os.open(path, os.O_WRONLY | os.O_TRUNC | BINARY)
        else:
            fd = safe_fs.open_file(dfd, Path(path).name, os.O_WRONLY, where=path)
            os.ftruncate(fd, 0)
    return os.fdopen(fd, "wb")


def write_file(path: Path, data: bytes, mode: int = 0o600, *, owner_root: bool = False) -> None:
    """`path` holds exactly `data` (mode `mode`; owned by root when `owner_root` and this is root): written to a new
    temporary name and renamed within the same folder descriptor."""
    path = Path(path)
    tmp = path.name + ".tmp"
    with _folder(path, create=True) as dfd:
        if dfd is None:
            p = path.with_name(tmp)
            try:
                p.write_bytes(data)
                os.replace(p, path)
            except BaseException:
                p.unlink(missing_ok=True)
                raise
            return
        try:
            os.unlink(tmp, dir_fd=dfd)
        except FileNotFoundError:
            pass
        fd = safe_fs.open_file(dfd, tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode, where=path.with_name(tmp))
        try:
            with os.fdopen(fd, "wb") as fh:
                os.fchmod(fh.fileno(), mode)
                if owner_root and is_root():
                    os.fchown(fh.fileno(), 0, 0)
                write_all(fh, data)
            safe_fs.replace(dfd, tmp, path.name, where=path)
            sync_folder_fd(dfd, path.parent)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise


def unlink(path: Path) -> bool:
    """The name `path` removed (a link is removed, never followed); True when there was one."""
    try:
        with _folder(path) as dfd:
            if dfd is None:
                existed = os.path.lexists(path)
                Path(path).unlink(missing_ok=True)
                return existed
            os.unlink(Path(path).name, dir_fd=dfd)
            return True
    except FileNotFoundError:
        return False


def replace(src: Path, dst: Path) -> None:
    """Rename `src` to `dst`, both in one folder, through that folder's descriptor (never over a link or a hard-linked
    file); the folder is synced after, so the new name survives a power cut."""
    src, dst = Path(src), Path(dst)
    if os.path.abspath(src.parent) != os.path.abspath(dst.parent):
        raise OSError(errno.EXDEV, "a rename between two folders", str(dst))
    with _folder(dst) as dfd:
        if dfd is None:
            os.replace(src, dst)
            return
        safe_fs.replace(dfd, src.name, dst.name, where=dst)
        sync_folder_fd(dfd, dst.parent)


def _guard_restore_folder(target: Path) -> None:
    """Reject a sealed folder or a seal beside any store the directory swap would remove."""
    from . import datastore_mode
    datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, target)
    try:
        if datastore_mode.find_seals([target]):
            raise datastore_mode.DatastoreRefused("sealed_source")
    except OSError:
        raise datastore_mode.DatastoreRefused("record_unreadable") from None


def _rename_restore(parent, src: str, dest: str) -> None:
    """Rename siblings without replacing even an empty directory. No check-then-replace fallback."""
    if isinstance(parent, Path):  # Windows rename fails if the destination exists.
        os.rename(parent / src, parent / dest)
        return
    import ctypes
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOTSUP, "exclusive restore rename is unavailable")
    if rename(parent, os.fsencode(src), parent, os.fsencode(dest), 1) != 0:  # RENAME_NOREPLACE
        raise OSError(ctypes.get_errno(), "exclusive restore rename failed")


def _remove_restore_tree(parent, name: str, verify) -> None:
    """Only called after moving an owned tree to the reserved retirement slot."""
    verify()
    if isinstance(parent, Path):
        shutil.rmtree(parent / name)
    else:
        _remove_pinned_tree(parent, name)


def _remove_pinned_tree(parent: int, name: str) -> None:
    """Postorder retirement with bounded descriptors even below the archive depth limit."""
    def entries(fd):
        scan = safe_fs.reopen_dir(fd, name)
        try:
            return iter(os.listdir(scan))
        finally:
            os.close(scan)

    seen = os.stat(name, dir_fd=parent, follow_symlinks=False)
    current = safe_fs.open_dir_at(parent, name, seen, name)
    try:
        # Keep identities and unfinished listings rather than an open fd per level.
        stack = [(name, seen, entries(current))]
        while stack:
            child = next(stack[-1][2], None)
            if child is not None:
                st = os.stat(child, dir_fd=current, follow_symlinks=False)
                if not stat.S_ISDIR(st.st_mode):
                    os.unlink(child, dir_fd=current)
                    continue
                sub = safe_fs.open_dir_at(current, child, st, child)
                os.close(current)
                current = sub
                stack.append((child, st, entries(current)))
                continue

            leaf, st, _ = stack.pop()
            if stack:
                # Never work through ".." unless it is still the parent we left.
                up = safe_fs.open_dir_at(current, "..", stack[-1][1], leaf)
                os.close(current)
                current = up
            dest = current if stack else parent
            if not os.path.samestat(st, os.stat(leaf, dir_fd=dest, follow_symlinks=False)):
                raise OSError("retired directory changed")
            os.rmdir(leaf, dir_fd=dest)
    finally:
        os.close(current)


class _RestoreSlot:
    """One restore attempt's sibling names under a pinned, trusted parent."""

    def __init__(self, path: Path, old: str, new: str, spool: str | None):
        self.path = path
        self.old = path.with_name(path.name + old)
        self.new = path.with_name(path.name + new)
        self.retiring = self.old.with_name(self.old.name + ".retiring")
        self.spool = spool
        self.original = self.staged = self.previous = None
        self.parent = path.parent
        self.parent_id = None
        self.published = False

    def pin(self, stack) -> None:
        if safe_fs.supported():
            self.parent = safe_fs.open_dir(self.path.parent)
            stack.callback(os.close, self.parent)
            st = os.fstat(self.parent)
            if st.st_uid not in (0, os.geteuid()) or st.st_mode & 0o022:
                raise OSError("untrusted restore parent")
        elif os.name == "nt":
            st = os.lstat(self.parent)
        else:
            raise OSError("exclusive restore rename is unavailable")
        self.parent_id = self._identity(st)
        self.stack = stack
        self.original = self._pin_source(self.path)
        self.verify()

    @staticmethod
    def _identity(st):
        if st is None:
            return None
        if not stat.S_ISDIR(st.st_mode) or not st.st_ino or getattr(st, "st_reparse_tag", 0):
            raise OSError("unexpected restore object")
        return st.st_dev, st.st_ino

    def _at(self, path):
        if self._identity(os.lstat(self.path.parent)) != self.parent_id:
            raise OSError("restore parent changed")
        st = lstat(path) if isinstance(self.parent, Path) else nofollow.lstat_at(path.name, self.parent)
        return self._identity(st)

    def _pin_source(self, path):
        # An open descriptor prevents inode recycling while a swap is in flight.
        if isinstance(self.parent, Path):
            return self._at(path)
        seen = nofollow.lstat_at(path.name, self.parent)
        if seen is not None:
            fd = safe_fs.open_dir_at(self.parent, path.name, seen, path)
            self.stack.callback(os.close, fd)
        return self._identity(seen)

    def verify(self):
        live = self.staged if self.published else (None if self.previous else self.original)
        if (self._at(self.old) != self.previous or self._at(self.path) != live
                or self._at(self.new) != (None if self.published else self.staged)
                or self._at(self.retiring) is not None):
            raise OSError("restore folders changed")

    def prepare(self):
        self.verify()
        if isinstance(self.parent, Path):
            os.mkdir(self.new, 0o700)
        else:
            os.mkdir(self.new.name, 0o700, dir_fd=self.parent)
        self.staged = self._pin_source(self.new)
        if self.staged is None:
            raise OSError("missing restore staging folder")

    def _move(self, src, dest, expected, *, guard=False):
        if expected is None or self._at(src) != expected:
            raise OSError("restore source changed")
        replace_folder(src, dest, guard_source=guard, exclusive_parent=self.parent)
        if self._at(dest) != expected:
            raise OSError("unexpected displaced folder")

    def publish(self):
        self.verify()
        if self.original is not None:
            self._move(self.path, self.old, self.original, guard=True)
            self.previous = self.original
        self._move(self.new, self.path, self.staged)
        self.published = True
        self.verify()

    def _evidence(self, root):
        if not self.spool:
            return {}
        folder = root / self.spool
        # Never accept an omitted link, subdirectory or unreadable spool as an empty queue.
        files = read_dir_files(folder)
        if lstat(folder) is not None:
            if isinstance(self.parent, Path):
                names = os.listdir(folder)
            else:
                fd = safe_fs.open_dir(root, *Path(self.spool).parts)
                try:
                    scan = safe_fs.reopen_dir(fd, folder)
                    try:
                        names = os.listdir(scan)
                    finally:
                        os.close(scan)
                finally:
                    os.close(fd)
            if set(names) != set(files):
                raise OSError("incomplete audit spool")
        return files

    def _taken(self, expected):
        """Names of `expected` the restore's own apply moved on to the event files."""
        from .enterprise.store.audit_spool import taken_to_files
        return taken_to_files(expected, self.path / self.spool) if self.spool else set()

    def accounted(self, expected):
        self.verify()
        if self.previous and self.spool:
            if self._evidence(self.old) != expected:
                raise OSError("retained audit spool changed")
            live, taken = self._evidence(self.path), self._taken(expected)
            if any(live.get(name) != data for name, data in expected.items() if name not in taken):
                raise OSError("incomplete audit carry")

    def _retire(self, path, identity, contents):
        # The restore guard excludes other attempts. The trusted parent prevents
        # a service writer from replacing the private retirement name.
        self._move(path, self.retiring, identity)
        try:
            def verify():
                if (self._at(self.retiring) != identity or self._evidence(self.retiring) != contents
                        or self._at(self.retiring) != identity):
                    raise OSError("retired audit spool changed")
                if path == self.old:
                    if self._at(self.path) != self.staged:
                        raise OSError("restored folder changed")
                    if contents:
                        live, taken = self._evidence(self.path), self._taken(contents)
                        if any(live.get(name) != data for name, data in contents.items() if name not in taken):
                            raise OSError("carried spool changed")

            _remove_restore_tree(self.parent, self.retiring.name, verify)
            if self._at(self.retiring) is not None:
                raise OSError("restore cleanup incomplete")
        except OSError:
            if self._at(self.retiring) == identity:
                self._move(self.retiring, path, identity)
            raise

    def finish(self, expected):
        self.accounted(expected)
        if self.previous:
            self._retire(self.old, self.previous, expected)
            self.previous = None

    def rollback(self):
        self.verify()
        if self.published:
            if self._evidence(self.path):
                raise OSError("new audit evidence during rollback")
            self._move(self.path, self.new, self.staged)
            self.published = False
        if self.previous:
            self._move(self.old, self.path, self.previous)
            self.previous = None
        if self.staged:
            self._retire(self.new, self.staged, {})
            self.staged = None
        self.verify()


def replace_folder(src: Path, dst: Path, *, guard_source: bool = False, exclusive_parent=None) -> None:
    """A root folder's swap (`.fk-restore-new` / `.fk-restore-old` beside it, in root's /var/lib or /etc): renamed
    within the parent's descriptor. Check the live root again at removal, never block rollback."""
    src, dst = Path(src), Path(dst)
    if guard_source:
        _guard_restore_folder(src)
    if exclusive_parent is not None:
        _rename_restore(exclusive_parent, src.name, dst.name)
        return
    if not safe_fs.supported():
        os.replace(src, dst)
        return
    dfd = safe_fs.open_dir(dst.parent)
    try:
        os.replace(src.name, dst.name, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        os.close(dfd)


def rmtree(path: Path) -> None:
    """A folder tree removed, errors ignored. shutil.rmtree walks by descriptor on Linux and never follows a link
    (shutil.rmtree.avoids_symlink_attacks)."""
    shutil.rmtree(path, ignore_errors=True)


def same_folder(a: Path, b: Path) -> bool:
    return os.path.abspath(a) == os.path.abspath(b)


def list_regular(folder: Path) -> list[tuple[str, os.stat_result]]:
    """(name, lstat) of each regular file in `folder` (no links, nothing below it), through its descriptor."""
    if not safe_fs.supported():
        try:
            listed = os.listdir(folder)
        except OSError:
            return []
        out = []
        for n in listed:
            st = os.lstat(Path(folder) / n)
            if stat.S_ISREG(st.st_mode):
                out.append((n, st))
        return out
    try:
        dfd = safe_fs.open_dir(folder)
    except OSError:
        return []
    try:
        rfd = safe_fs.reopen_dir(dfd, folder)
        try:
            listed = os.listdir(rfd)
        finally:
            os.close(rfd)
        out = []
        for n in listed:
            st = nofollow.lstat_at(n, dfd)
            if st is not None and stat.S_ISREG(st.st_mode):
                out.append((n, st))
        return out
    finally:
        os.close(dfd)


def take_note(folder: Path, name: str, max_bytes: int) -> bytes | None:
    """The small file `name` in the root-only `folder`, read and removed through the folder's descriptor (None when
    there is none, or it is a link or has a second name)."""
    if not safe_fs.supported():
        p = Path(folder) / name
        try:
            data = p.read_bytes()
        except OSError:
            return None
        p.unlink(missing_ok=True)
        return data
    try:
        dfd = safe_fs.open_dir(folder)
    except OSError:
        return None
    try:
        try:
            fd = open_read_at(dfd, name, Path(folder) / name)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(max_bytes)
        try:
            os.unlink(name, dir_fd=dfd)
        except OSError:
            pass
        return data
    finally:
        os.close(dfd)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with os.fdopen(open_read(path), "rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def copy_in(src: Path, dest: Path) -> Path:
    """The file the administrator named (`src`, anywhere) copied once into `dest` in root-only scratch (F-100)."""
    with create_excl(dest) as out:
        with _marked(), open(src, "rb") as fh:
            shutil.copyfileobj(fh, out, CHUNK)
    return dest


MOUNTS = Path("/proc/self/mountinfo")  # the kernel's table of what is mounted where


def mounted_folders(folders: list[Path]) -> list[Path]:
    """The mount points at or below `folders`, a bind mount within one disk included; none where the kernel has no table
    of them."""
    try:
        table = MOUNTS.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return []
    points = {re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4])
              for line in table.splitlines() if len(line.split()) > 4}
    found = []
    for folder in folders:
        real = Path(os.path.realpath(folder.parent), folder.name)
        found += [folder / p.relative_to(real) for p in sorted(map(Path, points)) if p.is_relative_to(real)]
    return found


def refuse_linked_data(files: list[Path]) -> None:
    """OSError when one of `files`, or the folder it is in, is a link that leads to it: a copy as it is would hold the
    link only. A link that leads nowhere passes: there is nothing to lose."""
    for f in files:
        if (os.path.islink(f) or os.path.islink(f.parent)) and os.path.exists(f):
            raise OSError(errno.ELOOP, f"{f} is reached through a link, so a copy would not hold its data")


def as_is_place(dest: Path, folder: Path) -> Path:
    """Where copy_as_is puts `folder` below `dest`: its own path."""
    return dest / folder.relative_to(folder.anchor)


def _raise(error: OSError) -> None:
    raise error


def _walk_as_is(top: Path):
    """(folder, the names in it, its descriptor or None) of `top` and every folder below it; no link is followed."""
    if hasattr(os, "fwalk"):
        for base, dirs, files, fd in os.fwalk(top, onerror=_raise):
            yield Path(base), dirs + files, fd
    else:
        for base, dirs, files in os.walk(top, onerror=_raise):
            yield Path(base), dirs + files, None


def copy_as_is(folders: list[Path], dest: Path, *, skip: Path, secrets: tuple[Path, ...] = ()) -> None:
    """The folders `folders` copied below the root-only folder `dest` under their own paths, as they are: files and
    folders with their owner, mode and time, links as links; sockets, pipes, `skip` and the files `secrets` (with every
    form of them, `<name>.new` say) are left out. No link is followed, and a file that goes while the folder is read is left out. OSError when something cannot be read or written, or the
    disk of `dest` has no room for it."""
    tops = [f for f in dict.fromkeys(folders)
            if os.path.isdir(f) and not any(f != other and f.is_relative_to(other) for other in folders)]
    found: list[tuple[Path, str, os.stat_result]] = []
    for top in tops:
        for base, names, fd in _walk_as_is(top):
            for name in names:
                path = base / name
                try:
                    st = os.stat(path if fd is None else name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not path.is_relative_to(skip) and not any(
                        path.parent == s.parent and (name == s.name or name.startswith(s.name + ".")) for s in secrets):
                    found.append((top, str(path.relative_to(top)), st))
    need = sum(st.st_size for _top, _rel, st in found if stat.S_ISREG(st.st_mode))
    need += max(64 * 2**20, need // 10)
    make_dirs(dest, 0o700)
    if shutil.disk_usage(dest).free < need:
        raise OSError(errno.ENOSPC, f"{(need >> 20) + 1} MB free are needed in {dest.parent.parent}")
    folders_made: list[tuple[Path, os.stat_result]] = []
    for top in tops:
        out = as_is_place(dest, top)
        out.mkdir(mode=0o700, parents=True)
        folders_made.append((out, os.stat(top)))
    for top, rel, st in found:      # a folder comes before what is in it
        out = as_is_place(dest, top) / rel
        if stat.S_ISDIR(st.st_mode):
            out.mkdir(mode=0o700)
            folders_made.append((out, st))
            continue
        try:
            if stat.S_ISLNK(st.st_mode):
                os.symlink(os.readlink(top / rel), out)
            elif stat.S_ISREG(st.st_mode):
                _copy_one_as_is(top, rel, out, st)
        except FileNotFoundError:
            continue
    for out, st in reversed(folders_made):
        _keep_as_it_was(out, st)


def _copy_one_as_is(top: Path, rel: str, out: Path, st: os.stat_result) -> None:
    flags = os.O_RDONLY | BINARY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if safe_fs.supported():      # through the folders' descriptors: a folder swapped for a link is not gone through
        parts = Path(rel).parts
        dfd = safe_fs.open_dir(top, *parts[:-1])
        try:
            fd = os.open(parts[-1], flags, dir_fd=dfd)
        finally:
            os.close(dfd)
    else:
        fd = os.open(top / rel, flags)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            return
        with create_excl(out) as target:
            shutil.copyfileobj(source, target, CHUNK)
    _keep_as_it_was(out, st)


def _keep_as_it_was(path: Path, st: os.stat_result) -> None:
    """The owner (as root), mode and time of `st` on `path`, inside the root-only copy."""
    if is_root():
        os.chown(path, st.st_uid, st.st_gid, follow_symlinks=False)
    os.chmod(path, stat.S_IMODE(st.st_mode) & 0o777)
    os.utime(path, (st.st_atime, st.st_mtime))


def finish_as_is(copy: Path, kept: Path) -> None:
    """The finished copy under its own name, on the disk before the restore goes on."""
    os.rename(copy, kept)
    if hasattr(os, "sync"):
        os.sync()


def starts_gzip(path: Path) -> bool:
    """Whether the file `path` is a gzip stream (a nightly backup, not a zip)."""
    with _marked(), open(path, "rb") as fh:
        return fh.read(2) == b"\x1f\x8b"


def pin_copy(fd: int, dest: Path) -> str:
    """The open upload `fd` (a regular file) copied into `dest` in the root-only backups folder, renamed in place;
    the sha256 of what was copied."""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise ValueError("the upload is not a plain file")
    tmp = Path(dest).with_name(Path(dest).name + ".tmp")
    unlink(tmp)
    h = hashlib.sha256()
    try:
        with create_excl(tmp) as w:
            while chunk := os.read(fd, CHUNK):
                h.update(chunk)
                w.write(chunk)
        replace(tmp, dest)
    finally:
        unlink(tmp)
    return h.hexdigest()


@contextlib.contextmanager
def scratch_dir(parent: Path | None, prefix: str) -> Iterator[Path]:
    """A new root-only (0700) folder in `parent` (mkdtemp), removed afterwards."""
    with tempfile.TemporaryDirectory(dir=parent, prefix=prefix) as d:
        yield Path(d)


_SCRATCH_LOCK = ".lock"  # ends the name of the file a run holds locked while its scratch folder is in use
_DUMP_MARK = ".dump-run"  # ends the name of the file a dump's run holds locked until the dump is finished
_DUMPS: dict = {}  # dump path -> its locked mark file, from mark_dump to finish_dump
_HELD: list[int] = []  # descriptors that keep files locked until this process ends


def _lock_new(path: Path):
    """A new file `path` that this process holds locked until it closes it. None, and nothing left, where nothing can
    be locked (Windows, a file system without locks)."""
    try:
        import fcntl
    except ImportError:
        return None
    while True:
        held = create_excl(path)
        try:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        except OSError:
            held.close()
            unlink(path)
            return None
        if os.fstat(held.fileno()).st_nlink:
            return held
        held.close()      # another run removed the name before the lock was on it


@contextlib.contextmanager
def _dead_lock(path: Path) -> Iterator[int | None]:
    """A descriptor of the lock file `path` when it is this account's and no living run holds it (held here
    meanwhile), else None."""
    import fcntl

    fd = open_read(path)
    try:
        free = os.fstat(fd).st_uid == os.geteuid()
        if free:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                free = False
        yield fd if free else None
    finally:
        os.close(fd)


def hold(path: Path) -> None:
    """Lock the file or folder `path` until this process ends, so that remove_unheld, or the removal of what killed
    restores left, leaves it. Nothing on Windows."""
    try:
        import fcntl
    except ImportError:
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW) if is_dir(path) else open_read(path)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    _HELD.append(fd)


def remove_unheld(path: Path, *beside: Path) -> None:
    """Remove `path` and the files `beside` it unless a living run holds `path`; without `path`, what is beside it."""
    try:
        import fcntl  # noqa: F401 - where nothing can be locked nothing is told dead
    except ImportError:
        return
    with _clearing(path):
        try:
            with _dead_lock(path) as fd:
                if fd is None:
                    return
                for name in (*beside, path):
                    unlink(name)
        except FileNotFoundError:
            for name in beside:
                unlink(name)


@contextlib.contextmanager
def _clearing(path: Path) -> Iterator[None]:
    """Whatever stops the removal of `path` is one log line, never the end of the caller's backup."""
    try:
        yield
    except FileNotFoundError:      # another run removed it meanwhile
        pass
    except Exception as exc:  # noqa: BLE001 - a planted tree too deep to walk raises RecursionError
        log.warning("what a dead backup run left was not removed: %s (%s)", path, type(exc).__name__)


def _own_alone(folder: Path) -> bool:
    """`folder` is this account's own and no other account may write in it."""
    seen = folder_owner_mode(folder)
    return seen is not None and seen[0] == os.geteuid() and not seen[2] & 0o022


def _left(parent: Path, made: re.Pattern) -> list[str]:
    """The files of `parent` whose whole name `made` matches, by which what dead runs left is cleared. None where
    nothing can be locked, and none, with one log line, where `parent` is not this account's alone: another account
    could rename anything of this account's there to a name that is cleared."""
    try:
        import fcntl  # noqa: F401
    except ImportError:
        return []
    with _clearing(parent):
        names = sorted(name for name, _st in list_regular(Path(parent)) if made.fullmatch(name))
        if names and not _own_alone(Path(parent)):
            log.warning("nothing is cleared in %s, which is not this account's alone; left there: %d, first %r",
                        parent, len(names), names[:5])
            return []
        return names
    return []


@contextlib.contextmanager
def owned_scratch_dir(parent: Path, prefix: str) -> Iterator[Path]:
    """Like scratch_dir, with a locked file beside the folder, by which remove_dead_scratch tells the folder a dead
    run left from one still in use. The lock is taken before the folder is made and let go after it is removed.
    Where nothing can be locked, this is scratch_dir."""
    lock = Path(parent) / f"{prefix}{secrets.token_hex(6)}{_SCRATCH_LOCK}"
    held = _lock_new(lock)
    if held is None:
        with scratch_dir(parent, prefix) as folder:
            yield folder
        return
    folder = lock.with_name(lock.name.removesuffix(_SCRATCH_LOCK))
    with held:
        try:
            make_dirs(folder, 0o700)
            yield folder
        finally:
            _remove_scratch(folder, lock)


def note_reserved(scratch: Path, name: str) -> None:
    """Write `name`, a file reserved beside the owned_scratch_dir folder `scratch`, into that folder's lock file: a
    later run removes it if this one dies."""
    lock = scratch.with_name(scratch.name + _SCRATCH_LOCK)
    if exists(lock):
        with open_trunc(lock) as fh:
            fh.write(name.encode("utf-8"))


def remove_dead_scratch(parent: Path, prefix: str, given: Path | None = None) -> None:
    """Remove the owned_scratch_dir folders in `parent` whose run is no longer alive (a power cut, a killed process).
    Only the names that function makes, with folder and lock owned by this account. Never raises.
    A restore's `.restore-dec-` folders are held on the folder itself and stay while a restore can be resumed, as does
    the one that holds `given`, the file the restore was given."""
    if prefix == ".restore-dec-":
        from .enterprise.store.restore import leftovers

        with leftovers.keeping(given):
            leftovers.remove_work_folders()
        return
    made = re.compile(re.escape(prefix) + r"[0-9a-f]{12}" + re.escape(_SCRATCH_LOCK))
    for name in _left(parent, made):
        lock = Path(parent) / name
        folder = lock.with_name(name.removesuffix(_SCRATCH_LOCK))
        with _clearing(folder), _dead_lock(lock) as fd:
            if fd is None:
                continue
            st = lstat(folder)
            if st is not None and (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid()):
                continue
            reserved = os.read(fd, 1024).decode("utf-8", "replace")
            with open_trunc(lock):      # emptied first: killed from here on, no lock is left that names the `.part`
                pass
            _remove_reserved(Path(parent), reserved)
            _remove_scratch(folder, lock)


def _remove_reserved(parent: Path, name: str) -> None:
    """The unfinished zip a dead run left under the name it reserved, and its encryption's temporary file."""
    if os.path.basename(name) != name or not name.endswith(".part") or exists(parent / name.removesuffix(".part")):
        return
    for left, _st in list_regular(parent):
        if left == name or left.startswith(f".{name}."):
            unlink(parent / left)


def _remove_scratch(folder: Path, lock: Path) -> None:
    """The scratch folder removed whole, then its lock file; the lock file stays while any of the folder does."""
    with _clearing(folder):
        st = lstat(folder)
        if st is not None and stat.S_ISDIR(st.st_mode):
            rmtree(folder)
        if lstat(folder) is None:
            unlink(lock)
        else:
            log.warning("what a dead backup run left was not removed: %s", folder)


def mark_dump(dump: Path, *, seal: bool) -> None:
    """A locked file beside `dump`, held until finish_dump: by it remove_dead_dumps tells what a killed dump, or a
    killed sealing of it (`seal`: it is to be sealed with the backup password), left."""
    mark = dump.with_name(f".{dump.name}{_DUMP_MARK}")
    try:
        held = _lock_new(mark)
    except FileExistsError:      # a living run's
        return
    if held is None:
        return
    _DUMPS[os.path.abspath(dump)] = held
    held.write(f"{'seal' if seal else 'plain'}\n{dump.name}".encode("utf-8"))
    held.flush()
    os.fsync(held.fileno())


def finish_dump(dump: Path, *, keep: bool = False) -> None:
    """Let go of `dump`'s mark and remove it; `keep`: it stays, for the next run to remove what is still there."""
    held = _DUMPS.pop(os.path.abspath(dump), None)
    if held is None:
        return
    mark = Path(dump).with_name(f".{Path(dump).name}{_DUMP_MARK}")
    with _clearing(mark), held:      # a close that fails too (full disk) never replaces the caller's error
        if not keep:
            unlink(mark)
            if safe_fs.supported():      # a mark back after a power cut would take a kept dump with it
                safe_fs.fsync_dir(mark.parent)


def remove_dead_dumps(parent: Path) -> None:
    """Remove what dumps in `parent` whose run is no longer alive left unfinished. Never raises."""
    for name in _left(parent, re.compile(r"\..+" + re.escape(_DUMP_MARK))):
        mark = Path(parent) / name
        dump = name[1:-len(_DUMP_MARK)]
        if os.path.abspath(Path(parent) / dump) in _DUMPS:
            continue
        with _clearing(mark), _dead_lock(mark) as fd:
            if fd is None:
                continue
            how, _, told = os.read(fd, 1024).decode("utf-8", "replace").partition("\n")
            if told == dump:      # else the run died before it wrote anything else
                _remove_dead_dump(Path(parent), dump, seal=how == "seal")
            unlink(mark)


def _remove_dead_dump(parent: Path, dump: str, *, seal: bool) -> None:
    """A dead run's dump: its temporary files go; a manifest without its dump goes; a plain dump goes when it was to
    be sealed: with a whole sealed copy that one stays, else both go. Without that mark an `.enc` is not the run's."""
    sealed = f"{dump}.enc"
    names = {name for name, _st in list_regular(parent)}
    temporary = re.compile(rf"\.{re.escape(dump)}(\.enc)?(\.manifest\.xml)?\..+")
    gone = [name for name in names if temporary.fullmatch(name) and not name.endswith(_DUMP_MARK)]
    if seal:
        gone += [dump, f"{dump}.manifest.xml"]
        if sealed not in names:
            gone.append(f"{sealed}.manifest.xml")
    elif dump not in names:
        gone.append(f"{dump}.manifest.xml")
    for name in gone:
        unlink(parent / name)


def temp_file(parent: Path | None):
    """An anonymous temporary file in `parent`."""
    return tempfile.TemporaryFile(dir=parent)


def spooled(parent: Path):
    return tempfile.SpooledTemporaryFile(max_size=8 * CHUNK, dir=parent)


# ---------------------------------------------------------------- archives and databases (streams after opening)


class _OwnedZip(zipfile.ZipFile):
    """A zip read from a descriptor this module opened: closing the zip closes it."""

    def __init__(self, fh):
        self._owned = fh
        try:
            super().__init__(fh)
        except BaseException:
            fh.close()
            raise

    def close(self):
        try:
            super().close()
        finally:
            self._owned.close()


def open_zip(path: Path) -> zipfile.ZipFile:
    """A zip in root-only scratch or the backups folder, for reading members."""
    return _OwnedZip(os.fdopen(open_read(path), "rb"))


def zip_writer(fh) -> zipfile.ZipFile:
    return zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED, allowZip64=True)


def member(zf: zipfile.ZipFile, name, mode: str = "r", **kw):
    """The member `name` of the open zip `zf` as a stream (never a file name)."""
    return zf.open(name, mode, **kw)


@contextlib.contextmanager
def open_tar(path: Path) -> Iterator[tarfile.TarFile]:
    """A nightly tar.gz in the backups folder or root-only scratch, for reading members."""
    with os.fdopen(open_read(path), "rb") as fh, tarfile.open(fileobj=fh, mode="r:gz") as tf:
        yield tf


class Gzip:
    """A gzip stream whose level can change on the way: each change starts a new gzip member, which every gzip
    reader takes as one stream."""

    def __init__(self, fh) -> None:
        self._fh = fh  # where the compressed bytes go; the caller closes it
        self._written = 0  # uncompressed bytes so far (what tarfile asks of tell)
        self._member = gzip.GzipFile(filename="", mode="wb", fileobj=fh)  # the member being written

    def write(self, data) -> int:
        self._member.write(data)
        self._written += len(data)
        return len(data)

    def tell(self) -> int:
        return self._written

    @property
    def closed(self) -> bool:
        return self._member.closed

    def level(self, level: int) -> None:
        self._member.close()
        self._member = gzip.GzipFile(filename="", mode="wb", fileobj=self._fh, compresslevel=level)

    def close(self) -> None:
        self._member.close()


class _GzTar(tarfile.TarFile):
    def close(self) -> None:
        was_closed = self.closed
        super().close()
        if not was_closed:
            self.fileobj.close()      # the gzip trailer; tarfile leaves a caller's stream open


def tar_writer(fh) -> tarfile.TarFile:
    """A .tar.gz written to ``fh``; the returned file's ``fileobj`` is a ``Gzip``."""
    return _GzTar.open(fileobj=Gzip(fh), mode="w", format=tarfile.PAX_FORMAT)


CopyFailed = backup_source.CopyFailed  # copy_for_root's refusal


def copy_for_root(db: Path, pinned: os.stat_result, user: str, copy: Path) -> bool:
    """As root, a database in a folder another account can change: fill `copy` by a child with the rights of its
    account `user` and say True. Otherwise False, nothing done."""
    if not safe_fs.really_root() or not backup_source.others_can_change(db.parent):
        return False
    backup_source.copy_as(user, db, pinned, copy)
    return True


def sqlite_ro(path: Path) -> sqlite3.Connection:
    """SQLite's read-only connection by name: the caller checks it holds the descriptor-pinned file open (fds_on)."""
    from . import datastore_mode
    datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, path, backend="sqlite")
    with _marked():
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def sqlite_scratch(path: Path) -> sqlite3.Connection:
    """A new database in root-only scratch (the online copy's target). DatastoreRefused, before the file is made, when
    the database mode refuses SQLite writes."""
    from . import datastore_mode
    datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, path)
    return sqlite3.connect(path)


def encrypt_file(src: Path, dst: Path, password: str, hold: Callable[[int], None] | None = None) -> None:
    """`src` encrypted to `dst`; `hold` gets the descriptor of the written file before the file has its name."""
    backup_crypt.encrypt_file(src, dst, password, on_written=hold)


def decrypt_file(src: Path, dst: Path, password: str) -> None:
    backup_crypt.decrypt_file(src, dst, password)


def is_encrypted(path: Path) -> bool:
    try:
        with os.fdopen(open_read(path), "rb") as fh:
            return fh.read(len(backup_crypt.MAGIC)) == backup_crypt.MAGIC
    except OSError:
        return False


# ---------------------------------------------------------------- the Spoolman database and the restore


def put_spoolman_db(zf: zipfile.ZipFile, db_target: Path, mode: int, *, new_suffix: str, old_suffix: str,
                    token: str, member: str = "spoolman/spoolman.db") -> Path | None:
    """The backup's Spoolman database in place of `db_target`; the earlier one's new name (None when there was none).
    Spoolman's user owns the folder, so every step goes through the folder's descriptor: the new file is made with
    O_CREAT | O_EXCL | O_NOFOLLOW under a random name, given its mode and owner through its own descriptor, and renamed
    within the folder, so a link that user put there is never written through (F-017)."""
    dfd = safe_fs.open_dir(db_target.parent)
    tmp = f"{db_target.name}{new_suffix}.{token}"
    made = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | safe_fs.NOFOLLOW | safe_fs.CLOEXEC, 0o600,
                     dir_fd=dfd)
        made = True
        with os.fdopen(fd, "wb") as fh, zf.open(member) as src:
            shutil.copyfileobj(src, fh, CHUNK)
            fh.flush()
            os.fchmod(fh.fileno(), mode)
            if is_root():
                st = os.fstat(dfd)
                os.fchown(fh.fileno(), st.st_uid, st.st_gid)
        db_old = None
        if nofollow.lstat_at(db_target.name, dfd) is not None:
            db_old = db_target.with_name(db_target.name + old_suffix)
            os.replace(db_target.name, db_old.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        try:
            os.replace(tmp, db_target.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            if db_old is not None:      # the caller's rollback does not know of it yet: put it back here
                os.replace(db_old.name, db_target.name, src_dir_fd=dfd, dst_dir_fd=dfd)
            raise
        made = False
        return db_old
    finally:
        if made:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
        os.close(dfd)


def plain_put_spoolman_db(zf: zipfile.ZipFile, db_target: Path, mode: int, *, new_suffix: str,
                          old_suffix: str, member: str = "spoolman/spoolman.db") -> Path | None:
    """Windows (tests): the same by name."""
    db_target.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_target.with_name(db_target.name + new_suffix)
    with open(tmp, "wb") as fh, zf.open(member) as src:
        shutil.copyfileobj(src, fh, CHUNK)
    db_old = None
    if db_target.exists():
        db_old = db_target.with_name(db_target.name + old_suffix)
        os.replace(db_target, db_old)
    os.replace(tmp, db_target)
    os.chmod(db_target, mode)
    return db_old


def plain_chmod_chown(path: Path, mode: int, ids: tuple[int, int] | None) -> None:
    """Windows (tests): mode and owner by name."""
    os.chmod(path, mode)
    if ids is not None:
        os.chown(path, *ids, follow_symlinks=False)


def extract_member(zf: zipfile.ZipFile, member_name: str, dst: Path) -> None:
    """The member `member_name` written to the new file `dst` (in the restore's own new folder)."""
    with create_excl(dst) as out, zf.open(member_name) as src:
        shutil.copyfileobj(src, out, CHUNK)


def plain_walk(base: Path, skip) -> Iterator[tuple[str, str, os.stat_result]]:
    """Windows (tests): ("root" | "dir" | "file", path below `base`, lstat) of the root folder `base` and what is in
    it, by os.walk without following a link; `skip(rel)` leaves a folder or file out (and a folder's contents)."""
    try:
        st = os.lstat(base)
    except FileNotFoundError:
        return
    if not os.path.isdir(base) or os.path.islink(base):
        return
    yield "root", "", st
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        rel_dir = Path(dirpath).relative_to(base).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        keep = []
        for d in sorted(dirnames):
            rel = f"{rel_dir}/{d}" if rel_dir else d
            full = Path(dirpath) / d
            if os.path.islink(full) or skip(rel):
                continue
            yield "dir", rel, os.lstat(full)
            keep.append(d)
        dirnames[:] = keep
        for f in sorted(filenames):
            rel = f"{rel_dir}/{f}" if rel_dir else f
            full = Path(dirpath) / f
            if skip(rel) or not os.path.isfile(full) or os.path.islink(full):
                continue
            yield "file", rel, os.lstat(full)


def plain_open_file(path: Path, *, no_reparse: bool = False):
    if no_reparse and os.name == "nt":
        # Open the entry itself. Never read through a swapped Windows reparse point.
        import _winapi
        import msvcrt

        read, share_read_write = 0x80000000, 0x3
        open_existing, open_reparse_point = 3, 0x00200000
        handle = _winapi.CreateFile(str(path), read, share_read_write, 0,
                                    open_existing, open_reparse_point, 0)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | BINARY)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise
        try:
            if os.fstat(fd).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError("storage.xml is a reparse point")
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
    return os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | BINARY), "rb")


def read_nofollow(path: Path, max_bytes: int = 1024 * 1024) -> bytes:
    """Read `path` without following links or hard links; b"" when missing."""
    path = Path(path)
    if safe_fs.supported():
        try:
            dfd = safe_fs.open_dir_of(path.parent)
        except FileNotFoundError:
            return b""
        try:
            fd = safe_fs.open_file(dfd, path.name, os.O_RDONLY, where=path)
        except FileNotFoundError:
            return b""
        finally:
            os.close(dfd)
        with os.fdopen(fd, "rb") as fh:
            return fh.read(max_bytes)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | BINARY
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return b""
    with os.fdopen(fd, "rb") as fh:
        return fh.read(max_bytes)


def write_atomic(path: Path, data: bytes, mode: int) -> None:
    """Write `data` atomically to `path` by descriptor, applying perms.TABLE when present else `mode`."""
    from . import perms
    path = Path(path)
    tmp = f".{path.name}.{secrets.token_hex(6)}.tmp"
    with _folder(path, create=True) as dfd:
        if dfd is None:
            p = path.with_name(tmp)
            try:
                p.write_bytes(data)
                os.replace(p, path)
            except BaseException:
                p.unlink(missing_ok=True)
                raise
            return
        try:
            os.unlink(tmp, dir_fd=dfd)
        except FileNotFoundError:
            pass
        fd = safe_fs.open_file(dfd, tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode, where=path.with_name(tmp))
        try:
            with os.fdopen(fd, "wb") as fh:
                key = perms.key_of(path)
                if perms.supported() and perms.lookup(key) is not None:
                    perms.apply(key, fh.fileno())
                else:
                    os.fchmod(fh.fileno(), mode)
                write_all(fh, data)
            safe_fs.replace(dfd, tmp, path.name, where=path)
            sync_folder_fd(dfd, path.parent)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise


def parse_statexml(data: bytes, root_tag: str) -> dict:
    """Parse an in-memory statexml document (e.g. config.xml) with defusedxml."""
    from .profiles import statexml
    return statexml.loads(data, root_tag)


def perms_lookup(root: str, rel: str) -> tuple[str, str, int] | None:
    """Look up (owner, group, mode) in perms.TABLE for a backup manifest item, or None."""
    from . import perms
    prefix = {"etc/filament-kit": "etc", "var/lib/filament-kit": "state"}.get(root)
    if prefix is None:
        return None
    key = f"{prefix}/{rel}" if rel else prefix
    perm = perms.lookup(key)
    if perm is None:
        return None
    return perm.owner, perm.group, perm.mode


def list_dir_files(folder: Path, max_bytes: int = 1024 * 1024) -> dict[str, bytes]:
    """Read all regular files directly inside `folder` (no links, no hard links), keyed by filename."""
    out: dict[str, bytes] = {}
    for name, _st in list_regular(folder):
        try:
            data = read_nofollow(folder / name, max_bytes=max_bytes)
        except OSError:
            continue
        if data:
            out[name] = data
    return out


def restore_dir_files(folder: Path, files: dict[str, bytes], *, dir_mode: int = 0o700,
                      file_mode: int = 0o600) -> None:
    """Put carried files back into `folder` atomically, setting modes through descriptors."""
    if not files:
        return
    make_dirs(folder, dir_mode)
    for name, data in files.items():
        write_atomic(folder / name, data, file_mode)
    chmod_folder(folder, dir_mode)


def read_dir_files(folder: Path, max_bytes: int = 16 * 2**20) -> dict[str, bytes]:
    """Every regular file directly inside `folder` (no links, no hard links), keyed by filename, empty ones too: {}
    when the folder is not there. A folder or file that is there but cannot be read raises OSError (an audit spool is
    never dropped unread)."""
    folder = Path(folder)
    if lstat(folder) is None:
        return {}
    if safe_fs.supported():                 # opened first so a folder that cannot be read raises (list_regular: [])
        os.close(safe_fs.open_dir(folder))
    else:
        os.listdir(folder)
    return {name: read_nofollow(folder / name, max_bytes=max(max_bytes, st.st_size + 1))
            for name, st in list_regular(folder)}


def carry_dir_files(folder: Path, files: dict[str, bytes]) -> None:
    """Put carried files back into `folder` (made when missing) by descriptor, each a new file beside those there;
    the folder and its files get their perms.TABLE owner and mode (root 0700/0600 where the table has none)."""
    if not files:
        return
    from . import perms
    folder = Path(folder)
    make_dirs(folder, 0o700)
    for name, data in sorted(files.items()):
        write_atomic(folder / name, data, 0o600)
    if perms.supported() and perms.lookup(perms.key_of(folder)) is not None:
        perms.fix(folder)
    else:
        chmod_folder(folder, 0o700)


def break_glass_dropped(why: str) -> None:
    """Record the loss of the Hub's ignored legacy break-glass file during a restore.

    The security event goes to the root spool when the database is unavailable."""
    import logging
    from datetime import datetime, timezone
    try:
        from .enterprise.store import break_glass
        break_glass._emit_break_glass_event(state="off", actor="restore", reason=f"dropped by a restore ({why})",
                                            severity="high", at=datetime.now(timezone.utc))
    except Exception:  # noqa: BLE001 - logged; the restore keeps the earlier folders
        logging.getLogger(__name__).error("restore: the dropped break-glass could not be recorded", exc_info=True)


def remove_legacy_enterprise_sessions() -> None:
    """Unlink any legacy XML enterprise session/seal files brought back by an older archive."""
    from . import config
    p = config.paths()
    for target in (
        p.etc / "enterprise" / "session_seals.xml",
        p.state / "enterprise" / "sessions.xml",
    ):
        try:
            unlink(target)
        except OSError:
            pass


def enterprise_dump(out_path: Path):
    """Take a snapshot-consistent Enterprise PostgreSQL dump to `out_path`; returns DumpManifest."""
    from .enterprise.store import restore as pg_restore
    return pg_restore.dump_to_file(out_path)


def enterprise_seal_dump(dump_path: Path) -> Path:
    """Encrypt a dump kept in the backups folder when a backup password is set; returns the file that holds it."""
    from .enterprise.store import restore as pg_restore
    return pg_restore.seal_dump_at_rest(dump_path)


def free_bytes(folder: Path) -> int:
    """Free bytes on the disk that holds `folder`."""
    return shutil.disk_usage(folder).free


def enterprise_dump_manifest_element(manifest) -> ET.Element:
    """Serialize a DumpManifest into an <enterprise-db> XML element for backup manifest.xml."""
    from .enterprise.store import restore as pg_restore
    return pg_restore.serialize_dump_manifest(manifest, tag="enterprise-db")


def enterprise_dump_manifest_bytes(manifest) -> bytes:
    """Serialize a DumpManifest into standalone XML bytes (sidecar / nightly tar)."""
    el = enterprise_dump_manifest_element(manifest)
    ET.indent(el)
    return ET.tostring(el, encoding="utf-8", xml_declaration=True) + b"\n"


def enterprise_restore(dump_path: Path, *, check_only: bool = False):
    """Run the 6-step crash-safe Enterprise PostgreSQL restore on `dump_path`. With `check_only`, change nothing and
    return why the last-administrator rule would refuse it ("" when it would not), for the zip restore to decide
    before it swaps any file in."""
    from .enterprise.store import restore as pg_restore
    if check_only:
        return pg_restore.last_admin_refusal(dump_path)
    return pg_restore.run(dump_path)


def refusal_naming_backup(why: str, zip_path: Path | None) -> str:
    """A refusal of the database check, with the commands that name this backup (ZIP when `zip_path` is None)."""
    from .enterprise.store.restore import never_wider

    named = "ZIP" if zip_path is None else shlex.quote(str(zip_path))
    if why == never_wider._EMPTY_LIVE_REFUSAL:
        return never_wider.empty_live_backup_refusal(named)
    if why == never_wider._MISSING_LIVE_REFUSAL:
        return never_wider.missing_live_backup_refusal(named)
    if why == never_wider._NO_ADMIN_LEFT_ZIP:
        return why.replace(" ZIP", f" {named}")
    return why


def enterprise_restore_next_step(error: Exception | None = None) -> str:
    """What to do after the zip restore's Enterprise database restore failed: finish or abandon it when it left a
    marker, else (it stopped before changing the database) restore the database again from a dump."""
    from .enterprise.store import conninfo, restore as pg_restore
    if isinstance(error, pg_restore.DestinationRefused):
        return "The backup files are in place. The Enterprise database was not changed."
    if conninfo.read_restore_pending_file() is not None or pg_restore.restore_pending_row() is True:
        return ("The Enterprise database stays closed until the restore is finished or abandoned, which only root can "
                "do on the Hub itself (not from this page): sudo spoolwarden enterprise db restore --resume "
                "(or --abandon)")
    return ("The Enterprise database was not changed (the files of the backup are in place). Fix the cause above, "
            "then restore the database from the backup zip or a dump: sudo spoolwarden enterprise db restore FILE "
            "(on the command line only: with --disaster when the live database cannot be read or the restore would "
            "leave no administrator who can sign in)")


def _restore_credentials_at_risk(roots: tuple[Path, ...]) -> bool:
    """Only enterprise/db and its immediate regular files are excluded and carried by the swap.
    Check both the configured name and its target: a link inside a swapped tree can itself be replaced."""
    from .enterprise.store import conninfo
    live = conninfo.load_config()
    kept = conninfo.credentials_dir_path()
    locations = [*roots, *(root.resolve() for root in roots)]

    def replaced(path: Path) -> bool:
        if not path.is_absolute() or ".." in path.parts:
            return True
        return any(name.is_relative_to(root) for name in (path, path.resolve()) for root in locations)

    # Even a state-only restore can replace a credential reached through a link in enterprise/db.
    # Never follow a linked directory to enumerate its contents.
    carrying = replaced(kept)
    kept_stat = lstat(kept)
    if kept_stat is not None and stat.S_ISDIR(kept_stat.st_mode):
        if safe_fs.supported():
            dfd = safe_fs.open_dir(kept)
            try:
                rfd = safe_fs.reopen_dir(dfd, kept)
                try:
                    names = listdir_fd(rfd)
                finally:
                    os.close(rfd)
            finally:
                os.close(dfd)
        else:
            names = os.listdir(kept)
        for name in names:
            path = kept / name
            entry = lstat(path)
            if entry is None:
                return True
            if stat.S_ISLNK(entry.st_mode) and (carrying or replaced(path)):
                return True
            # The no-follow reader cannot carry a regular file with another name.
            if carrying and stat.S_ISREG(entry.st_mode) and entry.st_nlink != 1:
                return True
    elif kept_stat is not None and carrying:
        return True

    systemd = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    for name in (live.credentials_dir or str(kept), live.raw.get("cred_dir"), systemd):
        if not name:
            continue
        folder = Path(name.strip())
        if folder == kept and not kept.is_symlink():
            continue
        if replaced(folder):
            return True
        prefixes = set(conninfo.LOGIN_ROLE_KEYS)
        if name == systemd:
            for aliases in conninfo._SYSTEMD_CRED_PREFIX.values():
                prefixes.update(aliases)
        for prefix in prefixes:
            for ext in ("key", "crt", "pass"):
                credential = folder / f"{prefix}.{ext}"
                if credential.is_symlink() and replaced(credential):
                    return True
    if live.sslrootcert and live.sslrootcert != "system":
        cert = Path(live.sslrootcert)
        if replaced(cert) and (cert.parent != kept or not is_dir(kept) or not is_file(cert)):
            return True
    return False


def enterprise_restore_unfinished(module_on: bool, has_dump: bool = False, *,
                                  archive_database_xml: bytes | None = None,
                                  swapped_roots: tuple[Path, ...] = ()) -> str:
    """Why a zip restore waits for an unfinished Enterprise database restore ('' when there is none): swapping etc/
    would drop its marker, and a new restore would then measure never-wider against half-restored data. The marker
    file is read whatever the modules (an unreadable path counts as present). A live database.xml establishes
    installation even when Enterprise is disabled. A backup with a dump (`has_dump`) is refused when the
    row cannot be read: its database step could not run either, after the files were swapped. Check the destination
    separately even without a dump: replacing Hub files must not separate a database from its cutover record."""
    from .enterprise.store import conninfo
    if conninfo.read_restore_pending_file() is not None:
        return ("an Enterprise database restore has not finished: sudo spoolwarden enterprise db restore --resume "
                "(or --abandon)")
    for target in swapped_roots:
        _guard_restore_folder(target)
    live_xml = conninfo.database_xml_path()
    if not is_file(live_xml):
        if lstat(live_xml) is None and archive_database_xml is None and not (module_on and has_dump):
            return ""
        return ("the Enterprise database destination cannot be verified; set up the live Enterprise database "
                "on this Hub before restoring")
    if swapped_roots and _restore_credentials_at_risk(swapped_roots):
        return ("the restore would replace live database credentials or TLS settings; move them outside the "
                "restored folders or into this Hub's enterprise/db directory before restoring")
    from .enterprise.store import restore as pg_restore
    row = pg_restore.restore_pending_row()
    if row is True:
        return ("an Enterprise database restore has not finished (the database still marks it): "
                "sudo spoolwarden enterprise db restore --abandon, then restore the database again")
    if row is None and has_dump:
        return ("the Enterprise database cannot be read, so this backup's database cannot be restored now; "
                "restore when the database answers again")
    return pg_restore.destination_refusal(archive_database_xml) or (pg_restore.lock_refusal() if has_dump else "")

def audit_restore_guard():
    """Exclude root and service drains while the live spools and database are being restored."""
    from .enterprise.store.audit_spool import restore_guard
    return restore_guard()


@contextlib.contextmanager
def inventory_snapshot(archive_path: Path):
    """Hold the Hub's rotation lock from selected database capture through state capture."""
    from . import config, inventory_identity
    from .enterprise.store import datastore_epoch
    # Name the enclosing zip or tar in epoch warnings, never the temporary dump member.
    with inventory_identity._LOCK, datastore_epoch.backup_name(archive_path):
        cfg = config.load()
        if cfg.get("inventory_backend", "spoolman") in ("spoolman", "native"):
            inventory_identity.dataset_id(cfg.get("inventory_backend", "spoolman"), cfg["spoolman_url"], False)
        yield


@contextlib.contextmanager
def telemetry_snapshot():
    """Keep reference pages immutable while copying the state tree."""
    from . import config
    from .telemetry_history import FILE, snapshot_lock
    state = config.paths().state
    if exists(state):
        with snapshot_lock(state / FILE):
            yield
    else:
        yield


@contextlib.contextmanager
def production_artifact_snapshot(state_dir=None):
    """Hold the production artifact snapshot lock while capturing DB and state tree. Only where production artifacts can
    be: Print management is on or its folder is already there (the lock makes the folder, which a Home Hub never has)."""
    from . import config, modules
    from .plugins.print_management.artifact_snapshot import snapshot_lock

    state = config.paths().state if state_dir is None else Path(state_dir)
    try:
        pm_on = "print_management" in modules.enabled(config.load())
    except Exception:  # noqa: BLE001 - settings that cannot be read: take the lock as before
        pm_on = True
    if exists(state) and (pm_on or exists(state / "production")):
        with snapshot_lock(state):
            yield
    else:
        yield


def verify_isolated_production_blobs(manifest_xml_bytes: bytes, artifacts_dir: Path, dump_path: Path) -> dict:
    """Verify production artifact blobs against the Enterprise dump manifest: a converted Hub's in the rows of the
    dump at `dump_path`, another's in the extracted files under `artifacts_dir`."""
    from . import datastore_mode
    from .enterprise.store.errors import StoreError
    from .enterprise.store.restore.models import parse_dump_manifest
    from .enterprise.store.restore.pg_dump_restore import inspect_dumped_blobs
    from .plugins.print_management.artifact_snapshot import inspect_blob_dir

    el = parse_xml(manifest_xml_bytes)
    manifest = parse_dump_manifest(el)
    if manifest.mode != datastore_mode.ENTERPRISE_PG:
        statuses = inspect_blob_dir(Path(artifacts_dir), manifest.artifact_blobs)
    else:
        try:
            statuses = inspect_dumped_blobs(dump_path, manifest.artifact_blobs, pg_major=manifest.pg_major)
        except StoreError as exc:
            raise ValueError(str(exc)) from exc
    held = [
        {"digest": digest, "reason": reason}
        for digest, reason in sorted(statuses.items())
        if reason != "ok"
    ]
    verified = sum(1 for reason in statuses.values() if reason == "ok")
    return {"verified": verified, "held": held}


def enterprise_dump_holds_inventory(manifest_xml):
    """True when the dump with this manifest is a converted Hub's, whose inventory is in the database."""
    from . import datastore_mode
    from .enterprise.store.restore.models import parse_dump_manifest

    manifest = parse_dump_manifest(parse_xml(manifest_xml))
    return manifest.mode == datastore_mode.ENTERPRISE_PG and "inventory.spool" in manifest.row_counts


def inventory_epoch_member(cfg):
    """Map archived configuration to its generation member without touching the live generation."""
    from .inventory_identity import selection_key
    return "files/var/lib/filament-kit/inventory-epochs/" + selection_key(
        cfg.get("inventory_backend", "spoolman"), cfg["spoolman_url"], False)


def rotate_restored_inventory():
    """Give a restored managed database a fresh generation before starting services."""
    from . import config, inventory_identity
    inventory_identity.rotate(config.load())


def enterprise_archive_status(sidecar, expected_digest):
    """Verify the isolated dump sidecar and summarize the last independent scheduled drill."""
    from .enterprise.store import drill, restore
    from .enterprise.store.errors import StoreError
    try:
        metadata = restore.read_dump_manifest(sidecar)
    except StoreError as exc:
        raise ValueError("invalid Enterprise dump manifest") from exc
    if metadata.sha256 != expected_digest:
        raise ValueError("the Enterprise dump and its manifest disagree")
    prior = drill.last_result()
    status = {"integrity": "verified", "restore": "unverified",
              "last_drill": {"ok": prior.ok, "at": prior.at.isoformat()} if prior else None}
    if metadata.cutover_id:
        status["cutover_id"] = metadata.cutover_id
    return status


def disarm_restored_webhooks(path):
    """The archive extractor created this regular file inside an unpublished private destination."""
    from .webhooks import disarm_snapshot
    with contextlib.closing(sqlite_scratch(path)) as db:
        disarm_snapshot(db)


def disarm_webhook_copy(db):
    """Disarm the backup's private online SQLite copy, preserving the live queue."""
    from .webhooks import disarm_snapshot
    disarm_snapshot(db)
