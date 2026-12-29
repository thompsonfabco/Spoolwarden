"""`InventoryRepository` over inventory.vendor, filament and spool, on a caller-owned psycopg connection."""
from __future__ import annotations

from contextlib import contextmanager
import json

from spoolwarden.inventory.repository import SAVE_MARK, Selection

from .. import retry
from . import intents, match, receipts
from .gate import write_transaction

_PARENT = {"spool": "filament", "filament": "vendor", "vendor": None}    # the parent kind of each kind

# one statement for each kind, so a document and its parents come from one view of the data
_DOCUMENTS = {
    "vendor": "SELECT v.id, v.payload FROM inventory.vendor v",
    "filament": "SELECT f.id, f.payload, v.id, v.payload FROM inventory.filament f"
                " LEFT JOIN inventory.vendor v ON v.id = f.vendor_id",
    "spool": "SELECT s.id, s.payload, f.id, f.payload, v.id, v.payload FROM inventory.spool s"
             " JOIN inventory.filament f ON f.id = s.filament_id LEFT JOIN inventory.vendor v ON v.id = f.vendor_id",
}
_ONE = {"vendor": " WHERE v.id = %s", "filament": " WHERE f.id = %s", "spool": " WHERE s.id = %s"}  # one record
_BY_ID = {"vendor": " ORDER BY v.id", "filament": " ORDER BY f.id", "spool": " ORDER BY s.id"}      # every record


class _Sql:
    """`psycopg.sql`, imported when a statement is built: an installation without PostgreSQL has no psycopg."""

    def __getattr__(self, name):
        from psycopg import sql as module

        return getattr(module, name)


sql = _Sql()    # stands for `psycopg.sql`


def _table(kind: str):
    if kind not in _PARENT:
        raise ValueError(f"unknown inventory kind {kind!r}")
    return sql.Identifier("inventory", kind)


def _compose(kind: str, row: tuple, parents: dict | None = None) -> dict | None:
    """The record of a row with its id, and its parent nested as SQLite's `json_set` builds it. `parents` keeps the
    ones already built, so that rows of one filament or vendor decode it once and share it."""
    if row[0] is None:
        return None
    document = json.loads(row[1])
    document["id"] = row[0]
    parent = _PARENT[kind]
    if parent:
        key = (parent, row[2])
        if parents is None or row[2] is None:
            document[parent] = _compose(parent, row[2:])
        else:
            if key not in parents:
                parents[key] = _compose(parent, row[2:], parents)
            document[parent] = parents[key]
    return document


def _text(document: dict) -> str:
    return json.dumps(document, ensure_ascii=False)


def _by_id_only(selection: Selection) -> bool:
    """Every record in id order: SQL counts and pages it."""
    return not (selection.matches or selection.active_only) and all(key.path is None for key in selection.order)


