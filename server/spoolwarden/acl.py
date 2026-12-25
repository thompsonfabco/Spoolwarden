"""POSIX ACLs on Linux without the `acl` package: the `system.posix_acl_access` / `system.posix_acl_default`
extended attributes, read and written directly (format of linux/posix_acl_xattr.h, version 2).

Used to give the web unit's own user (filament-kit-web, never in the filament-kit group) exactly the files and
folders it needs from the kit server's state and settings (apply's `web_state`, and every root writer of a file
the web reads: config.json, web_passphrase, anthropic_key). A grant keeps the entries already there, and adds or
replaces the named users given. No grant changes the mask or the owning group's entry of a file or folder that is there:
what the mode shuts out stays shut and is said, with the mode the path needs, so the owner's chmod back restores
everything. An apply that a person started always says it; other runs say it once per path and day. The one exception:
where the group's own entry is short of what perms.TABLE gives the group and the mode of today allows it, it is set
back. A first entry writes the group's own entry with the table's right added; the mask keeps the effect as it is. A
path without an ACL whose mode shuts the named user out gets none. An ACL that is already as asked is not written
again. Everything is a no-op where xattrs or ACLs are not
supported (Windows, a file system without ACLs): `supported()` says which."""
from __future__ import annotations

import contextlib
import errno
import os
import stat
import struct
import time
from pathlib import Path

from . import nofollow

ACCESS, DEFAULT = "system.posix_acl_access", "system.posix_acl_default"
VERSION = 2
USER_OBJ, USER, GROUP_OBJ, GROUP, MASK, OTHER = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20
UNDEFINED = 0xFFFFFFFF
R, W, X = 4, 2, 1
SAID = "user.spoolwarden.said"  # xattr on a path: the day its shut rights were last told
AUTOMATIC = "SPOOLWARDEN_AUTOMATIC"  # set in the environment of a run no person started (the update timer's unit)
_told: set[str] | None = None  # inside a person's apply: what it has said so far; None in any other run


def supported() -> bool:
    return hasattr(os, "setxattr")


def encode(entries: list[tuple[int, int, int]]) -> bytes:
    """(tag, perm, id) entries -> the xattr value, sorted as the kernel wants (by tag, then id)."""
    out = struct.pack("<I", VERSION)
    for tag, perm, eid in sorted(entries, key=lambda e: (e[0], e[2])):
        out += struct.pack("<HHI", tag, perm, eid)
    return out


def decode(data: bytes) -> list[tuple[int, int, int]]:
    if len(data) < 4 or struct.unpack("<I", data[:4])[0] != VERSION or (len(data) - 4) % 8:
        raise ValueError("not a POSIX ACL")
    return [struct.unpack("<HHI", data[i:i + 8]) for i in range(4, len(data), 8)]


