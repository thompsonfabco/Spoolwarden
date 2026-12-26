"""Native inventory tables and transactional import of a quiesced inventory."""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import math
from pathlib import Path
from itertools import zip_longest
from datetime import datetime, timezone

from . import datastore_mode
from .inventory.repository import PRIVATE_PREFIX, SAVE_MARK, InventoryRepository, Match, Selection, SortKey
from .inventory.sqlite_repository import SqliteRepository
from .inventory_client import InventoryError, names_as_text
from .spoolman import SpoolmanError


def verify_snapshot(db):
    db.execute("PRAGMA trusted_schema=OFF")
    tables = {"vendor": ("id", "payload"), "filament": ("id", "vendor_id", "payload"),
              "spool": ("id", "filament_id", "payload")}
    if db.execute("PRAGMA user_version").fetchone() != (1,):
        raise ValueError("unsupported native inventory version")
    schema = set(db.execute("SELECT type,name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"))
    if schema != {("table", name) for name in tables}:
        raise ValueError("unexpected native inventory schema")
    for name, columns in tables.items():
        actual = tuple(row[1] for row in db.execute(f"PRAGMA table_info({name})"))
        if actual != columns:
            raise ValueError("unexpected inventory columns")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("inventory database failed integrity checks")


# SQLite sidecar suffixes that must not exist beside a store about to be created.
SIDECARS = ("-wal", "-shm", "-journal")
# The v1 table definitions, in the order 0.7.7's verify_snapshot expects them.
_SCHEMA = (
    "CREATE TABLE vendor(id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL)",
    "CREATE TABLE filament(id INTEGER PRIMARY KEY AUTOINCREMENT, vendor_id INTEGER "
    "REFERENCES vendor(id), payload TEXT NOT NULL)",
    "CREATE TABLE spool(id INTEGER PRIMARY KEY AUTOINCREMENT, filament_id INTEGER NOT NULL "
    "REFERENCES filament(id), payload TEXT NOT NULL)",
)


def _create_tables(db):
    for statement in _SCHEMA:
        db.execute(statement)
    db.execute("PRAGMA user_version=1")


