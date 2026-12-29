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

import ctypes
import errno
import os
import stat
import time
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


def seal_target(path: str | os.PathLike[str]) -> Path:
    """Resolve a possible symlink for a second seal lookup, never to authorize a write through the link."""
    return Path(os.path.realpath(path))


SETTLED_NS = 2_000_000_000     # a file changed more recently is read again: its times may not have moved yet


def settled_signature(path: str | os.PathLike[str]) -> tuple | None:
    """What moves when the file at `path` is replaced, written, removed or given another owner or mode, so that what
    was parsed from it can be kept while this stays the same. None when nothing may be kept: no such regular file, one
    changed within SETTLED_NS (two writes inside one clock step look the same), or Windows (no change time). A change of
    this process's user counts too: it may no longer be allowed to read the file."""
    if os.name == "nt":
        return None
    try:
        st = os.stat(path, follow_symlinks=False)
    except (OSError, ValueError):
        return None          # the read itself says why
    if not stat.S_ISREG(st.st_mode) or time.time_ns() - max(st.st_mtime_ns, st.st_ctime_ns) < SETTLED_NS:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, os.geteuid(), os.getegid())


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
    ids = {0, getattr(os, "getuid", lambda: 0)(), getattr(os, "geteuid", lambda: 0)()}     # Windows has neither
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
    """(trusted root, parts below it, owners a part may have: root, this process, the root's service user and the
    root folder's own owner) for the folder `folder`: below the state, web or settings folder every part is walked;
    anywhere else the folder itself is the start."""
    f = _abs(folder)
    for root, user in _roots():
        r = _abs(root)
        if f == r or r in f.parents:
            return r, f.relative_to(r).parts, owners(user) | _owner_of(r)
    return f, (), owners()


def _owner_of(root: Path) -> frozenset[int]:
    """The owner of a trusted root itself (its parent is root's, so this lstat is not raced): the service user it
    belongs to may own the folders below it, also where that user has another name or only a uid (X-CI-02)."""
    try:
        return frozenset({os.lstat(root).st_uid})
    except OSError:
        return frozenset()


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
    or device, or a file with a second name is refused, also when it is put there between the check and the open.
    O_TRUNC never reaches the open: the file is cut with ftruncate only after those checks (F-115), so a hard link
    to a file of root's is never emptied."""
    where = where if where is not None else name
    trunc = bool(flags & os.O_TRUNC)
    flags &= ~os.O_TRUNC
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
        if trunc:
            os.ftruncate(fd, 0)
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


def _as_root() -> bool:
    return supported() and getattr(os, "geteuid", lambda: -1)() == 0


def really_root() -> bool:
    """The real user is root as well: False in a process that only fakes geteuid (a test driving root's choices),
    which cannot give a file to root nor needs a refusal meant for root (its callers fall back to what they did
    before safe_fs)."""
    return getattr(os, "getuid", lambda: -1)() == 0


def unlink(path, *, missing_ok: bool = False) -> None:
    """Remove the name `path` (a link there is removed itself, never what it points to). As root through the folder's
    descriptor, walked from its trusted root, so a folder on the way swapped for a link is never gone through (P1)."""
    path = _abs(path)
    if not _as_root():
        path.unlink(missing_ok=missing_ok)
        return
    try:
        dfd = open_dir_of(path.parent)
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    try:
        _step("unlink", path)
        os.unlink(path.name, dir_fd=dfd)
    except FileNotFoundError:
        if not missing_ok:
            raise
    finally:
        os.close(dfd)