_NO_ACL_ERRNOS = frozenset(
    c
    for c in (
        getattr(errno, "ENODATA", None),
        getattr(errno, "ENOATTR", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOTSUP", None),
    )
    if c is not None
)


def _read(target, name: str) -> list[tuple[int, int, int]] | None:
    """The ACL `name` of a path (never through a link) or an open descriptor."""
    try:
        if isinstance(target, int):
            return decode(os.getxattr(target, name))
        return decode(os.getxattr(target, name, follow_symlinks=False))
    except OSError as e:
        if e.errno in _NO_ACL_ERRNOS:
            return None
        raise


def _base(mode: int) -> list[tuple[int, int, int]]:
    return [(USER_OBJ, (mode >> 6) & 7, UNDEFINED), (GROUP_OBJ, (mode >> 3) & 7, UNDEFINED),
            (OTHER, mode & 7, UNDEFINED)]


def _with_users(entries: list[tuple[int, int, int]], users: dict[int, int]) -> list[tuple[int, int, int]]:
    """`entries` with the named users of `users` set (uid -> perm). The mask stays as it is (without one it is the
    group's right, which is the mode's) and so does every other entry: a user the mask shuts out stays shut."""
    mask = next((perm for tag, perm, _ in entries if tag == MASK), None)
    if mask is None:
        mask = next(perm for tag, perm, _ in entries if tag == GROUP_OBJ)
    kept = [e for e in entries if e[0] != MASK and not (e[0] == USER and e[2] in users)]
    kept += [(USER, perm, uid) for uid, perm in users.items()]
    if any(tag in (USER, GROUP) for tag, _, _ in kept):
        kept.append((MASK, mask, UNDEFINED))
    return kept


def _without_users(entries: list[tuple[int, int, int]], uids) -> list[tuple[int, int, int]]:
    """`entries` without the named users `uids`, the mode unchanged: the mask stays while a named entry is left;
    without one the group's entry becomes what it had in effect."""
    mask = next((perm for tag, perm, _ in entries if tag == MASK), None)
    kept = [e for e in entries if e[0] != MASK and not (e[0] == USER and e[2] in uids)]
    if mask is None:
        return kept
    if any(tag in (USER, GROUP) for tag, _, _ in kept):
        return [*kept, (MASK, mask, UNDEFINED)]
    return [(tag, perm & mask if tag == GROUP_OBJ else perm, eid) for tag, perm, eid in kept]


def allows(path, uid: int, gids: set[int], perm: int) -> bool:
    """Whether the user `uid` in the groups `gids` has all of `perm` on `path`, as the kernel decides it: the owner's
    entry, else the named user's, else those of its groups, else the others'; the mask limits the middle two. False
    for a link."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        return False
    entries = _read(path, ACCESS) or _base(st.st_mode)
    mask = next((p for tag, p, _ in entries if tag == MASK), 7)
    if uid == st.st_uid:
        held = [next(p for tag, p, _ in entries if tag == USER_OBJ)]
    else:
        held = [p & mask for tag, p, eid in entries if tag == USER and eid == uid]
        held = held or [p & mask for tag, p, eid in entries
                        if (tag == GROUP_OBJ and st.st_gid in gids) or (tag == GROUP and eid in gids)]
        held = held or [next(p for tag, p, _ in entries if tag == OTHER)]
    return any(p & perm == perm for p in held)


def _table_mode(where) -> int | None:
    """The mode perms.TABLE gives the path `where`; None when it has none."""
    from . import perms
    entry = perms.lookup(perms.key_of(where))
    return None if entry is None else entry.mode


def _rwx(perm: int) -> str:
    return "".join(c if perm & bit else "-" for c, bit in (("r", R), ("w", W), ("x", X)))


def _account(uid: int) -> str:
    try:
        import pwd
        return pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        return f"uid {uid}"


@contextlib.contextmanager
def persons_apply():
    """An apply that a person started: it says each shut path (once in the run), whatever was said that day."""
    global _told
    before = _told
    _told = None if os.environ.get(AUTOMATIC) else set()
    try:
        yield
    finally:
        _told = before


def _say(fd: int, text: str) -> None:
    """Print `text` about the open path `fd`: in a person's apply once per run, else once per path and day (told where
    the day cannot be kept on it)."""
    today = time.strftime("%Y-%m-%d").encode()
    if _told is None:
        try:
            if os.getxattr(fd, SAID) == today:
                return
        except OSError:
            pass
    elif text in _told:
        return
    else:
        _told.add(text)
    print(text)
    try:
        os.setxattr(fd, SAID, today)
    except OSError:
        pass


def _set_access(fd: int, st: os.stat_result, users: dict[int, int], where) -> None:
    """The access ACL of the open path `fd` with `users` in it, by the module's rules."""
    held = _read(fd, ACCESS)
    entries = held or _base(st.st_mode)
    mode = stat.S_IMODE(st.st_mode)
    allowed = (mode >> 3) & 7           # the mask where there is one, else the group's own entry
    table = _table_mode(where)
    wanted = 0 if table is None else (table >> 3) & 7
    group = next(perm for tag, perm, _ in entries if tag == GROUP_OBJ)
    back = wanted & ~group & allowed
    if back:
        entries = [(tag, perm | back if tag == GROUP_OBJ else perm, eid) for tag, perm, eid in entries]
        print(f"the group's own entry on {where} lacked {_rwx(back)}; it is set back")
    short = wanted & ~group & ~allowed if held else 0
    shut = {uid: perm for uid, perm in users.items() if perm & ~allowed}
    if shut or short:
        need = short
        for perm in shut.values():
            need |= perm
        want = table if table is not None else mode | (need << 3)
        who = [_account(uid) for uid in shut] + (["its group"] if short else [])
        _say(fd, f"warning: {where} has mode {mode:o}, which keeps out {' and '.join(who)}; it needs {want:o}: "
                 f"`sudo chmod {want:o} {where}`, then `sudo spoolwarden modules apply`.")
    if held is None and shut:
        return                          # an entry now would keep the group's short right through a chmod back
    new = _with_users(entries, users)   # the mask of a first entry is the group's right of today
    if held is None:
        new = [(tag, perm | wanted if tag == GROUP_OBJ else perm, eid) for tag, perm, eid in new]
    _write(fd, ACCESS, held, new)


