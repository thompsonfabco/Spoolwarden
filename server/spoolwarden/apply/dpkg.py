"""A package install that a reset cut: dpkg is left interrupted and apt refuses every install until it is finished."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from .systemd_units import _AGAIN, ApplyError, _Exec, _under

LOCKS = ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock")    # held by whoever installs or removes packages
JOURNAL = "/var/lib/dpkg/updates"            # numbered files here are what apt calls "dpkg was interrupted"
WAIT_S = 300                                 # as long as apt itself waits for the lock (systemd_units.APT)
# asks nothing; a settings file the owner changed stays as it is
CONFIGURE = ["env", "DEBIAN_FRONTEND=noninteractive", "dpkg", "--force-confdef", "--force-confold", "--configure", "-a"]


def interrupted(root: Path) -> bool:
    try:
        return any(name.isdigit() for name in os.listdir(_under(root, JOURNAL)))
    except OSError:
        return False


def _holder(root: Path) -> str:
    """The program that holds dpkg's lock, by name and process id; "" when the lock is free."""
    try:
        import fcntl
    except ImportError:    # the Windows Hub has no dpkg
        return ""
    for lock in LOCKS:
        try:
            fd = os.open(_under(root, lock), os.O_RDWR)
        except OSError:
            continue
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)    # given back by the close
        except OSError:
            return _name_of(os.fstat(fd).st_ino)
        finally:
            os.close(fd)
    return ""


def _name_of(inode: int) -> str:
    try:
        for line in Path("/proc/locks").read_text(encoding="ascii").splitlines():
            words = line.split()    # "1: POSIX ADVISORY WRITE <pid> <major>:<minor>:<inode> 0 EOF"
            if words[1] != "->" and words[5].rsplit(":", 1)[-1] == str(inode):
                name = Path(f"/proc/{words[4]}/comm").read_text(encoding="utf-8", errors="replace").strip()
                return f"{name} (process {words[4]})"
    except (OSError, IndexError):
        pass
    return "another program"


def finish_cut(ex: _Exec) -> None:
    """Called before an apt call of the Hub's: finish what dpkg left undone, only when dpkg says so. Another program
    that works on the packages is waited for, never stopped. ApplyError when it stays, or when dpkg cannot finish."""
    if ex.dry or not interrupted(ex.root):    # a running install has these files too: judged again once it is over
        return
    end = time.monotonic() + WAIT_S
    told = False    # the waiting is said once
    while holder := _holder(ex.root):
        if time.monotonic() >= end:
            raise ApplyError(f"{holder} still holds the lock of the system's packages after {WAIT_S // 60} minutes; "
                             "nothing was taken from it", fix=f"wait until it has ended, then {_AGAIN}")
        if not told:
            print(f"Waiting for {holder} to finish with the system's packages…", flush=True)
            told = True
        time.sleep(2)
    if not interrupted(ex.root):
        return
    print("A package install was cut off: finishing it first (dpkg --configure -a).")
    try:
        ex.cmd(CONFIGURE)
    except (subprocess.CalledProcessError, OSError) as e:
        raise ApplyError("the package install that was cut off could not be finished (`dpkg --configure -a` failed; "
                         "see the messages above)",
                         fix=f"run `sudo dpkg --configure -a`, mend what it names, then {_AGAIN}") from e
