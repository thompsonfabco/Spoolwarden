"""`sudo spoolwarden datastore discard-damaged`: remove the damaged records of the shopping list, recalls,
preferences, slot maps and extra fields and settings, which stop a conversion.

Damaged is what the preflight says (`damaged_records.damaged` over the import's own reader, through `core.run`), never a
second rule; this module only finds where in the file each such record is. For each file: under the locks of the Hub's
own writers of that store it reads the file again and must find exactly what was shown, copies the whole file into a new
root-only folder (synced), removes only those records in one step (SQLite: one transaction; JSON: a synced temporary
file and a rename; a slot map: its files, the XML last), and reads it again: the sound records must be as they were. A
file that cannot be read as a whole is never touched.

As root, no SQLite store is opened in root's own process (D594): a process with the rights of its folder's owner, as
the conversion's replay child has, lists it and removes from it, and is killed after that child's time limit. It reads
the bytes through the checked folder (F47), holding SQLite's shared lock, and SQLite reads that copy. On Linux closing
any plain descriptor of the file drops every lock the process holds on it, so a process that lists its own store (the
Hub's Checks) lets SQLite alone open it. The removal holds the file it checked and the write lock from its read to the
commit, goes on only when SQLite reads that file's bytes, and reports success only when the name still is that file and
it holds what was committed. What that process answers is not root's own: an answer of another form is refused, and its
texts are escaped before they are shown.

What keeps a store from being read or written, and what to do about it, is what this process sees itself (`_look`),
never a text of that process. It is said in words; no command to change an owner or a mode is printed (D654)."""
from __future__ import annotations

import errno
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import BinaryIO

from ... import config, hostlayout, locks, pairing, safe_fs, work_admission
from ... import datastore_mode as dm
from ...import_adapters import core
from ...station.page import catalogue_text
from . import conversion_files as files
from . import conversion_freeze, conversion_replay, import_registry
from .damaged_records import COMMAND, DAMAGED, SETTLES, SLOT_MAP, damaged, linked, unfinished, whole_file

KEEP = conversion_freeze.WORK       # the copies' folder: root's alone; purge removes it, a plain uninstall names it
LOCK_WAIT = 10.0                    # seconds to wait for a writer's lock before refusing
NOT_A_DATABASE = b"not a database\n"    # the copy of a file SQLite cannot read as a whole: the reader refuses it whole
PENDING_BYTE = 0x40000000           # SQLite's lock bytes in a database file: a writer that waits to write
RESERVED_BYTE = PENDING_BYTE + 1    # held by the one writer that has begun, as long as its journal is live
SHARED_FIRST = PENDING_BYTE + 2     # the first of the bytes a reader locks
SHARED_SIZE = 510                   # how many of them there are
CHILD = ("import sys; sys.path.insert(0, sys.argv[1]); "
         "from spoolwarden.enterprise.store.damaged_discard import _child; _child()")  # the removal's own process
MAP_FORMS = ("slotmap.json.sha256", "slotmap.json", "slotmap.xml")  # a slot map's files, removed XML last: no twin left
MAP_WRITERS = (hostlayout.HUB_UNIT, hostlayout.WEB_UNIT, hostlayout.MOONRAKER_INVENTORY_UNIT)  # hold no shared lock
TABLES = {          # SQLite stores: code -> (table, its rows in the reader's order, the place's words, key columns)
    "M19": (("preferences", "SELECT rowid, scope, authority FROM preferences ORDER BY scope, authority", "row",
             ("scope", "authority")),),
    "I02": (("field", "SELECT rowid, entity, key FROM field ORDER BY entity, key", "field record", ("entity", "key")),
            ("setting", "SELECT rowid, key FROM setting ORDER BY key", "setting record", ("key",))),
}
DELETES = {         # table -> the fixed statement that removes one of its rows by rowid (no table name is formatted in)
    "preferences": "DELETE FROM preferences WHERE rowid = ?",
    "field": "DELETE FROM field WHERE rowid = ?",
    "setting": "DELETE FROM setting WHERE rowid = ?",
}
BACKENDS = {"M19": "sqlite"}        # the guard's backend where it is not "file"


class Refused(Exception):
    """Nothing was removed from this file, or (said in the text) not all; the text says why and where the copy is."""


@dataclass(frozen=True)
class Record:
    line: str                       # store, key and reason, as shown to the owner
    key: tuple                      # what is removed: JSON keys, (table, rowid) or (the printer's folder name,)


@dataclass
class Plan:
    """The damaged records of one file (for a slot map: of one printer's folder)."""
    code: str                                           # the store's code, a key of DAMAGED
    path: Path                                          # the file, or the printer's folder
    records: list[Record] = field(default_factory=list)     # what would be removed
    blocked: list[str] = field(default_factory=list)        # damaged records this command does not remove, and why
    unfinished: bool = False        # a journal a power cut left stands beside the SQLite file: SQLite settles it
    fix: str = ""                   # what keeps the store from being used, and what it should be (`_wrong`)
    unread: bool = False            # the store was not looked into: nothing is known of its records
    link: bool = False              # a link stands among the printer folders, as root's own look at them found

    @property
    def shown_path(self) -> str:
        return _safe(str(self.path))

    @property
    def store(self) -> str:
        return DAMAGED[self.code][0]

    @property
    def shown(self) -> tuple:
        return tuple(r.line for r in self.records), tuple(self.blocked)

    @property
    def advice(self) -> str:
        """What to do about a file this command does not touch."""
        if self.link:
            also = f"; {self.fix}" if self.fix else ""
            return (f"remove the link itself (never what it points to) in {self.shown_path} and put the printer's own "
                    f"folder there{also}")
        if self.fix:
            return f"this file is not changed: {self.fix}"
        if self.unread:
            return "this file is not changed: it could not be looked into; run this command again"
        if self.unfinished:
            return f"this file is not changed: {SETTLES.format(path=self.shown_path)}"
        remap = "map that printer's slots again in the Hub, or " if self.code == SLOT_MAP else ""
        return (f"this file is not changed: {remap}restore {self.shown_path} from a backup "
                "(`sudo spoolwarden restore` brings back the whole Hub)")



def _shown(value) -> str:
    """A key as the owner reads it: quoted, control characters escaped, cut at 80 characters."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def _clean(text: str) -> str:
    """A text or a path as the owner reads it: every character that does not print is escaped."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def _safe(text: str) -> str:
    """A name or a text that holds names (never one with the program's own commands): escaped as `_clean` does, and
    so are the backquote and "$(", which a console's reader could take for a command (D668)."""
    return _clean(text).replace("`", "\\x60").replace("$(", "\\x24(")