def _write(target, name: str, old: list[tuple[int, int, int]] | None, new: list[tuple[int, int, int]]) -> None:
    """Set the ACL `name` to `new`, unless it holds exactly that: a read-only mount refuses even an equal write."""
    if old is None or encode(old) != encode(new):
        os.setxattr(target, name, encode(new))


def _grant_fd(fd: int, users: dict[int, int], default: dict[int, int] | None, where) -> None:
    st = os.fstat(fd)
    _set_access(fd, st, users, where)
    if default and stat.S_ISDIR(st.st_mode):
        held = _read(fd, DEFAULT)
        dfl = held or [(USER_OBJ, 7, UNDEFINED), (GROUP_OBJ, 5, UNDEFINED), (OTHER, 5, UNDEFINED)]
        _write(fd, DEFAULT, held, _with_users(dfl, default))


def grant(path, users: dict[int, int], default: dict[int, int] | None = None) -> None:
    """Give each uid in `users` its perm (R/W/X bits) on `path`; on a folder `default` also becomes inherited by
    what is made in it later. Never follows a symbolic link: the file itself is opened with O_NOFOLLOW and changed
    through its descriptor (a link, FIFO or device is left alone). The folders on the way are the caller's to
    trust; grant_at works below a folder descriptor."""
    path = Path(path)
    try:
        dfd = nofollow.open_dir(path.parent)
    except nofollow.LinkRefused:
        return
    try:
        grant_at(dfd, path.name, users, default, where=path)
    finally:
        os.close(dfd)


def grant_at(dir_fd: int, name: str, users: dict[int, int], default: dict[int, int] | None = None, *,
             tree: bool = False, where=None) -> bool:
    """`grant` on `name` in the folder `dir_fd`; with `tree`, on everything below it too, X only on folders (like
    setfacl's capital X), never walking into or acting on a link (nofollow.walk / open_node). False when `name`
    is missing or was skipped."""
    where = where if where is not None else name
    fd = nofollow.open_node(name, dir_fd, where)
    if fd is None:
        return False
    try:
        _grant_fd(fd, users, default, where)
        if tree and stat.S_ISDIR(os.fstat(fd).st_mode):
            files = {u: p & ~X for u, p in users.items()}
            for parent, child, path in nofollow.walk(fd, where):
                cfd = nofollow.open_node(child, parent, path)
                if cfd is None:
                    continue
                try:
                    is_dir = stat.S_ISDIR(os.fstat(cfd).st_mode)
                    _grant_fd(cfd, users if is_dir else files, default if is_dir else None, path)
                finally:
                    os.close(cfd)
    finally:
        os.close(fd)
    return True


def revoke(path, uids) -> bool:
    """Take the named-user entries of `uids` off `path`'s access ACL (the mode unchanged). Never
    follows a link (the file is opened as `grant` opens it). False when there was nothing to take or no file."""
    path = Path(path)
    try:
        dfd = nofollow.open_dir(path.parent)
    except (FileNotFoundError, nofollow.LinkRefused):
        return False
    try:
        fd = nofollow.open_node(path.name, dfd, path)
        if fd is None:
            return False
        try:
            acc = _read(fd, ACCESS)
            if not acc or not any(t == USER and e in uids for t, _p, e in acc):
                return False
            os.setxattr(fd, ACCESS, encode(_without_users(acc, uids)))
            return True
        finally:
            os.close(fd)
    finally:
        os.close(dfd)


def grant_tree(path, users: dict[int, int], default: dict[int, int] | None = None) -> None:
    """`grant` on `path` and everything below it (grant_at with tree)."""
    path = Path(path)
    try:
        dfd = nofollow.open_dir(path.parent)
    except (FileNotFoundError, nofollow.LinkRefused):
        return
    try:
        grant_at(dfd, path.name, users, default, tree=True, where=path)
    finally:
        os.close(dfd)


def users_of(path, name: str = ACCESS) -> dict[int, int]:
    """uid -> perm of the named users on `path` (for tests and checks)."""
    return {eid: perm for tag, perm, eid in (_read(Path(path), name) or []) if tag == USER}
