"""File operations for root on names another user can change (POSIX only).

The kit server's user owns /var/lib/filament-kit, and the web unit's user owns /var/lib/filament-kit-web. When
root (`modules apply`) acts on names in those folders, either user could have swapped a name for a symbolic link
to a file of root's, so nothing here goes through a link:

  - folders are opened one part at a time with O_NOFOLLOW | O_DIRECTORY, and the work below them goes through the
    folder's descriptor (dir_fd), so a part swapped for a link later is never walked through;
  - a file is opened with O_NOFOLLOW and changed through its descriptor (fchmod, fchown, fsetxattr), after
    checking that it is the same regular file or folder that lstat saw (no FIFO or device is opened);
  - a file root creates is made with O_CREAT | O_EXCL | O_NOFOLLOW, so a planted link (dangling or not) is never
    used as the name of a new file.

A link that is skipped is logged as a warning with its path."""
from __future__ import annotations

import functools
import inspect
import logging
import os
import stat
import threading
from collections.abc import Iterator
from pathlib import Path

log = logging.getLogger(__name__)

NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_NODE = os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_CLOEXEC", 0)


class LinkRefused(OSError):
    """A folder on the way is a link (or not a folder): nothing below it is touched."""


def skipped(where, why: str = "a symbolic link") -> None:
    log.warning("skipped %s: %s; root does not act through it (remove it if you did not make it)", where, why)


def open_dir(path, *parts: str) -> int:
    """A descriptor of the folder `path`/`parts`, each part opened without following a link (LinkRefused when one
    is a link or not a folder; FileNotFoundError when one is missing). The caller closes it."""
    try:
        fd = os.open(path, os.O_RDONLY | DIRECTORY | NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError as e:
        if isinstance(e, FileNotFoundError):
            raise
        raise LinkRefused(e.errno, f"{path} is a link or not a folder", str(path)) from None
    where = Path(path)
    try:
        for part in parts:
            where = where / part
            nfd = open_dir_at(fd, part, where)
            os.close(fd)
            fd = nfd
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_dir_at(dir_fd: int, name: str, where=None) -> int:
    """A descriptor of the folder `name` in `dir_fd`, never through a link (LinkRefused)."""
    try:
        return os.open(name, os.O_RDONLY | DIRECTORY | NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=dir_fd)
    except FileNotFoundError:
        raise
    except OSError as e:
        where = where if where is not None else name
        raise LinkRefused(e.errno, f"{where} is a link or not a folder", str(where)) from None


def lstat_at(name: str, dir_fd: int) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def open_node(name: str, dir_fd: int, where=None, *, dirs: bool = True) -> int | None:
    """A read-only descriptor of the regular file (or, with `dirs`, folder) `name` in `dir_fd`, never through a
    link: None (a link, a hard-linked file or a FIFO/device logged as skipped) when it is anything else or missing."""
    st = lstat_at(name, dir_fd)
    if st is None:
        return None
    where = where if where is not None else name
    if stat.S_ISLNK(st.st_mode):
        skipped(where)
        return None
    is_dir = stat.S_ISDIR(st.st_mode)
    if not (stat.S_ISREG(st.st_mode) or (dirs and is_dir)):
        skipped(where, "not a regular file" + (" or folder" if dirs else ""))
        return None
    if not is_dir and st.st_nlink > 1:
        skipped(where, "a hard link (another name for a file that may be outside this folder)")
        return None
    try:
        fd = os.open(name, _NODE | (DIRECTORY if is_dir else 0), dir_fd=dir_fd)
    except OSError as e:
        skipped(where, f"could not be opened without following a link ({e.strerror})")
        return None
    got = os.fstat(fd)
    if (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino):
        os.close(fd)
        skipped(where, "changed while it was being opened")
        return None
    return fd


def create_or_open(name: str, dir_fd: int, mode: int, where=None) -> tuple[int | None, bool]:
    """(descriptor, created) of the regular file `name` in `dir_fd`: made with O_EXCL | O_NOFOLLOW when missing,
    else the existing one opened without following a link. (None, False) for a link or anything not a regular
    file (logged)."""
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | getattr(os, "O_CLOEXEC", 0), mode,
                     dir_fd=dir_fd)
        return fd, True
    except FileExistsError:
        pass
    return open_node(name, dir_fd, where, dirs=False), False