def _other_names(source: core.Source, path: Path) -> list[Path]:
    """The other names, below the program's folders, of the file `path`. By lstat alone: nothing is opened."""
    mine, found = os.path.abspath(path), {}
    with core.anchored(source):
        try:
            own = core.lstat(path)
        except (core.Unreadable, OSError):
            return []
        for top in (source.state, source.inventory, source.etc, source.web):
            with suppress(core.Unreadable, OSError):        # a folder that cannot be listed: the words do without
                for other, info in core.tree(top):
                    if own and (info.st_dev, info.st_ino) == (own.st_dev, own.st_ino):
                        if os.path.abspath(other) != mine:
                            found[os.path.abspath(other)] = other
    return [found[name] for name in sorted(found)]


def _second_name(source: core.Source, where: Path) -> str:
    """What to remove and what to keep for a file with a second name. A name that is a store's own is not said to be
    removed."""
    others = _other_names(source, where)
    stores = {name for _store, _root, name in DAMAGED.values()} | set(MAP_FORMS)
    if not others or any(other.name in stores for other in others):
        return catalogue_text("damaged_second_name_unfound", "{where} has a second name that cannot safely be removed "
                              "from here: put a new copy of the file in place of {where}, and keep that",
                              where=str(where))
    return catalogue_text("damaged_second_name", "{where} has a second name, {other}: remove {other} and keep {where}",
                          where=str(where), other=", ".join(map(str, others)))


def _link_words(where: Path, *, folder: bool) -> str:
    """What to remove and what must come back for a link; the link's own text is read, never followed."""
    try:
        target = os.path.normpath(os.path.join(os.path.dirname(where), os.readlink(where)))
    except OSError:
        target = "?"
    if folder:
        return catalogue_text("damaged_link_folder", "a link stands at {where}: remove the link, never what it points "
                              "to, and put the folder itself at {where}. The link points to {target}: put a copy of "
                              "that folder there if it is the program's own, else restore it from a backup",
                              where=str(where), target=target)
    return catalogue_text("damaged_link_file", "a link stands at {where}: remove the link, never what it points to, and "
                          "put the file itself at {where}. The link points to {target}: put a copy of that file there "
                          "if it is this store's own, else restore it from a backup", where=str(where), target=target)


def _theirs(text: str) -> str:
    """A text of the reading process: escaped, and no backquote, which marks a command, comes through (D633)."""
    return _clean(text.replace("`", "'"))


def _cleaned(shown) -> list:
    """`Plan.shown`, escaped: what root was shown and what the removal's process reads are compared so."""
    return [[_theirs(text) for text in part] for part in shown]


def _file(source: core.Source, code: str) -> Path:
    _store, root, name = DAMAGED[code]
    return getattr(source, root) / name


def _read(source: core.Source, code: str, *, live: bool = True) -> tuple[list[core.Refused], list[core.Row]]:
    """(damaged records, sound rows) of one store, read by the import's own reader as the preflight reads it: in the
    `live` folders no link is followed (F47)."""
    adapter = next(a for a in import_registry.ADAPTERS if code in a.codes)
    try:
        with core.anchored(source) if live else nullcontext():
            result = core.run(adapter, source)
    except core.Linked as e:
        raise _linked(source, e) from None
    except core.CopyFailed as e:
        raise Refused(f"{e}; {e.advice}") from None
    return [i for i in result.refused if i.code == code and damaged(i)], result.rows


# ---------------------------------------------------------------- where each damaged record is

def _json_plan(code: str, path: Path, found: list[core.Refused], data) -> Plan:
    plan = Plan(code, path)
    pattern = re.compile(re.escape(path.name) + r" inventory (\d+)(?: entry (\d+))?")
    for item in found:
        match = pattern.fullmatch(item.place)
        if whole_file(item) or not match or not isinstance(data, dict):
            plan.blocked.append(f"{plan.store}: {item.place}: {item.reason}")
            continue
        names = sorted(data)                        # the reader's order: `sorted(found.items())`, keys are unique
        n = int(match[1])
        authority = names[n - 1] if 0 < n <= len(names) else None
        entries = data.get(authority) if authority is not None else None
        if match[2] is None and authority is not None:
            plan.records.append(Record(f"{plan.store}: inventory {_shown(authority)}: {item.reason}", (authority,)))
            continue
        filaments = sorted(entries) if isinstance(entries, dict) else []
        m = int(match[2] or 0)
        if not 0 < m <= len(filaments):
            plan.blocked.append(f"{plan.store}: {item.place}: {item.reason}")
            continue
        plan.records.append(Record(f"{plan.store}: inventory {_shown(authority)} filament {_shown(filaments[m - 1])}: "
                                   f"{item.reason}", (authority, filaments[m - 1])))
    return plan


def _sqlite_plan(code: str, path: Path, found: list[core.Refused], db: sqlite3.Connection | None) -> Plan:
    """Positions are the reader's ORDER BY. Rows that sort alike are told apart by nothing: they are removed only when
    every one of them is damaged."""
    plan, placed = Plan(code, path), set()          # placed: ids of the refusals a table below takes
    plan.unfinished = any(unfinished(item) for item in found)
    for table, select, words, columns in TABLES[code]:
        pattern = re.compile(re.escape(path.name) + f" {words} " + r"(\d+)")
        hits = {}                                   # position (from 1) -> its refusal
        for item in found:
            match = pattern.fullmatch(item.place)
            if match and not whole_file(item):
                hits[int(match[1])] = item
                placed.add(id(item))
        if not hits:
            continue
        try:
            rows = db.execute(select).fetchall()
        except (sqlite3.Error, AttributeError):     # no connection, or not the table the reader read
            rows = []
        groups: list[list[int]] = []                # positions that sort alike
        for n, row in enumerate(rows, 1):
            if groups and rows[groups[-1][0] - 1][1:] == row[1:]:
                groups[-1].append(n)
            else:
                groups.append([n])
        for group in groups:
            mine = [n for n in group if n in hits]
            for n in mine:
                item = hits.pop(n)
                if len(mine) < len(group):
                    plan.blocked.append(f"{plan.store}: {item.place}: {item.reason} (it cannot be told apart from a "
                                        "sound record)")
                    continue
                key = " ".join(f"{c} {_shown(v)}" for c, v in zip(columns, rows[n - 1][1:]))
                plan.records.append(Record(f"{plan.store}: {table} {key}: {item.reason}", (table, rows[n - 1][0])))
        plan.blocked.extend(f"{plan.store}: {item.place}: {item.reason}" for item in hits.values())  # not found
    plan.blocked.extend(f"{plan.store}: {item.place}: {item.reason}" for item in found if id(item) not in placed)
    return plan