def rename(src, dst) -> None:
    """os.replace of `src` to `dst`, both names in one folder: as root through that folder's descriptor (P1). A link
    at either name is moved or replaced itself, never followed."""
    src, dst = _abs(src), _abs(dst)
    if src.parent != dst.parent:
        raise ValueError(f"{src} and {dst} are not in one folder")
    if not _as_root():
        os.replace(src, dst)
        return
    dfd = open_dir_of(src.parent)
    try:
        _step("rename", src)
        os.replace(src.name, dst.name, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        os.close(dfd)


def open_read(path, flags: int = os.O_RDONLY, *, transient: frozenset = frozenset()) -> int:
    """A read descriptor of the regular file `path`. As root its folder is walked from the trusted root and the file
    opened through it like open_file: never a link, a FIFO or device, nor a file with a second name (st_nlink > 1: a
    hard link the service user made to a file of root's while fs.protected_hardlinks is off), except a file whose
    (st_dev, st_ino) is in `transient`: this process's own move, which names it twice for a moment (E13). Not root:
    os.open with O_NOFOLLOW where there is one."""
    path = _abs(path)
    if not _as_root():
        return os.open(path, flags | NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    dfd = open_dir_of(path.parent)
    try:
        seen = nofollow.lstat_at(path.name, dfd)
        if seen is not None and stat.S_ISREG(seen.st_mode) and seen.st_nlink > 1                 and (seen.st_dev, seen.st_ino) in transient:
            fd = os.open(path.name, flags | NOFOLLOW | CLOEXEC | getattr(os, "O_NONBLOCK", 0), dir_fd=dfd)
            got = os.fstat(fd)
            if (got.st_dev, got.st_ino) != (seen.st_dev, seen.st_ino) or not stat.S_ISREG(got.st_mode):
                os.close(fd)
                raise _refuse(path, "changed while it was being opened")
            return fd
        return open_file(dfd, path.name, flags, where=path)
    finally:
        os.close(dfd)


def link(src, dst) -> tuple[int, int] | None:
    """A second name `dst` for the file `src`, both in one folder, never for what a link at `src` points to
    (follow_symlinks=False: a link swapped in at `src` gets the new name, not its target). As root through the folder's
    descriptor (P1)."""
    src, dst = _abs(src), _abs(dst)
    if src.parent != dst.parent:
        raise ValueError(f"{src} and {dst} are not in one folder")
    if not _as_root():
        if os.name == "nt":                 # Windows: no follow_symlinks for links; a dev machine, no other user
            os.link(src, dst)
            return None
        os.link(src, dst, follow_symlinks=False)
        got = os.lstat(dst)
        if not stat.S_ISREG(got.st_mode):                   # a link swapped in at `src`: its new name goes again
            os.unlink(dst)
            raise _refuse(src, "a link or not a regular file")
        return got.st_dev, got.st_ino
    dfd = open_dir_of(src.parent)
    try:
        _step("link", src)
        os.link(src.name, dst.name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
        got = nofollow.lstat_at(dst.name, dfd)
        if got is None or not stat.S_ISREG(got.st_mode):
            if got is not None:
                os.unlink(dst.name, dir_fd=dfd)
            raise _refuse(src, "a link or not a regular file")
        return got.st_dev, got.st_ino
    finally:
        os.close(dfd)


# ---- the path gateway (E12): the modules in the P1 scope reach the file system only through these and the
# descriptor functions above. As root each walks the folder from its trusted root (no link on the way) and acts on the
# last name through that folder's descriptor, never through a link; for any other process (the kit server, the web
# unit, a dev machine, Windows) it is the plain path operation it replaces.

def mkdir_at(dir_fd: int, name: str, mode: int = 0o700) -> bool:
    """mkdir of `name` in the folder `dir_fd` (mkdir never follows a link at the name); False when it was there."""
    try:
        os.mkdir(name, mode, dir_fd=dir_fd)
        return True
    except FileExistsError:
        return False


def unlink_at(dir_fd: int, name: str) -> None:
    """Remove the name `name` in the folder `dir_fd` (the name itself, never a link's target); missing is fine."""
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass


def listdir_fd(fd: int) -> list[str]:
    """The names in the folder of the read descriptor `fd`."""
    return os.listdir(fd)


def lstat(path) -> os.stat_result | None:
    """lstat of `path` (None when it or a folder on the way is missing)."""
    path = _abs(path)
    if not _as_root():
        try:
            return os.lstat(path)
        except FileNotFoundError:
            return None
    try:
        dfd = open_dir_of(path.parent)
    except FileNotFoundError:
        return None
    try:
        return nofollow.lstat_at(path.name, dfd)
    finally:
        os.close(dfd)


def is_file(path) -> bool:
    st = lstat(path)
    return st is not None and stat.S_ISREG(st.st_mode)


def is_link(path) -> bool:
    st = lstat(path)
    return st is not None and stat.S_ISLNK(st.st_mode)


def open_path(path, flags: int, mode: int = 0o600) -> int:
    """os.open of the regular file `path`, O_NOFOLLOW added. As root through its folder's descriptor (open_file: no
    link, FIFO, device or hard-linked file, O_TRUNC only after the checks)."""
    path = _abs(path)
    if not _as_root():
        return os.open(path, flags | NOFOLLOW | getattr(os, "O_BINARY", 0), mode)
    dfd = open_dir_of(path.parent)
    try:
        return open_file(dfd, path.name, flags, mode, where=path)
    finally:
        os.close(dfd)


def read_bytes(path, max_bytes: int | None = None) -> bytes:
    """The bytes of the regular file `path` (open_read: as root never a link or a second name)."""
    fd = open_read(path)
    with os.fdopen(fd, "rb") as fh:
        return fh.read() if max_bytes is None else fh.read(max_bytes)


def listdir(path) -> list[str]:
    """The names in the folder `path`; as root the folder is reached from its trusted root, never through a link."""
    path = _abs(path)
    if not _as_root():
        return os.listdir(path)
    dfd = open_dir_of(path)
    try:
        rfd = reopen_dir(dfd, path)
        try:
            return os.listdir(rfd)
        finally:
            os.close(rfd)
    finally:
        os.close(dfd)


def makedirs(path) -> None:
    """mkdir -p; as root each missing part is made through its parent's descriptor (open_dir_of create)."""
    path = _abs(path)
    if not _as_root():
        path.mkdir(parents=True, exist_ok=True)
        return
    os.close(open_dir_of(path, create=True))


def flush_filesystems(folders: list[Path]) -> None:
    """Write out the file systems that hold `folders`, each once; OSError when one does not take it (a full or failing
    disk). A missing folder is passed over. Not os.sync(), which reports nothing and waits for every disk (POSIX only)."""
    if os.name != "posix":
        return
    libc = ctypes.CDLL(None, use_errno=True)
    done: set[int] = set()      # device numbers already written out
    for folder in folders:
        try:
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        except (FileNotFoundError, NotADirectoryError):
            continue
        try:
            device = os.fstat(fd).st_dev
            if device not in done:
                if libc.syncfs(fd):
                    raise OSError(ctypes.get_errno(), "the file system could not be written out", str(folder))
                done.add(device)
        finally:
            os.close(fd)


def fsync_dir(path) -> None:
    """fsync the folder `path`, so a new name or a rename survives a power loss (POSIX only)."""
    if os.name == "nt":
        return
    path = _abs(path)
    if _as_root():
        dfd = open_dir_of(path)
        try:
            fd = reopen_dir(dfd, path)
        finally:
            os.close(dfd)
    else:
        fd = os.open(path, os.O_RDONLY | DIRECTORY | CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_durable(path, data: bytes, mode: int) -> None:
    """`data` as `path` so that a power cut leaves the old file or the whole new one: written beside it and fsynced,
    renamed over it, then the folder's entry fsynced."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.chmod(tmp, mode)
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


def chmod(path, mode: int) -> None:
    """The mode of `path`; as root through descriptors (change). Elsewhere the plain chmod (Windows, dev)."""
    if _as_root():
        change(path, mode=mode)
    else:
        os.chmod(path, mode)


def chown(path, uid: int, gid: int) -> None:
    """The owner of `path`; as root through descriptors (change), never through a link. Elsewhere lchown."""
    if _as_root():
        change(path, uid=uid, gid=gid)
    else:
        os.lchown(path, uid, gid)


def rmtree(path) -> None:
    """Remove the folder `path` and everything below; shutil.rmtree works by descriptors on Linux and never follows
    a link (shutil.rmtree.avoids_symlink_attacks); a link at `path` itself is refused. Errors are ignored."""
    import shutil
    if is_link(path):
        return
    shutil.rmtree(path, ignore_errors=True)


ROOT_LOCK_WAIT_S = 60.0     # how long root waits for a lock another process holds, then the operation fails (F-077)


class LockWaitExpired(RuntimeError):
    """Root waited ROOT_LOCK_WAIT_S for a lock another process holds and gave up: the operation did NOT happen. Not
    an OSError on purpose, so no `except OSError` around a store write takes it for a harmless file problem (E9)."""


def flock(fd: int, how: int, where) -> None:
    """fcntl.flock; as root bounded by ROOT_LOCK_WAIT_S (LockWaitExpired after it), so a process of a service user
    that holds a lock it can open cannot stall root's commands for good (F-077). Everyone else waits as flock does."""
    import fcntl
    import time
    if getattr(os, "geteuid", lambda: -1)() != 0:
        fcntl.flock(fd, how)
        return
    deadline = time.monotonic() + ROOT_LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(fd, how | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise LockWaitExpired(f"another process holds {where} for over {int(ROOT_LOCK_WAIT_S)} s; nothing "
                                      f"was changed (find it with: fuser -v {where})") from None
            time.sleep(0.05)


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


nofollow.mark_module(globals())         # the wrappers' marker (E16): every function here counts as anchored