def fsync_file(path) -> None:
    """Flush the file `path` to disk. Windows flushes only through a handle that may write, so it is opened read-write
    there (the caller made the file); elsewhere read-only."""
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0) if os.name == "nt" else os.O_RDONLY
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_folder(path) -> None:
    """Flush the folder `path`'s entries, so a new name or a rename survives a power loss. POSIX only: Windows has no
    folder handle to flush (the files themselves are flushed by fsync_file)."""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def link_new_file(write, path):
    """Write a file by temp file, fsync and hard link; never replaces `path`. `write(tmp)` fills the temp file."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.new-{os.getpid()}-{secrets.token_hex(4)}")
    try:
        write(tmp)
        fsync_file(tmp)
        os.link(tmp, path)
    finally:
        for leftover in (tmp, *(tmp.with_name(tmp.name + suffix) for suffix in SIDECARS)):
            leftover.unlink(missing_ok=True)
    fsync_folder(path.parent)


def create_empty(path: Path) -> None:
    """Write an empty v1 store at `path` (temp file, fsync, link). Never opens or replaces an existing file.
    DatastoreRefused, before anything is written, when the database mode refuses the store (I01)."""
    path = Path(path)
    datastore_mode.guard_store("I01", path)
    for name in (path.name, *(path.name + suffix for suffix in SIDECARS)):
        if path.with_name(name).exists():
            raise FileExistsError(f"{path.with_name(name)} exists")

    def write(tmp):
        db = sqlite3.connect(tmp)
        try:
            _create_tables(db)
            db.commit()
        finally:
            db.close()
        os.chmod(tmp, 0o600)

    link_new_file(write, path)


def is_empty(db: sqlite3.Connection) -> bool:
    """True when a v1 store holds no vendor, filament or spool. ValueError when the schema is not v1."""
    verify_snapshot(db)
    return not any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in ("vendor", "filament", "spool"))


def _id(value):
    if type(value) is not int or not 1 <= value < 2**63:
        raise ValueError("invalid inventory identity")
    return value


_SAVE_KEY = re.compile("[a-f0-9]{64}")  # a save's key and the digest of its request


_DERIVED = ("used_length", "remaining_length")  # spool fields worked out on reading, never compared


def _record(row, relation=None, *, required=False):
    if not isinstance(row, dict):
        raise ValueError("invalid inventory record")
    data = dict(row)
    data.pop(SAVE_MARK, None)               # a copied spool was not made by a save of this inventory
    if relation == "filament":              # a spool: its copy carries no private key
        data = {name: value for name, value in data.items() if not name.startswith(PRIVATE_PREFIX)}
    key = _id(data.pop("id", None))
    related = None
    if relation:
        nested = data.pop(relation, None)
        related = data.pop(relation + "_id", None)
        if nested is not None:
            if not isinstance(nested, dict):
                raise ValueError("invalid inventory relationship")
            nested_id = _id(nested.get("id"))
            if related is not None and _id(related) != nested_id:
                raise ValueError("conflicting inventory relationship")
            related = nested_id
        if required or related is not None:
            related = _id(related)
    payload = json.dumps(data, allow_nan=False, separators=(",", ":"))
    return (key, related, payload) if relation else (key, payload)


def _same_fields(source: str, staged: str, spool: bool) -> bool:
    """Two stored payloads hold the same JSON values. A spool's lengths are left out on both sides: they are worked
    out from the weights on reading and a write of this inventory does not store them. So are the save mark and a spool's
    other private keys, which a copy of a record does not carry (`_record`)."""
    if source == staged:
        return True
    first, second = ({key: value for key, value in json.loads(text).items() if key not in (*_DERIVED, SAVE_MARK)
                      and not (spool and key.startswith(PRIVATE_PREFIX))}
                     for text in (source, staged))  # the stored fields of each side
    return json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def import_inventory(db: sqlite3.Connection, *, vendors, filaments, spools):
    """Create all native tables and records together in an empty database.

    The caller supplies a consistent source snapshot including archived spools.
    An existing schema is never replaced. Source identifiers stay stable.
    """
    if db.in_transaction:
        raise ValueError("inventory import requires its own transaction")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            try:
                initialized_empty = is_empty(db)    # a v1 store with no records is accepted
            except ValueError:
                initialized_empty = False
            if not initialized_empty:
                raise ValueError("inventory import requires an empty database")
        else:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):     # a newer store: its version is kept
                raise ValueError("inventory import requires an empty database")
            for statement in _SCHEMA:
                db.execute(statement)
        db.executemany("INSERT INTO vendor VALUES (?, ?)", (_record(row) for row in vendors))
        db.executemany("INSERT INTO filament VALUES (?, ?, ?)", (_record(row, "vendor") for row in filaments))
        db.executemany("INSERT INTO spool VALUES (?, ?, ?)",
                       (_record(row, "filament", required=True) for row in spools))
        db.execute("PRAGMA user_version=1")     # unchanged on an initialized store
        db.commit()
    except BaseException:
        db.rollback()
        raise


def start_above(db: sqlite3.Connection, number: int) -> None:
    """New spools are numbered from above `number`, also where no spool has it (any more)."""
    with db:
        if not db.execute("UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name = 'spool'", (number,)).rowcount:
            db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('spool', ?)", (number,))


def verify_import(db: sqlite3.Connection, *, vendors, filaments, spools):
    """Compare the source IDs, relationships and JSON values under a single read snapshot."""
    if db.in_transaction:
        raise ValueError("inventory verification requires its own transaction")
    db.execute("BEGIN")
    try:
        verify_snapshot(db)
        for table, parent, rows in (("vendor", None, vendors), ("filament", "vendor", filaments),
                                    ("spool", "filament", spools)):
            expected = sorted((_record(row, parent, required=table == "spool") for row in rows),
                              key=lambda row: row[0])
            actual = db.execute(f"SELECT * FROM {table} ORDER BY id")
            for source, staged in zip_longest(expected, actual):
                if source is None or staged is None or source[:-1] != staged[:-1]:
                    raise ValueError(f"{table} IDs or relationships differ from source snapshot")
                if not _same_fields(source[-1], staged[-1], table == "spool"):    # JSON types exactly, key order ignored
                    raise ValueError(f"{table} {source[0]} fields differ from source snapshot")
    finally:
        db.rollback()


_PARENT = {"spool": "filament", "filament": "vendor"}   # the parent kind of each kind


def _grams_per_mm(filament):
    diameter, density = filament.get("diameter"), filament.get("density")
    if any(type(n) not in (float, int) or n <= 0 for n in (diameter, density)):
        return None
    try:
        factor = math.pi * (diameter / 2) ** 2 * density / 1000
    except OverflowError:
        return None
    return factor if math.isfinite(factor) and factor > 0 else None


def _document(kind, raw):
    doc = json.loads(raw)
    if kind == "spool":
        for name in [name for name in doc if name.startswith(PRIVATE_PREFIX)]:
            del doc[name]
        factor = _grams_per_mm(doc["filament"])
        for weight_key, length_key in (("used_weight", "used_length"), ("remaining_weight", "remaining_length")):
            doc.pop(length_key, None)
            weight = doc.get(weight_key)
            if factor and type(weight) in (float, int):
                try:
                    length = weight / factor
                except OverflowError:
                    continue
                if math.isfinite(length):
                    doc[length_key] = length
    return doc


# Fields a list may be sorted by, with the document path each reads from a document of a kind.
_SORT_FIELDS = {"id": None, "registered": "registered", "name": "name", "remaining_weight": "remaining_weight",
                "last_used": "last_used"}
# A spool has no name of its own: it sorts by its filament's.
_SPOOL_NAME = "filament.name"


# What a client of the compatible API may sort by: the stored fields of each kind (the parent's are reached as `filament.x`).
_SORTABLE = {
    "vendor": ("id", "registered", "name", "comment", "empty_spool_weight", "external_id"),
    "filament": ("id", "registered", "name", "material", "price", "density", "diameter", "weight", "spool_weight",
                 "article_number", "comment", "settings_extruder_temp", "settings_bed_temp", "color_hex", "external_id"),
    "spool": ("id", "registered", "first_used", "last_used", "used_weight", "remaining_weight", "initial_weight",
              "spool_weight", "location", "lot_nr", "comment", "price", "archived"),
}
# The filters of each list: query name -> (path in the document, "int" or "text"). Older names stay as aliases.
LIST_FILTERS = {
    "vendor": {"name": ("name", "text"), "external_id": ("external_id", "text")},
    "filament": {"name": ("name", "text"), "material": ("material", "text"), "article_number": ("article_number", "text"),
                 "external_id": ("external_id", "text"), "color_hex": ("color_hex", "text"),
                 "vendor.name": ("vendor.name", "text"), "vendor_name": ("vendor.name", "text"),
                 "vendor.id": ("vendor.id", "int"), "vendor_id": ("vendor.id", "int")},
    "spool": {"filament.name": ("filament.name", "text"), "filament_name": ("filament.name", "text"),
              "filament.material": ("filament.material", "text"), "filament_material": ("filament.material", "text"),
              "filament.id": ("filament.id", "int"), "filament_id": ("filament.id", "int"),
              "filament.vendor.name": ("filament.vendor.name", "text"), "vendor_name": ("filament.vendor.name", "text"),
              "filament.vendor.id": ("filament.vendor.id", "int"), "vendor_id": ("filament.vendor.id", "int"),
              "location": ("location", "text"), "lot_nr": ("lot_nr", "text")},
}
_INT_LIST = re.compile(r"-?\d+(,-?\d+)*\Z")      # a comma-separated list of whole numbers
_KIND_NAME = {"vendor": "Vendor", "filament": "Filament", "spool": "Spool"}   # how an error names a kind
_CHAIN = {"spool": ("filament", "vendor"), "filament": ("vendor",), "vendor": ()}   # the parents above each kind, nearest first
_LOOKUPS = {"location": ("spool", "location"), "material": ("filament", "material"),
            "lot-number": ("spool", "lot_nr")}    # lookup route -> (table, document key)


def _compat_order(kind, sort):
    """The order for a client's `sort`: `field:asc|desc[,...]`, parents as `filament.name`, empty values last."""
    parts = []
    for item in sort.split(","):
        field, colon, direction = item.partition(":")
        if not colon:
            raise InventoryError(f"Invalid sort '{item}', expected the form 'field:asc' or 'field:desc'.", status=400)
        *prefix, name = field.split(".")
        chain = _CHAIN[kind]
        table = ({"": kind, "filament": "filament", "vendor": "vendor", "filament.vendor": "vendor"}.get(".".join(prefix))
                 if tuple(prefix) == chain[:len(prefix)] else None)
        if table is None or name not in _SORTABLE[table]:
            raise InventoryError(f"Invalid field name '{field}', '{field}' is not a valid field on '{_KIND_NAME[kind]}'.", status=400)
        if direction.lower() not in ("asc", "desc"):
            raise InventoryError(f"Invalid sort direction '{direction}' for field '{field}', expected 'asc' or 'desc'.", status=400)
        parts.append(SortKey(None if field == "id" else field, direction.lower() == "desc", empty_last=True))
    return tuple(parts)


