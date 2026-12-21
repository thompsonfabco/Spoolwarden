"""The first-run file: what the Getting started panel needs that cannot be computed.

One XML file, `firstrun.xml`, in the Hub's STATE folder (never beside the config file: the Hub cannot write there):

    <firstrun version="1" hidden="false" finished="false"><answered what="name"/>...</firstrun>

  - `hidden`: the owner pressed Hide, or the Hub was updated from a version without the panel, or restored from a backup.
  - `finished`: every shown step was done and the panel said "All set" once; it never shows again.
  - `answered`: the three steps whose "done" is a fact of the past, not of the present: `name`, `storage`, `features`
    (the installer's question was answered, the page saved it once, or Keep was pressed).

Owned like storage.xml: the state folder's owner, mode 644, written by a temporary file and a rename under a lock,
never through a symbolic link. Written by the installer (as root) and by the Hub process itself (Hide, Show, Keep, the
marks); never through the root helper. A start never fails for it: a file that is missing, unreadable, a link or not
valid reads as hidden, and a write that fails returns False and changes nothing else.

Run as a program (`python -I -m spoolwarden.firstrun new [WHAT...] | mark WHAT | hidden`) for install.sh.
"""
from __future__ import annotations

import contextlib
import errno
import logging
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from . import config, datastore_mode, locks, moved_store, pairing

log = logging.getLogger("spoolwarden.firstrun")

FILE = "firstrun.xml"
VERSION = "1"
MODE = 0o644
MARKS = ("name", "storage", "features")         # the steps answered once (their ids in the panel's contract)
DONE_STEPS = ("name", "storage", "features", "reader", "key", "printer", "slots", "phone", "passphrase", "pc", "spool",
              "backup")

_LOCK = locks.ProcessLock(lambda: config.paths().state / "firstrun.lock")


@dataclass(frozen=True)
class FirstRun:
    hidden: bool = True              # no file (an updated Hub) or an unreadable one: hidden
    finished: bool = False
    answered: frozenset = frozenset()
    present: bool = False            # the file exists and was read
    done: frozenset[str] = frozenset()

    @property
    def shows(self) -> bool:
        """Does the panel show: a file of this version or later is there, not hidden, not finished."""
        return self.present and not self.hidden and not self.finished


def _file() -> Path:
    return config.paths().state / FILE


def _in_database() -> bool:
    """True when the state is a row in the database; else the file's guard, as before."""
    if moved_store.in_database("M12"):
        return True
    datastore_mode.guard_store("M12", _file(), backend="file")
    return False


def _db():
    from .enterprise.store.repos import intake_state_c   # lazily: the database packages are not always installed
    return intake_state_c


@contextlib.contextmanager
def _locked(in_db: bool):
    """What a load-change-save holds: the file lock, and in the database one write transaction with its own lock."""
    with _LOCK, (moved_store.transaction("firstrun") if in_db else contextlib.nullcontext()):
        yield


def _to_doc(st: FirstRun) -> dict:
    return {"hidden": st.hidden, "finished": st.finished, "answered": [w for w in MARKS if w in st.answered],
            "done": [w for w in DONE_STEPS if w in st.done]}


def _from_doc(doc: dict) -> FirstRun:
    return FirstRun(hidden=doc.get("hidden") is True, finished=doc.get("finished") is True,
                    answered=frozenset(w for w in doc.get("answered") or () if w in MARKS), present=True,
                    done=frozenset(w for w in doc.get("done") or () if w in DONE_STEPS))


def _to_xml(st: FirstRun) -> str:
    marks = "".join(f"<answered what={quoteattr(w)}/>" for w in MARKS if w in st.answered)
    done_marks = "".join(f"<done what={quoteattr(w)}/>" for w in DONE_STEPS if w in st.done)
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<firstrun version={quoteattr(VERSION)} '
            f'hidden={quoteattr(str(st.hidden).lower())} finished={quoteattr(str(st.finished).lower())}>'
            f"{marks}{done_marks}</firstrun>\n")


def _from_xml(data: bytes) -> FirstRun:
    root = DET.fromstring(data)
    if root.tag != "firstrun":
        raise ValueError("not a firstrun file")
    flag = lambda v: str(v).strip().lower() == "true"          # noqa: E731
    marks = frozenset(e.get("what") for e in root.findall("answered") if e.get("what") in MARKS)
    done = frozenset(e.get("what") for e in root.findall("done") if e.get("what") in DONE_STEPS)
    return FirstRun(hidden=flag(root.get("hidden")), finished=flag(root.get("finished")),
                    answered=marks, present=True, done=done)