def _listing(fd: int) -> tuple[list[tuple[str, os.stat_result]], list[str]]:
    """(folders with the lstat seen, other names) in the folder `fd`, nothing opened."""
    dirs, files = [], []
    try:
        names = sorted(os.listdir(fd))
    except OSError:                     # an unreadable folder is passed over, as os.fwalk does
        return dirs, files
    for name in names:
        st = lstat_at(name, fd)
        if st is None:
            continue
        if stat.S_ISDIR(st.st_mode):
            dirs.append((name, st))
        else:
            files.append(name)
    return dirs, files


def _open_sub(dir_fd: int, name: str, seen: os.stat_result, where) -> int | None:
    """The folder `name` in `dir_fd`, opened only as a folder (O_DIRECTORY | O_NOFOLLOW | O_NONBLOCK) and only when it
    is still the folder `seen`; None (logged) when it was swapped for a link, a device or another folder."""
    try:
        fd = os.open(name, _NODE | DIRECTORY, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as e:
        skipped(where, f"a link or not a folder ({e.strerror})")
        return None
    got = os.fstat(fd)
    if not stat.S_ISDIR(got.st_mode) or (got.st_dev, got.st_ino) != (seen.st_dev, seen.st_ino):
        os.close(fd)
        skipped(where, "changed while it was being opened")
        return None
    return fd


def walk(dir_fd: int, where) -> Iterator[tuple[int, str, str]]:
    """(descriptor of the folder, name, path for messages) of every entry below the folder `dir_fd`, folders
    before their contents; never descends into a link. Only folders are ever opened here, each relative to its
    parent with O_DIRECTORY | O_NOFOLLOW | O_NONBLOCK and checked (fstat) to be the folder lstat listed, so a name
    swapped for a link to a device or a FIFO is never opened (F-103; os.fwalk opens a subfolder without O_NOFOLLOW
    before it compares). Depth-first without recursion: one descriptor per level is open."""
    fd, base = os.dup(dir_fd), Path(where)
    stack: list[tuple[int, Path, Iterator[tuple[str, os.stat_result]]]] = []
    try:
        while True:
            if fd is not None:
                dirs, files = _listing(fd)
                for name in [*(d for d, _st in dirs), *files]:
                    yield fd, name, str(base / name)
                stack.append((fd, base, iter(dirs)))
                fd = None
            if not stack:
                return
            pfd, pbase, rest = stack[-1]
            nxt = next(rest, None)
            if nxt is None:
                stack.pop()
                os.close(pfd)
                continue
            name, seen = nxt
            base = pbase / name
            fd = _open_sub(pfd, name, seen, base)
    finally:
        if fd is not None:
            os.close(fd)
        for pfd, _base, _rest in stack:
            os.close(pfd)


# ---- the wrappers' marker (E16): set while a function of nofollow or safe_fs runs, per thread, so the root-path tests'
# audit hook can tell a file operation the wrappers do (anchored) from one a module does on its own by path

_ACTIVE = threading.local()


def active() -> bool:
    """True while this thread is inside a function of nofollow or safe_fs."""
    return getattr(_ACTIVE, "depth", 0) > 0


def _marked(f):
    if inspect.isgeneratorfunction(f):
        @functools.wraps(f)
        def gen(*a, **kw):
            it = f(*a, **kw)
            send = None
            while True:
                _ACTIVE.depth = getattr(_ACTIVE, "depth", 0) + 1
                try:
                    item = it.send(send)
                except StopIteration as stop:
                    return stop.value
                finally:
                    _ACTIVE.depth -= 1
                send = yield item
        return gen

    @functools.wraps(f)
    def run(*a, **kw):
        _ACTIVE.depth = getattr(_ACTIVE, "depth", 0) + 1
        try:
            return f(*a, **kw)
        finally:
            _ACTIVE.depth -= 1
    return run


def mark_module(ns: dict) -> None:
    """Wrap every function defined in the module `ns` (its globals) with the marker."""
    for name, f in list(ns.items()):
        if inspect.isfunction(f) and f.__module__ == ns["__name__"] and name not in ("active", "_marked", "mark_module"):
            ns[name] = _marked(f)


mark_module(globals())