def _compat_filters(kind, query):
    """The matches for the filters a client named in `query` (a dict of query name -> text)."""
    matches = []
    for name, (path, how) in LIST_FILTERS[kind].items():
        if name not in query:
            continue
        value = query[name]
        if how == "int":
            if not _INT_LIST.match(value):
                raise InventoryError(f"Value of '{name}' must be a comma-separated list of whole numbers.", status=422)
            matches.append(Match(path, tuple(("number", int(part)) for part in value.split(","))))
            continue
        options = []
        for part in value.split(","):
            if part == "":
                options.append(("empty", None))
            elif len(part) >= 2 and part[0] == part[-1] == '"':
                options.append(("equals", part[1:-1]))      # quoted: the whole value, same case
            else:
                options.append(("contains", part))          # unquoted: contains, any case
        matches.append(Match(path, tuple(options)))
    return tuple(matches)


def compat_record(kind, doc):
    """A record as a client of the compatible API expects it: empty values left out, and the lists and flags that
    every record carries there (`extra`, `tags`, `archived`) present. Parents are shaped too."""
    shaped = {key: value for key, value in doc.items() if value is not None}
    shaped.setdefault("extra", {})
    if kind != "vendor":
        shaped.setdefault("tags", [])
    if kind == "spool":
        shaped.setdefault("archived", False)
    parent = _PARENT.get(kind)
    if parent and isinstance(shaped.get(parent), dict):
        shaped[parent] = compat_record(parent, shaped[parent])
    return shaped


