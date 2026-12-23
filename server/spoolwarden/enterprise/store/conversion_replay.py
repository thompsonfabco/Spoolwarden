"""Root never replays a journal (D562, D574). A rollback journal can name another file by absolute path and SQLite
deletes it, so a process that is root replays a database's sidecars only in a child process, on private copies, with the
rights of the source folder's owner, or of the Hub's service account when that owner is root, and no others. When that
cannot be done it is refused by name."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from ... import hostlayout, safe_fs
from ...import_adapters import core
from . import conversion_files as files

_WORK = "/var/tmp"      # where a child's working folder is made: the run's folder is closed to the child
_PREFIX = "spoolwarden-replay-"     # names those folders, so that one a killed run left is found and removed
CHILD_TIMEOUT_S = 240   # the child is killed after this: under the datastore check unit's TimeoutStartSec
_END_TRIES = 5          # kills of a child that does not end, a second apart, before it is given up on
_EMPTY_AGE_S = 60       # an empty working folder this old is a killed run's, not one about to be locked
_REMOVE_S = 60          # the longest that removing one working folder goes on
_ERRORS = ("DatabaseError", "OperationalError", "IntegrityError", "DataError", "InternalError", "ProgrammingError",
           "NotSupportedError", "InterfaceError", "Error")     # the sqlite3 errors a child may report by name
# What the child runs (-I -c): the standard library only. argv: check|checkpoint, the database, the URI's query.
_CHILD = """
import json, sqlite3, sys
from contextlib import closing
from pathlib import Path
action, path, query = sys.argv[1:]
try:
    if action == "check":
        with closing(sqlite3.connect(Path(path).as_uri() + "?" + query, uri=True)) as db:
            out = {"ok": db.execute("PRAGMA quick_check").fetchone()[0] == "ok"}
    else:
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("PRAGMA schema_version")
        out = {"ok": True}
except sqlite3.Error as exc:
    out = {"error": type(exc).__name__, "code": getattr(exc, "sqlite_errorcode", None), "text": str(exc)}
except (ValueError, LookupError, RecursionError):
    out = {"ok": False}
print(json.dumps(out))
"""


def _identity(live: core.Source, path: Path) -> tuple[int, int] | None:
    """Who has to replay the database `path`: None when this process is not root, so may itself; else the (uid, gid) of
    the folder's owner, or of the Hub's service account when the folder is root's. Root is never the answer."""
    if not safe_fs.supported() or not safe_fs.really_root():
        return None
    import pwd

    with files.folder(live, path.parent) as dfd:
        top = os.fstat(dfd)
    try:
        if top.st_uid == 0:
            account = pwd.getpwnam(hostlayout.HUB_USER)
            uid, gid = account.pw_uid, account.pw_gid
        else:
            uid, gid = top.st_uid, pwd.getpwuid(top.st_uid).pw_gid
    except KeyError:
        if top.st_uid == 0:
            raise safe_fs.Refused(1, f"{path}: its journal is not replayed: its folder is root's and there is no "
                                  f"{hostlayout.HUB_USER} account to replay it as", str(path)) from None
        uid, gid = top.st_uid, top.st_gid
    if uid == 0 or gid == 0:
        raise safe_fs.Refused(1, f"{path}: its journal is not replayed: uid {uid} has root's rights or group",
                              str(path))
    return uid, gid


def sweep() -> None:
    """Remove what killed replays left, for an abandon."""
    if os.name == "posix":
        _sweep()


