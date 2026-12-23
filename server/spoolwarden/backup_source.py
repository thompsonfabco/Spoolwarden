"""A root backup's copy of a database that lies where another account can change what its name means: a child with
that service account's rights opens it, so this process never does (F65, D641)."""
from __future__ import annotations

import contextlib
import functools
import os
from pathlib import Path
import stat
import subprocess
import sys

from . import backup_io as bio, config, safe_fs

LEFTOVER = ".spoolwarden-copy-"  # how the folder the child makes for its copy is named; the file walk leaves it out

# What the child runs (-I -c), the standard library only. argv: the database, the device and inode of the file root
# looked at, the account's name, /tmp, the name above, then `suffix=descriptor` for each database file root hands over
# (only "sweep" after these: remove what an earlier child left, nothing else). It writes a whole copy of the database
# to standard output, which is root's scratch file. The copy is made in a folder of its own, in /tmp when that has room
# and else beside the database, and is SQLite's online copy into a file whose name is already gone. mode=rw, so that
# closing as the last connection removes the -wal and -shm files; SQLite opens a file the account may not write
# read-only. Where SQLite cannot open the source (a file the account may not read; a database in log mode with no -shm
# file in a folder it may not write), the database and its log are copied byte for byte and SQLite opens that copy.
_COPY = """
import fcntl, os, shutil, sqlite3, stat, sys, tempfile
from contextlib import closing
from urllib.parse import quote
path, seen, user = sys.argv[1], (int(sys.argv[2]), int(sys.argv[3])), sys.argv[4]
tmp, mark = sys.argv[5], sys.argv[6]
lent = dict((a.split("=")[0], int(a.split("=")[1])) for a in sys.argv[7:] if "=" in a)
beside = os.path.dirname(path)
changed = "the database changed while it was being opened"
def sweep():
    for place in (tmp, beside):
        try:
            names = [n for n in os.listdir(place) if n.startswith(mark)]
        except OSError:
            continue
        for name in names:
            try:
                fd = os.open(os.path.join(place, name), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held by the child that made it, while it lives
                shutil.rmtree(os.path.join(place, name), ignore_errors=True)
            except BlockingIOError:
                pass
            finally:
                os.close(fd)
def folder(need):
    need += max(16 << 20, need // 10)
    for place in (tmp, beside):
        room = os.statvfs(place)
        if room.f_bavail * room.f_frsize >= need and os.access(place, os.W_OK):
            break
    else:
        raise SystemExit(f"no room for the copy: {(need >> 20) + 1} MB free are needed in {tmp} or in {beside}")
    while True:
        own = tempfile.mkdtemp(prefix=mark, dir=place)
        try:
            fd = os.open(own, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            continue  # another child's sweep took it before it was locked
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.path.exists(own):
            return own
        os.close(fd)
def send(made):
    shutil.copyfileobj(made, sys.stdout.buffer, 1 << 20)
def held():
    for n in os.listdir("/proc/self/fd"):
        try:
            got = os.fstat(int(n))
        except (OSError, ValueError):
            continue
        if (got.st_dev, got.st_ino) == seen:
            return True
    return False
def files():
    found = dict()
    for end in ("", "-wal", "-journal", "-shm"):
        try:
            found[end] = os.lstat(path + end)
        except FileNotFoundError:
            pass
    return found
def logged():  # in log (WAL) mode, which SQLite cannot open without a -shm file it can make
    with open(path, "rb") as head:
        return head.read(19)[18:] == bytes([2])
def state(found):
    return [(end, s.st_ino, s.st_size, s.st_mtime_ns) for end, s in found.items() if end != "-shm"]
sweep()
if sys.argv[7:] == ["sweep"]:
    raise SystemExit(0)
now = os.lstat(path)
if not stat.S_ISREG(now.st_mode) or now.st_nlink != 1 or (now.st_dev, now.st_ino) != seen:
    raise SystemExit(changed)
found = files()
unread = [end for end in found if not os.access(path + end, os.R_OK)]
for end in unread:
    if end != "-shm" and end not in lent:
        raise SystemExit(f"{path + end} cannot be read; it should belong to {user}, mode 0600")
own = None
try:
    if lent or unread or ("-shm" not in found and not os.access(beside, os.W_OK) and logged()):
        ends = [end for end in found if end != "-shm"]
        own = folder(sum(found[end].st_size for end in ends) + (found["-wal"].st_size if "-wal" in ends else 0))
        copy = os.path.join(own, "copy.db")
        for end in ends:
            fd = lent[end] if end in unread else os.open(path + end, os.O_RDONLY | os.O_NOFOLLOW)
            with open(fd, "rb") as source, open(copy + end, "xb") as dest:
                if not end and (os.fstat(fd).st_dev, os.fstat(fd).st_ino) != seen:
                    raise SystemExit(changed)
                shutil.copyfileobj(source, dest, 1 << 20)
        if state(files()) != state(found):
            raise SystemExit("the database changed while it was being copied")
        with closing(sqlite3.connect(copy)) as dest:
            dest.execute("SELECT count(*) FROM sqlite_master").fetchone()
            dest.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # a failure here is reported; one at close is not
        with open(copy, "rb") as made:
            send(made)
    else:
        with closing(sqlite3.connect("file:" + quote(path) + "?mode=rw", uri=True)) as source:
            size = source.execute("PRAGMA page_size").fetchone()[0]
            pages = source.execute("PRAGMA page_count").fetchone()[0]
            if not held():
                raise SystemExit(changed)
            own = folder(size * pages)
            copy = os.path.join(own, "copy.db")
            with open(copy, "x+b") as made:
                with closing(sqlite3.connect(copy)) as dest:
                    dest.execute("PRAGMA journal_mode=OFF")  # no second file, so the name can go before the content
                    os.unlink(copy)
                    os.rmdir(own)
                    source.backup(dest)
                send(made)
finally:
    if own:
        shutil.rmtree(own, ignore_errors=True)
"""
_TMP = "/tmp"  # the child's first place for its copy
_TIMEOUT_S = 1200  # the child is killed after this: its account can stop it or keep the database locked
_SWEEP_TIMEOUT_S = 60  # the same limit for the run that only removes what a killed child left
_REASON_LIMIT = 200  # characters of a failure's reason that are shown


