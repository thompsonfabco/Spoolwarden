"""Root's file operations on names in folders a service user owns (POSIX), for the enterprise store and restore.

The kit server's user owns /var/lib/filament-kit (and with it state/enterprise), the web unit's user owns
/var/lib/filament-kit-web, Spoolman's user owns /var/lib/spoolman. When root (the command line, the root helper, a
restore) writes, chowns or chmods a name in one of them, that user could have made the name (or a folder on its way)
a symbolic link or a hard link to a file of root's, or swap it for one between two steps. So, built on nofollow.py:

  - a folder is reached from its trusted root (the state, web or settings folder, whose parent only root changes)
    one part at a time with O_NOFOLLOW | O_DIRECTORY, each part checked to be the folder lstat saw and owned by
    root or that root's service user; the work below it goes through the folder's descriptor (dir_fd);
  - a file is opened with O_NOFOLLOW through that descriptor and refused when it is not a regular file or has a
    second name (st_nlink > 1); modes and owners change through descriptors (fchmod, fchown);
  - a rename goes from and to the same folder descriptor, and never over a link or a hard-linked file.

Anything refused raises Refused (an OSError): nothing is done through it. `supported()` is False on Windows (a dev
machine), where the callers keep their plain path operations."""
from __future__ import annotations

import errno
import os
import stat
from collections.abc import Callable
from pathlib import Path

from . import config, nofollow

NOFOLLOW = nofollow.NOFOLLOW
DIRECTORY = nofollow.DIRECTORY
CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_WALK = getattr(os, "O_PATH", os.O_RDONLY) | DIRECTORY | NOFOLLOW | CLOEXEC     # O_PATH: search permission is enough

# Called with (step, path) between a check and the act it guards; tests set it to swap a name at that moment.
race_hook: Callable[[str, str], None] | None = None


class Refused(nofollow.LinkRefused):
    """A link, a hard link, something not a folder or regular file, a folder of another user, or a name swapped
    between two steps: nothing was done through it."""


def supported() -> bool:
    return (os.name != "nt" and bool(NOFOLLOW) and bool(DIRECTORY) and os.open in os.supports_dir_fd
            and os.stat in os.supports_dir_fd)


def _step(name: str, where) -> None:
    if race_hook is not None:
        race_hook(name, str(where))


def _refuse(where, why: str, err: int = errno.ELOOP) -> Refused:
    return Refused(err, f"{where}: {why}; root does not act through it", str(where))


def owners(user: str | None = None) -> frozenset[int]:
    """Who may own a folder on the way: root, this process (a dev or test run), and `user` when it exists here."""
    ids = {0, os.getuid(), os.geteuid()}
    uid = config.uid_of(user) if user else None
    if uid is not None:
        ids.add(uid)
    return frozenset(ids)


def _abs(path) -> Path:
    return Path(os.path.abspath(path))


def below(path, root) -> bool:
    """`path` is `root` or inside it, by name (no link is resolved)."""
    p, r = _abs(path), _abs(root)
    return p == r or r in p.parents


def _roots() -> tuple[tuple[Path, str | None], ...]:
    p = config.paths()
    return (p.state, config.KIT_USER), (p.web, config.WEB_USER), (p.etc, None)


def split(folder) -> tuple[Path, tuple[str, ...], frozenset[int]]:
    """(trusted root, parts below it, owners a part may have) for the folder `folder`: below the state, web or
    settings folder every part is walked; anywhere else the folder itself is the start."""
    f = _abs(folder)
    for root, user in _roots():
        r = _abs(root)
        if f == r or r in f.parents:
            return r, f.relative_to(r).parts, owners(user)
    return f, (), owners()


def _check_dir(fd: int, where, allowed: frozenset[int] | None, seen: os.stat_result | None = None) -> None:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        raise _refuse(where, "not a folder", errno.ENOTDIR)
    if seen is not None and (st.st_dev, st.st_ino) != (seen.st_dev, seen.st_ino):
        raise _refuse(where, "changed while it was being opened")
    if allowed is not None and st.st_uid not in allowed:
        raise _refuse(where, f"a folder of another user (uid {st.st_uid})", errno.EPERM)


