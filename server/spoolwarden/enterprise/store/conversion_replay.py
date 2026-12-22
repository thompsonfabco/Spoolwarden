"""Root never replays a journal it was handed (D562). A rollback journal can name another file by absolute path and
SQLite deletes it, so a copy of a service user's database with its sidecars is replayed in a child process that has the
rights of the source folder's owner and no others. When that cannot be done it is refused by name."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from ... import safe_fs
from ...import_adapters import core
from . import conversion_files as files

_WORK = "/var/tmp"      # where a child's working folder is made: the run's folder is closed to the child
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


def _identity(live: core.Source, path: Path, names: list[str]) -> tuple[int, int] | None:
    """Who has to replay the database `path`, whose sidecars among `names` are there: None when this process may (it
    is not root, or nobody but root can write any of it), else the (uid, gid) of the folder's owner."""
    if not safe_fs.supported() or not safe_fs.really_root():
        return None
    import pwd

    with files.folder(live, path.parent) as dfd:
        top = os.fstat(dfd)
        infos = [top] + [i for n in names if (i := files.look(dfd, n, path.with_name(n))) is not None]
    if all(i.st_uid == 0 and not i.st_mode & (0o022 if i.st_gid else 0o002) for i in infos):
        return None
    if top.st_uid == 0:
        raise safe_fs.Refused(1, f"{path}: its journal is not replayed: others than root can write it, and its folder "
                              "is root's, so there is no other user to replay it as", str(path))
    try:
        gid = pwd.getpwuid(top.st_uid).pw_gid
    except KeyError:
        gid = top.st_gid
    if gid == 0:
        raise safe_fs.Refused(1, f"{path}: its journal is not replayed: the owner of its folder (uid {top.st_uid}) "
                              "has no group but root's", str(path))
    return top.st_uid, gid


class Stage:
    """A folder for private copies of one database. With `who`, only that user's child opens them with SQLite."""

    def __init__(self, source: Path, folder: Path, who: tuple[int, int] | None):
        self.source, self.who = source, who     # the source database (for messages); who replays, None: this process
        self.path = Path(tempfile.mkdtemp(dir=folder if who is None else _WORK))      # the copies
        self._fd = -1                           # the folder, held before the child's user may rename it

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
            done = subprocess.run(
                [sys.executable, "-I", "-c", _CHILD, action, str(target), query],
                user=self.who[0], group=self.who[1], extra_groups=[], cwd="/", stdin=subprocess.DEVNULL,
                capture_output=True, text=True, check=False,
                env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})    # as port_handoff starts its child
            out = json.loads(done.stdout) if done.returncode == 0 else None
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
        fd = safe_fs.open_file(self._fd, target.name, os.O_RDONLY, where=self.source)
        return os.fdopen(fd, "rb")

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1
        shutil.rmtree(self.path, ignore_errors=True)    # follows no link


@contextmanager
def stage(live: core.Source, path: Path, names: list[str], folder: Path) -> Iterator[Stage]:
    """A Stage for the database `path`; `names` are the sidecars that will be replayed, none means no replay. Its copies
    lie in `folder`, or where the replaying user can reach them; it is removed on the way out."""
    who = _identity(live, path, [path.name, *names]) if names else None
    made = Stage(path, folder, who)
    try:
        yield made
    finally:
        made.close()
