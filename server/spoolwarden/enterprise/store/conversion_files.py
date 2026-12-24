"""Root's reads and writes in the source folders of a conversion (T06-6, T06-7, D520). The service users own those
folders, so every
step goes through `safe_fs`: the folder is walked from its source root without following a link, each part must belong
to a user that may own it, and a link, a second name or a special file is refused by name, never repaired."""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from ... import config, hostlayout, safe_fs
from ...import_adapters import core

PENDING_SUFFIX = ".conversion-pending"      # the name a file has until it is whole; never a source
_NAME_MAX = 255                             # bytes a file name may have


def _roots(live: core.Source) -> list[Path]:
    """The folders a walk may start at, the deepest first."""
    roots = [live.inventory, live.etc, live.state, live.web, live.backups, live.inventory.parent]
    return sorted((Path(r) for r in roots if r is not None), key=lambda r: -len(r.parts))


def owners(live: core.Source) -> frozenset[int]:
    """Who may own what lies in a source folder: root, this process, the Hub's service users and the owner of a root."""
    allowed = set()
    for user in (config.KIT_USER, config.WEB_USER, hostlayout.INVENTORY_USER, hostlayout.STATION_USER):
        allowed |= safe_fs.owners(user)
    allowed.update(os.lstat(r).st_uid for r in _roots(live) if r.is_dir())      # a moved or a test installation
    return frozenset(allowed)


@contextmanager
def folder(live: core.Source, path: Path):
    """A descriptor of the folder `path`, which lies in a source root."""
    for root in _roots(live):
        if safe_fs.below(path, root):
            fd = safe_fs.open_dir(root, *Path(path).relative_to(root).parts, allowed=owners(live))
            break
    else:
        raise safe_fs.Refused(1, f"{path}: outside every source folder", str(path))
    try:
        yield fd
    except OSError as exc:      # a call through the descriptor names only the file: say in which folder
        for attribute in ("filename", "filename2"):
            name = getattr(exc, attribute, None)
            if isinstance(name, str) and not os.path.isabs(name):
                setattr(exc, attribute, os.path.join(path, name))
        raise
    finally:
        os.close(fd)


def look(dir_fd: int, name: str, where: Path) -> os.stat_result | None:
    """lstat of `name`; None when it is not there. A link or a second name is refused."""
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
        raise safe_fs.Refused(1, f"{where}: a link stands where the conversion recorded none; root does not act through "
                              "it. Remove it, then run the command again", str(where))
    return info


def read(dir_fd: int, name: str, where: Path) -> BinaryIO:
    return os.fdopen(safe_fs.open_file(dir_fd, name, os.O_RDONLY, where=where), "rb")


def sync(dir_fd: int) -> None:
    fd = safe_fs.reopen_dir(dir_fd)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def pending_name(name: str) -> str:
    """The name a file is written under; a name with no room for the suffix is named by its digest."""
    if len(os.fsencode(name + PENDING_SUFFIX)) > _NAME_MAX:
        name = hashlib.sha256(os.fsencode(name)).hexdigest()[:32]
    return name + PENDING_SUFFIX


def write(dir_fd: int, name: str, data: BinaryIO, where: Path, *, mode: int, owner: tuple[int, int] | None = None,
          mtime_ns: int | None = None) -> None:
    """`name` with this content, whole or not at all: written beside it, synced, renamed over it. The pending file is
    removed on any error."""
    pending = pending_name(name)
    if look(dir_fd, pending, where.with_name(pending)) is not None:     # a planted link is refused, not removed
        safe_fs.unlink_at(dir_fd, pending)      # an earlier attempt's leftover
    try:
        fd = safe_fs.open_file(dir_fd, pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, where=where)
        with os.fdopen(fd, "wb") as handle:
            shutil.copyfileobj(data, handle)
            handle.flush()
            os.fchmod(handle.fileno(), mode)    # the umask does not decide who may read it
            if owner is not None:
                os.fchown(handle.fileno(), *owner)
            if mtime_ns is not None:
                os.utime(handle.fileno(), ns=(mtime_ns, mtime_ns))
            os.fsync(handle.fileno())
        safe_fs.replace(dir_fd, pending, name, where=where)
    except BaseException:
        safe_fs.unlink_at(dir_fd, pending)
        raise
    sync(dir_fd)


def stat_of(live: core.Source, path: Path) -> os.stat_result | None:
    """lstat of `path` reached folder by folder; None when it is not there. A link in the last part is answered as
    itself, one in the folders is refused. A Windows Hub is never converted: there the path is asked directly."""
    try:
        if not safe_fs.supported():
            return os.lstat(path)
        with folder(live, path.parent) as dfd:
            return os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:      # an error through the open folder names only the last part
        if exc.filename == path.name:
            exc.filename = str(path)
        raise


def link_target(live: core.Source, path: Path) -> str:
    if not safe_fs.supported():
        return os.readlink(path)
    with folder(live, path.parent) as dfd:
        return os.readlink(path.name, dir_fd=dfd)


@contextmanager
def source(live: core.Source, path: Path):
    """(open file, its status) of the regular source file `path`: no link on the way or at the end, one name only and a
    permitted owner, all checked on the descriptor that is read. An error while it is used names the file."""
    try:
        if not safe_fs.supported():
            with open(path, "rb") as handle:
                yield handle, os.fstat(handle.fileno())
            return
        with folder(live, path.parent) as dfd:
            handle = read(dfd, path.name, path)
        with handle:
            info = os.fstat(handle.fileno())
            if info.st_uid not in owners(live):
                raise safe_fs.Refused(1, f"{path}: a file of another user (uid {info.st_uid}); root does not act through it",
                                      str(path))
            yield handle, info
    except safe_fs.Refused:
        raise
    except OSError as exc:      # a read names no file, an open only its last part
        if exc.filename in (None, path.name):
            exc.filename = str(path)
        raise


def walk(live: core.Source, top: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """(path, lstat) of everything below the source folder `top`, by folder and then by name; no link is entered."""
    if not safe_fs.supported():
        for where, folders, names in os.walk(top):
            folders.sort()
            for name in sorted(folders + names):
                yield Path(where) / name, os.lstat(Path(where) / name)
        return
    with folder(live, top) as fd:
        for where, folders, names, dfd in os.fwalk(".", dir_fd=fd):
            folders.sort()
            for name in sorted(folders + names):
                try:
                    info = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                except OSError as exc:      # an error through the open folder names only the last part
                    exc.filename = str(top / where / name)
                    raise
                yield top / where / name, info