class CopyFailed(Exception):
    """No copy was made; the text is one line for the owner."""


def others_can_change(folder: Path) -> bool:
    """True when an account other than root can change what a name in `folder` means: it owns the folder or one above
    it, or may write there (root's own group may). A sticky folder above (/tmp) is not such a case: only an entry's
    owner may rename it."""
    system = {0, os.stat("/").st_uid}  # the owner of / is root; in a user namespace it shows as an unmapped uid
    for chain in {os.path.abspath(folder), os.path.realpath(folder)}:
        for depth, part in enumerate((Path(chain), *Path(chain).parents)):
            found = os.stat(part)
            writable = found.st_mode & (0o002 if found.st_gid == 0 else 0o022)  # by others than root
            if found.st_uid not in system or (writable and not (depth and found.st_mode & stat.S_ISVTX)):
                return True
    return False


def copy_as(user: str, db: Path, pinned: bio.StatResult, copy: Path) -> None:
    """Fill `copy`, in root-only scratch, with a copy of `db` made with the rights of the account `user`: its own group,
    no others. `pinned` is the file that must be the one copied."""
    uid = config.uid_of(user)
    if not uid:
        raise CopyFailed(f"{db}: it needs the account {user} to be copied, which "
                          f"{'is missing' if uid is None else 'has the rights of root'}; no backup was written")
    import pwd  # not on Windows

    lent: dict[str, int] = {}  # suffix -> descriptor of a database file the child is handed
    try:
        gid = pwd.getpwnam(user).pw_gid
        lent = _lend(db, gid)
        with bio.create_excl(copy) as out:
            args = [sys.executable, "-I", "-c", _COPY, str(db), str(pinned.st_dev), str(pinned.st_ino), user, _TMP,
                    LEFTOVER]
            run = functools.partial(
                subprocess.run, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
                cwd="/", start_new_session=True, check=True, user=uid, group=gid,
                extra_groups=[], env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
            try:
                run(args + [f"{end}={fd}" for end, fd in lent.items()], stdout=out, timeout=_TIMEOUT_S,
                    pass_fds=tuple(lent.values()))
            except BaseException:  # the time limit and Ctrl-C kill the child before it can remove its folder
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    run(args + ["sweep"], stdout=subprocess.DEVNULL, timeout=_SWEEP_TIMEOUT_S)
                raise
    except (KeyError, OSError, subprocess.SubprocessError) as exc:
        raise CopyFailed(f"{db}: the account {user} could not copy it ({_reason(exc)}); no backup was written") from exc
    finally:
        for fd in lent.values():
            bio.close(fd)


def _lend(db: Path, gid: int) -> dict[str, int]:
    """Descriptors of the database and its logs where they are root's, writable by root alone and not readable by an
    account of the group `gid` alone: the child is handed these, since it cannot open them. Opened in the folder's
    descriptor, never through a link."""
    lent: dict[str, int] = {}  # suffix -> descriptor
    folder = safe_fs.open_dir(db.parent)
    try:
        for end in ("", "-wal", "-journal"):
            try:
                fd = bio.open_read_at(folder, db.name + end, f"{db}{end}")
            except OSError:  # missing, or not a plain file: the child says what is wrong with it
                continue
            found = bio.fstat(fd)
            if found.st_uid or found.st_mode & 0o026 or (found.st_gid == gid and found.st_mode & 0o040):
                bio.close(fd)
            else:
                lent[end] = fd
    finally:
        bio.close(folder)
    return lent


def _reason(exc: Exception) -> str:
    """One printable line of limited length that says why the child made no copy."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"not finished within {exc.timeout} s"
    text = str(exc)
    if isinstance(exc, subprocess.CalledProcessError):
        lines = (exc.stderr or "").strip().splitlines()  # the last one names the error
        text = lines[-1] if lines else f"the copy ended with status {exc.returncode}"
    return "".join(c if c.isprintable() else " " for c in text)[:_REASON_LIMIT]
