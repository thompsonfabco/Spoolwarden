"""Native inventory tables and transactional import of a quiesced inventory."""
from __future__ import annotations

import json
import hashlib
import os
import re
import secrets
import sqlite3
import math
from pathlib import Path
from itertools import zip_longest
from contextlib import contextmanager
from datetime import datetime, timezone

from .inventory_client import InventoryError
from .spoolman import SpoolmanError


# Version 1 remains the default for imports and new installations. Version 2 is
# explicitly enabled only after the station transaction and recovery rollout.
RECEIPT_VERSION = 2
EFFECTS_VERSION = 3
RECEIPT_VERSIONS = (RECEIPT_VERSION, EFFECTS_VERSION)
NATIVE_VERSIONS = (1, *RECEIPT_VERSIONS)
RECEIPT_TABLE = (
    "CREATE TABLE station_action_receipt("
    "device TEXT NOT NULL, action_id TEXT NOT NULL, authority TEXT NOT NULL, "
    "request_sha256 TEXT NOT NULL, outcome TEXT NOT NULL "
    "CHECK(outcome IN ('effects_pending','rejected')), spool_id INTEGER, "
    "message TEXT NOT NULL, PRIMARY KEY(device,action_id), "
    "CHECK((outcome='rejected' AND spool_id IS NULL) OR "
    "(outcome='effects_pending' AND spool_id IS NOT NULL AND spool_id>0)))"
)
_RECEIPT_COLUMNS = ("device", "action_id", "authority", "request_sha256", "outcome", "spool_id", "message")
EFFECT_KINDS = ("audit_added", "audit_weighed", "audit_returned", "intake_history",
                "profile_lines", "profile_rebuild", "printer_return")
EFFECT_TABLE = (
    "CREATE TABLE station_action_effect("
    "seq INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT NOT NULL, action_id TEXT NOT NULL, "
    "kind TEXT NOT NULL CHECK(kind IN (" + ",".join("'" + kind + "'" for kind in EFFECT_KINDS) + ")), "
    "payload TEXT NOT NULL CHECK(length(payload)<=16384), "
    "state TEXT NOT NULL CHECK(state IN ('pending','done')), "
    "UNIQUE(device,action_id,kind), "
    "FOREIGN KEY(device,action_id) REFERENCES station_action_receipt(device,action_id))"
)
_EFFECT_COLUMNS = ("seq", "device", "action_id", "kind", "payload", "state")
EFFECT_ITEM_FIELDS = ("vendor", "name", "material", "color_hex", "net", "tare", "density",
                      "nozzle", "bed", "nozzle_range", "bed_range", "price_per_kg", "line",
                      "bambu_parent")
_RECEIPT_LIMIT = 100_000
_STATION_CATALOG_ROWS = 20_000
_STATION_CATALOG_BYTES = 4 * 1024 * 1024


def snapshot_header_version(header):
    """SQLite user_version from a complete database header, not an archive label."""
    if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
        raise ValueError("invalid native inventory header")
    version = int.from_bytes(header[60:64], "big")
    if version not in NATIVE_VERSIONS:
        raise ValueError("unsupported native inventory version")
    return version


def verify_snapshot(db, *, expected_version=None):
    db.execute("PRAGMA trusted_schema=OFF")
    tables = {"vendor": ("id", "payload"), "filament": ("id", "vendor_id", "payload"),
              "spool": ("id", "filament_id", "payload")}
    version, = db.execute("PRAGMA user_version").fetchone()
    if version not in NATIVE_VERSIONS or (expected_version is not None and version != expected_version):
        raise ValueError("unsupported or mismatched native inventory version")
    if version in RECEIPT_VERSIONS:
        tables["station_action_receipt"] = _RECEIPT_COLUMNS
        definition = db.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='station_action_receipt'").fetchone()
        if definition != (RECEIPT_TABLE,):
            raise ValueError("unexpected station receipt constraints")
    if version == EFFECTS_VERSION:
        tables["station_action_effect"] = _EFFECT_COLUMNS
        definition = db.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='station_action_effect'").fetchone()
        if definition != (EFFECT_TABLE,):
            raise ValueError("unexpected station effect constraints")
    schema = set(db.execute("SELECT type,name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"))
    if schema != {("table", name) for name in tables}:
        raise ValueError("unexpected native inventory schema")
    for name, columns in tables.items():
        actual = tuple(row[1] for row in db.execute(f"PRAGMA table_info({name})"))
        if actual != columns:
            raise ValueError("unexpected inventory columns")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("inventory database failed integrity checks")


def upgrade_station_receipts(db):
    """Explicit, additive migration. Never run as part of normal open or import.

    The caller must hold the maintenance fence and retain a pre-migration
    backup before enabling this schema on a real installation.
    """
    if db.in_transaction:
        raise ValueError("receipt migration requires its own transaction")
    db.execute("BEGIN IMMEDIATE")
    try:
        verify_snapshot(db)
        if db.execute("PRAGMA user_version").fetchone() == (1,):
            db.execute(RECEIPT_TABLE)
            db.execute(f"PRAGMA user_version={RECEIPT_VERSION}")
        verify_snapshot(db, expected_version=RECEIPT_VERSION)
        db.commit()
    except BaseException:
        db.rollback()
        raise


