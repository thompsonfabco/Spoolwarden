"""Native inventory tables and transactional import of a quiesced inventory."""
from __future__ import annotations

import json
import sqlite3
import math
from itertools import zip_longest
from contextlib import contextmanager
from datetime import datetime, timezone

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
                if source[-1] == staged[-1]:
                    continue
                # Compare JSON types exactly, ignoring the order of object keys.
                if (json.dumps(json.loads(source[-1]), sort_keys=True) !=
                        json.dumps(json.loads(staged[-1]), sort_keys=True)):
                    raise ValueError(f"{table} {source[0]} fields differ from source snapshot")
    finally:
        db.rollback()


_VENDOR = "SELECT id, json_set(payload, '$.id', id) AS doc FROM vendor"
_FILAMENT = f"""SELECT f.id, json_set(f.payload, '$.id', f.id, '$.vendor', json(v.doc)) AS doc
                FROM filament f LEFT JOIN ({_VENDOR}) v ON v.id=f.vendor_id"""
_SPOOL = f"""SELECT s.id, json_set(s.payload, '$.id', s.id, '$.filament', json(f.doc)) AS doc
             FROM spool s JOIN ({_FILAMENT}) f ON f.id=s.filament_id"""
_QUERIES = {"vendor": _VENDOR, "filament": _FILAMENT, "spool": _SPOOL}
_PARENT = {"spool": "filament", "filament": "vendor"}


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


class NativeInventory:
    """Semantic inventory operations on a dedicated, caller-owned connection."""

    def __init__(self, db):
        if db.in_transaction or db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise ValueError("expected a migrated inventory database")
        db.execute("PRAGMA foreign_keys=ON")
        self.db = db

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
        if kind == "spool" and key is None:
            data["registered"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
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