def _map_plans(source: core.Source, found: list[core.Refused]) -> list[Plan]:
    folder = source.state / "printers"
    try:
        with core.anchored(source):
            entries = core.entries(folder)
    except core.Unreadable:
        entries = []
    plans: dict[Path, Plan] = {}
    for item in found:
        if linked(item):
            plan = plans.setdefault(folder, Plan(SLOT_MAP, folder))
            plan.blocked.append(f"slot map: {item.place}: a link stands here, not a printer folder")
            plan.link = True
            continue
        number = re.fullmatch(r"printers printer number (\d+) slotmap\.xml", item.place)
        named = re.fullmatch(r"printers printer ([A-Za-z0-9._-]{1,64}) slotmap\.xml", item.place)
        where = (entries[int(number[1]) - 1] if number and 0 < int(number[1]) <= len(entries)
                 else folder / named[1] if named else None)
        plan = plans.setdefault(where or folder, Plan(SLOT_MAP, where or folder))
        if where is None or whole_file(item):
            plan.blocked.append(f"slot map: {item.place}: {item.reason}")
        else:
            plan.records.append(Record(f"slot map: printer folder {_shown(where.name)}: {item.reason}", (where.name,)))
    return list(plans.values())


def _sqlite(path: Path, *, write: bool) -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True,
                         timeout=LOCK_WAIT, isolation_level=None)
    db.text_factory = bytes         # a key that is not UTF-8 is shown, not refused
    return db


def _memory(image: bytes | None) -> sqlite3.Connection:
    """A connection to the copy `image`, in memory; empty when there is none SQLite can read."""
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.text_factory = bytes
    if image and image != NOT_A_DATABASE:
        with suppress(sqlite3.Error):
            db.deserialize(image)
    return db


def _linked(source: core.Source, error: core.Linked) -> Refused:
    where = Path(error.path)
    words = (_second_name(source, where) if str(error) == core.SECOND_NAME
             else _link_words(where, folder=str(error) == core.LINK_FOLDER))
    return Refused(_safe(f"{where} cannot be read: {error}; {words}"))


def _lock(handle: BinaryIO, path: Path) -> None:
    """SQLite's shared lock on the database `handle`, taken as SQLite takes it: no writer changes the file until it is
    closed."""
    import fcntl
    end = time.monotonic() + LOCK_WAIT
    while True:
        try:
            fcntl.lockf(handle, fcntl.LOCK_SH | fcntl.LOCK_NB, 1, PENDING_BYTE)
            try:
                fcntl.lockf(handle, fcntl.LOCK_SH | fcntl.LOCK_NB, SHARED_SIZE, SHARED_FIRST)
                return
            finally:
                fcntl.lockf(handle, fcntl.LOCK_UN, 1, PENDING_BYTE)
        except OSError as e:
            if e.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            if time.monotonic() > end:
                raise Refused(f"the Hub is writing {path}; try again") from None
            time.sleep(0.05)


def _bytes(source: core.Source, path: Path) -> dict[str, bytes]:
    """The database `path` and what SQLite would read beside it, by the name's ending: every one reached through the
    checked folder. The journal of a write that is going on now is left out. Only for a process that holds no SQLite
    lock: closing these files would drop it."""
    import fcntl
    try:
        with core.anchored(source):
            with core.open_binary(path) as handle:
                _lock(handle, path)
                found = {"": handle.read(core.MAX_FILE + 1)}
                sides = ["-wal"]
                try:
                    fcntl.lockf(handle, fcntl.LOCK_SH | fcntl.LOCK_NB, 1, RESERVED_BYTE)
                    sides.append("-journal")        # no writer has begun: a journal here was left behind
                except OSError as e:
                    if e.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                for side in sides:
                    data = core.read_bytes(path.with_name(path.name + side))
                    if data is not None:
                        found[side] = data
    except core.Linked as e:
        raise _linked(source, e) from None
    except (core.Unreadable, OSError) as e:
        raise Refused(f"{path} could not be read ({getattr(e, 'strerror', None) or e}); nothing was removed") from None
    if len(found[""]) > core.MAX_FILE:
        raise Refused(f"{path} is too large to be read; nothing was removed")
    return found


def _named(source: core.Source, path: Path) -> tuple[int, int]:
    """(device, inode) of the store `path`: a plain file, and no link or second name stands there or beside it. Not
    through `files.folder`, whose account lookups cost the Hub's Checks more than the read does."""
    try:
        with core.anchored(source):
            for side in ("-wal", "-journal", ""):      # the store last: `info` is its own
                info = core.lstat(path.with_name(path.name + side))
                where = path.with_name(path.name + side)
                if info is not None and stat.S_ISLNK(info.st_mode):
                    raise Refused(_safe(_link_words(where, folder=False)))
                if info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                    raise Refused(_safe(_second_name(source, where)))
    except (core.Unreadable, OSError) as e:
        raise Refused(f"{path} could not be read ({getattr(e, 'strerror', None) or e}); nothing was removed") from None
    if info is None or not stat.S_ISREG(info.st_mode):
        raise Refused(f"{path} is not a plain file; nothing was removed")
    return info.st_dev, info.st_ino


def _still(source: core.Source, path: Path, checked: tuple[int, int]) -> bool:
    """Whether the name `path` still is the file `checked`."""
    try:
        return _named(source, path) == checked
    except Refused:
        return False


def _image(source: core.Source, path: Path) -> bytes | None:
    """`_sqlite_image` of this process's own store: SQLite alone opens the file, so this process keeps its locks on it,
    and the name is the same plain file before and after."""
    if not safe_fs.supported():
        return _sqlite_image(path)
    checked = _named(source, path)
    image = _sqlite_image(path)
    if not _still(source, path, checked):
        raise Refused(f"{path} was replaced while it was read; nothing was removed: try again")
    return image


def _copy_image(source: core.Source, path: Path) -> bytes | None:
    """`_sqlite_image` of a private copy of the bytes read through the checked folder (F47): no link is followed and a
    journal is replayed on the copy. Only for a process that holds no SQLite lock (`_bytes`)."""
    found = _bytes(source, path)
    try:
        with core.scratch(path, source.backups or config.paths().backups) as folder:
            for side, data in found.items():
                (folder / (path.name + side)).write_bytes(data)
            return _sqlite_image(folder / path.name, of=path)
    except core.CopyFailed as e:
        raise Refused(f"{e}; {e.advice}") from None
    except OSError as e:
        raise Refused(f"the copy of {path} made for reading could not be written ({e.strerror})") from None


