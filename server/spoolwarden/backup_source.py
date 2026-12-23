"""A root backup's copy of a database that lies where another account can change what its name means: a child with
that service account's rights opens it, so this process never does (F65, D641)."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys

from . import backup_io as bio, config

# What the child runs (-I -c), the standard library only. argv: the database, then the device and inode of the file
# root looked at. It makes SQLite's online copy in a folder of its own and writes that file to standard output, which
# is root's scratch file. mode=rw, so that closing as the last connection removes the -wal and -shm files; SQLite
# opens a file the account may not write read-only.
_COPY = """
import os, shutil, sqlite3, stat, sys, tempfile
from contextlib import closing
from urllib.parse import quote
path, seen = sys.argv[1], (int(sys.argv[2]), int(sys.argv[3]))
changed = "the database changed while it was being opened"
def held():
    for n in os.listdir("/proc/self/fd"):
        try:
            got = os.fstat(int(n))
        except (OSError, ValueError):
            continue
        if (got.st_dev, got.st_ino) == seen:
            return True
    return False
now = os.lstat(path)
if not stat.S_ISREG(now.st_mode) or now.st_nlink != 1 or (now.st_dev, now.st_ino) != seen:
    raise SystemExit(changed)
own = tempfile.mkdtemp(prefix="spoolwarden-copy-")
try:
    copy = os.path.join(own, "copy.db")
    with closing(sqlite3.connect("file:" + quote(path) + "?mode=rw", uri=True)) as source:
        source.execute("SELECT count(*) FROM sqlite_master").fetchone()
        if not held():
            raise SystemExit(changed)
        with closing(sqlite3.connect(copy)) as dest:
            source.backup(dest)
    with open(copy, "rb") as made:
        shutil.copyfileobj(made, sys.stdout.buffer, 1 << 20)
finally:
    shutil.rmtree(own, ignore_errors=True)
"""
_TIMEOUT_S = 3600  # the child is killed after this: its account can stop it or keep the database locked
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

    try:
        with bio.create_excl(copy) as out:
            subprocess.run([sys.executable, "-I", "-c", _COPY, str(db), str(pinned.st_dev), str(pinned.st_ino)],
                           stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.PIPE, text=True, errors="replace",
                           cwd="/", start_new_session=True, timeout=_TIMEOUT_S, check=True, user=uid,
                           group=pwd.getpwnam(user).pw_gid, extra_groups=[],
                           env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
    except (KeyError, OSError, subprocess.SubprocessError) as exc:
        raise CopyFailed(f"{db}: the account {user} could not copy it ({_reason(exc)}); no backup was written") from exc


def _reason(exc: Exception) -> str:
    """One printable line of limited length that says why the child made no copy."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"not finished within {exc.timeout} s"
    text = str(exc)
    if isinstance(exc, subprocess.CalledProcessError):
        lines = (exc.stderr or "").strip().splitlines()  # the last one names the error
        text = lines[-1] if lines else f"the copy ended with status {exc.returncode}"
    return "".join(c if c.isprintable() else " " for c in text)[:_REASON_LIMIT]
