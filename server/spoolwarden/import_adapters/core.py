"""The shapes every import adapter uses (T03-9, T06-1).

An adapter only reads its source and yields `Row` and `Refused`. It never writes, creates a folder, takes a lock or
reads the clock, and two runs over the same source yield the same rows in the same order. The conversion gives it the
copies taken with every writer stopped (T06 5.1, phases 2 to 4), never a live folder; the loader also compares the folders
before and after the whole import (`unchanged`). A source that is not there yields nothing. A record that cannot be imported is a `Refused` with its
place and a fixed reason: never dropped silently, never repaired, and neither holds a stored value or a secret."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .. import config

SECRET_COLUMN = "secret"            # plaintext in a row of ops.sealed_secret; the loader seals it
MAX_FILE = 512 * 1024 * 1024        # no source file read here is larger


@dataclass(frozen=True)
class Source:
    """Where the stores to import are."""
    etc: Path                       # settings folder
    state: Path                     # the Hub's state folder
    web: Path                       # the web unit's state folder
    inventory: Path                 # the native inventory's folder
    backups: Path | None = None     # where the follow queues lie; None: the installed place
    # the SIEM targets the policy configures (enterprise.siem.config._active_targets); None: rows for every target
    siem_targets: tuple[str, ...] | None = None

    @classmethod
    def installed(cls) -> "Source":
        paths = config.paths()
        return cls(paths.etc, paths.state, paths.web, Path("/var/lib/spoolwarden-inventory"), paths.backups)


@dataclass(frozen=True)
class Row:
    """One row for one table. `values` holds the key columns too; columns the database fills itself are left out."""
    table: str                      # "schema.table"
    key: tuple                      # what makes the row unique within the table
    values: dict                    # column -> None, bool, int, float, Decimal, str, bytes, datetime, dict or list
    # Where the row holds the inventory's identity, which changes at the cutover: (path, form). A path is a column,
    # "column.name" inside a JSON value, or "key.N" for a part of the key; the form is "id" or "sha256" of the id.
    identity: tuple[tuple[str, str], ...] = ()

    def __repr__(self) -> str:      # values may hold secrets
        return f"Row({self.table}, {self.key!r})"


def remap(row: Row, old: str, new: str) -> Row:
    """The row with the old inventory identity replaced by the new one, in every place `row.identity` names. A place
    that holds something else, or nothing, stays. The loader maps the source's rows with this before it compares
    their digest with the target's."""
    if not row.identity:
        return row
    key, values = list(row.key), dict(row.values)
    for path, form in row.identity:
        was, now = (old, new) if form == "id" else (hashlib.sha256(old.encode()).hexdigest(),
                                                    hashlib.sha256(new.encode()).hexdigest())
        first, _, rest = path.partition(".")
        if first == "key":
            if key[int(rest)] == was:
                key[int(rest)] = now
        elif not rest:
            if values.get(first) == was:
                values[first] = now
        elif isinstance(values.get(first), dict) and values[first].get(rest) == was:
            values[first] = {**values[first], rest: now}
    return Row(row.table, tuple(key), values, row.identity)


@dataclass(frozen=True)
class Refused:
    """A record that is not imported, for the import report."""
    code: str                       # store code
    place: str                      # file name and record id, never contents
    reason: str                     # fixed wording
    stops: bool = False             # the conversion must not go on: the Hub could replace what was not imported


@dataclass(frozen=True)
class Adapter:
    codes: tuple[str, ...]          # the store codes it reads
    version: int                    # raised whenever the rows it yields for the same source change
    tables: tuple[str, ...]         # targets, parents before children
    read: Callable[[Source], Iterator[Row | Refused]]     # the rows of one source
    control: tuple[str, ...] = ()   # tables of these whose seeded rows --abandon must keep


TORN = "the XML form is damaged: the JSON form beside it was imported, as the program reads it"


class SourceChanged(Exception):
    """A source folder was written while it was being read: nothing of this run can be used."""