def _sqlite_image(path: Path, of: Path | None = None) -> bytes | None:
    """The database as SQLite reads it, copied by SQLite's backup from a connection of its own: SQLite keeps the
    process's locks on the file when that connection closes, which a plain open and close would drop. None: a journal a
    power cut left must be rolled back first; NOT_A_DATABASE: SQLite cannot read it as a whole. A refusal names `of`,
    the store `path` is a copy of."""
    of = of or path
    until = time.monotonic() + LOCK_WAIT

    def busy(status: int, _left: int, _total: int) -> None:      # backup() itself tries a locked file without end
        if status in (5, 6) and time.monotonic() > until:        # SQLITE_BUSY, SQLITE_LOCKED
            raise Refused(f"the Hub is writing {of}; try again")

    try:
        with closing(_sqlite(path, write=False)) as db, closing(sqlite3.connect(":memory:")) as copy:
            db.backup(copy, progress=busy)
            return copy.serialize()
    except sqlite3.Error as error:
        name = getattr(error, "sqlite_errorname", "") or ""
        if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
            raise Refused(f"the Hub is writing {of}; try again") from None
        if name.startswith(("SQLITE_IOERR", "SQLITE_NOMEM", "SQLITE_CANTOPEN")):    # not the file's content: no restore
            raise Refused(f"{of} could not be read ({name}); nothing was removed") from None
        return None if name == "SQLITE_READONLY_ROLLBACK" else NOT_A_DATABASE


def _read_copy(source: core.Source, code: str,
               image: bytes | None) -> tuple[list[core.Refused], list[core.Row]]:
    """`_read` of a SQLite store over its copy `image`, in a private folder where the other copies go, removed after.
    The reader's own rule sees what SQLite read; a journal to roll back first (None) stands beside the copy as beside
    the file."""
    name = DAMAGED[code][2]
    try:
        with core.scratch(_file(source, code), source.backups or config.paths().backups) as folder:
            written = {name: image or b""} if image is not None else {name: b"", name + "-journal": b"\1"}
            for file_name, data in written.items():
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                with os.fdopen(os.open(folder / file_name, flags, 0o600), "wb") as handle:
                    handle.write(data)
            return _read(core.Source(folder, folder, folder, folder, folder), code, live=False)
    except core.CopyFailed as e:
        raise Refused(f"{e}; {e.advice}") from None


def _plain(source: core.Source, path: Path) -> bool:
    """A regular file, reached without following a link."""
    try:
        with core.anchored(source):
            return core.is_file(path)
    except core.Unreadable:
        return False


def _apart(path: Path) -> bool:
    """Whether a process of its own has to read the SQLite store `path`: always as root (D594), whether or not the file
    is there at this moment, and for a file of another user. A process that is not root reads its own file itself."""
    if not safe_fs.supported():
        return False
    if safe_fs.really_root():
        return True
    try:
        info = os.lstat(path)
    except OSError:
        return False            # nothing to open: the reader says what is wrong
    return info.st_uid != os.geteuid()


def _unwritable(path: Path) -> bool:
    """Whether this process, which has the folder owner's rights, may not write the folder of the SQLite store `path`,
    where SQLite makes its journal, or the file."""
    return safe_fs.supported() and any(os.path.lexists(p) and not os.access(p, os.W_OK) for p in (path.parent, path))


@dataclass
class Look:
    """What this process itself sees of one store (for a slot map: of the printers folder or one printer's folder)."""
    wrong: list[str] = field(default_factory=list)     # what keeps it from being used, and what it should be
    stands: bool = False        # something else than a plain file or folder stands there: it is not read
    store: bool = False         # a store's file is in the folder, or it cannot be seen whether
    blind: bool = False         # this run has no right to look
    linked: bool = False        # a link stands there, or on the way there