def upgrade_station_effects(db):
    """Explicit v2 to v3 upgrade; existing receipts have no fabricated effect data."""
    if db.in_transaction:
        raise ValueError("effect migration requires its own transaction")
    db.execute("BEGIN IMMEDIATE")
    try:
        version, = db.execute("PRAGMA user_version").fetchone()
        if version not in RECEIPT_VERSIONS:
            raise ValueError("enable v2 station receipts before station effects")
        verify_snapshot(db, expected_version=version)
        if version == RECEIPT_VERSION:
            db.execute(EFFECT_TABLE)
            db.execute(f"PRAGMA user_version={EFFECTS_VERSION}")
        verify_snapshot(db, expected_version=EFFECTS_VERSION)
        db.commit()
    except BaseException:
        db.rollback()
        raise


def station_snapshot_digest(spool):
    """Compare the reviewed record with the record inside the inventory write lock."""
    return hashlib.sha256(json.dumps(spool, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def _receipt_key(device, action_id):
    if (not isinstance(device, str) or not 1 <= len(device) <= 128
            or not re.fullmatch(r"[A-Za-z0-9_.:-]+", device)
            or not isinstance(action_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", action_id)):
        raise ValueError("invalid station action identity")
    return device, action_id


def _receipt_digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("invalid station action digest")
    return value


def _station_uid(uid):
    from . import tags

    if not isinstance(uid, str) or len(uid) > 29:
        raise ValueError("invalid station tag")
    uid = tags.normalize_uid(uid)
    if len(uid.split(":")) not in (4, 7, 10):
        raise ValueError("invalid station tag length")
    return uid


def _station_add_shape(plan):
    """Validate the internal reviewed plan before allowing a native transaction."""
    if not isinstance(plan, dict) or set(plan) != {"vendor", "filament", "spool", "sealed"}:
        raise ValueError("invalid station creation plan")
    vendor, filament, spool = plan["vendor"], plan["filament"], plan["spool"]
    if type(plan["sealed"]) is not bool or not isinstance(filament, dict) or not isinstance(spool, dict):
        raise ValueError("invalid station creation plan")
    required = {"initial_weight", "spool_weight", "remaining_weight", "location", "comment"}
    if not required <= set(spool) or set(spool) - (required | {"lot_nr"}):
        raise ValueError("invalid station spool fields")
    for key in ("initial_weight", "spool_weight", "remaining_weight"):
        if type(spool[key]) not in (int, float) or not 0 <= spool[key] <= 4500:
            raise ValueError("invalid station spool weight")
    if not 0 < spool["initial_weight"] or not 0 < spool["spool_weight"] or spool["remaining_weight"] > spool["initial_weight"]:
        raise ValueError("invalid station spool capacity")
    if any(not isinstance(spool[key], str) or len(spool[key]) > 1024 for key in ("location", "comment", "lot_nr") if key in spool):
        raise ValueError("invalid station spool text")
    if "id" in filament:
        if vendor is not None or set(filament) - {"id", "line"}:
            raise ValueError("invalid existing filament plan")
        _id(filament["id"])
        if "line" in filament and (not isinstance(filament["line"], str) or not 1 <= len(filament["line"]) <= 100):
            raise ValueError("invalid station product line")
    else:
        if set(filament) != {"values"} or not isinstance(filament["values"], dict):
            raise ValueError("invalid new filament plan")
        vals = filament["values"]
        required = {"name", "material", "density", "diameter", "weight", "spool_weight", "comment", "extra"}
        allowed = required | {"color_hex", "settings_extruder_temp", "settings_bed_temp", "price"}
        if not required <= set(vals) or set(vals) - allowed:
            raise ValueError("invalid new filament fields")
        if (not isinstance(vendor, dict) or set(vendor) not in ({"id"}, {"values"})):
            raise ValueError("invalid station vendor plan")
        if "id" in vendor:
            _id(vendor["id"])
        else:
            values = vendor["values"]
            if not isinstance(values, dict) or set(values) != {"name", "empty_spool_weight"}:
                raise ValueError("invalid new vendor fields")
            if (not isinstance(values["name"], str) or not values["name"].strip()
                    or type(values["empty_spool_weight"]) not in (int, float)
                    or not 0 < values["empty_spool_weight"] <= 4500):
                raise ValueError("invalid new vendor")
        if (any(not isinstance(vals[key], str) or not vals[key].strip() for key in ("name", "material"))
                or any(type(vals[key]) not in (int, float) or not 0 < vals[key] <= 4500
                       for key in ("density", "diameter", "weight", "spool_weight"))
                or not isinstance(vals["extra"], dict)):
            raise ValueError("invalid new filament")
    try:
        encoded = json.dumps(plan, allow_nan=False, ensure_ascii=True)
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError("invalid station creation plan") from exc
    if len(encoded) > 16 * 1024:
        raise ValueError("station creation plan too large")


def _station_create_context(context):
    if (not isinstance(context, dict) or set(context) != {"item", "read_id", "gross_g"}
            or not isinstance(context["item"], dict) or set(context["item"]) - set(EFFECT_ITEM_FIELDS)):
        raise ValueError("invalid station follow-up context")
    read_id, gross = context["read_id"], context["gross_g"]
    if read_id is not None and (not isinstance(read_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", read_id)):
        raise ValueError("invalid station read identity")
    if type(gross) not in (int, float) or not 20 <= gross <= 4500:
        raise ValueError("invalid station gross weight")
    for value in context["item"].values():
        if value is None:
            continue
        if isinstance(value, str) and len(value) <= 1024 and "\x00" not in value:
            continue
        if type(value) in (int, float) and abs(value) <= 10**9 and math.isfinite(value):
            continue
        raise ValueError("invalid station follow-up item value")
    if len(json.dumps(context, ensure_ascii=True, allow_nan=False)) > 8192:
        raise ValueError("station follow-up context too large")


def _effect_snapshot(spool):
    """Only the committed business evidence needed by follow-up owners, not NFC or arbitrary extras."""
    from .inventory.queries import prev_entry

    if spool is None:
        return None
    filament = spool["filament"]
    home, since = prev_entry(spool)
    return {**{k: spool.get(k) for k in ("id", "registered", "remaining_weight", "initial_weight",
                                        "spool_weight", "location", "archived")},
            "home": home, "since": since, "filament_id": filament["id"],
            "vendor": (filament.get("vendor") or {}).get("name"),
            "name": filament.get("name"), "material": filament.get("material")}


def _receipt_view(action_id, row):
    outcome, spool_id, message = row
    result = {"action_id": action_id, "durable": True, "outcome": outcome, "message": message}
    if spool_id is not None:
        result["spool_id"] = spool_id
    return result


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
    """Write an empty v1 store at `path` (temp file, fsync, link). Never opens or replaces an existing file."""
    path = Path(path)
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
    verify_snapshot(db, expected_version=1)
    return not any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in ("vendor", "filament", "spool"))


def _id(value):
    if type(value) is not int or not 1 <= value < 2**63:
        raise ValueError("invalid inventory identity")
    return value


def _record(row, relation=None, *, required=False):
    if not isinstance(row, dict):
        raise ValueError("invalid inventory record")
    data = dict(row)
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


def verify_import(db: sqlite3.Connection, *, vendors, filaments, spools):
    """Compare the source IDs, relationships and JSON values under a single read snapshot."""
    if db.in_transaction:
        raise ValueError("inventory verification requires its own transaction")
    db.execute("BEGIN")
    try:
        verify_snapshot(db, expected_version=1)
        for table, parent, rows in (("vendor", None, vendors), ("filament", "vendor", filaments),
                                    ("spool", "filament", spools)):
            expected = sorted((_record(row, parent, required=table == "spool") for row in rows),
                              key=lambda row: row[0])
            actual = db.execute(f"SELECT * FROM {table} ORDER BY id")
            for source, staged in zip_longest(expected, actual):
                if source is None or staged is None or source[:-1] != staged[:-1]:
                    raise ValueError(f"{table} IDs or relationships differ from source snapshot")
                if source[-1] == staged[-1]:
                    continue
                # Compare JSON types exactly, ignoring the order of object keys.
                if (json.dumps(json.loads(source[-1]), sort_keys=True) !=
                        json.dumps(json.loads(staged[-1]), sort_keys=True)):
                    raise ValueError(f"{table} {source[0]} fields differ from source snapshot")
    finally:
        db.rollback()


_VENDOR = "SELECT id, json_set(payload, '$.id', id) AS doc FROM vendor"   # a vendor row as one document
_FILAMENT = f"""SELECT f.id, json_set(f.payload, '$.id', f.id, '$.vendor', json(v.doc)) AS doc
                FROM filament f LEFT JOIN ({_VENDOR}) v ON v.id=f.vendor_id"""   # a filament row with its vendor nested
_SPOOL = f"""SELECT s.id, json_set(s.payload, '$.id', s.id, '$.filament', json(f.doc)) AS doc
             FROM spool s JOIN ({_FILAMENT}) f ON f.id=s.filament_id"""   # a spool row with its filament (and vendor) nested
_QUERIES = {"vendor": _VENDOR, "filament": _FILAMENT, "spool": _SPOOL}   # the document query of each kind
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


# Fields a list may be sorted by, with the JSON path each reads from a document of a kind.
_SORT_FIELDS = {"id": None, "registered": "$.registered", "name": "$.name", "remaining_weight": "$.remaining_weight",
                "last_used": "$.last_used"}
# A spool has no name of its own: it sorts by its filament's.
_SPOOL_NAME = "$.filament.name"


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
    "vendor": {"name": ("$.name", "text"), "external_id": ("$.external_id", "text")},
    "filament": {"name": ("$.name", "text"), "material": ("$.material", "text"), "article_number": ("$.article_number", "text"),
                 "external_id": ("$.external_id", "text"), "color_hex": ("$.color_hex", "text"),
                 "vendor.name": ("$.vendor.name", "text"), "vendor_name": ("$.vendor.name", "text"),
                 "vendor.id": ("$.vendor.id", "int"), "vendor_id": ("$.vendor.id", "int")},
    "spool": {"filament.name": ("$.filament.name", "text"), "filament_name": ("$.filament.name", "text"),
              "filament.material": ("$.filament.material", "text"), "filament_material": ("$.filament.material", "text"),
              "filament.id": ("$.filament.id", "int"), "filament_id": ("$.filament.id", "int"),
              "filament.vendor.name": ("$.filament.vendor.name", "text"), "vendor_name": ("$.filament.vendor.name", "text"),
              "filament.vendor.id": ("$.filament.vendor.id", "int"), "vendor_id": ("$.filament.vendor.id", "int"),
              "location": ("$.location", "text"), "lot_nr": ("$.lot_nr", "text")},
}
_INT_LIST = re.compile(r"-?\d+(,-?\d+)*\Z")      # a comma-separated list of whole numbers
_KIND_NAME = {"vendor": "Vendor", "filament": "Filament", "spool": "Spool"}   # how an error names a kind
_CHAIN = {"spool": ("filament", "vendor"), "filament": ("vendor",), "vendor": ()}   # the parents above each kind, nearest first
_LOOKUPS = {"location": ("spool", "location"), "material": ("filament", "material"),
            "lot-number": ("spool", "lot_nr")}    # lookup route -> (table, document key)


def _compat_order(kind, sort):
    """The ORDER BY text for a client's `sort`: `field:asc|desc[,...]`, parents as `filament.name`, empty values last."""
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
        column = "id" if field == "id" else f"json_extract(doc, '$.{field}')"
        parts.append(f"({column} IS NULL) ASC, {column} {direction.upper()}")
    return ", ".join(parts + ["id ASC"])


def _compat_filters(kind, query):
    """(WHERE terms, parameters) for the filters a client named in `query` (a dict of query name -> text)."""
    terms, params = [], []
    for name, (path, how) in LIST_FILTERS[kind].items():
        if name not in query:
            continue
        value = query[name]
        column = f"json_extract(doc, '{path}')"
        if how == "int":
            if not _INT_LIST.match(value):
                raise InventoryError(f"Value of '{name}' must be a comma-separated list of whole numbers.", status=422)
            numbers = [int(part) for part in value.split(",")]
            terms.append(f"{column} IN ({','.join('?' for _ in numbers)})")
            params.extend(numbers)
            continue
        options = []
        for part in value.split(","):
            if part == "":
                options.append(f"{column} IS NULL")
            elif len(part) >= 2 and part[0] == part[-1] == '"':
                options.append(f"{column} = ?")       # quoted: the whole value, same case
                params.append(part[1:-1])
            else:
                options.append(f"{column} LIKE ? ESCAPE '!'")      # unquoted: contains, any case
                params.append("%" + part.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%")
        terms.append("(" + " OR ".join(options) + ")")
    return terms, params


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
    """The ORDER BY text for `field:asc|desc[,field:...]`; the fields are a whitelist, never user text."""
    parts = []
    for item in sort.split(","):
        field, _, direction = item.strip().partition(":")
        direction = (direction or "asc").lower()
        if field not in _SORT_FIELDS or direction not in ("asc", "desc"):
            raise ValueError(f"cannot sort by {item.strip()!r}")
        path = _SPOOL_NAME if kind == "spool" and field == "name" else _SORT_FIELDS[field]
        column = "id" if path is None else f"json_extract(doc, '{path}')"
        if field == "name":
            column += " COLLATE NOCASE"
        parts.append(f"{column} {direction.upper()}")
    return ", ".join(parts + ["id ASC"])


class NativeInventory:
    """Semantic inventory operations on a dedicated, caller-owned connection."""

    def __init__(self, db, *, compat=False):
        if db.in_transaction or db.execute("PRAGMA user_version").fetchone()[0] not in NATIVE_VERSIONS:
            raise ValueError("expected a migrated inventory database")
        db.execute("PRAGMA foreign_keys=ON")
        self.db = db
        self.compat = compat    # True for the compatible API: new records carry what its clients expect of them

    def _get(self, kind, key):
        row = self.db.execute(f"SELECT doc FROM ({_QUERIES[kind]}) WHERE id=?", (_id(key),)).fetchone()
        if row is None:
            raise SpoolmanError(f"missing inventory {kind}", status=404)
        return _document(kind, row[0])

    def _list(self, kind, condition=""):
        return list(self._rows(kind, condition))

    def _rows(self, kind, condition=""):
        for row in self.db.execute(f"SELECT doc FROM ({_QUERIES[kind]}) {condition} ORDER BY id"):
            yield _document(kind, row[0])

    def export_rows(self, kind):
        """Read all records, including archived spools, under one SQLite statement snapshot."""
        return self._rows({"spools": "spool", "filaments": "filament"}[kind])

    def list_spools(self, *, archived=False):
        return self._list("spool", "" if archived else "WHERE COALESCE(json_extract(doc,'$.archived'),0)=0")

    def list_filaments(self):
        return self._list("filament")

    def list_vendors(self):
        return self._list("vendor")

    def page(self, kind, *, allow_archived=False, limit=None, offset=0, sort="id:asc", filters=None):
        """One page of documents and the total before paging (spools nested as get_spool). `filters` (the compatible
        API's query names and texts) also selects the client rules: a negative limit or offset is ignored, `sort` may
        name parent fields, and empty values sort last."""
        if kind not in _QUERIES:
            raise ValueError(f"unknown inventory kind {kind!r}")
        if filters is not None:
            limit = None if limit is not None and limit < 0 else limit
            offset = max(offset, 0) if limit is not None else 0     # without a limit the whole list comes back
        if (limit is not None and (type(limit) is not int or limit < 0)) or type(offset) is not int or offset < 0:
            raise ValueError("limit and offset must be whole numbers, not below 0")
        terms, params = [], []
        if filters is None:
            order = _order(kind, sort)
        else:
            order = _compat_order(kind, sort)
            terms, params = _compat_filters(kind, filters)
        if kind == "spool" and not allow_archived:
            terms.append("COALESCE(json_extract(doc,'$.archived'),0)=0")
        condition = "WHERE " + " AND ".join(terms) if terms else ""
        owned = not self.db.in_transaction
        if owned:
            self.db.execute("BEGIN")    # one read snapshot for the total and the page
        try:
            total = self.db.execute(f"SELECT COUNT(*) FROM ({_QUERIES[kind]}) {condition}", params).fetchone()[0]
            rows = self.db.execute(f"SELECT doc FROM ({_QUERIES[kind]}) {condition} ORDER BY {order} LIMIT ? OFFSET ?",
                                   (*params, -1 if limit is None else limit, offset)).fetchall()
        finally:
            if owned:
                self.db.rollback()
        return [_document(kind, row[0]) for row in rows], total

    def lookup(self, name):
        """The values in use for a lookup route (`location`, `material`, `lot-number`), each once, in the order the
        records were made."""
        table, key = _LOOKUPS[name]
        seen = {}
        for (value,) in self.db.execute(f"SELECT json_extract(payload, '$.{key}') FROM {table} ORDER BY id"):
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

        self.db.create_function("normalized_tag_uid", 1, canonical, deterministic=True)
        rows = self.db.execute(
            "SELECT id, filament_id FROM spool "
            "WHERE COALESCE(json_extract(payload, '$.archived'), 0) = 0 "
            "AND normalized_tag_uid(json_extract(payload, '$.extra.nfc_id')) = ? LIMIT 2",
            (uid,),
        ).fetchall()
        if not rows:
            raise SpoolmanError("no active spool linked to that tag", status=404)
        if len(rows) != 1:
            raise SpoolmanError("tag is linked to more than one active spool", status=409)
        spool, filament = rows[0]
        return {"id": spool, "filament": {"id": filament}}

    def get_spool(self, spool_id):
        return self._get("spool", spool_id)

    def get_filament(self, filament_id):
        return self._get("filament", filament_id)

    def get_vendor(self, vendor_id):
        return self._get("vendor", vendor_id)

    @contextmanager
    def _write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _save(self, kind, body, key=None):
        parent = _PARENT.get(kind)
        if not isinstance(body, dict) or "id" in body or (parent and parent in body):
            raise SpoolmanError("invalid inventory update", status=422)
        data = self._get(kind, key) if key is not None else {}
        data.pop("id", None)
        if parent:
            previous = data.pop(parent, None)
            related = body.get(parent + "_id", previous["id"] if previous else None)
            if related is not None or kind == "spool":
                self._get(parent, related)
        if kind == "spool" and "registered" in body:
            raise SpoolmanError("spool registration is assigned at creation", status=422)
        data.update(body)
        if (kind == "spool" or self.compat) and key is None:
            data["registered"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        if self.compat and kind == "spool" and key is None and "spool_weight" not in body:
            tare = self.get_filament(related).get("spool_weight")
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
                initial = self.get_filament(related).get("weight") or 1000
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
        columns.append("payload")
        values.append(json.dumps(data, allow_nan=False))
        if key is None:
            marks = ",".join("?" for _ in columns)
            key = self.db.execute(f"INSERT INTO {kind} ({','.join(columns)}) VALUES ({marks})", values).lastrowid
        else:
            assignments = ",".join(col + "=?" for col in columns)
            self.db.execute(f"UPDATE {kind} SET {assignments} WHERE id=?", (*values, key))
        return self._get(kind, key)

    def _require_receipts(self):
        version, = self.db.execute("PRAGMA user_version").fetchone()
        if version not in RECEIPT_VERSIONS:
            raise InventoryError("station receipts are not provisioned", status=503)
        return version

    def _require_effects(self):
        if self._require_receipts() != EFFECTS_VERSION:
            raise InventoryError("station effects are not provisioned", status=503)

    def station_effects(self, authority, *, limit=50, after=0, kind=None, pending=False):
        """Private, bounded effect inspection; authority comes from the selected native inventory."""
        _receipt_digest(authority)
        self._require_effects()
        if type(limit) is not int or not 1 <= limit <= 50 or type(after) is not int or not 0 <= after < 2**63:
            raise ValueError("invalid station effect page")
        if kind is not None and kind not in EFFECT_KINDS:
            raise ValueError("invalid station effect kind")
        terms, params = ["r.authority=?", "e.seq>?"], [authority, after]
        if kind is not None:
            terms.append("e.kind=?")
            params.append(kind)
        if pending:
            terms.append("e.state='pending'")
        rows = self.db.execute(
            "SELECT e.seq,e.device,e.action_id,e.kind,e.payload,e.state,r.spool_id "
            "FROM station_action_effect e JOIN station_action_receipt r USING(device,action_id) "
            "WHERE " + " AND ".join(terms) + " ORDER BY e.seq LIMIT ?", (*params, limit + 1)).fetchall()
        page = rows[:limit]
        return {"effects": [{"seq": seq, "device": device, "action_id": action, "kind": effect,
                             "payload": json.loads(payload), "state": state, "spool_id": spool_id}
                            for seq, device, action, effect, payload, state, spool_id in page],
                "next": page[-1][0] if len(rows) > limit else None}

    def acknowledge_profile_requests(self, authority, sequences):
        """Acknowledge durable queue requests, not completion of the asynchronous profile build."""
        return {"queued": self._acknowledge_station_effects(authority, sequences, "profile_rebuild")}

    def acknowledge_profile_lines(self, authority, sequences):
        """Acknowledge persisted line reconciliation and its follow-up rebuild request."""
        return {"reconciled": self._acknowledge_station_effects(authority, sequences, "profile_lines")}

    def _acknowledge_station_effects(self, authority, sequences, kind):
        _receipt_digest(authority)
        if (not isinstance(sequences, list) or not 1 <= len(sequences) <= 50
                or any(type(seq) is not int or not 1 <= seq < 2**63 for seq in sequences)
                or len(set(sequences)) != len(sequences)):
            raise ValueError("invalid station effect acknowledgement")
        with self._write():
            self._require_effects()
            for seq in sequences:
                row = self.db.execute(
                    "SELECT e.kind,r.authority FROM station_action_effect e "
                    "JOIN station_action_receipt r USING(device,action_id) WHERE e.seq=?", (seq,)).fetchone()
                if row != (kind, authority):
                    raise InventoryError("station effect identity changed", status=409)
                self.db.execute("UPDATE station_action_effect SET state='done' WHERE seq=?", (seq,))
        return len(sequences)

    def station_receipt(self, device, action_id, authority):
        """Recover a result only for its owner and the selected inventory generation."""
        key = _receipt_key(device, action_id)
        _receipt_digest(authority)
        self._require_receipts()
        row = self.db.execute(
            "SELECT outcome,spool_id,message FROM station_action_receipt "
            "WHERE device=? AND action_id=? AND authority=?",
            (*key, authority)).fetchone()
        return None if row is None else _receipt_view(action_id, row)

    def station_pending_receipts(self, authority, *, limit=50, after=None):
        """List immutable pending-effect receipts, including unpaired device IDs."""
        _receipt_digest(authority)
        self._require_receipts()
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid station receipt page size")
        params = [authority]
        where = "authority=? AND outcome='effects_pending'"
        if after is not None:
            if not isinstance(after, (tuple, list)) or len(after) != 2:
                raise ValueError("invalid station receipt cursor")
            params.extend(_receipt_key(*after))
            where += " AND (device,action_id) > (?,?)"
        rows = self.db.execute(
            "SELECT device,action_id,outcome,spool_id,message FROM station_action_receipt "
            "WHERE " + where + " ORDER BY device,action_id LIMIT ?", (*params, limit + 1)).fetchall()
        page = rows[:limit]
        cursor = "/".join(page[-1][:2]) if len(rows) > limit else None
        return {"receipts": [{"device": row[0], **_receipt_view(row[1], row[2:])} for row in page],
                "next": cursor}

    def station_catalog(self):
        """One bounded snapshot of the fields relevant to new-spool placement.

        Existing weight consumption does not invalidate a placement review.
        Product metadata, locations, archival state and NFC links do.
        """
        self._require_receipts()
        owned = not self.db.in_transaction
        if owned:
            self.db.execute("BEGIN")
        try:
            rows = size = 0
            for table in ("vendor", "filament", "spool"):
                count, total = self.db.execute(f"SELECT COUNT(*), COALESCE(SUM(length(payload)),0) FROM {table}").fetchone()
                rows += count
                size += total
            if rows > _STATION_CATALOG_ROWS or size > _STATION_CATALOG_BYTES:
                raise InventoryError("station catalog exceeds review limits", status=503)
            spools = [{"id": sid, "location": location, "archived": bool(archived),
                       "extra": {"nfc_id": uid}}
                      for sid, location, archived, uid in self.db.execute(
                          "SELECT id,json_extract(payload,'$.location'),json_extract(payload,'$.archived'),"
                          "json_extract(payload,'$.extra.nfc_id') FROM spool ORDER BY id")]
            result = {"vendors": self.list_vendors(), "filaments": self.list_filaments(), "spools": spools}
            if len(json.dumps(result, ensure_ascii=True, allow_nan=False)) > _STATION_CATALOG_BYTES:
                raise InventoryError("station catalog exceeds review limits", status=503)
            return result
        finally:
            if owned:
                self.db.rollback()

    def station_create_receipt(self, device, action_id, authority, *, uid, expected_digest, plan, intent_digest, context=None):
        """Create a reviewed spool, its catalog records, tag and receipt together."""
        uid = _station_uid(uid)
        _receipt_digest(expected_digest)
        _receipt_digest(intent_digest)
        _station_add_shape(plan)
        parts = ["create", authority, uid, expected_digest, plan, intent_digest]
        if context is not None:
            _station_create_context(context)
            parts.append(context)
        return self._station_action(device, action_id, authority, station_snapshot_digest(parts),
                                    lambda: self._apply_station_create(uid, expected_digest, plan),
                                    kind="create", context=context)

    def _apply_station_create(self, uid, expected_digest, plan):
        from . import tags

        catalog = self.station_catalog()
        if station_snapshot_digest(catalog) != expected_digest:
            return "rejected", None, "Catalog or storage changed. Review again."
        # Archived tags also count as occupied, as in the legacy intake flow.
        for spool in catalog["spools"]:
            stored = tags.stored(spool)
            if not stored:
                continue
            try:
                stored = tags.normalize_uid(stored)
            except ValueError:
                continue
            if stored == uid:
                return "rejected", None, "Tag already linked. Scan again."
        choice = plan["filament"]
        if "id" in choice:
            fid = choice["id"]
            current = self.get_filament(fid)
            if "line" in choice:
                self._save("filament", {"extra": {**(current.get("extra") or {}),
                                                   "line": json.dumps(choice["line"])}}, fid)
        else:
            vendor = plan["vendor"]
            vid = vendor["id"] if "id" in vendor else self._save("vendor", vendor["values"])["id"]
            fid = self._save("filament", {**choice["values"], "vendor_id": vid})["id"]
        body = {**plan["spool"], "filament_id": fid, "extra": {"nfc_id": json.dumps(uid)}}
        if not plan["sealed"]:
            body["first_used"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        created = self._save("spool", body)
        if (tags.stored(created) != uid or created["remaining_weight"] != plan["spool"]["remaining_weight"]
                or not 1 <= created["id"] <= 2**31 - 1):
            raise InventoryError("station creation changed during storage", status=409)
        return "effects_pending", created["id"], "Spool saved and tagged; follow-up pending.", None, created

    def station_weight_receipt(self, device, action_id, authority, *, uid, spool_id,
                               expected_digest, remaining_g, intent_digest=None):
        """Atomic compare-and-set for an existing spool's reviewed remaining weight.

        Only an authorized Hub domain caller may supply the canonical dry-run
        weight and expected record. Not exposed to station or compatibility HTTP.
        Follow-up audit/notification effects are deliberately not claimed complete.
        """
        _receipt_digest(expected_digest)
        _id(spool_id)
        uid = _station_uid(uid)
        if type(remaining_g) not in (int, float) or not 0 <= remaining_g <= 4500:
            raise ValueError("invalid reviewed remaining weight")
        if intent_digest is not None:
            _receipt_digest(intent_digest)
        fingerprint = station_snapshot_digest([authority, uid, spool_id, expected_digest, float(remaining_g), intent_digest])
        return self._station_action(device, action_id, authority, fingerprint,
                                    lambda: self._apply_station_weight(uid, spool_id, expected_digest, remaining_g),
                                    kind="weight")

    def _station_action(self, device, action_id, authority, fingerprint, apply, *, kind, context=None, weighed_return=False):
        key = _receipt_key(device, action_id)
        _receipt_digest(authority)
        with self._write():
            version = self._require_receipts()
            row = self.db.execute(
                "SELECT request_sha256,outcome,spool_id,message FROM station_action_receipt "
                "WHERE device=? AND action_id=?", key).fetchone()
            if row is not None:
                if row[0] != fingerprint:
                    raise InventoryError("station action payload changed", status=409)
                return _receipt_view(action_id, row[1:])
            if kind == "create" and (version == EFFECTS_VERSION) != (context is not None):
                raise InventoryError("station effect context does not match the native schema", status=409)
            self._receipt_capacity()
            applied = apply()
            outcome, sid, message = applied[:3]
            receipt = self._insert_station_receipt(key, authority, fingerprint, outcome, sid, message)
            if version == EFFECTS_VERSION and outcome == "effects_pending":
                self._insert_station_effects(key, kind, applied[3], applied[4], context, weighed_return)
            return receipt

    def _insert_station_effects(self, key, kind, before, after, context, weighed_return):
        evidence = {"before": _effect_snapshot(before), "after": _effect_snapshot(after)}
        if kind == "create":
            effects = [("audit_added", evidence),
                       ("intake_history", {**evidence, **context}),
                       ("profile_lines", {"item": context["item"], "filament_id": evidence["after"]["filament_id"]}),
                       ("profile_rebuild", {})]
        elif kind == "weight":
            effects = [("audit_weighed", evidence)]
        else:
            effects = ([("audit_weighed", evidence)] if weighed_return else []) + [
                ("audit_returned", evidence), ("printer_return", evidence)]
        for effect, payload in effects:
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
            if len(encoded) > 16384:
                raise ValueError("station effect evidence too large")
            self.db.execute("INSERT INTO station_action_effect(device,action_id,kind,payload,state) VALUES (?,?,?,?,'pending')",
                            (*key, effect, encoded))

    def _receipt_capacity(self):
        # Never evict receipts to make room: a device can still be recovering one.
        if self.db.execute("SELECT COUNT(*) FROM station_action_receipt").fetchone()[0] >= _RECEIPT_LIMIT:
            raise InventoryError("station receipt capacity exhausted", status=503)

    def _insert_station_receipt(self, key, authority, fingerprint, outcome, sid, message):
        self.db.execute(
            "INSERT INTO station_action_receipt VALUES (?,?,?,?,?,?,?)",
            (*key, authority, fingerprint, outcome, sid, message))
        return _receipt_view(key[1], (outcome, sid, message))

    def station_fence_receipt(self, device, action_id, authority):
        """Close a missing action after operator reconciliation, without an inventory mutation.

        The same primary key and BEGIN IMMEDIATE used by all station mutations
        make the fence race-safe. Never replace a committed or old-generation
        receipt. A late submission must fail its fingerprint comparison.
        """
        key = _receipt_key(device, action_id)
        _receipt_digest(authority)
        with self._write():
            self._require_receipts()
            row = self.db.execute(
                "SELECT authority,outcome,spool_id,message FROM station_action_receipt WHERE device=? AND action_id=?",
                key).fetchone()
            if row is not None:
                if row[0] != authority:
                    raise InventoryError("station action belongs to another inventory generation", status=409)
                return _receipt_view(action_id, row[1:])
            self._receipt_capacity()
            fingerprint = station_snapshot_digest(["operator-fence", authority, device, action_id])
            return self._insert_station_receipt(key, authority, fingerprint, "rejected", None,
                                                "Action closed by operator; no further write allowed.")

    def station_return_receipt(self, device, action_id, authority, *, uid, spool_id, expected_digest,
                               catalog_digest, plan, intent_digest):
        uid = _station_uid(uid)
        _id(spool_id)
        for value in (expected_digest, catalog_digest, intent_digest):
            _receipt_digest(value)
        if (not isinstance(plan, dict) or set(plan) != {"location", "remaining_g"}
                or not isinstance(plan["location"], str) or len(plan["location"]) > 1024):
            raise ValueError("invalid station return plan")
        remaining = plan["remaining_g"]
        if remaining is not None and (type(remaining) not in (int, float) or not 0 <= remaining <= 4500):
            raise ValueError("invalid station return weight")
        fingerprint = station_snapshot_digest(["return", authority, uid, spool_id, expected_digest,
                                               catalog_digest, plan, intent_digest])
        return self._station_action(device, action_id, authority, fingerprint,
                                    lambda: self._apply_station_return(uid, spool_id, expected_digest,
                                                                       catalog_digest, plan),
                                    kind="return", weighed_return=remaining is not None)

    def _station_spool(self, uid, spool_id, expected_digest):
        # All reads and the write use the same BEGIN IMMEDIATE transaction.
        try:
            linked = self.nfc_identity(uid)
        except InventoryError as exc:
            if exc.status in (404, 409):
                return None
            raise
        if linked["id"] != spool_id:
            return None
        spool = self.get_spool(spool_id)
        return None if spool.get("archived") or station_snapshot_digest(spool) != expected_digest else spool

    @staticmethod
    def _station_weight_fits(spool, remaining_g):
        initial = spool.get("initial_weight")
        if initial is None:
            initial = spool["filament"].get("weight") or 1000
        return type(initial) in (int, float) and math.isfinite(initial) and 0 <= remaining_g <= initial

    def _apply_station_return(self, uid, spool_id, expected_digest, catalog_digest, plan):
        from .inventory.queries import checked_out, prev_extra

        spool = self._station_spool(uid, spool_id, expected_digest)
        if spool is None or not checked_out(spool):
            return "rejected", None, "Spool or checkout changed. Scan again."
        if station_snapshot_digest(self.station_catalog()) != catalog_digest:
            return "rejected", None, "Storage changed. Review return again."
        remaining = plan["remaining_g"]
        if remaining is not None and not self._station_weight_fits(spool, remaining):
            return "rejected", None, "Reviewed weight exceeds spool capacity."
        patch = {"location": plan["location"], "extra": {**(spool.get("extra") or {}), **prev_extra("")}}
        if remaining is not None:
            patch["remaining_weight"] = remaining
        final = self._save("spool", patch, spool_id)
        expected_weight = spool.get("remaining_weight") if remaining is None else remaining
        if checked_out(final) or final.get("location") != plan["location"] or final.get("remaining_weight") != expected_weight:
            raise InventoryError("reviewed return changed during storage", status=409)
        return "effects_pending", spool_id, "Returned to storage; printer and audit follow-up pending.", spool, final

    def _apply_station_weight(self, uid, spool_id, expected_digest, remaining_g):
        from .inventory.queries import checked_out

        spool = self._station_spool(uid, spool_id, expected_digest)
        if spool is None or checked_out(spool):
            return "rejected", None, "Inventory changed. Review the spool again."
        if not self._station_weight_fits(spool, remaining_g):
            return "rejected", None, "Reviewed weight exceeds spool capacity."
        final = self._save("spool", {"remaining_weight": remaining_g}, spool_id)
        if final["remaining_weight"] != remaining_g:
            raise InventoryError("reviewed weight changed during storage", status=409)
        return "effects_pending", spool_id, "Weight saved; follow-up pending.", spool, final

    def create_vendor(self, body):
        with self._write():
            return self._save("vendor", body)

    def create_filament(self, body):
        with self._write():
            return self._save("filament", body)

    def create_spool(self, body):
        with self._write():
            return self._save("spool", body)

    def update_spool(self, spool_id, body):
        with self._write():
            return self._save("spool", body, spool_id)

    def update_filament(self, filament_id, body):
        with self._write():
            return self._save("filament", body, filament_id)

    def update_vendor(self, vendor_id, body):
        with self._write():
            return self._save("vendor", body, vendor_id)

    def _delete_unused(self, kind, key):
        child = _REFERENCED_BY[kind]
        with self._write():
            self._get(kind, key)
            used = self.db.execute(f"SELECT COUNT(*) FROM {child} WHERE {kind}_id=?", (key,)).fetchone()[0]
            if used:
                raise InventoryInUse(kind, key, used)
            self.db.execute(f"DELETE FROM {kind} WHERE id=?", (key,))

    def delete_filament(self, filament_id):
        """Delete a filament no spool (archived included) references."""
        self._delete_unused("filament", filament_id)

    def delete_vendor(self, vendor_id):
        """Delete a vendor no filament references."""
        self._delete_unused("vendor", vendor_id)

    def archive_spool(self, spool_id):
        """Spools are never deleted (D11): this marks the spool archived."""
        with self._write():
            return self._save("spool", {"archived": True}, spool_id)

    def measure(self, spool_id, weight):
        """Set what is left from the weighed spool: `weight` is the whole spool (filament and empty spool) in grams."""
        if type(weight) not in (float, int) or not math.isfinite(weight):
            raise InventoryError("invalid measured weight", status=422)
        with self._write():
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

    def record_usage(self, spool_id, grams=None, *, length_mm=None):
        if (grams is None) == (length_mm is None):
            raise SpoolmanError("provide one usage measurement", status=422)
        with self._write():
            spool = self.get_spool(spool_id)
            if length_mm is not None:
                factor = _grams_per_mm(spool["filament"])
                if (type(length_mm) not in (float, int) or not math.isfinite(length_mm) or length_mm < 0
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
