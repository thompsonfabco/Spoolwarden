"""The SQLite store of the native inventory (HOME and LEGACY_SPLIT): the v1 file, the meta file and the
observation tables. Only storage is here; see `repository` for what each method means."""
from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

from .repository import SAVE_MARK, Match, Selection

_VENDOR = "SELECT id, json_set(payload, '$.id', id) AS doc FROM vendor"   # a vendor row as one document
_FILAMENT = f"""SELECT f.id, json_set(f.payload, '$.id', f.id, '$.vendor', json(v.doc)) AS doc
                FROM filament f LEFT JOIN ({_VENDOR}) v ON v.id=f.vendor_id"""   # a filament row with its vendor nested
_SPOOL = f"""SELECT s.id, json_set(s.payload, '$.id', s.id, '$.filament', json(f.doc)) AS doc
             FROM spool s JOIN ({_FILAMENT}) f ON f.id=s.filament_id"""   # a spool row with its filament (and vendor) nested
_QUERIES = {"vendor": _VENDOR, "filament": _FILAMENT, "spool": _SPOOL}   # the document query of each kind
_ACTIVE = "COALESCE(json_extract(doc,'$.archived'),0)=0"   # a document that is not archived
_SELECT_FIELD = ('SELECT entity, key, name, "order", unit, field_type, default_value, choices, multi_choice '
                 'FROM field')   # a field row in the order of the port


