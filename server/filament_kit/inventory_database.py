"""Native inventory tables and transactional import of a quiesced inventory."""
from __future__ import annotations

import json
import sqlite3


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
            raise ValueError("inventory import requires an empty database")
        db.execute("CREATE TABLE vendor(id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL)")
        db.execute("CREATE TABLE filament(id INTEGER PRIMARY KEY AUTOINCREMENT, vendor_id INTEGER "
                   "REFERENCES vendor(id), payload TEXT NOT NULL)")
        db.execute("CREATE TABLE spool(id INTEGER PRIMARY KEY AUTOINCREMENT, filament_id INTEGER NOT NULL "
                   "REFERENCES filament(id), payload TEXT NOT NULL)")
        db.executemany("INSERT INTO vendor VALUES (?, ?)", (_record(row) for row in vendors))
        db.executemany("INSERT INTO filament VALUES (?, ?, ?)", (_record(row, "vendor") for row in filaments))
        db.executemany("INSERT INTO spool VALUES (?, ?, ?)",
                       (_record(row, "filament", required=True) for row in spools))
        db.execute("PRAGMA user_version=1")
        db.commit()
    except BaseException:
        db.rollback()
        raise