def _look(source: core.Source, code: str, path: Path) -> Look:
    """The store's folder, walked without following a link and held open, and the store's files in it by lstat: no file
    is opened or followed (D633, D654)."""
    look = Look()
    if not safe_fs.supported():
        return look
    folder = path if code == SLOT_MAP else path.parent
    root = safe_fs.really_root()
    name = hostlayout.HUB_USER if DAMAGED[code][1] == "state" else hostlayout.INVENTORY_USER
    uid = config.uid_of(name)
    seen: list[tuple[Path, os.stat_result]] = []        # what is there, the folder first
    above: list[tuple[Path, os.stat_result]] = []       # the state folder over `printers`, looked at like it (D668)
    if code == SLOT_MAP and folder == source.state / "printers":
        with suppress(core.Unreadable, OSError), core.anchored(source):
            info = core.lstat(source.state)
            if info is not None and stat.S_ISDIR(info.st_mode):
                above.append((source.state, info))
    read_only, target = False, folder

    def stop(text: str) -> None:            # something stands there that is not read
        look.wrong.append(text)
        look.stands = True

    def link(where, *, a_folder: bool = True) -> None:
        look.linked = True
        stop(_link_words(Path(where), folder=a_folder))

    try:
        with core.anchored(source), core.held(folder) as fd:
            seen.append((folder, os.fstat(fd)))
            read_only = bool(os.fstatvfs(fd).f_flag & os.ST_RDONLY)
            for file_name in (MAP_FORMS if code == SLOT_MAP else (path.name,)):
                target = folder / file_name
                try:
                    info = os.stat(file_name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                look.store = True
                if stat.S_ISLNK(info.st_mode):
                    link(target, a_folder=False)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                    stop(_second_name(source, target))
                elif not stat.S_ISREG(info.st_mode):
                    stop(f"{target} is not a plain file, which it should be: move it away")
                else:
                    seen.append((target, info))
    except FileNotFoundError:
        return look
    except (core.Unreadable, core.Linked, OSError) as e:
        there = None
        try:
            with core.anchored(source):
                there = core.lstat(folder) if not seen else None
        except core.Linked as above:        # a folder on the way
            link(above.path)
            return look
        except (core.Unreadable, OSError):
            pass
        if there is not None and stat.S_ISLNK(there.st_mode):
            link(folder)
        elif there is not None and not stat.S_ISDIR(there.st_mode):
            stop(f"{folder} is not a plain folder, which it should be: move it away")
        else:
            look.wrong.append(f"{target} cannot be looked at ({getattr(e, 'strerror', None) or e})")
            look.store = look.blind = True
    if look.stands:
        return look
    if read_only:
        look.wrong.append(f"{folder} is on a file system mounted read-only: it should be writable")
    for target, info in above + seen:
        need = 0o700 if stat.S_ISDIR(info.st_mode) else 0o600      # what its owner has to be able to do
        blind = not root and not os.access(target, os.R_OK if need == 0o600 else os.X_OK)
        look.blind = look.blind or blind
        short = info.st_mode & need != need
        if uid is None and (info.st_uid == 0 or short):
            look.wrong.append(f"{target} belongs to uid {info.st_uid}, it should belong to the account {name}, which "
                              "does not exist on this host")
        elif uid is not None and info.st_uid != uid:
            look.wrong.append(f"{target} belongs to uid {info.st_uid}, it should belong to {name}")
        if short:
            look.wrong.append(f"{target} has mode {stat.S_IMODE(info.st_mode):04o}, its owner needs at least {need:04o}")
        elif blind:
            look.wrong.append(f"{target} may not be read by this run")
    return look


def _words(*looks: Look) -> str:
    """One line of what is wrong and what it should be; "" when nothing is."""
    wrong = list(dict.fromkeys(text for look in looks for text in look.wrong))
    if not wrong:
        return ""
    then = (f"correct that; `{COMMAND}` lists it again afterwards" if safe_fs.really_root()
            else f"look again as root: `{COMMAND}`")
    return f"{_safe('; '.join(wrong))}; {then}"


def _absent(source: core.Source, path: Path) -> bool:
    """Nothing stands at the store's name; False when that cannot be seen."""
    try:
        with core.anchored(source):
            return core.lstat(path) is None
    except (core.Unreadable, core.Linked, OSError):
        return False


def _plans(source: core.Source, code: str) -> list[Plan]:
    """The plans of one store. A store that cannot be read or written is one blocked plan, sound or not, and never a
    refusal: the other stores are listed all the same (D633, D654)."""
    path = source.state / "printers" if code == SLOT_MAP else _file(source, code)
    if _absent(source, path):
        return []
    top = _look(source, code, path)
    if top.stands:
        return [_unread(code, path, "it is not read", _words(top))]
    failed = False              # the listing itself: its one plan then says all that is wrong below
    try:
        plans = {plan.path: plan for plan in _listed(source, code)}
    except (Refused, OSError) as e:
        plans, failed = {path: _unread(code, path, str(e), "")}, True
    looks = {path: top}             # each folder is looked at once
    if code == SLOT_MAP:
        folders = []
        with suppress(core.Unreadable, OSError), core.anchored(source):
            folders = core.entries(path)
        for folder in folders:
            look = looks[folder] = _look(source, code, folder)
            if look.wrong and look.store and not failed:
                plans.setdefault(folder, Plan(code, folder))
    if top.wrong:
        plans.setdefault(path, Plan(code, path))
    for plan in plans.values():
        if plan.path == path:
            # a harmless entry, such as a plain file among the printer folders, adds no words (D668)
            mine = [top, *(look for where, look in looks.items()
                           if where != path and (look.linked or (failed and look.store)))
                    ] if failed or plan.link else [top]
        else:
            mine = [top, looks.get(plan.path) or _look(source, code, plan.path)]
        plan.fix = _words(*mine)
        plan.unread = plan.unread or (not safe_fs.really_root() and any(look.blind for look in mine))
        if plan.fix:
            plan.blocked += [r.line for r in plan.records]
            plan.records = []
    return list(plans.values())


def _unread(code: str, path: Path, why: str, fix: str) -> Plan:
    return Plan(code, path, blocked=[f"{DAMAGED[code][0]}: {_safe(why)}"], fix=fix, unread=True)


def _listed(source: core.Source, code: str) -> list[Plan]:
    """The plans as the store's reader finds them: here, or for a SQLite store in a process of its own (`_apart`)."""
    if code not in TABLES:
        return _plans_here(source, code, _file(source, code))
    path = _file(source, code)
    try:
        if not _apart(path):
            return _plans_here(source, code, path)
        if not os.path.lexists(path.parent):
            return []           # no folder: no store, and nobody to read it as
        with _process(_as_owner(source, path), path) as (proc, stopped):
            with suppress(BrokenPipeError):
                _send(proc.stdin, {"plans": code, "source": _folders(source)})
            found = _answer(proc, None, path, stopped, "plans")[0]["plans"]
    except OSError as e:
        raise Refused(f"{path} could not be read ({e.strerror or e}); nothing was removed") from None
    return [Plan(code, path, [Record(_theirs(r["line"]), tuple(r["key"])) for r in p["records"]],
                 [_theirs(text) for text in p["blocked"]], p["unfinished"]) for p in found]


def _plans_here(source: core.Source, code: str, path: Path, image_of=None) -> list[Plan]:
    """The plans as this process reads them; `image_of` reads a SQLite store, `_image` when not given."""
    if code in TABLES:
        if not _plain(source, path):    # nothing, a link or a folder: the reader opens no database through it
            found, image = _read(source, code)[0], None
        else:
            image = (image_of or _image)(source, path)
            found = _read_copy(source, code, image)[0]
        if not found:
            return []
        with closing(_memory(image)) as db:
            return [_sqlite_plan(code, path, found, db)]
    found, _rows = _read(source, code)
    if not found:
        return []
    if code == SLOT_MAP:
        return _map_plans(source, found)
    try:
        with core.anchored(source):
            data = core.read_json(path)
    except core.Unreadable:
        data = None
    return [_json_plan(code, path, found, data)]


# ---------------------------------------------------------------- checks, locks and the copy

def _guarded(plan: Plan) -> Path:
    return plan.path / "slotmap.xml" if plan.code == SLOT_MAP else plan.path


def allowed(code: str, path: Path) -> None:
    """Refused during a conversion, after the move to PostgreSQL and in every mode the store's writers are refused."""
    if os.path.lexists(conversion_freeze.run_file()):
        raise Refused("a conversion is unfinished: end it first with `sudo spoolwarden datastore migrate --resume` "
                      "or `--abandon`")
    dm.guard_store(code, path, backend=BACKENDS.get(code, "file"))


def survey(source: core.Source | None = None) -> list[Plan]:
    """Every damaged record of the five stores, one plan per file. Changes nothing."""
    source = source or core.Source.installed()
    try:
        for code in DAMAGED:
            allowed(code, _file(source, code) if code != SLOT_MAP else source.state / "printers" / "slotmap.xml")
        return [plan for code in DAMAGED for plan in _plans(source, code)]
    except (core.Unreadable, OSError) as e:     # a file or folder was swapped under the listing (D668)
        raise Refused(_safe(f"the listing stopped, a file or folder changed while it was read ({e}); run the command "
                            "again")) from None


def check_plans(source: core.Source | None = None) -> list[Plan] | None:
    """For the Hub's Checks: the plans of `survey`, [] when there is no damaged record; None on PostgreSQL or while a
    conversion is unfinished (its own rows speak then). A store that cannot be read raises, never answers "none". The
    inventory's meta file belongs to the inventory service alone: a process that may not open it leaves it to root's
    command and the preflight."""
    if dm.read_mode().mode == dm.ENTERPRISE_PG or os.path.lexists(conversion_freeze.run_file()):
        return None
    source = source or core.Source.installed()
    meta = _file(source, "I02")
    mine = os.access(meta.parent, os.X_OK) and (not os.path.lexists(meta) or os.access(meta, os.R_OK))
    codes = [c for c in DAMAGED if c != "I02" or mine]
    for code in codes:
        allowed(code, _file(source, code) if code != SLOT_MAP else source.state / "printers" / "slotmap.xml")
    with core.folders_kept():
        return [plan for code in codes for plan in _plans(source, code)]


@contextmanager
def _held(plan: Plan, source: core.Source):
    """The locks of the Hub's own writers of the store; Refused while they cannot be had."""
    with ExitStack() as stack:
        if plan.code in ("M20", "M14"):
            lock = locks.ProcessLock(plan.path.with_suffix(".lock"))       # shopping_list._LOCK, recalls._LOCK
            if not lock.acquire(timeout=LOCK_WAIT):
                raise Refused(f"the Hub is writing {plan.path}; try again")
            stack.callback(lock.release)
        elif plan.code == SLOT_MAP:
            running = [u for u in MAP_WRITERS if conversion_freeze._is_active(u)]
            if running:
                raise Refused("the Hub writes slot maps under a lock only it can hold. Map that printer's slots again "
                              f"in the Hub, which is enough; or stop it (sudo systemctl stop {' '.join(running)}), run "
                              "this command, and start it again")
            lock_files = [source.state / "printer-work.lock", plan.path / "mapping.lock"]
            for path in (p for p in lock_files if p.name == "printer-work.lock" or p.exists()):
                try:
                    stack.enter_context(closing(work_admission.acquire(path, True)))
                except work_admission.WorkBusy:
                    raise Refused(f"work is going on ({path} is held); try again when it has ended") from None
        yield


def _keep(plan: Plan, copies: dict[str, bytes]) -> Path:
    """Each file whole, in a new folder of KEEP: root's alone, synced before anything is removed. A second run makes
    another folder, never writing over a copy."""
    KEEP.mkdir(mode=0o700, parents=True, exist_ok=True)
    top = safe_fs.open_dir(KEEP)        # not through a link
    try:
        seen = os.fstat(top)
        if seen.st_uid != os.geteuid() or stat.S_IMODE(seen.st_mode) & 0o077:
            raise Refused(f"{KEEP} is not root's alone; nothing was removed")
        name = f"discarded-{plan.code}-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
        if not safe_fs.mkdir_at(top, name, 0o700):
            raise Refused(f"{KEEP / name} is there already; nothing was removed")
        folder = safe_fs.open_dir_at(top, name, os.stat(name, dir_fd=top, follow_symlinks=False), KEEP / name)
        try:
            for file_name, data in copies.items():
                fd = safe_fs.open_file(folder, file_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600,
                                       where=KEEP / name / file_name)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
            files.sync(folder)
        finally:
            os.close(folder)
        files.sync(top)
    finally:
        os.close(top)
    return KEEP / name


def _same(plan: Plan, now: list[Plan]) -> Plan:
    """The plan for the same file read again under the lock; Refused unless it is what was shown."""
    fresh = next((p for p in now if p.path == plan.path), Plan(plan.code, plan.path))
    if fresh.shown != plan.shown:
        raise Refused(f"the damaged records of {plan.path} changed since they were listed; run the command again")
    return fresh


def _check(plan: Plan, source: core.Source, rows: list[core.Row], kept: Path) -> None:
    """Read the file again: no damaged record of it is left and every sound record is as it was. (A SQLite store is
    checked before its commit, in `_remove_in_child`.)"""
    if plan.code == SLOT_MAP:      # one read, and no look at every printer's folder: removal stays quick (D668)
        found, now = _read(source, plan.code)
        left = [p for p in _map_plans(source, found) if p.path == plan.path]
    else:
        left = [p for p in _plans(source, plan.code) if p.path == plan.path]
        now = _read(source, plan.code)[1]
    if left or now != rows:
        raise Refused(f"{plan.path} does not read as expected after the removal. The whole file as it was is kept in "
                      f"{kept}; put it back from there")


# ---------------------------------------------------------------- the removal

def discard(plan: Plan, source: core.Source | None = None) -> Path:
    """Remove the damaged records of `plan` as shown; the folder that keeps the copy. Refused (or DatastoreRefused)
    with nothing removed, unless the text says otherwise."""
    if plan.blocked or not plan.records:
        raise Refused(f"{plan.path} is not changed by this command: {plan.advice}")
    source = source or core.Source.installed()
    with dm.transition_lock():          # no conversion or mode change starts meanwhile
        allowed(plan.code, _guarded(plan))
        looked = [plan.path]                                # as it stands now
        if plan.code == SLOT_MAP:
            looked.insert(0, plan.path.parent)
        fix = _words(*(_look(source, plan.code, path) for path in looked))
        if fix:
            raise Refused(f"{plan.shown_path} is not changed by this command: {fix}; nothing was removed")
        with _held(plan, source):
            if plan.code in TABLES:
                return _discard_sqlite(plan, source)
            if plan.code == SLOT_MAP:
                return _discard_map(plan, source)
            return _discard_json(plan, source)


def _read_file(source: core.Source, path: Path) -> tuple[bytes, os.stat_result]:
    with files.folder(source, path.parent) as dfd:
        info = files.look(dfd, path.name, path)          # a link or a second name is refused
        if info is None or not stat.S_ISREG(info.st_mode):
            raise Refused(f"{path} is not a plain file; nothing was removed")
        with files.read(dfd, path.name, path) as handle:
            return handle.read(), info


def _discard_json(plan: Plan, source: core.Source) -> Path:
    raw, _info = _read_file(source, plan.path)
    _found, rows = _read(source, plan.code)
    fresh = _same(plan, _plans(source, plan.code))
    data = json.loads(raw.decode("utf-8"))
    kept = _keep(plan, {plan.path.name: raw})
    for record in fresh.records:
        if len(record.key) == 1:
            del data[record.key[0]]
        else:
            del data[record.key[0]][record.key[1]]
    _remove_json(plan, data)
    _check(plan, source, rows, kept)
    return kept


def _remove_json(plan: Plan, data: dict) -> None:
    """One step: the Hub's own writer's way, a synced temporary file renamed over the file."""
    dm.guard_store(plan.code, plan.path, backend="file")
    pairing._write_atomic(plan.path, json.dumps(data).encode("utf-8"), 0o600, state_owned=True)
    safe_fs.fsync_dir(plan.path.parent)


def _send(stream: BinaryIO, message: dict, data: bytes = b"") -> None:
    """One message between root's command and the removal's process: a JSON line, then `size` bytes."""
    stream.write(json.dumps({**message, "size": len(data)}).encode("utf-8") + b"\n" + data)
    stream.flush()


def _receive(stream: BinaryIO) -> tuple[dict, bytes]:
    """EOFError when the other side has gone."""
    line = stream.readline()
    if not line.endswith(b"\n"):
        raise EOFError
    message = json.loads(line.decode("utf-8"))
    data = stream.read(message["size"]) if message["size"] else b""
    if len(data) != message["size"]:
        raise EOFError
    return message, data


def _as_owner(source: core.Source, path: Path) -> dict:
    """Popen's arguments that run a process with the rights the replay child has for this store: the folder's owner, or
    the Hub's service account for a folder of root's, whoever owns the file (D594). Nothing when not root."""
    try:
        who = conversion_replay._identity(source, path)
    except OSError as e:
        raise Refused(f"{e.strerror or e}; nothing was removed") from None
    if who is None:
        return {}
    return {"user": who[0], "group": who[1], "extra_groups": [], "start_new_session": True}


def _folders(source: core.Source) -> dict:
    """The source folders as a process of its own takes them: it has none of this one's settings."""
    folders = {**asdict(source), "backups": source.backups or config.paths().backups}
    del folders["siem_targets"]
    return {name: str(folder) for name, folder in folders.items()}


def _source(folders: dict) -> core.Source:
    return core.Source(**{name: Path(folder) for name, folder in folders.items()})


@contextmanager
def _process(as_user: dict, path: Path) -> Iterator[tuple[subprocess.Popen, threading.Event]]:
    """A process of this program that runs `_child` for the store `path`, told over its stdin; ended when the block
    ends, and killed after the replay child's time limit, which sets the event."""
    top = str(Path(__file__).resolve().parents[3])             # the folder this program is imported from
    try:
        proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", CHILD, top], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=os.path.abspath(os.sep),
                                env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")}, **as_user)
    except (OSError, subprocess.SubprocessError) as e:
        raise Refused(f"the process for {path} could not be started ({e}); nothing was removed") from None
    stopped = threading.Event()         # the time limit passed

    def stop() -> None:
        stopped.set()
        proc.kill()

    limit = threading.Timer(conversion_replay.CHILD_TIMEOUT_S, stop)    # ends a read that waits for an answer
    limit.daemon = True
    try:
        limit.start()
        yield proc, stopped
    finally:
        with suppress(OSError):
            proc.stdin.close()          # a removal not yet told to go rolls back and ends
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=LOCK_WAIT)
        limit.cancel()
        conversion_replay._end(proc)