def _term(match: Match, params: list) -> str:
    column = f"json_extract(doc, '$.{match.path}')"
    if match.options and match.options[0][0] == "number":
        params.extend(value for _, value in match.options)
        return f"{column} IN ({','.join('?' for _ in match.options)})"
    options = []
    for how, value in match.options:
        if how == "empty":
            options.append(f"{column} IS NULL")
        elif how == "equals":
            options.append(f"{column} = ?")
            params.append(value)
        else:
            options.append(f"{column} LIKE ? ESCAPE '!'")      # contains, any case
            params.append("%" + value.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%")
    return "(" + " OR ".join(options) + ")"


def _where(selection: Selection) -> tuple[str, list]:
    params: list = []       # the values of the question marks, in order
    terms = [_term(match, params) for match in selection.matches]
    if selection.active_only:
        terms.append(_ACTIVE)
    return ("WHERE " + " AND ".join(terms) if terms else ""), params


def _order_by(selection: Selection) -> str:
    parts = []
    for key in selection.order:
        column = "id" if key.path is None else f"json_extract(doc, '$.{key.path}')"
        if key.nocase:
            column += " COLLATE NOCASE"
        if key.empty_last:
            parts.append(f"({column} IS NULL) ASC")
        parts.append(f"{column} {'DESC' if key.descending else 'ASC'}")
    return ", ".join(parts + ["id ASC"])


class SqliteRepository:
    """`InventoryRepository` on a caller-owned connection to a v1 store."""

    def __init__(self, db: sqlite3.Connection):
        if db.in_transaction:
            raise ValueError("expected a migrated inventory database")
        self.db = db    # the caller's connection; the caller closes it
        self.check_version()
        db.execute("PRAGMA foreign_keys=ON")

    def check_version(self):
        from ..inventory_client import InventoryError

        # 503, not 422: the store is unavailable to this program and the caller's record is not at fault.
        if self.db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise InventoryError("expected a migrated inventory database", status=503)

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            # Another process may have changed the format since __init__; under the write lock it no longer can.
            self.check_version()
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    @contextmanager
    def snapshot(self):
        owned = not self.db.in_transaction
        if owned:
            self.db.execute("BEGIN")
        try:
            yield
        finally:
            if owned:
                self.db.rollback()

    def document(self, kind, key):
        row = self.db.execute(f"SELECT doc FROM ({_QUERIES[kind]}) WHERE id=?", (key,)).fetchone()
        return None if row is None else row[0]

    reference = document    # one writer at a time: nothing to share

    def documents(self, kind, *, active_only=False):
        condition = f"WHERE {_ACTIVE}" if active_only else ""
        for row in self.db.execute(f"SELECT doc FROM ({_QUERIES[kind]}) {condition} ORDER BY id"):
            yield row[0]

    def count(self, kind, selection):
        condition, params = _where(selection)
        return self.db.execute(f"SELECT COUNT(*) FROM ({_QUERIES[kind]}) {condition}", params).fetchone()[0]

    def select(self, kind, selection, *, limit, offset):
        condition, params = _where(selection)
        rows = self.db.execute(
            f"SELECT doc FROM ({_QUERIES[kind]}) {condition} ORDER BY {_order_by(selection)} LIMIT ? OFFSET ?",
            (*params, -1 if limit is None else limit, offset)).fetchall()
        return [row[0] for row in rows]

    def payload_values(self, kind, field):
        for (value,) in self.db.execute(f"SELECT json_extract(payload, '$.{field}') FROM {kind} ORDER BY id"):
            yield value

    def active_spools_by_tag(self, canonical, uid):
        self.db.create_function("normalized_tag_uid", 1, canonical, deterministic=True)
        return self.db.execute(
            "SELECT id, filament_id FROM spool "
            "WHERE COALESCE(json_extract(payload, '$.archived'), 0) = 0 "
            "AND normalized_tag_uid(json_extract(payload, '$.extra.nfc_id')) = ? LIMIT 2",
            (uid,),
        ).fetchall()

    def spool_by_save(self, save, number):
        return self.db.execute(
            f"SELECT id, json_extract(payload, '$.{SAVE_MARK}.digest') FROM spool "
            f"WHERE json_extract(payload, '$.{SAVE_MARK}.save')=? AND json_extract(payload, '$.{SAVE_MARK}.number')=?",
            (save, number)).fetchone()

    def unless_saved(self, create):
        return create()      # one writer at a time: the lookup before it already answered

    def spools_of_save(self, save):
        return self.db.execute(
            f"SELECT json_extract(payload, '$.{SAVE_MARK}.number') AS number, id, json_extract(payload, '$.registered'), "
            f"json_extract(payload, '$.{SAVE_MARK}.digest') FROM spool "
            f"WHERE json_extract(payload, '$.{SAVE_MARK}.save')=? ORDER BY number, id", (save,)).fetchall()

    def payload(self, kind, key):
        raw, = self.db.execute(f"SELECT payload FROM {kind} WHERE id=?", (key,)).fetchone()
        return raw

    def insert(self, kind, values):
        marks = ",".join("?" for _ in values)
        return self.db.execute(f"INSERT INTO {kind} ({','.join(values)}) VALUES ({marks})",
                               list(values.values())).lastrowid

    def update(self, kind, key, values):
        assignments = ",".join(column + "=?" for column in values)
        self.db.execute(f"UPDATE {kind} SET {assignments} WHERE id=?", (*values.values(), key))

    def references(self, child, parent, key):
        return self.db.execute(f"SELECT COUNT(*) FROM {child} WHERE {parent}_id=?", (key,)).fetchone()[0]

    def delete(self, kind, key):
        self.db.execute(f"DELETE FROM {kind} WHERE id=?", (key,))

    def check_readable(self):
        self.db.execute("SELECT s.payload, f.payload, v.payload FROM spool s "
                        "JOIN filament f ON f.id=s.filament_id LEFT JOIN vendor v ON v.id=f.vendor_id LIMIT 0")


class SqliteMetaRepository:
    """`MetaRepository` on an autocommit connection to the meta file."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db    # the caller's connection; the caller closes it

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def fields(self, entity):
        return self.db.execute(_SELECT_FIELD + ' WHERE entity=? ORDER BY "order", key', (entity,)).fetchall()

    def field(self, entity, key):
        return self.db.execute(_SELECT_FIELD + " WHERE entity=? AND key=?", (entity, key)).fetchone()

    def field_type(self, entity, key):
        row = self.db.execute("SELECT field_type FROM field WHERE entity=? AND key=?", (entity, key)).fetchone()
        return None if row is None else row[0]

    def add_field(self, entity, key, values):
        self.db.execute('INSERT INTO field(entity, key, name, "order", unit, field_type, default_value, choices, '
                        "multi_choice) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (entity, key, *(values[c] for c in ("name", "order", "unit", "field_type", "default_value",
                                                            "choices", "multi_choice"))))

    def change_field(self, entity, key, values):
        self.db.execute('UPDATE field SET name=?, "order"=?, unit=?, default_value=?, choices=?, multi_choice=? '
                        "WHERE entity=? AND key=?",
                        (values["name"], values["order"], values["unit"], values["default_value"], values["choices"],
                         values["multi_choice"], entity, key))

    def setting(self, key):
        row = self.db.execute("SELECT value FROM setting WHERE key=?", (key,)).fetchone()
        return None if row is None else row[0]

    def put_setting(self, key, value):
        self.db.execute("INSERT INTO setting VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))


class SqliteObservations:
    """`ObservationRepository` on the Hub's observation file."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db    # the caller's connection; the caller closes it

    @contextmanager
    def transaction(self):
        with self.db:
            yield

    def lock(self):
        self.db.execute("BEGIN IMMEDIATE")

    def add_tare(self, row):
        try:
            self.db.execute("INSERT INTO tare_v1 VALUES (?,?,?,?,?,?,?,?,?)", row)
        except sqlite3.IntegrityError:
            return False
        return True

    def tare_samples(self, authority, context):
        return list(self.db.execute("SELECT spool, grams, uncertainty FROM tare_v1 WHERE authority=? "
                                    "AND vendor=? AND line=? AND construction=? AND revision=? ORDER BY spool",
                                    (authority, *context)))

    def rating(self, authority, entry):
        return self.db.execute("SELECT product,facts FROM rating_v1 WHERE authority=? AND entry=?",
                               (authority, entry)).fetchone()

    def add_rating(self, authority, product, entry, facts):
        self.db.execute("INSERT INTO rating_v1 VALUES (?,?,?,?)", (authority, product, entry, facts))

    def ratings_of(self, authority, product):
        return [row[0] for row in self.db.execute(
            "SELECT facts FROM rating_v1 WHERE authority=? AND product=? ORDER BY rowid DESC", (authority, product))]


class SqliteStoreProvider:
    """`StoreProvider` for the inventory file `database` and its meta file."""

    unavailable = (sqlite3.Error,)          # the file cannot be used now
    rejected = (sqlite3.IntegrityError,)    # a constraint refused the record

    def __init__(self, database: Path, meta: Path):
        self.meta = meta                                    # the meta file beside the store
        self._read_only = database.resolve().as_uri() + "?mode=ro"    # URI that cannot write
        self._read_write = database.resolve().as_uri() + "?mode=rw"   # URI that never creates the file

    @contextmanager
    def open(self):
        with closing(sqlite3.connect(self._read_write, uri=True, timeout=10)) as db:
            db.execute("PRAGMA synchronous=EXTRA")  # an answered write survives a power cut
            yield SqliteRepository(db)

    @contextmanager
    def open_read_only(self):
        with closing(sqlite3.connect(self._read_only, uri=True, timeout=2)) as db:
            yield SqliteRepository(db)

    def probe(self):
        with closing(sqlite3.connect(self._read_write, uri=True, timeout=2)) as db:
            db.execute("SELECT s.id FROM spool s JOIN filament f ON f.id=s.filament_id LIMIT 1").fetchone()

    def meta_exists(self):
        return self.meta.exists()

    @contextmanager
    def open_meta(self, *, write):
        from .. import inventory_meta

        with closing(inventory_meta.open_meta(self.meta, write=write)) as db:
            yield SqliteMetaRepository(db)