class InventoryInUse(ValueError):
    """A delete was refused because other records still point at the record."""

    def __init__(self, kind: str, key: int, used_by: int):
        super().__init__(f"{kind} {key} is used by {used_by} {_REFERENCED_BY[kind]} record(s)")
        self.kind = kind    # the kind that could not be deleted
        self.id = key       # its id
        self.used_by = used_by  # how many records reference it


# The kind that references each deletable kind.
_REFERENCED_BY = {"filament": "spool", "vendor": "filament"}


def _order(kind, sort):
    """The order for `field:asc|desc[,field:...]`; the fields are a whitelist, never user text."""
    parts = []
    for item in sort.split(","):
        field, _, direction = item.strip().partition(":")
        direction = (direction or "asc").lower()
        if field not in _SORT_FIELDS or direction not in ("asc", "desc"):
            raise ValueError(f"cannot sort by {item.strip()!r}")
        path = _SPOOL_NAME if kind == "spool" and field == "name" else _SORT_FIELDS[field]
        parts.append(SortKey(path, direction == "desc", nocase=field == "name"))
    return tuple(parts)


class NativeInventory:
    """Semantic inventory operations on a store: an `InventoryRepository`, or a dedicated, caller-owned SQLite
    connection to a v1 store."""

    def __init__(self, store, *, compat=False):
        self.repo: InventoryRepository = SqliteRepository(store) if isinstance(store, sqlite3.Connection) else store  # the store
        self.compat = compat    # True for the compatible API: new records carry what its clients expect of them

    def _get(self, kind, key, *, referred=False):
        """`referred`: a record that the write at hand refers to and does not change."""
        raw = (self.repo.reference if referred else self.repo.document)(kind, _id(key))
        if raw is None:
            raise SpoolmanError(f"missing inventory {kind}", status=404)
        return _document(kind, raw)

    def _list(self, kind, *, active_only=False):
        return list(self._rows(kind, active_only=active_only))

    def _rows(self, kind, *, active_only=False):
        for raw in self.repo.documents(kind, active_only=active_only):
            yield _document(kind, raw)

    def export_rows(self, kind):
        """Read all records, including archived spools, under one statement snapshot."""
        return (names_as_text(row) for row in self._rows({"spools": "spool", "filaments": "filament"}[kind]))

    def list_spools(self, *, archived=False):
        return names_as_text(self._list("spool", active_only=not archived))

    def list_filaments(self):
        return names_as_text(self._list("filament"))

    def list_vendors(self):
        return names_as_text(self._list("vendor"))

    def page(self, kind, *, allow_archived=False, limit=None, offset=0, sort="id:asc", filters=None):
        """One page of documents and the total before paging (spools nested as get_spool). `filters` (the compatible
        API's query names and texts) also selects the client rules: a negative limit or offset is ignored, `sort` may
        name parent fields, and empty values sort last."""
        if kind not in _KIND_NAME:
            raise ValueError(f"unknown inventory kind {kind!r}")
        if filters is not None:
            limit = None if limit is not None and limit < 0 else limit
            offset = max(offset, 0) if limit is not None else 0     # without a limit the whole list comes back
        if (limit is not None and (type(limit) is not int or limit < 0)) or type(offset) is not int or offset < 0:
            raise ValueError("limit and offset must be whole numbers, not below 0")
        matches = ()
        if filters is None:
            order = _order(kind, sort)
        else:
            order = _compat_order(kind, sort)
            matches = _compat_filters(kind, filters)
        selection = Selection(matches, order, active_only=kind == "spool" and not allow_archived)
        with self.repo.snapshot():      # one read snapshot for the total and the page
            total = self.repo.count(kind, selection)
            rows = self.repo.select(kind, selection, limit=limit, offset=offset)
        return names_as_text([_document(kind, raw) for raw in rows]), total

    def lookup(self, name):
        """The values in use for a lookup route (`location`, `material`, `lot-number`), each once, in the order the
        records were made."""
        table, key = _LOOKUPS[name]
        seen = {}
        for value in self.repo.payload_values(table, key):
            if isinstance(value, str) and value:
                seen.setdefault(value, None)
        return list(seen)

    def nfc_identity(self, uid):
        from . import tags

        def canonical(raw):
            if not isinstance(raw, str) or len(raw) > 64:
                return None
            try:
                value = tags.stored({"extra": {"nfc_id": raw}})
                return tags.normalize_uid(value) if value else None
            except ValueError:
                return None

        rows = self.repo.active_spools_by_tag(canonical, uid)
        if not rows:
            raise SpoolmanError("no active spool linked to that tag", status=404)
        if len(rows) != 1:
            raise SpoolmanError("tag is linked to more than one active spool", status=409)
        spool, filament = rows[0]
        return {"id": spool, "filament": {"id": filament}}

    def get_spool(self, spool_id):
        return names_as_text(self._get("spool", spool_id))

    def get_filament(self, filament_id):
        return names_as_text(self._get("filament", filament_id))

    def get_vendor(self, vendor_id):
        return names_as_text(self._get("vendor", vendor_id))

    def _save(self, kind, body, key=None, *, mark=None):
        parent = _PARENT.get(kind)
        if not isinstance(body, dict) or "id" in body or (parent and parent in body):
            raise SpoolmanError("invalid inventory update", status=422)
        data = self._get(kind, key) if key is not None else {}
        data.pop("id", None)
        if parent:
            previous = data.pop(parent, None)
            related = body.get(parent + "_id", previous["id"] if previous else None)
            if related is not None or kind == "spool":
                self._get(parent, related, referred=True)
        if kind == "spool" and "registered" in body:
            raise SpoolmanError("spool registration is assigned at creation", status=422)
        data.update(body)
        if (kind == "spool" or self.compat) and key is None:
            data["registered"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        if self.compat and kind == "spool" and key is None and "spool_weight" not in body:
            tare = self._get("filament", related, referred=True).get("spool_weight")
            if tare is not None:
                data["spool_weight"] = tare     # a new spool starts with its filament's empty-spool weight
        columns, values = [], []
        if parent:
            data.pop(parent + "_id", None)
            columns.append(parent + "_id")
            values.append(related)
        if kind == "spool":
            data.pop("used_length", None)
            data.pop("remaining_length", None)
            initial = data.get("initial_weight")
            if initial is None:
                initial = self._get("filament", related, referred=True).get("weight") or 1000
            remaining = data.get("remaining_weight")
            if type(initial) not in (int, float) or not math.isfinite(initial) or initial < 0:
                raise SpoolmanError("invalid initial weight", status=422)
            if ("used_weight" in body and "remaining_weight" not in body) or remaining is None:
                used = data.get("used_weight", 0)
                if type(used) not in (int, float) or not math.isfinite(used):
                    raise SpoolmanError("invalid used weight", status=422)
                remaining = initial - used
            if type(remaining) not in (int, float) or not math.isfinite(remaining):
                raise SpoolmanError("invalid spool weights", status=422)
            remaining = round(min(initial, max(0, remaining)), 3)
            data.update(initial_weight=initial, remaining_weight=remaining, used_weight=round(initial - remaining, 3))
            data = {n: v for n, v in data.items() if not n.startswith(PRIVATE_PREFIX)}  # a client never sets one
            if key is not None:                 # and a change never loses one
                stored = json.loads(self.repo.payload("spool", key))
                data.update((n, v) for n, v in stored.items() if n.startswith(PRIVATE_PREFIX))
            if mark:
                data[SAVE_MARK] = mark
        columns.append("payload")
        values.append(json.dumps(data, allow_nan=False))
        record = dict(zip(columns, values))
        if key is None:
            key = self.repo.insert(kind, record)
        else:
            self.repo.update(kind, key, record)
        return self._get(kind, key)

    def create_vendor(self, body):
        with self.repo.write():
            return self._save("vendor", body)

    def create_filament(self, body):
        with self.repo.write():
            return self._save("filament", body)

    def create_spool(self, body):
        with self.repo.write():
            return self._save("spool", body)

    def save_spool_once(self, body, *, save, number, digest, intent=None):
        """Create spool `number` of the save `save` unless it is there already, in one transaction: the mark is in the new
        row itself. A spool that was there comes back as it is now, with `replayed`. 409 when that save was another request.
        `intent`: the tag that is still to be linked to it, stored with it (`inventory.save_intent`); 409 with code
        tag_save_pending when another save waits for that tag."""
        if (not all(isinstance(x, str) and _SAVE_KEY.fullmatch(x) for x in (save, digest))
                or type(number) is not int or number < 0):
            raise InventoryError("invalid save mark", status=422)
        with self.repo.write():
            row = self.repo.spool_by_save(save, number)
            if row is None:
                made = self.repo.unless_saved(lambda: self._save(
                    "spool", body, mark={"save": save, "number": number, "digest": digest}))
                if made is not None:
                    if intent is not None:      # the same transaction: a refusal takes the spool back
                        self.repo.add_intent({**intent, "digest": digest}, made["id"], made["registered"])
                    return made
                row = self.repo.spool_by_save(save, number)     # the other writer's, committed by now
            if row[1] != digest:
                raise InventoryError("this save was another request", status=409)
            return {**self.get_spool(row[0]), "replayed": True}

    def save_intent(self, installation, **asked):
        """The recorded save that `asked` names (producer and save_id, or the pending uid), or None."""
        return self.repo.intent(installation, **asked)

    def left_over_intents(self, installation, older_s):
        """The saves whose tag is still to be linked `older_s` seconds after their spool was made."""
        return self.repo.left_over_intents(installation, older_s)

    def pending_save_intents(self, installation):
        """The recorded saves whose tag is still to be linked."""
        return self.repo.pending_intents(installation)

    def end_save_intent(self, installation, producer, save_id, state):
        """The pending tag of a save is settled: "linked", or "conflict" when it cannot be linked."""
        if state not in ("linked", "conflict") or not (isinstance(producer, str) and isinstance(save_id, str)):
            raise InventoryError("invalid save intent", status=422)
        with self.repo.write():
            if state == "conflict" and self._has_pending_tag(installation, producer, save_id):
                state = "linked"        # another process linked it meanwhile
            self.repo.end_intent(installation, producer, save_id, state)

    def _has_pending_tag(self, installation, producer, save_id) -> bool:
        """Whether the spool of this save is there and carries the tag the save was to link."""
        intent = self.repo.intent(installation, producer=producer, save_id=save_id)
        if intent is None:
            return False
        try:
            spool = self.get_spool(intent["spool_id"])
        except InventoryError as e:
            if e.status != 404:
                raise
            return False
        from . import tags

        return (str(spool.get("registered")) == intent["spool_registered"]
                and tags.stored(spool) == intent["pending_uid"])

    def saved_spools(self, save):
        """The spools the save `save` made, archived ones too: [{number, id, registered, digest}] in its own order."""
        if not isinstance(save, str) or not _SAVE_KEY.fullmatch(save):
            raise InventoryError("invalid save mark", status=422)
        return [dict(zip(("number", "id", "registered", "digest"), row)) for row in self.repo.spools_of_save(save)]

    def update_spool(self, spool_id, body):
        with self.repo.write():
            return self._save("spool", body, spool_id)

    def update_filament(self, filament_id, body):
        with self.repo.write():
            return self._save("filament", body, filament_id)

    def update_vendor(self, vendor_id, body):
        with self.repo.write():
            return self._save("vendor", body, vendor_id)

    def _delete_unused(self, kind, key):
        child = _REFERENCED_BY[kind]
        with self.repo.write():
            self._get(kind, key)
            used = self.repo.references(child, kind, key)
            if used:
                raise InventoryInUse(kind, key, used)
            self.repo.delete(kind, key)

    def delete_filament(self, filament_id):
        """Delete a filament no spool (archived included) references."""
        self._delete_unused("filament", filament_id)

    def delete_vendor(self, vendor_id):
        """Delete a vendor no filament references."""
        self._delete_unused("vendor", vendor_id)

    def archive_spool(self, spool_id):
        """Spools are never deleted (D11): this marks the spool archived."""
        with self.repo.write():
            return self._save("spool", {"archived": True}, spool_id)

    def measure(self, spool_id, weight):
        """Set what is left from the weighed spool: `weight` is the whole spool (filament and empty spool) in grams."""
        if type(weight) not in (float, int) or not math.isfinite(weight):
            raise InventoryError("invalid measured weight", status=422)
        with self.repo.write():
            spool = self.get_spool(spool_id)
            initial = spool.get("initial_weight")
            if initial is None:
                initial = spool["filament"].get("weight") or 1000
            tare = spool.get("spool_weight")
            if tare is None:
                tare = spool["filament"].get("spool_weight") or 0
            now = datetime.now(timezone.utc).isoformat()
            return self._save("spool", {"used_weight": initial - (weight - tare), "last_used": now,
                                        "first_used": spool.get("first_used") or now}, spool_id)

    def record_usage(self, spool_id, grams=None, *, length_mm=None, give_back=False):
        """`give_back`: a negative length returns what a recorded use took (a reversal)."""
        if (grams is None) == (length_mm is None):
            raise SpoolmanError("provide one usage measurement", status=422)
        with self.repo.write():
            spool = self.get_spool(spool_id)
            if length_mm is not None:
                factor = _grams_per_mm(spool["filament"])
                if (type(length_mm) not in (float, int) or not math.isfinite(length_mm) or (length_mm < 0 and not give_back)
                        or factor is None):
                    raise SpoolmanError("length usage requires valid filament diameter and density", status=422)
                grams = length_mm * factor
            if type(grams) not in (float, int) or not math.isfinite(grams):
                raise SpoolmanError("invalid usage weight", status=422)
            initial = spool.get("initial_weight")
            if initial is None:
                initial = spool["filament"].get("weight") or 1000
            used = spool.get("used_weight")
            if used is None:
                used = initial - spool.get("remaining_weight", initial)
            now = datetime.now(timezone.utc).isoformat()
            return self._save("spool", {"used_weight": used + grams, "last_used": now,
                                        "first_used": spool.get("first_used") or now}, spool_id)