def _open_base(base: Path) -> int:
    try:
        fd = os.open(base, _WALK)
    except FileNotFoundError:
        raise
    except OSError as e:
        raise _refuse(base, f"a link or not a folder ({e.strerror})", e.errno or errno.ELOOP) from None
    try:
        _check_dir(fd, base, None)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_dir(base, *parts: str, create: bool = False, allowed: frozenset[int] | None = None,
             on_made: Callable[[int, Path], None] | None = None) -> int:
    """A descriptor of the folder `base`/`parts` (search-only where O_PATH exists): `base` opened without following
    a link in its last part, each part below it opened the same way, checked to be the folder lstat saw and owned by
    one of `allowed` (None: anyone). With `create` the missing base and parts are made; `on_made(fd, path)` is called
    for each part this call made, with its descriptor. The caller closes it."""
    base = _abs(base)
    if create:
        base.mkdir(parents=True, exist_ok=True)
    fd = _open_base(base)
    where = base
    try:
        for part in parts:
            where = where / part
            made = False
            if create:
                try:
                    os.mkdir(part, 0o777, dir_fd=fd)
                    made = True
                except FileExistsError:
                    pass
            seen = nofollow.lstat_at(part, fd)
            if seen is None:
                raise FileNotFoundError(errno.ENOENT, "No such folder", str(where))
            if not stat.S_ISDIR(seen.st_mode):
                raise _refuse(where, "a link or not a folder")
            _step("open_dir", where)
            try:
                nfd = os.open(part, _WALK, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError as e:
                raise _refuse(where, f"a link or not a folder ({e.strerror})", e.errno or errno.ELOOP) from None
            os.close(fd)
            fd = nfd
            _check_dir(fd, where, allowed, seen)
            if made and on_made is not None:
                on_made(fd, where)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_dir_of(folder, *, create: bool = False, on_made: Callable[[int, Path], None] | None = None) -> int:
    """open_dir for `folder`, walked from its trusted root (split)."""
    base, parts, allowed = split(folder)
    return open_dir(base, *parts, create=create, allowed=allowed, on_made=on_made)


def open_dir_at(dir_fd: int, name: str, seen: os.stat_result, where) -> int:
    """A search descriptor of the folder `name` in `dir_fd`, never through a link, and the same folder `seen` (an
    lstat of it taken earlier, as when a folder is listed and walked later): Refused otherwise."""
    _step("open_dir", where)
    try:
        fd = os.open(name, _WALK, dir_fd=dir_fd)
    except OSError as e:
        raise _refuse(where, f"a link or not a folder ({e.strerror})", e.errno or errno.ELOOP) from None
    try:
        _check_dir(fd, where, None, seen)
    except BaseException:
        os.close(fd)
        raise
    return fd


def reopen_dir(dir_fd: int, where="") -> int:
    """A read descriptor of the folder `dir_fd` itself (for fchmod and fchown), the same folder. The caller closes it."""
    fd = os.open(".", os.O_RDONLY | DIRECTORY | NOFOLLOW | CLOEXEC, dir_fd=dir_fd)
    try:
        a, b = os.fstat(fd), os.fstat(dir_fd)
        if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
            raise _refuse(where, "changed while it was being opened")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _check_file(st: os.stat_result, where) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise _refuse(where, "a symbolic link")
    if not stat.S_ISREG(st.st_mode):
        raise _refuse(where, "not a regular file", errno.EINVAL)
    if st.st_nlink > 1:
        raise _refuse(where, "a hard link (another name for a file that may be outside this folder)", errno.EMLINK)


def open_file(dir_fd: int, name: str, flags: int, mode: int = 0o600, where=None) -> int:
    """A descriptor of the regular file `name` in `dir_fd` (`flags` as os.open; O_NOFOLLOW is added): a link, a FIFO
    or device, or a file with a second name is refused, also when it is put there between the check and the open."""
    where = where if where is not None else name
    seen = nofollow.lstat_at(name, dir_fd)
    if seen is not None:
        if flags & os.O_EXCL:
            raise FileExistsError(errno.EEXIST, "File exists", str(where))
        _check_file(seen, where)
    _step("open_file", where)
    try:
        fd = os.open(name, flags | NOFOLLOW | CLOEXEC | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0),
                     mode, dir_fd=dir_fd)
    except (FileNotFoundError, FileExistsError, PermissionError):
        raise
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.EMLINK, errno.ENXIO, errno.EISDIR):
            raise _refuse(where, f"could not be opened without following a link ({e.strerror})", e.errno) from None
        raise
    try:
        got = os.fstat(fd)
        _check_file(got, where)
        if seen is not None and (got.st_dev, got.st_ino) != (seen.st_dev, seen.st_ino):
            raise _refuse(where, "changed while it was being opened")
        if getattr(os, "O_NONBLOCK", 0):
            os.set_blocking(fd, True)
    except BaseException:
        os.close(fd)
        raise
    return fd


