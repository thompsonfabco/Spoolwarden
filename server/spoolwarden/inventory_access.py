"""The native inventory service's account in the Hub's settings folder (D642). It has to see whether the restore marker
(etc/enterprise/restore-pending.xml) is there, or it must take a restore as running: so it may search the two folders
on the way, by a POSIX ACL entry of its own (acl.py), and do nothing else there. It gets no group and may not list a
name. Search also opens what every account may read by its name, so each such file in those two folders gets an entry
that gives this account nothing."""
from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

from . import acl

USER = "spoolwarden-inventory"  # the account of the inventory service and of its printer listener
SUBFOLDER = "enterprise"        # the folder below the settings folder that holds the restore marker
NO_ACL = (                      # what apply prints where the account cannot be given its search
    "The file system of {etc} keeps no access lists, so the inventory service cannot see whether a restore is "
    "running and stays closed while the database holds the data. Keep {etc} on a file system with POSIX ACLs.")


def _uid() -> int | None:
    """The account's uid; None where there is nothing to set (no such account, no extended attributes)."""
    if not acl.supported():
        return None
    import pwd
    try:
        return pwd.getpwnam(USER).pw_uid
    except KeyError:
        return None


def _open_to_all(folder: Path) -> list[Path]:
    """What in `folder` every account may read or enter; a link is left alone, and so is the marker's folder."""
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    found = []
    for name in names:
        try:
            mode = os.lstat(folder / name).st_mode
        except FileNotFoundError:
            continue
        if mode & stat.S_IRWXO and not stat.S_ISLNK(mode) and name != SUBFOLDER:
            found.append(folder / name)
    return found


def grant(etc: Path) -> None:
    """Search only on `etc` and its enterprise folder, after closing what that would open. Run it again after anything
    that makes these folders anew. A file system without ACLs stays closed, and says so."""
    uid = _uid()
    if uid is None:
        return
    try:
        for folder in (etc, etc / SUBFOLDER):
            for path in _open_to_all(folder):
                acl.grant(path, {uid: 0})
            acl.grant(folder, {uid: acl.X})
    except OSError as e:
        if e.errno not in (errno.EOPNOTSUPP, errno.ENOTSUP):
            raise
        print(NO_ACL.format(etc=etc))


def revoke(etc: Path) -> None:
    """Take the account's entries off again, the search first."""
    uid = _uid()
    if uid is None:
        return
    for folder in (etc / SUBFOLDER, etc):
        acl.revoke(folder, {uid})
        for path in _open_to_all(folder):
            acl.revoke(path, {uid})


def shield(path: Path) -> None:
    """For a writer of a file every account may read, before the file takes its name: where the account may search the
    folder, this file gives it nothing."""
    uid = _uid()
    if uid is not None and acl.users_of(path.parent).get(uid, 0) & acl.X:
        acl.grant(path, {uid: 0})
