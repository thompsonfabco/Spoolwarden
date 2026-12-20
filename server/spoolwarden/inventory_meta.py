"""The inventory meta file: custom field definitions and settings, kept beside inventory.db.

A second SQLite file, so inventory.db stays exactly the v1 store that 0.7.x reads. It has its own user_version and
format id (`spoolwarden-meta-v1`).
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import datastore_mode
from .inventory_database import link_new_file

PATH = Path("/var/lib/spoolwarden-inventory/inventory-meta.db")   # beside inventory.db; owner spoolwarden-inventory, 0600
FORMAT = "spoolwarden-meta-v1"      # format id stored in the file and in its backup member
USER_VERSION = 1                    # PRAGMA user_version of this file

ENTITIES = ("spool", "filament", "vendor")      # the record kinds a field can hang on
FIELD_TYPES = ("text", "integer", "integer_range", "float", "float_range", "datetime", "boolean", "choice")  # allowed field_type values
# The built-in fields: (entity, key, type). Kept equal to the Hub's own list (test_native_inventory_service).
KIT_FIELDS = (
    ("spool", "nfc_id", "text"),
    ("spool", "prev_location", "text"),
    ("spool", "prev_since", "text"),
    ("spool", "box_humidity", "float"),
    ("spool", "humidity_checked", "datetime"),
    ("filament", "nozzle_range", "text"),
    ("filament", "bed_range", "text"),
    ("filament", "line", "text"),
)
DEFAULT_CURRENCY = "EUR"            # what GET /setting/currency reports until one is set
# Settings a source can carry that the native store keeps, with the type each reports.
SETTING_TYPES = {"currency": "string", "locations_spoolorders": "object"}
_KEY = re.compile(r"[a-z0-9_]{1,64}\Z")      # a field key
_CURRENCY = re.compile(r"[A-Z]{3}\Z")       # a currency code
_FIELD_COLUMNS = ("name", "order", "unit", "field_type", "default_value", "choices", "multi_choice")  # editable parts
_SCHEMA = (     # the three tables of the meta file
    "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    'CREATE TABLE field(entity TEXT NOT NULL, key TEXT NOT NULL, name TEXT NOT NULL, "order" INTEGER NOT NULL DEFAULT 0, '
    "unit TEXT, field_type TEXT NOT NULL, default_value TEXT, choices TEXT, multi_choice INTEGER, "
    "PRIMARY KEY(entity, key))",
    "CREATE TABLE setting(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)


@dataclass(frozen=True)
class FieldConflict:
    key: str            # `<entity>.<key>`
    kept_type: str      # the type the file keeps (the built-in one)
    source_type: str    # the type the source had


@dataclass(frozen=True)
class FieldMerge:
    added: tuple[str, ...]      # `<entity>.<key>` of fields that were new
    merged: tuple[str, ...]     # fields that existed and took the source's name and order
    conflicts: tuple[FieldConflict, ...]    # fields whose source type lost to the file's


@dataclass(frozen=True)
class SettingsResult:
    imported: tuple[str, ...]   # setting keys now stored
    skipped: tuple[str, ...]    # setting keys not imported


def create(path: Path) -> None:
    """Write the meta file with the built-in field definitions (temp file, fsync, link). FileExistsError when it exists.
    DatastoreRefused, before anything is written, when the database mode refuses the store (I02)."""
    path = Path(path)
    datastore_mode.guard_store("I02", path)
    if path.exists():
        raise FileExistsError(f"{path} exists")

    def write(tmp):
        db = sqlite3.connect(tmp)
        try:
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute("INSERT INTO meta VALUES ('format', ?)", (FORMAT,))
            db.executemany('INSERT INTO field(entity, key, name, "order", field_type) VALUES (?, ?, ?, 0, ?)',
                           [(entity, key, key, kind) for entity, key, kind in KIT_FIELDS])
            db.execute(f"PRAGMA user_version={USER_VERSION}")
            db.commit()
        finally:
            db.close()
        tmp.chmod(0o600)

    link_new_file(write, path)


def open_meta(path: Path = PATH, *, write: bool = False) -> sqlite3.Connection:
    """Open the meta file and check its format. ValueError on a file that is not one. Autocommit: see `_tx`.
    DatastoreRefused, before the open, when the database mode refuses the store (I02): reads and writes."""
    datastore_mode.guard_store("I02", path)
    uri = Path(path).resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    db = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] != USER_VERSION:
            raise ValueError("unsupported inventory meta version")
        if {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")} != {"meta", "field", "setting"}:
            raise ValueError("unexpected inventory meta schema")
        if db.execute("SELECT value FROM meta WHERE key='format'").fetchone() != (FORMAT,):
            raise ValueError("not an inventory meta file")
    except sqlite3.DatabaseError as exc:
        db.close()
        raise ValueError(f"not an inventory meta file: {exc}") from None
    except BaseException:
        db.close()
        raise
    return db


@contextmanager
def _tx(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def _entity(entity):
    if entity not in ENTITIES:
        raise ValueError(f"unknown field entity {entity!r}")
    return entity


def _field_key(key):
    if not isinstance(key, str) or not _KEY.match(key):
        raise ValueError("a field key is 1 to 64 lowercase letters, digits or underscores")
    return key


def _text(value, what):
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{what} must be text")
    return value


def _clean(body, *, require_type):
    """The stored form of the editable parts of a field definition."""
    if not isinstance(body, dict):
        raise ValueError("a field definition is an object")
    kind = body.get("field_type")
    if kind is None and require_type:
        raise ValueError("field_type is required")
    if kind is not None and kind not in FIELD_TYPES:
        raise ValueError(f"unknown field_type {kind!r}")
    order = body.get("order", 0)
    if type(order) is not int:
        raise ValueError("order must be a whole number")
    choices = body.get("choices")
    if choices is not None and (not isinstance(choices, list) or not all(isinstance(c, str) for c in choices)):
        raise ValueError("choices must be a list of text")
    multi = body.get("multi_choice")
    if multi is not None and type(multi) is not bool:
        raise ValueError("multi_choice must be true or false")
    return {"name": _text(body.get("name"), "name"), "order": order, "unit": _text(body.get("unit"), "unit"),
            "field_type": kind, "default_value": _text(body.get("default_value"), "default_value"),
            "choices": None if choices is None else json.dumps(choices),
            "multi_choice": None if multi is None else int(multi)}


def _row(row):
    entity, key, name, order, unit, kind, default, choices, multi = row
    return {"key": key, "name": name, "order": order, "unit": unit, "field_type": kind, "default_value": default,
            "choices": None if choices is None else json.loads(choices),
            "multi_choice": None if multi is None else bool(multi)}


_SELECT_FIELD = 'SELECT entity, key, name, "order", unit, field_type, default_value, choices, multi_choice FROM field'   # reads a field row in the order _row expects


def list_fields(db, entity: str) -> list[dict]:
    """The field definitions of one entity in the shape of `GET /field/{entity}`, by order, then key."""
    _entity(entity)
    return [_row(r) for r in db.execute(_SELECT_FIELD + ' WHERE entity=? ORDER BY "order", key', (entity,))]


def import_fields(db, fields: list[dict]) -> FieldMerge:
    """Merge field definitions from a source (entity_type, key, name, field_type, order, unit, default_value, choices,
    multi_choice). A field already here takes the source's name, order and other settings; its type stays, and a
    different source type is reported as a conflict. Safe to run again with the same definitions."""
    added, merged, conflicts = [], [], []
    with _tx(db):
        for item in fields:
            if not isinstance(item, dict):
                raise ValueError("a field definition is an object")
            entity, key = _entity(item.get("entity_type")), _field_key(item.get("key"))
            clean = _clean(item, require_type=True)
            clean["name"] = clean["name"] or key
            label = f"{entity}.{key}"
            old = db.execute("SELECT field_type FROM field WHERE entity=? AND key=?", (entity, key)).fetchone()
            if old is None:
                db.execute('INSERT INTO field(entity, key, name, "order", unit, field_type, default_value, choices, '
                           "multi_choice) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (entity, key, *(clean[c] for c in _FIELD_COLUMNS)))
                added.append(label)
                continue
            db.execute('UPDATE field SET name=?, "order"=?, unit=?, default_value=?, choices=?, multi_choice=? '
                       "WHERE entity=? AND key=?",
                       (clean["name"], clean["order"], clean["unit"], clean["default_value"], clean["choices"],
                        clean["multi_choice"], entity, key))
            merged.append(label)
            if old[0] != clean["field_type"]:
                conflicts.append(FieldConflict(label, old[0], clean["field_type"]))
    return FieldMerge(tuple(added), tuple(merged), tuple(conflicts))


class FieldExists(ValueError):
    """An add names a key that is already stored; the stored field was not changed."""


def set_field(db, entity: str, key: str, body: dict, *, typed_adds: bool = False) -> dict:
    """Create a field, or rename and reorder one (name, order, unit, default_value, choices, multi_choice). A field is
    never deleted and its type never changes (ValueError). With `typed_adds` a body with a field_type only creates:
    FieldExists when the key is stored."""
    _entity(entity)
    _field_key(key)
    clean = _clean(body, require_type=False)
    with _tx(db):
        old = db.execute("SELECT field_type FROM field WHERE entity=? AND key=?", (entity, key)).fetchone()
        if old is None:
            if clean["field_type"] is None:
                raise ValueError("field_type is required for a new field")
            clean["name"] = clean["name"] or key
            db.execute('INSERT INTO field(entity, key, name, "order", unit, field_type, default_value, choices, '
                       "multi_choice) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (entity, key, *(clean[c] for c in _FIELD_COLUMNS)))
        else:
            if clean["field_type"] not in (None, old[0]):
                raise ValueError("the type of a field cannot be changed")
            if typed_adds and clean["field_type"] is not None:
                raise FieldExists("a field with this key already exists; it was not changed")
            kept = db.execute(_SELECT_FIELD + " WHERE entity=? AND key=?", (entity, key)).fetchone()
            current = _row(kept)
            for column in ("name", "order", "unit", "default_value", "choices", "multi_choice"):
                if column in body:      # only what the request names changes
                    current[column] = body[column] if column != "name" or body[column] else key
            clean = _clean(current, require_type=False)
            db.execute('UPDATE field SET name=?, "order"=?, unit=?, default_value=?, choices=?, multi_choice=? '
                       "WHERE entity=? AND key=?",
                       (clean["name"], clean["order"], clean["unit"], clean["default_value"], clean["choices"],
                        clean["multi_choice"], entity, key))
        return _row(db.execute(_SELECT_FIELD + " WHERE entity=? AND key=?", (entity, key)).fetchone())


def get_setting(db, key: str) -> dict | None:
    """`GET /setting/{key}`: the value JSON-encoded, whether it was set, and its type. None for an unknown key."""
    stored = db.execute("SELECT value FROM setting WHERE key=?", (key,)).fetchone()
    if stored is not None:
        return {"value": stored[0], "is_set": True, "type": SETTING_TYPES.get(key, "string")}
    if key == "currency":
        return {"value": json.dumps(DEFAULT_CURRENCY), "is_set": False, "type": "string"}
    return None


def set_currency(db, value: str) -> dict:
    """Store the currency (a three-letter code). The only setting a client may write."""
    if not isinstance(value, str) or not _CURRENCY.match(value):
        raise ValueError("a currency is a three-letter capital code")
    with _tx(db):
        db.execute("INSERT INTO setting VALUES ('currency', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (json.dumps(value),))
    return get_setting(db, "currency")


def _decoded(raw):
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def import_settings(db, settings: dict[str, str]) -> SettingsResult:
    """Import the currency and the location order when present and valid; every other key is listed as skipped."""
    imported, skipped = [], []
    with _tx(db):
        for key, raw in settings.items():
            value = _decoded(raw)
            if key == "currency" and isinstance(value, str) and _CURRENCY.match(value):
                stored = json.dumps(value)
            elif key == "locations_spoolorders" and isinstance(value, dict):
                stored = json.dumps(value)
            else:
                skipped.append(key)
                continue
            db.execute("INSERT INTO setting VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, stored))
            imported.append(key)
    return SettingsResult(tuple(imported), tuple(skipped))


def read(path: Path = PATH):
    """A read-only connection that closes itself: `with read(path) as db`."""
    return closing(open_meta(path))