def replace(dir_fd: int, src: str, dst: str, where=None) -> None:
    """Rename `src` to `dst`, both in the folder `dir_fd`; never over a link, a hard-linked file or a non-file."""
    seen = nofollow.lstat_at(dst, dir_fd)
    if seen is not None:
        _check_file(seen, where if where is not None else dst)
    _step("replace", where if where is not None else dst)
    os.replace(src, dst, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def change(path, *, mode: int | None = None, uid: int = -1, gid: int = -1, base=None,
           allowed: frozenset[int] | None = None) -> None:
    """Set the mode and/or owner of the file or folder `path` through a descriptor, never through a link: the folders
    on its way are walked from `base` (default: its trusted root, split) as open_dir walks them, a folder is checked
    like them and a file must be a regular file with one name (Refused otherwise; FileNotFoundError when missing)."""
    path = _abs(path)
    if base is None:
        start, parts, default_allowed = split(path)
        if not parts and not any(_abs(r) == path for r, _user in _roots()):     # a file outside the trusted roots
            start, parts, default_allowed = split(path.parent)
            parts = (*parts, path.name)
        allowed = default_allowed if allowed is None else allowed
    else:
        start = _abs(base)
        parts = path.relative_to(start).parts
    if not parts:
        dfd = _open_base(start)
        try:
            fd = reopen_dir(dfd, start)
        finally:
            os.close(dfd)
    else:
        dfd = open_dir(start, *parts[:-1], allowed=allowed)
        try:
            seen = nofollow.lstat_at(parts[-1], dfd)
            if seen is None:
                raise FileNotFoundError(errno.ENOENT, "No such file", str(path))
            if stat.S_ISDIR(seen.st_mode):
                _step("change", path)
                try:
                    sub = os.open(parts[-1], _WALK, dir_fd=dfd)
                except OSError as e:
                    raise _refuse(path, f"a link or not a folder ({e.strerror})", e.errno or errno.ELOOP) from None
                try:
                    _check_dir(sub, path, allowed, seen)
                    fd = reopen_dir(sub, path)
                finally:
                    os.close(sub)
            else:
                fd = open_file(dfd, parts[-1], os.O_RDONLY, where=path)
        finally:
            os.close(dfd)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        if uid != -1 or gid != -1:
            os.fchown(fd, uid, gid)
    finally:
        os.close(fd)


# ---------------------------------------------------------------- read-side primitives for the backup and restore
# (group f's block, DECISIONS E2: change() could be built on open_node at the merge)

def open_node(path, *, base=None, allowed: frozenset[int] | None = None) -> int:
    """A read descriptor of the file or folder `path`, reached as change() reaches it (the folders on its way walked
    from `base`, default its trusted root, without following a link; a folder checked like them; a file a regular
    file with one name): for fchmod, fchown or fstat through it. Refused otherwise; FileNotFoundError when missing.
    The caller closes it."""
    path = _abs(path)
    if base is None:
        start, parts, default_allowed = split(path)
        if not parts and not any(_abs(r) == path for r, _user in _roots()):     # a file outside the trusted roots
            start, parts, default_allowed = split(path.parent)
            parts = (*parts, path.name)
        allowed = default_allowed if allowed is None else allowed
    else:
        start = _abs(base)
        parts = path.relative_to(start).parts
    if not parts:
        dfd = _open_base(start)
        try:
            return reopen_dir(dfd, start)
        finally:
            os.close(dfd)
    dfd = open_dir(start, *parts[:-1], allowed=allowed)
    try:
        seen = nofollow.lstat_at(parts[-1], dfd)
        if seen is None:
            raise FileNotFoundError(errno.ENOENT, "No such file", str(path))
        if not stat.S_ISDIR(seen.st_mode):
            return open_file(dfd, parts[-1], os.O_RDONLY, where=path)
        _step("change", path)
        try:
            sub = os.open(parts[-1], _WALK, dir_fd=dfd)
        except OSError as e:
            raise _refuse(path, f"a link or not a folder ({e.strerror})", e.errno or errno.ELOOP) from None
        try:
            _check_dir(sub, path, allowed, seen)
            return reopen_dir(sub, path)
        finally:
            os.close(sub)
    finally:
        os.close(dfd)