def _content(path: str, info: os.stat_result) -> str:
    """The digest of a regular file's bytes; of a link, its target; "" for anything else."""
    if stat.S_ISLNK(info.st_mode):
        return os.readlink(path)
    if not stat.S_ISREG(info.st_mode):
        return ""
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def fingerprint(source: "Source | None") -> str:
    """Name, size, write time, file number and content digest of everything under the source folders."""
    out = hashlib.sha256()
    roots = [] if source is None else [source.etc, source.state, source.web, source.inventory,
                                       source.backups or config.paths().backups]     # where the follow queues lie
    for root in roots:
        for folder, folders, files in os.walk(root):
            folders.sort()
            for name in sorted(files + folders):
                path = os.path.join(folder, name)
                try:
                    info = os.lstat(path)
                    # a folder's own time moves with what is listed below
                    seen = "folder" if name in folders else (
                        f"{info.st_size} {info.st_mtime_ns} {info.st_ino} {_content(path, info)}")
                except OSError:
                    seen = "gone"
                out.update(f"{path}\0{seen}\n".encode("utf-8", "surrogateescape"))
    return out.hexdigest()


@contextmanager
def unchanged(source: "Source | None") -> Iterator[None]:
    """SourceChanged when anything under the source folders differs after the block. The loader wraps the whole
    import in this, once."""
    before = fingerprint(source)
    yield
    if fingerprint(source) != before:
        raise SourceChanged("a source changed while it was read")


class Unreadable(Exception):
    """A source file that is there and cannot be used; the text is a fixed reason."""


def read_bytes(path: Path, cap: int = MAX_FILE) -> bytes | None:
    """The bytes of a regular file, links not followed; None when it is not there."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return None
    except OSError:
        raise Unreadable("cannot be opened") from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode) or path.is_symlink():
            raise Unreadable("not a regular file")
        data = handle.read(cap + 1)
    if len(data) > cap:
        raise Unreadable("too large")
    return data


def read_json(path: Path, cap: int = MAX_FILE):
    """The parsed JSON file, or None when it is not there."""
    data = read_bytes(path, cap)
    if data is None:
        return None
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Unreadable("not valid JSON") from None


def entries(folder: Path) -> list[Path]:
    """The names in `folder`, sorted; empty when it is not there. A link in its place is refused."""
    if folder.is_symlink():
        raise Unreadable("a link instead of a folder")
    try:
        return sorted(folder.iterdir(), key=lambda p: p.name)
    except FileNotFoundError:
        return []
    except OSError:
        raise Unreadable("cannot be listed") from None


def _canonical(value):
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, (float, Decimal)):
        return int(value) if value == int(value) else {"f": repr(float(value))}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"b": hashlib.sha256(bytes(value)).hexdigest()}
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("a time without a zone")
        return {"t": value.astimezone(timezone.utc).isoformat()}
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    raise TypeError(f"a {type(value).__name__} has no canonical form")


def _line(row: Row) -> str:
    """The hash of one row as its digest sees it: no stored value, clear secrets among them, is kept."""
    text = json.dumps([row.table, _canonical(list(row.key)), _canonical(row.values)], sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _sum(lines: Iterable[str]) -> str:
    out = hashlib.sha256()
    for line in sorted(lines):
        out.update(line.encode("ascii") + b"\n")
    return out.hexdigest()


def digest(rows: Iterable[Row]) -> str:
    """SHA-256 over the rows in a fixed order: the same for the rows of the source and those read from the target."""
    return _sum(map(_line, rows))


@dataclass
class Result:
    rows: list[Row] = field(default_factory=list)             # what to import; empty when a sink took them
    refused: list[Refused] = field(default_factory=list)      # for the report
    lines: list[str] = field(default_factory=list, repr=False)  # one hash per row, what the digest is made of

    @property
    def digest(self) -> str:
        return _sum(self.lines)


def run(adapter: Adapter, source: Source, sink: Callable[[Row], None] | None = None) -> Result:
    """All of one adapter's rows. A second row with a key already seen, or one outside its tables, is refused.

    With a `sink` each row is handed to it as it is read and not kept, so artifact and build bytes are held one row
    at a time."""
    result, seen = Result(), set()
    keep = result.rows.append if sink is None else sink
    number = 0                      # place of the row among those read: keys can name a person or a host
    for item in adapter.read(source):
        if isinstance(item, Refused):
            result.refused.append(item)
            continue
        number += 1
        place = f"{item.table} row {number}"
        if item.table not in adapter.tables:
            result.refused.append(Refused(adapter.codes[0], place, "a table the adapter does not name"))
        elif (item.table, repr(item.key)) in seen:
            result.refused.append(Refused(adapter.codes[0], place, "a second record with this key"))
        else:
            seen.add((item.table, repr(item.key)))
            result.lines.append(_line(item))
            keep(item)
    return result