class PostgresRepository:

    def __init__(self, connection):
        self.connection = connection    # the caller's connection, not in autocommit; the caller returns it
        self._writing = False           # inside `write`: records that are read are locked
        self._cache: dict | None = None     # kind -> its records, while a snapshot is open

    def _all(self, statement, values=()) -> list[tuple]:
        with self.connection.cursor() as cursor:
            cursor.execute(statement, values)
            return cursor.fetchall()

    def _one(self, statement, values=()) -> tuple | None:
        with self.connection.cursor() as cursor:
            cursor.execute(statement, values)
            return cursor.fetchone()

    def check_version(self):
        """Nothing to do: the pool checks the schema version of every connection it opens."""

    @contextmanager
    def write(self):
        if self._writing:       # part of a keyed request's transaction
            yield
            return
        with write_transaction(self.connection):
            self._writing = True
            try:
                yield
            finally:
                self._writing = False

    def receipted(self, claim: receipts.Claim, apply):
        """`apply()` once for the claim's key (`receipts.once`), in one write transaction with its receipt. A deadlock
        or serialization failure runs the transaction again (`retry.run`): `apply` changes the database only."""
        def unit():
            with self.write():
                with self.connection.cursor() as cursor:
                    return receipts.once(cursor, claim, apply)

        if self._writing:       # part of an outer transaction, which only its owner could run again
            return unit()
        return retry.run(unit)

    @contextmanager
    def snapshot(self):
        if self._writing:
            yield
            return
        self.connection.rollback()
        with self.connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        self._cache = {}
        try:
            yield
        finally:
            self._cache = None
            self.connection.rollback()

    def document(self, kind, key):
        if self._writing:       # held to the commit, so two writers of one record take turns
            self._one(sql.SQL("SELECT id FROM {} WHERE id = %s FOR UPDATE").format(_table(kind)), (key,))
        row = self._one(sql.SQL(_DOCUMENTS[kind] + _ONE[kind]), (key,))
        return None if row is None else _text(_compose(kind, row))

    def _composed(self, kind) -> list[dict]:
        """Every record of the kind; inside `snapshot` read once, so a page and its total share them. No caller changes
        them."""
        if self._cache is not None and kind in self._cache:
            return self._cache[kind]
        parents: dict = {}
        found = [_compose(kind, row, parents) for row in self._all(sql.SQL(_DOCUMENTS[kind] + _BY_ID[kind]))]
        if self._cache is not None:
            self._cache[kind] = found
        return found

    def documents(self, kind, *, active_only=False):
        for document in self._composed(kind):
            if not (active_only and match.archived(document)):
                yield _text(document)

    def reference(self, kind, key):
        """The record a write only refers to: held against its removal and change, shared with other such writes."""
        if self._writing:
            self._one(sql.SQL("SELECT id FROM {} WHERE id = %s FOR SHARE").format(_table(kind)), (key,))
        row = self._one(sql.SQL(_DOCUMENTS[kind] + _ONE[kind]), (key,))
        return None if row is None else _text(_compose(kind, row))

    def count(self, kind, selection: Selection):
        if _by_id_only(selection):
            return self._one(sql.SQL("SELECT count(*) FROM {}").format(_table(kind)), ())[0]
        return len(match.apply(self._composed(kind), selection))

    def select(self, kind, selection: Selection, *, limit, offset):
        if _by_id_only(selection):      # nothing to decode beyond the page
            direction = " DESC" if selection.order and selection.order[0].descending else ""
            rows = self._all(sql.SQL(_DOCUMENTS[kind] + _BY_ID[kind] + direction + " LIMIT %s OFFSET %s"), (limit, offset))
            return [_text(_compose(kind, row)) for row in rows]
        found = match.apply(self._composed(kind), selection)
        return [_text(d) for d in found[offset:None if limit is None else offset + limit]]

    def _payloads(self, kind) -> list[tuple[int, dict]]:
        statement = sql.SQL("SELECT id, payload FROM {} ORDER BY id").format(_table(kind))
        return [(key, json.loads(raw)) for key, raw in self._all(statement)]

    def payload_values(self, kind, field):
        for _, payload in self._payloads(kind):
            yield match.extract(payload, field)

    def active_spools_by_tag(self, canonical, uid):
        statement = sql.SQL("SELECT id, filament_id, payload FROM inventory.spool ORDER BY id")
        found = []
        for key, filament, raw in self._all(statement):
            payload = json.loads(raw)
            if not match.archived(payload) and canonical(match.extract(payload, "extra.nfc_id")) == uid:
                found.append((key, filament))
                if len(found) == 2:
                    break
        return found

    def spool_by_save(self, save, number):
        statement = sql.SQL("SELECT id, payload_json #>> {digest} FROM inventory.spool"
                            " WHERE payload_json #>> {save} = %s AND payload_json #>> {number} = %s").format(
            **{name: sql.Literal(f"{{{SAVE_MARK},{name}}}") for name in ("save", "number", "digest")})
        return self._one(statement, (save, str(number)))

    def unless_saved(self, create):
        """`create()`, or None when another writer made this save's spool first: the unique index of the save mark
        (migration 0064) holds the second until the first ends."""
        from psycopg import errors

        try:
            with self.connection.transaction():     # a savepoint: the transaction stays usable
                return create()
        except errors.UniqueViolation:
            return None

    def add_intent(self, intent, spool_id, registered):
        with self.connection.cursor() as cursor:
            intents.add(cursor, intent, spool_id, registered)

    def intent(self, installation, *, producer=None, save_id=None, uid=None):
        with self.connection.cursor() as cursor:
            return intents.find(cursor, installation, producer=producer, save_id=save_id, uid=uid)

    def left_over_intents(self, installation, older_s):
        with self.connection.cursor() as cursor:
            return intents.left_over(cursor, installation, older_s)

    def pending_intents(self, installation):
        with self.connection.cursor() as cursor:
            return intents.pending(cursor, installation)

    def end_intent(self, installation, producer, save_id, state):
        with self.connection.cursor() as cursor:
            intents.end(cursor, installation, producer, save_id, state)

    def spools_of_save(self, save):
        found = []
        for key, payload in self._payloads("spool"):
            mark = payload.get(SAVE_MARK)
            if isinstance(mark, dict) and mark.get("save") == save:
                found.append((mark.get("number"), key, payload.get("registered"), mark.get("digest")))
        return sorted(found, key=lambda item: (item[0], item[1]))

    def payload(self, kind, key):
        raw, = self._one(sql.SQL("SELECT payload FROM {} WHERE id = %s").format(_table(kind)), (key,))
        return raw

    def insert(self, kind, values):
        statement = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING id").format(
            _table(kind), sql.SQL(", ").join(map(sql.Identifier, values)),
            sql.SQL(", ").join(sql.Placeholder() for _ in values))
        return self._one(statement, list(values.values()))[0]

    def update(self, kind, key, values):
        assignments = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(name)) for name in values)
        statement = sql.SQL("UPDATE {} SET {} WHERE id = %s").format(_table(kind), assignments)
        with self.connection.cursor() as cursor:
            cursor.execute(statement, (*values.values(), key))

    def references(self, child, parent, key):
        statement = sql.SQL("SELECT count(*) FROM {} WHERE {} = %s").format(
            _table(child), sql.Identifier(f"{parent}_id"))
        return self._one(statement, (key,))[0]

    def delete(self, kind, key):
        with self.connection.cursor() as cursor:
            cursor.execute(sql.SQL("DELETE FROM {} WHERE id = %s").format(_table(kind)), (key,))

    def check_readable(self):
        self._all(sql.SQL(_DOCUMENTS["spool"] + " LIMIT 0"))