def _read() -> FirstRun | None:
    """The file as written, None when there is none. Raises OSError or ValueError for one that cannot be read."""
    if _in_database():
        with moved_store.reading() as tx:
            doc = _db().read(tx, "firstrun")
        return None if doc is None else _from_doc(doc)
    f = _file()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(f, flags)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise ValueError(f"{f.name} is a symbolic link") from None
        raise
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(65536)
    try:
        return _from_xml(data)
    except (DET.ParseError, DefusedXmlException, UnicodeDecodeError) as e:
        raise ValueError(f"{f.name} is not valid: {e}") from None


def load() -> FirstRun:
    """The saved state; never raises. A missing or unreadable file reads as hidden (the panel is not forced on a Hub
    that was installed before it, and a broken file changes nothing else)."""
    try:
        return _read() or FirstRun()
    except (OSError, ValueError, datastore_mode.DatastoreRefused) as e:
        log.warning("first-run file not read, the Getting started panel stays hidden: %s", e)
        return FirstRun()


def _write(st: FirstRun) -> None:
    if _in_database():
        with moved_store.transaction("firstrun") as tx:
            _db().save(tx, "firstrun", _to_doc(st))
        return
    f = _file()
    try:
        if stat.S_ISLNK(os.lstat(f).st_mode):
            raise OSError(errno.ELOOP, f"{f.name} is a symbolic link")
    except FileNotFoundError:
        pass
    pairing.make_state_dir(f.parent)
    pairing._write_atomic(f, _to_xml(st).encode("utf-8"), MODE, state_owned=True)


def _change(update, create: bool = False) -> bool:
    """Read, let `update(state)` return the new one (or None for no change), write: under the lock. False when nothing
    was written because the file cannot be used or the write failed; never raises."""
    in_db = _in_database()
    try:
        with _locked(in_db):
            try:
                now = _read()
            except (OSError, ValueError):
                return False                     # an unreadable file is left as it is
            if now is None and not create:
                now = FirstRun()
            new = update(now or FirstRun(hidden=False, present=True))
            if new is None or new == now:
                return now is not None
            _write(FirstRun(new.hidden, new.finished, new.answered, True, new.done))
            return True
    except OSError as e:
        log.warning("first-run file not written: %s", e)
        return False


def install_first(answered=()) -> bool:
    """The installer's first install: make the file with the panel shown and the steps the installer asked marked. A
    file that is already there is not touched (a re-run is not a first install)."""
    marks = frozenset(w for w in answered if w in MARKS)
    in_db = _in_database()
    try:
        with _locked(in_db):
            if in_db:
                try:
                    there = _read() is not None
                except ValueError:
                    there = True                     # an unreadable row is left as it is
            else:
                there = _file().exists() or os.path.islink(_file())
            if there:
                return False
            _write(FirstRun(hidden=False, answered=marks, present=True))
            return True
    except OSError as e:
        log.warning("first-run file not written: %s", e)
        return False


def mark(what: str) -> bool:
    """Step `what` (name, storage, features) is answered: saved on the page once, asked by the installer, or Keep."""
    if what not in MARKS:
        raise ValueError(f"unknown step {what!r}")
    return _change(lambda s: FirstRun(s.hidden, s.finished, s.answered | {what}, True, s.done))


def mark_done(what: str) -> FirstRun:
    """Step `what` was marked done by the user."""
    if what not in DONE_STEPS:
        raise ValueError(f"unknown step {what!r}")
    _change(lambda s: FirstRun(s.hidden, s.finished, s.answered, True, s.done | {what}))
    return load()


def set_hidden(hidden: bool) -> bool:
    """Hide this list (True) or Show (False)."""
    return _change(lambda s: FirstRun(bool(hidden), s.finished, s.answered, True, s.done))


def finish() -> bool:
    """Every shown step is done and "All set" was said once: the panel is gone for good."""
    return _change(lambda s: FirstRun(s.hidden, True, s.answered, True, s.done))


def hide_after_restore() -> bool:
    """A Hub restored from a backup starts hidden: the backup's file (if it carried one) is hidden, and a backup from
    before the panel gets a hidden file."""
    return _change(lambda s: FirstRun(True, s.finished, s.answered, True, s.done), create=True)


def _main(argv: list[str]) -> int:
    if argv[:1] == ["new"] and all(w in MARKS for w in argv[1:]):
        install_first(argv[1:])
        return 0
    if len(argv) == 2 and argv[0] == "mark" and argv[1] in MARKS:
        return 0 if mark(argv[1]) else 1
    print("usage: python -I -m spoolwarden.firstrun new [name|storage|features ...] | mark name|storage|features",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