def _discard_sqlite(plan: Plan, source: core.Source) -> Path:
    """Root keeps the copy and holds the file it checked; the folder's owner does the rest in its own process
    (`_child`), which holds SQLite's write lock from its read until its commit. SQLite never opens the file as root."""
    try:
        with files.folder(source, plan.path.parent) as dfd:
            info = files.look(dfd, plan.path.name, plan.path)      # a link or a second name is refused
            if info is None or not stat.S_ISREG(info.st_mode):
                raise Refused(f"{plan.path} is not a plain file; nothing was removed: run the command again to see "
                              "what stands there")
            held = files.read(dfd, plan.path.name, plan.path)
    except OSError as e:
        raise Refused(f"{plan.path} could not be opened ({e.strerror or e}); nothing was removed: run the command "
                      "again to see what stands there") from None
    kept = None
    with held, _process(_as_owner(source, plan.path), plan.path) as (proc, stopped):
        checked = os.fstat(held.fileno())
        checked = checked.st_dev, checked.st_ino
        with suppress(BrokenPipeError):     # a process that has gone is named by `_answer`
            _send(proc.stdin, {"code": plan.code, "path": str(plan.path), "shown": plan.shown,
                               "source": _folders(source), "file": checked})
        image = _answer(proc, kept, plan.path, stopped, "copy")[1]
        _written(held, plan.path)
        kept = _keep(plan, {plan.path.name: image})             # whole, root's alone and on disk before any removal
        with suppress(BrokenPipeError):
            _send(proc.stdin, {"kept": str(kept)})
        _answer(proc, kept, plan.path, stopped, "done")
        if not _still(source, plan.path, checked):
            raise Refused(f"{plan.path} was replaced during the removal, which is not done for the file that stands "
                          f"there now. The whole file as it was is kept in {kept}")
        return kept