def _sweep() -> None:
    """Remove the working folders that runs which were killed left: ours (made by this user) and locked by nobody."""
    import fcntl

    for old in Path(_WORK).glob(f"{_PREFIX}*"):
        try:
            fd = os.open(old, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            continue            # another user's, not a folder, or gone
        try:
            if os.fstat(fd).st_uid == os.geteuid():
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # A new empty one may be a run's that has not locked it yet.
                if os.listdir(fd) or time.time() - os.fstat(fd).st_mtime > _EMPTY_AGE_S:
                    _remove(old)
        except OSError:
            pass                # in use
        finally:
            os.close(fd)


def _remove(top: Path) -> None:
    """Remove a working folder however deep the child nested folders in it: what a folder below holds is moved up to
    the top, so there is no recursion and no path grows. No link is followed. What cannot be removed stays."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(top, flags)
    except OSError:
        return
    moved = 0               # names the entries that were moved up
    until = time.monotonic() + _REMOVE_S
    try:
        progress = True
        while progress and time.monotonic() < until:
            progress = False
            for name in os.listdir(fd):
                try:
                    if not stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                        os.unlink(name, dir_fd=fd)
                    else:
                        sub = os.open(name, flags, dir_fd=fd)
                        try:
                            os.fchown(sub, os.geteuid(), -1)    # its maker can put nothing more in
                            os.fchmod(sub, 0o700)
                            for inner in os.listdir(sub):
                                moved += 1
                                os.rename(inner, f".up{moved}", src_dir_fd=sub, dst_dir_fd=fd)
                        finally:
                            os.close(sub)
                        os.rmdir(name, dir_fd=fd)
                    progress = True
                except OSError:
                    moved += 1      # a taken name: the next round tries another
        os.rmdir(top)
    except OSError:
        pass
    finally:
        os.close(fd)


def _end(child: subprocess.Popen) -> None:
    """Kill a child that has not ended and wait for it, a bounded time: a process that traces it can hold its exit
    back, and then it stays a dead entry that this process does not wait for."""
    for _ in range(_END_TRIES):     # again: a tracer may have stopped it on its way out
        if child.returncode is not None:
            break
        child.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=1)
    child.stdout.close()


class Stage:
    """A folder for private copies of one database. With `who`, only that user's child opens them with SQLite."""

    def __init__(self, source: Path, folder: Path, who: tuple[int, int] | None):
        self.source, self.who = source, who     # the source database (for messages); who replays, None: this process
        self._fd = -1                           # the copies' folder, held once the child's user owns it
        self._lock = -1                         # the folder around it, locked while in use
        self._top = None                        # that folder: this user's, so the child cannot rename the copies'
        if who is None:
            self.path = Path(tempfile.mkdtemp(dir=folder))      # the copies
            return
        import fcntl

        _sweep()
        self._top = Path(tempfile.mkdtemp(prefix=_PREFIX, dir=_WORK))
        try:
            self._lock = os.open(self._top, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fcntl.flock(self._lock, fcntl.LOCK_EX)
            os.fchmod(self._lock, 0o711)        # the child passes through, and can neither list nor change it
            self.path = self._top / "copy"
            self.path.mkdir(mode=0o700)
        except FileNotFoundError:       # stalled so long before the lock that another run's sweep took it for dead
            if self._lock >= 0:
                os.close(self._lock)
            raise safe_fs.Refused(1, f"{source}: its journal was not replayed: the working folder {self._top} was "
                                  "removed before it could be locked. Run the command again", str(source)) from None

    def admit(self, info: os.stat_result, path: Path) -> None:
        """Refused when the replaying user could not read the file where it lies: the copy would hand it over."""
        if self.who is None or info.st_uid == self.who[0]:
            return
        if not info.st_mode & (0o040 if info.st_gid == self.who[1] else 0o004):
            raise safe_fs.Refused(1, f"{path}: uid {self.who[0]}, which replays the journal of {self.source}, may not "
                                  "read it", str(path))

    def _hand_over(self) -> None:
        self._fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        for name in os.listdir(self._fd):
            os.chmod(name, 0o600, dir_fd=self._fd)
            os.chown(name, *self.who, dir_fd=self._fd, follow_symlinks=False)
        os.fchown(self._fd, *self.who)

    def _run(self, action: str, target: Path, query: str) -> dict:
        refused = safe_fs.Refused(1, f"{self.source}: its journal could not be replayed as the owner of its folder "
                                  f"(uid {self.who[0]})", str(self.source))
        try:
            self._hand_over()
            child = subprocess.Popen(      # not run(): that waits without a limit after its kill
                [sys.executable, "-I", "-c", _CHILD, action, str(target), query],
                user=self.who[0], group=self.who[1], extra_groups=[], cwd="/", stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                start_new_session=True,     # not root's terminal
                env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})    # as port_handoff starts its child
            try:
                said, _ = child.communicate(timeout=CHILD_TIMEOUT_S)
            finally:
                _end(child)
            out = json.loads(said) if child.returncode == 0 else None
        except subprocess.TimeoutExpired as exc:
            raise safe_fs.Refused(1, f"{self.source}: replaying its journal did not finish within {CHILD_TIMEOUT_S} "
                                  "seconds and was stopped", str(self.source)) from exc
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise refused from exc
        if not isinstance(out, dict):
            raise refused
        return out

    def check(self, target: Path, query: str) -> bool:
        """PRAGMA quick_check in the child; its sqlite3 error is raised here as that error."""
        out = self._run("check", target, query)
        if "error" in out:
            name = out["error"] if out["error"] in _ERRORS else "DatabaseError"
            exc = getattr(sqlite3, name)(str(out.get("text")))
            exc.sqlite_errorcode = out.get("code")
            raise exc
        return out.get("ok") is True

    def checkpoint(self, target: Path) -> BinaryIO:
        """Replay into the database file in the child; answer the result, opened without following a link."""
        out = self._run("checkpoint", target, "")
        if out.get("ok") is not True:
            raise safe_fs.Refused(1, f"{self.source}: its journal could not be replayed ({out.get('error')})",
                                  str(self.source))
        try:
            fd = safe_fs.open_file(self._fd, target.name, os.O_RDONLY, where=self.source)
        except FileNotFoundError as exc:
            raise safe_fs.Refused(1, f"{self.source}: the replayed copy of it is gone", str(self.source)) from exc
        return os.fdopen(fd, "rb")

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1
        if self._top:
            _remove(self._top)      # the child's user made what is in it
        else:
            shutil.rmtree(self.path, ignore_errors=True)    # follows no link
        if self._lock >= 0:
            os.close(self._lock)
            self._lock = -1


@contextmanager
def stage(live: core.Source, path: Path, names: list[str], folder: Path) -> Iterator[Stage]:
    """A Stage for the database `path`; `names` are the sidecars that will be replayed, none means no replay. Its copies
    lie in `folder`, or where the replaying user can reach them; it is removed on the way out."""
    who = _identity(live, path) if names else None
    made = Stage(path, folder, who)
    try:
        yield made
    finally:
        made.close()
