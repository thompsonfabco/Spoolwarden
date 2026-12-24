"""A root backup's copy of a database that lies where another account can change what its name means: a child with
that service account's rights opens it, so this process never does (F65, D641)."""
from __future__ import annotations

from contextlib import closing, suppress
import functools
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

from . import backup_io as bio, config, nofollow, progress, safe_fs

LEFTOVER = ".spoolwarden-copy-"  # how the folder the child makes for its copy is named; the file walk leaves it out

# What the child runs (-I -c), the standard library only. argv: the database, the device and inode of the file root
# looked at, the account's name, /tmp, the name above, then `device:free bytes:folder` of the disk root's copy goes to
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
kept, free, kept_in = sys.argv[7].split(":", 2)  # root's copy: its disk, what is free there, where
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
                fd = os.open(os.path.join(place, name), os.O_RDONLY + os.O_DIRECTORY + os.O_NOFOLLOW)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX + fcntl.LOCK_NB)  # held by the child that made it, while it lives
                shutil.rmtree(os.path.join(place, name), ignore_errors=True)
            except BlockingIOError:
                pass
            finally:
                os.close(fd)
def reserved(size):
    return size + max(16 << 20, size // 10)
def folder(need):  # this copy and root's exist at the same time, on one disk or on two
    wants = []
    for place in (tmp, beside):
        shared = os.stat(place).st_dev == int(kept)
        want = reserved(2 * need if shared else need)
        wants.append(f"{(want >> 20) + 1} MB free are needed in {place}")
        if not shared and int(free) < reserved(need):
            raise SystemExit(f"no room for the copy: {(reserved(need) >> 20) + 1} MB free are needed in {kept_in}")
        room = os.statvfs(place)
        if room.f_bavail * room.f_frsize >= want and os.access(place, os.W_OK):
            break
    else:
        raise SystemExit("no room for the copy: " + " or ".join(wants))
    while True:
        own = tempfile.mkdtemp(prefix=mark, dir=place)
        try:
            fd = os.open(own, os.O_RDONLY + os.O_DIRECTORY)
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
if sys.argv[8:] == ["sweep"]:
    raise SystemExit(0)
now = os.lstat(path)
if not stat.S_ISREG(now.st_mode) or now.st_nlink != 1 or (now.st_dev, now.st_ino) != seen:
    raise SystemExit(changed)
found = files()
unread = [end for end in found if not os.access(path + end, os.R_OK)]
for end in unread:
    if end != "-shm":
        raise SystemExit(f"{path + end} cannot be read; it should belong to {user}, mode 0600")
own = None
try:
    if unread or ("-shm" not in found and not os.access(beside, os.W_OK) and logged()):
        ends = [end for end in found if end != "-shm"]
        own = folder(sum(found[end].st_size for end in ends) + (found["-wal"].st_size if "-wal" in ends else 0))
        copy = os.path.join(own, "copy.db")
        for end in ends:
            fd = os.open(path + end, os.O_RDONLY + os.O_NOFOLLOW)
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
_SWEEP_TIMEOUT_S = 60  # longest the run that only removes what a killed child left may take
_REASON_LIMIT = 200  # characters of a failure's reason that are shown
_SET = ("", "-wal", "-journal")  # a database and the files that hold its content, by suffix
_LOOKS = 10  # how often root looks at a set that changes under its own copy before it gives up
_LOOK_WAIT_S = 0.1  # the wait before the second look; each later one waits this much longer
_JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")  # ends a rollback journal that names a second journal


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

    try:
        gid = pwd.getpwnam(user).pw_gid
        if _copy_closed(db, pinned, user, uid, gid, copy):
            return
        room = os.statvfs(copy.parent)
        with bio.create_excl(copy) as out:
            args = [sys.executable, "-I", "-c", _COPY, str(db), str(pinned.st_dev), str(pinned.st_ino), user, _TMP,
                    LEFTOVER, f"{os.stat(copy.parent).st_dev}:{room.f_bavail * room.f_frsize}:{copy.parent.parent}"]
            run = functools.partial(
                _run, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace", cwd="/",
                start_new_session=True, user=uid, group=gid, extra_groups=[],
                env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
            try:
                run(args, stdout=out, out=out.fileno())
            except BaseException:  # a stalled copy and Ctrl-C kill the child before it can remove its folder
                with suppress(OSError, subprocess.SubprocessError):
                    run(args + ["sweep"], stdout=subprocess.DEVNULL, timeout=_SWEEP_TIMEOUT_S)
                raise
    except (KeyError, OSError, subprocess.SubprocessError, sqlite3.Error) as exc:
        raise CopyFailed(f"{db}: the account {user} could not copy it ({_reason(exc)}); no backup was written") from exc


def _run(args: list[str], *, timeout: float | None = None, out: int | None = None, **how) -> None:
    """subprocess.run with `check`, which does not return or raise before the child is gone: after Ctrl-C that one
    waits a quarter of a second only, and a child still ending keeps its folder locked. Without `timeout` the child is
    ended only when it stands still: neither the file `out` grows nor does it write (its account can stop it or keep the
    database locked)."""
    with subprocess.Popen(args, **how) as child:
        try:
            if timeout is None:
                said = progress.wait(child, lambda: (os.fstat(out).st_size, _written(child.pid)))
            else:
                said = child.communicate(timeout=timeout)[1]
        finally:
            child.kill()  # nothing to do when it has ended
            child.wait()
    if child.returncode:
        raise subprocess.CalledProcessError(child.returncode, args, stderr=said)


def _written(pid: int) -> str:
    """What process `pid` has written so far, as the kernel says it; "" when it cannot be read."""
    try:
        with open(f"/proc/{pid}/io", encoding="ascii") as said:
            return next(line for line in said if line.startswith("wchar:"))
    except (OSError, StopIteration):
        return ""


def _up_to(source, size: int) -> SimpleNamespace:
    """A reader of `source` that ends after `size` bytes, however far the file has grown since."""
    left = size  # bytes still to give out

    def read(count: int) -> bytes:
        nonlocal left
        got = source.read(min(count, left))
        left -= len(got)
        return got

    return SimpleNamespace(read=read)


def _copy_closed(db: Path, pinned: bio.StatResult, user: str, uid: int, gid: int, copy: Path) -> bool:
    """Where a file of the database's set is root's, writable by root alone and not readable by an account of the group
    `gid` alone, make `copy` here and say True: root reads the whole set through descriptors opened in the folder's,
    never through a link, into its own scratch, and SQLite opens it there only. No byte of it reaches the account."""
    folder = safe_fs.open_dir(db.parent)
    changed = f"{db}: the database changed while it was being copied; no backup was written"

    def look() -> dict[str, os.stat_result]:
        return {end: got for end in _SET if (got := nofollow.lstat_at(db.name + end, folder)) is not None}

    def state(found) -> list:
        return [(end, s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) for end, s in found.items()]

    def take(found) -> bool:
        """Copy the files of `found`, each to the size it had there; False, and no copy left, if one changed."""
        opened: dict[str, int] = {}  # suffix -> descriptor
        try:
            for end, seen in found.items():
                opened[end] = bio.open_read_at(folder, db.name + end, f"{db}{end}")
                got = bio.fstat(opened[end])
                if (got.st_dev, got.st_ino) != (seen.st_dev, seen.st_ino):
                    return False  # another file than the one looked at, even if the name is given back
                if not (got.st_uid == uid and got.st_mode & stat.S_IRUSR) and (got.st_uid or got.st_mode & 0o022):
                    raise CopyFailed(f"{db}{end} cannot be read; it should belong to {user}, mode 0600; "
                                     "no backup was written")
            main = found.get("")
            if main is None or (main.st_dev, main.st_ino) != (pinned.st_dev, pinned.st_ino):
                raise CopyFailed(changed)
            need = sum(s.st_size for s in found.values()) + (found["-wal"].st_size if "-wal" in found else 0)
            need += max(16 << 20, need // 10)
            room = os.statvfs(copy.parent)
            if room.f_bavail * room.f_frsize < need:
                raise CopyFailed(f"{db}: no room for the copy: {(need >> 20) + 1} MB free are needed in "
                                 f"{copy.parent.parent}; no backup was written")
            for end, fd in opened.items():
                with bio.create_excl(Path(f"{copy}{end}")) as out, bio.fdopen(fd, "rb", closefd=False) as source:
                    shutil.copyfileobj(_up_to(source, found[end].st_size), out, bio.CHUNK)
            if state(look()) == state(found):
                return True
            for end in opened:
                bio.unlink(Path(f"{copy}{end}"))
        except FileNotFoundError:  # gone since the look: SQLite removes a log or a journal it is done with
            pass
        finally:
            for fd in opened.values():
                bio.close(fd)
        return False

    try:
        for looked in range(_LOOKS):  # a database in use changes now and then
            time.sleep(looked * _LOOK_WAIT_S)
            found = look()
            if all(s.st_uid or s.st_mode & 0o026 or (s.st_gid == gid and s.st_mode & 0o040) for s in found.values()):
                return False
            if take(found):
                break
        else:
            raise CopyFailed(changed)
    finally:
        bio.close(folder)
    if "-journal" in found:  # recovery as root would delete the file such a journal names
        with bio.open_scratch_read(Path(f"{copy}-journal")) as journal:
            journal.seek(max(0, journal.seek(0, os.SEEK_END) - len(_JOURNAL_MAGIC)))  # its end only: any size
            if journal.read() == _JOURNAL_MAGIC:
                raise CopyFailed(f"{db}-journal names a second journal; no backup was written")
    with closing(bio.sqlite_scratch(copy)) as made:
        made.execute("SELECT count(*) FROM sqlite_master").fetchone()
        made.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # a failure here is reported; one at close is not
    return True


def _reason(exc: Exception) -> str:
    """One printable line of limited length that says why the child made no copy."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"no progress for {exc.timeout:g} s"
    text = str(exc)
    if isinstance(exc, subprocess.CalledProcessError):
        lines = (exc.stderr or "").strip().splitlines()  # the last one names the error
        text = lines[-1] if lines else f"the copy ended with status {exc.returncode}"
    return "".join(c if c.isprintable() else " " for c in text)[:_REASON_LIMIT]
