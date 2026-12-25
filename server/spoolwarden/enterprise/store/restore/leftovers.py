"""The work folder of a restore (of the database, or of a backup zip) holds the opened, unencrypted backup. A killed
run leaves it (D546): it is removed by the next restore or drill, and by the resume or abandon that ends the restore.

Only a folder this program made: the work folder's name, this account (root) as owner and mode 0700; never through a
link, never one a running process holds, and none while a restore can still be resumed. The run's mark inside is on the
disk before the first unencrypted byte; a folder whose mark a reset lost or cut short is a left one like any other.
Never a leftover that is, or holds, the file the running command was given (`keeping`)."""
from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path

from .... import backup_io as bio
from ....backup import policy
from . import journal as restore_journal
from .journal import Refused

log = logging.getLogger(__name__)  # for work folders of earlier runs that could not be removed

PREFIX = ".restore-db-"                 # the start of a database restore's work folder name
DEC_PREFIX = ".restore-dec-"            # the same for the restore of a backup zip and `db restore ZIP`
MARK = ".restore-work"                  # the file in a work folder that says this program made it
_MARK_TEXT = b"spoolwarden database restore\n"   # what that file holds
_MADE = re.compile(f"(?:{re.escape(PREFIX)}|{re.escape(DEC_PREFIX)})[a-z0-9_]{{8}}")  # a work folder as mkdtemp names it
_KEPT: ContextVar[tuple[str, ...]] = ContextVar("kept", default=())  # the real paths of the files given to commands


def _parent() -> Path:
    return policy._scratch_parent() or Path(tempfile.gettempdir())


@contextlib.contextmanager
def keeping(given: Path | str | None) -> Iterator[None]:
    """While this runs, no cleaning removes a leftover that is or holds `given`, the file the command was given."""
    token = _KEPT.set(_KEPT.get() + ((os.path.realpath(given),) if given else ()))
    try:
        yield
    finally:
        _KEPT.reset(token)


def _holds_given(left: Path) -> bool:
    """By real paths, so a given file reached through a link counts."""
    real = Path(os.path.realpath(left))
    return any(Path(given).is_relative_to(real) for given in _KEPT.get())


def _lock(folder: Path) -> int | None:
    """An exclusive lock on the folder itself, as its open descriptor; None for a link, a folder of another account or
    of other rights, or one a running restore holds. The lock goes with the process, however it ends."""
    import fcntl
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def _dead() -> Iterator[Path]:
    """Every work folder left by a run that no longer exists, each held while the caller has it."""
    if os.name == "nt":
        return
    for folder in (f for prefix in (PREFIX, DEC_PREFIX) for f in _parent().glob(f"{prefix}*")):
        if not _MADE.fullmatch(folder.name) or _holds_given(folder):
            continue
        fd = _lock(folder)
        if fd is None:
            continue
        try:
            yield folder
        finally:
            os.close(fd)


def _resumable() -> bool:
    try:
        return restore_journal.load() is not None
    except (Refused, OSError):
        return True             # what cannot be read is taken for unfinished


def drop_uploads() -> None:
    """Remove the setup page's upload copies, and their notes, of restores that no longer run. None while a restore is
    unfinished, and never the copy a running restore holds."""
    if _resumable():
        return
    folder = policy.backups_dir()
    notes: dict[str, list[Path]] = {}    # upload copy -> the files kept beside it
    for name, _seen in bio.list_regular(folder):
        copy = name.removesuffix(".password").removesuffix(".import.xml")
        if policy.JOB_UPLOAD.fullmatch(copy):
            beside = notes.setdefault(copy, [])
            if name != copy:
                beside.append(folder / name)
    for copy, beside in notes.items():
        if _holds_given(folder / copy):
            continue
        bio.remove_unheld(folder / copy, *beside)


def remove() -> None:
    """Remove what killed runs left. Nothing while a restore is unfinished."""
    drop_uploads()      # the uploaded copy too
    remove_work_folders()


def remove_work_folders() -> None:
    """remove() without the upload copies, for a run whose input may be one that nothing holds."""
    if _resumable():
        return
    for folder in _dead():
        shutil.rmtree(folder, ignore_errors=True)
        if folder.exists():
            log.warning("restore: could not remove the work folder %s of an earlier run", folder)


def notice() -> str:
    """For check-start: the folders killed runs left, named; "" when there is none."""
    found = [str(folder) for folder in _dead()]
    if not found:
        return ""
    return ("a stopped restore left its unencrypted work folder, which the next restore or restore drill "
            "removes (after --resume or --abandon when one is unfinished): " + ", ".join(found))


def _write_mark(work: Path) -> None:
    """The mark, with its name and the folder's own name on the disk before the caller writes anything else."""
    with open(work / MARK, "xb") as mark:
        mark.write(_MARK_TEXT)
        mark.flush()
        os.fsync(mark.fileno())
    if os.name == "nt":
        return
    for folder in (work, work.parent):
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextlib.contextmanager
def work_folder(prefix: str = PREFIX) -> Iterator[Path]:
    """This run's own work folder, held and marked for as long as it runs and removed afterwards."""
    with bio.scratch_dir(policy._scratch_parent(), prefix) as work:
        fd = None if os.name == "nt" else _lock(work)
        if fd is None and os.name != "nt":      # without the lock another run could remove it while it is in use
            raise Refused("work", f"the work folder {work} could not be held; nothing was changed")
        try:
            _write_mark(work)
            yield work
        finally:
            if fd is not None:
                os.close(fd)