def _written(held: BinaryIO, path: Path) -> None:
    """Refused unless a writer holds SQLite's reserved byte of the file `held`: the removal's process, which is about to
    remove from the file of this name. Nothing on Windows."""
    if not safe_fs.supported():
        return
    import fcntl

    try:
        fcntl.lockf(held, fcntl.LOCK_SH | fcntl.LOCK_NB, 1, RESERVED_BYTE)
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EAGAIN):
            return
        raise Refused(f"{path} could not be locked ({e.strerror}); nothing was removed") from None
    fcntl.lockf(held, fcntl.LOCK_UN, 1, RESERVED_BYTE)
    raise Refused(f"{path} was replaced while it was read; nothing was removed: run the command again")


def _is_plan(plan) -> bool:
    """Whether `plan` is one plan of a listing as `_child` sends it."""
    return (isinstance(plan, dict) and set(plan) == {"code", "path", "records", "blocked", "unfinished"}
            and isinstance(plan["records"], list) and isinstance(plan["blocked"], list)
            and all(isinstance(text, str) for text in plan["blocked"]) and isinstance(plan["unfinished"], bool)
            and all(isinstance(r, dict) and set(r) == {"line", "key"} and isinstance(r["line"], str)
                    and isinstance(r["key"], list) for r in plan["records"]))


ANSWERS = {         # what `_child` was asked for -> whether its value has the agreed form
    "plans": lambda value: isinstance(value, list) and all(map(_is_plan, value)),
    "copy": lambda value: value is True,
    "done": lambda value: value is True,
}


def _answer(proc: subprocess.Popen, kept: Path | None, path: Path, stopped: threading.Event,
            want: str) -> tuple[dict, bytes]:
    """The next message of the process, which is `want` (only "copy" comes with bytes) or a refusal."""
    try:
        message, data = _receive(proc.stdout)
        refused = set(message) == {"refused", "size"} and isinstance(message["refused"], str) and not data
        if not refused and not (set(message) == {want, "size"} and ANSWERS[want](message[want])
                                and (want == "copy" or not data)):
            raise ValueError
    except Exception as error:  # noqa: BLE001 - whatever its bytes make the reading raise, it is one line for the owner
        if stopped.is_set():
            why = f"did not finish within {conversion_replay.CHILD_TIMEOUT_S} seconds and was stopped"
        elif isinstance(error, (EOFError, OSError)):
            why = "ended before it answered"
        else:
            why = "gave an answer that cannot be used"
        if kept is None:
            raise Refused(f"the process for {path} {why}; nothing was removed: try again") from None
        raise Refused(f"the process for {path} {why}: run the command again to see what is left. The whole file as it "
                      f"was is kept in {kept}") from None
    if refused:
        copy = "" if kept is None else f". A copy of the file as it was is kept in {kept}"
        raise Refused(_theirs(message["refused"]) + copy)
    return message, data


