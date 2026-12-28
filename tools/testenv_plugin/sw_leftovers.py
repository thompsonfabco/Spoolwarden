"""Stops and removes what a killed test run left: temp folders, and the PostgreSQL servers that run from them.

A test that starts a server marks its temp folder with `own()`. `sweep()` acts only on a folder whose mark this account
wrote, in this pid namespace, and whose owning process is gone, and signals only a process id that a server's own lock file names and whose working folder is
that server's data folder. Nothing is matched by program name. Linux only; elsewhere both calls do nothing.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path

MARK = ".sw-owner"                                          # "<pid> <start time> <pid namespace>" of the maker
_RUN_TEMP = re.compile(r"sw-run\.[A-Za-z0-9]{6}")           # testenv.sh's TMPDIR: marked folders lie one level down
_RAM_RUN = re.compile(r"run\.[A-Za-z0-9]{6}")               # testenv.sh's run folder in SPOOLWARDEN_TEST_RAMDIR
_LINUX = sys.platform.startswith("linux")                   # /proc tells whether a process lives and where it works
_WAIT_S = 15.0                                              # how long a server has to stop before SIGKILL


def _started(pid: int) -> str | None:
    """When process `pid` started (clock ticks since boot), or None when it is gone. A reused pid differs in this."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return None if fields[0] == "Z" else fields[19]


def _namespace() -> str:
    """This process's pid namespace. A pid and its start time mean nothing to a process in another one."""
    return os.readlink("/proc/self/ns/pid")


def own(folder: os.PathLike | str) -> Path:
    """Record this process as the owner of `folder`, and return the folder."""
    folder = Path(folder)
    if _LINUX:
        tmp = folder / f"{MARK}.new"
        tmp.write_text(f"{os.getpid()} {_started(os.getpid())} {_namespace()}\n", encoding="ascii")
        os.replace(tmp, folder / MARK)
    return folder


def _abandoned(folder: Path) -> bool:
    try:
        # the mark's account, not the folder's: a run as root gives its cluster folders to postgres after marking them
        if folder.is_symlink() or (folder / MARK).lstat().st_uid != os.geteuid():
            return False
        pid, start, namespace = (folder / MARK).read_text(encoding="ascii").split()
        return namespace == _namespace() and _started(int(pid)) != start
    except (OSError, ValueError):
        return False                                        # not marked, or not readable: not ours to touch


def _folders(roots) -> list[Path]:
    """The folders in `roots`, and those inside a run's own temp folder there."""
    found: list[Path] = []
    for root in roots:
        try:
            children = [p for p in Path(root).iterdir() if p.is_dir() and not p.is_symlink()]
        except OSError:
            continue
        for child in children:
            found.append(child)
            if _RUN_TEMP.fullmatch(child.name):
                found += _folders([child])
    return found


def _default_roots() -> list[Path]:
    temp = Path(tempfile.gettempdir())
    roots = [Path("/tmp"), temp]
    if _RUN_TEMP.fullmatch(temp.name):                      # inside testenv.sh: earlier runs' folders lie beside it
        roots.append(temp.parent)
    ram = os.environ.get("SPOOLWARDEN_TEST_RAMDIR")
    if ram and os.path.isdir(ram):
        roots.append(Path(ram))
        roots += [p / "temp" for p in Path(ram).iterdir() if _RAM_RUN.fullmatch(p.name)]
    return list(dict.fromkeys(roots))


def _works_in(pid: int, data: str) -> bool:
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd").removesuffix(" (deleted)")
    except OSError:
        return False
    return cwd == os.path.realpath(data)


def _servers(folder: Path):
    """(pid, data folder) of each server with its data folder or its Unix socket below `folder`."""
    for here, _dirs, files in os.walk(folder):
        for name in files:
            if name != "postmaster.pid" and not (name.startswith(".s.PGSQL.") and name.endswith(".lock")):
                continue
            try:
                lines = Path(here, name).read_text(encoding="utf-8", errors="replace").splitlines()
                pid, data = int(lines[0]), lines[1]         # both files start with the server's pid and data folder
            except (OSError, ValueError, IndexError):
                continue
            if pid > 1:
                yield pid, data


def _stop(pid: int, data: str, account: int) -> bool:
    """Stop the server `pid` if it works in `data`; False when it is still there afterwards. `account` owns the folder:
    a lock file there is its owner's word, so a root sweep signals no other account's process on it."""
    for sig in (signal.SIGQUIT, signal.SIGKILL):            # SIGQUIT is PostgreSQL's immediate shutdown
        if _started(pid) is None or not _works_in(pid, data):
            return True
        try:
            if os.stat(f"/proc/{pid}").st_uid != account:
                return False
            os.kill(pid, sig)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        end = time.monotonic() + _WAIT_S
        while _started(pid) is not None and time.monotonic() < end:
            time.sleep(0.05)
    return _started(pid) is None


def _remove(folder: Path) -> bool:
    """Remove `folder`, the mark last: what cannot be removed stays marked, for a later sweep. True when it is gone."""
    try:
        for child in folder.iterdir():
            if child.name == MARK:
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
        if [child.name for child in folder.iterdir()] != [MARK]:
            return False
        (folder / MARK).unlink()
        folder.rmdir()
    except OSError:                                         # not removable, or another sweep took it first
        return False
    return True


def sweep(roots=None) -> list[Path]:
    """Stop the servers of abandoned folders in `roots` and remove those folders; returns the removed ones."""
    if not _LINUX:
        return []
    removed: list[Path] = []
    for folder in _folders(_default_roots() if roots is None else roots):
        if not _abandoned(folder):
            continue
        # every server is tried, also after one did not stop
        try:
            account = folder.stat().st_uid
        except OSError:                                     # another sweep removed it
            continue
        if not all([_stop(pid, data, account) for pid, data in _servers(folder)]):
            print(f"note: a PostgreSQL server of the dead run in {folder} did not stop", file=sys.stderr)
            continue
        if _remove(folder):
            removed.append(folder)
    return removed


if __name__ == "__main__":
    for gone in sweep():
        print(f"==> removed {gone}, left by a killed test run")