def _child() -> None:
    """A process of its own, talked to over stdin and stdout: the plans of a SQLite store for `_plans`, or the removal
    from it, run by `_discard_sqlite`; as root's command, with the rights of the store's folder's owner."""
    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    stopped = "the process stopped"         # the words for an end nothing names
    try:
        request, _ = _receive(reader)
        source = _source(request["source"])
        if "plans" in request:
            path = _file(source, request["plans"])
            stopped = f"{path} could not be read"
            plans = _plans_here(source, request["plans"], path, _copy_image)
            _send(writer, {"plans": [{"code": p.code, "path": str(p.path), "records": [asdict(r) for r in p.records],
                                      "blocked": p.blocked, "unfinished": p.unfinished} for p in plans]})
        else:
            stopped = f"the removal from {request['path']} stopped"
            _remove_in_child(request, reader, writer)
    except Refused as refused:
        text = str(refused)
    except BaseException as error:  # noqa: BLE001 - every end is answered; the transaction was rolled back
        text = (f"{stopped} ({type(error).__name__}: {error}); nothing was removed: run the command again to see what "
                "stands there")
    else:
        return
    with suppress(OSError):
        _send(writer, {"refused": text})


def _whole(held: BinaryIO) -> bytes:
    """All bytes of the file `held`, read in place: closing a second descriptor would drop SQLite's locks."""
    return os.pread(held.fileno(), os.fstat(held.fileno()).st_size, 0)


def _remove_in_child(request: dict, reader: BinaryIO, writer: BinaryIO) -> None:
    """Under BEGIN IMMEDIATE, what SQLite reads must be the bytes of the file that was checked and is held open; the
    reader's rule over them, the copy handed to root, and once root has it on disk the removal, checked on this
    connection before COMMIT and in the held file after it. Any other end before COMMIT rolls back."""
    code, path, source = request["code"], Path(request["path"]), _source(request["source"])
    _bytes(source, path)        # refuses a link or a second name by name, before SQLite opens anything
    changed = f"{path} changed while it was read; nothing was removed: run the command again"
    with files.folder(source, path.parent) as dfd:
        held = files.read(dfd, path.name, path)
    # `held` is closed after the connection: closing it earlier would drop the connection's locks
    with held:
        seen = os.fstat(held.fileno())
        checked = seen.st_dev, seen.st_ino
        if "file" in request and list(checked) != request["file"]:
            raise Refused(changed)
        if _unwritable(path):
            raise Refused(f"{path} may not be written by uid {os.geteuid()}, which removes from it for the owner of its "
                          "folder; nothing was removed: run this command again to see what is wrong")
        with closing(_sqlite(path, write=True)) as db:
            try:
                db.execute("PRAGMA locking_mode=EXCLUSIVE")     # no writer between the commit and the look after it
                db.execute("BEGIN IMMEDIATE")                   # the Hub's writers take this same lock
            except sqlite3.OperationalError:
                raise Refused(f"the Hub is writing {path}; try again") from None
            try:
                try:
                    image = db.serialize()
                except sqlite3.Error:
                    raise Refused(f"{path} cannot be read as a whole now; nothing was removed") from None
                if image != _whole(held):               # SQLite opened another file by the name
                    raise Refused(changed)
                found, rows = _read_copy(source, code, image)
                fresh = _sqlite_plan(code, path, found, db) if found else Plan(code, path)
                if _cleaned(fresh.shown) != _cleaned(request["shown"]):
                    raise Refused(f"the damaged records of {path} changed since they were listed; run the command "
                                  "again")
                _send(writer, {"copy": True}, image)
                if not _receive(reader)[0].get("kept"):     # root's word that the copy is whole and on disk
                    raise Refused(f"{path}: the copy was not kept; nothing was removed")
                _remove_rows(fresh, db)
                left, now = _read_copy(source, code, db.serialize())   # this connection's view, not yet committed
                if left or now != rows:
                    raise Refused(f"{path} would not read as expected after the removal; nothing was removed")
                if not _still(source, path, checked):
                    raise Refused(changed)
                try:
                    db.execute("COMMIT")
                except sqlite3.OperationalError:
                    raise Refused(f"{path} is in use; nothing was removed: try again") from None
                if not _still(source, path, checked) or _whole(held) != db.serialize():
                    raise Refused(f"{path} was replaced during the removal, which is therefore not reported as done: "
                                  "run the command again to see what is left")
            except sqlite3.OperationalError:
                if _still(source, path, checked):
                    raise
                raise Refused(changed) from None            # SQLite will not write a file that lost its name
            finally:
                if db.in_transaction:
                    db.execute("ROLLBACK")
    _send(writer, {"done": True})


def _remove_rows(plan: Plan, db: sqlite3.Connection) -> None:
    """In the open transaction, which commits them in one step."""
    for record in plan.records:
        table, rowid = record.key
        if db.execute(DELETES[table], (rowid,)).rowcount != 1:
            raise Refused(f"{plan.path}: a record to remove was not there; nothing was removed")


def _discard_map(plan: Plan, source: core.Source) -> Path:
    found, rows = _read(source, SLOT_MAP)
    _same(plan, _map_plans(source, found))
    copies = {}
    with files.folder(source, plan.path) as dfd:
        for name in MAP_FORMS:
            info = files.look(dfd, name, plan.path / name)     # a link or a second name is refused
            if info is None:
                continue
            if not stat.S_ISREG(info.st_mode):
                raise Refused(f"{plan.path / name} is not a plain file; nothing was removed")
            with files.read(dfd, name, plan.path / name) as handle:
                copies[name] = handle.read()
        kept = _keep(plan, copies)
        _remove_map(plan, dfd, list(copies))
    _check(plan, source, rows, kept)
    return kept


def _remove_map(plan: Plan, dfd: int, names: list[str]) -> None:
    """The slot map's files, each in one step, the XML last; then the folder is synced."""
    dm.guard_store(SLOT_MAP, plan.path / "slotmap.xml")
    for name in names:
        safe_fs.unlink_at(dfd, name)
    files.sync(dfd)
