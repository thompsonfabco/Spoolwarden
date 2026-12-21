"""One small implementation for each table form of the moved stores (reports/db-t04-map.md):
F1 `Document`, F2 `Records`, F3 `Journal`, F4 `Queue`, F5 `Payload`, F6 `Sealed`.

Every method takes the transaction from `spoolwarden.moved_store.read()` or `write()`. Rows come and go as dicts.
`json_columns` names the json and jsonb columns (arrays and bytea are passed as they are). `scope` is fixed column
values, such as an authority, that every statement of that object is held to."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Mapping

from ..errors import StoreError

CHUNK_BYTES = 1024 * 1024  # size of one payload chunk (the tables' CHECK)


def _sql() -> Any:
    from psycopg import sql
    return sql


class Records:
    """F2: keyed records."""

    def __init__(self, table: str, key: tuple[str, ...], *, json_columns: Iterable[str] = (),
                 scope: Mapping[str, Any] | None = None, version: str | None = None) -> None:
        self.table = table                        # "schema.table"
        self.key = tuple(key)                     # key columns, without the scope's
        self.json_columns = frozenset(json_columns)  # columns written as JSON text
        self.scope = dict(scope or {})            # fixed column values
        self.version = version                    # column raised on each change, if the table has one

    def _name(self) -> Any:
        return _sql().Identifier(*self.table.split(".", 1))

    def _value(self, column: str, value: Any) -> Any:
        if column in self.json_columns and value is not None:
            return json.dumps(value, ensure_ascii=False, allow_nan=False)
        return value

    def _where(self, match: Mapping[str, Any]) -> tuple[Any, list[Any]]:
        sql = _sql()
        match = {**match, **self.scope}
        if not match:
            return sql.SQL("TRUE"), []
        parts = [sql.SQL("{} = %s").format(sql.Identifier(c)) for c in match]
        return sql.SQL(" AND ").join(parts), [self._value(c, v) for c, v in match.items()]

    @staticmethod
    def _rows(cur: Any) -> list[dict[str, Any]]:
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]

    def _key(self, key: tuple[Any, ...]) -> dict[str, Any]:
        if len(key) != len(self.key):
            raise ValueError(f"{self.table}: the key is {self.key}")
        return dict(zip(self.key, key))

    def get(self, tx: Any, *key: Any, lock: bool = False) -> dict[str, Any] | None:
        """One row, or None. `lock` holds it against other writers until the transaction ends."""
        sql = _sql()
        where, values = self._where(self._key(key))
        tail = sql.SQL(" FOR UPDATE" if lock else "")
        tx.cur.execute(sql.SQL("SELECT * FROM {} WHERE {}{}").format(self._name(), where, tail), values)
        rows = self._rows(tx.cur)
        return rows[0] if rows else None

    def rows(self, tx: Any, match: Mapping[str, Any] | None = None, *, order: tuple[str, ...] = (),
             limit: int | None = None) -> list[dict[str, Any]]:
        """Every row that matches, in `order` (the key's order when none is given)."""
        sql = _sql()
        where, values = self._where(match or {})
        by = sql.SQL(", ").join(sql.Identifier(c) for c in (order or self.key))
        statement = sql.SQL("SELECT * FROM {} WHERE {} ORDER BY {}").format(self._name(), where, by)
        if limit is not None:
            statement, values = statement + sql.SQL(" LIMIT %s"), [*values, limit]
        tx.cur.execute(statement, values)
        return self._rows(tx.cur)

    def add(self, tx: Any, row: Mapping[str, Any], *, returning: str | None = None) -> Any:
        """Insert a row; a row with the same key is a ConstraintViolation."""
        sql = _sql()
        row = {**row, **self.scope}
        statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            self._name(), sql.SQL(", ").join(map(sql.Identifier, row)), sql.SQL(", ").join([sql.Placeholder()] * len(row)))
        if returning:
            statement += sql.SQL(" RETURNING {}").format(sql.Identifier(returning))
        tx.cur.execute(statement, [self._value(c, v) for c, v in row.items()])
        return tx.cur.fetchone()[0] if returning else None

    def put(self, tx: Any, row: Mapping[str, Any]) -> None:
        """Insert, or change the row with this key. A changed row keeps its order number; `version` goes up."""
        sql = _sql()
        row = {**row, **self.scope}
        key = (*self.scope, *(k for k in self.key if k not in self.scope))
        sets = [sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(c)) for c in row if c not in key]
        if self.version:
            sets.append(sql.SQL("{0} = t.{0} + 1").format(sql.Identifier(self.version)))
        action = sql.SQL("DO UPDATE SET {}").format(sql.SQL(", ").join(sets)) if sets else sql.SQL("DO NOTHING")
        tx.cur.execute(sql.SQL("INSERT INTO {} AS t ({}) VALUES ({}) ON CONFLICT ({}) {}").format(
            self._name(), sql.SQL(", ").join(map(sql.Identifier, row)), sql.SQL(", ").join([sql.Placeholder()] * len(row)),
            sql.SQL(", ").join(map(sql.Identifier, key)), action), [self._value(c, v) for c, v in row.items()])

    def change(self, tx: Any, match: Mapping[str, Any], values: Mapping[str, Any]) -> int:
        """Set `values` on the matching rows and return how many. A column in `match` that may be NULL is compared
        with =, so pass it only when it has a value."""
        sql = _sql()
        where, found = self._where(match)
        sets = [sql.SQL("{} = %s").format(sql.Identifier(c)) for c in values]
        if self.version:
            sets.append(sql.SQL("{0} = {0} + 1").format(sql.Identifier(self.version)))
        tx.cur.execute(sql.SQL("UPDATE {} SET {} WHERE {}").format(self._name(), sql.SQL(", ").join(sets), where),
                       [*(self._value(c, v) for c, v in values.items()), *found])
        return tx.cur.rowcount

    def delete(self, tx: Any, match: Mapping[str, Any]) -> int:
        where, values = self._where(match)
        tx.cur.execute(_sql().SQL("DELETE FROM {} WHERE {}").format(self._name(), where), values)
        return tx.cur.rowcount


class Document(Records):
    """F1: one document for each key, saved only over the version that was read."""

    def __init__(self, table: str, key: tuple[str, ...], *, body: str, version: str,
                 json_body: bool = True) -> None:
        super().__init__(table, key, json_columns=(body,) if json_body else (), version=version)
        self.body = body                          # column that holds the document

    def read(self, tx: Any, *key: Any, lock: bool = False) -> tuple[Any, int] | None:
        """`(document, version)`, or None when nothing is stored."""
        row = self.get(tx, *key, lock=lock)
        return None if row is None else (row[self.body], row[self.version])

    def save(self, tx: Any, *key: Any, document: Any, expect: int | None) -> bool:
        """Store `document` over version `expect` (None: nothing stored yet). False when someone else saved first;
        nothing is changed then."""
        match = self._key(key)
        if expect is None:
            sql = _sql()
            row = {**match, self.body: document}
            tx.cur.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({}) ON CONFLICT DO NOTHING").format(
                self._name(), sql.SQL(", ").join(map(sql.Identifier, row)),
                sql.SQL(", ").join([sql.Placeholder()] * len(row))), [self._value(c, v) for c, v in row.items()])
            return tx.cur.rowcount == 1
        return self.change(tx, {**match, self.version: expect}, {self.body: document}) == 1


class Journal(Records):
    """F3: rows added in order and not changed."""

    def __init__(self, table: str, order: str, **options: Any) -> None:
        super().__init__(table, (order,), **options)
        self.order = order                        # identity column that numbers the rows

    def append(self, tx: Any, row: Mapping[str, Any]) -> Any:
        return self.add(tx, row, returning=self.order)

    def after(self, tx: Any, number: Any, *, limit: int = 500) -> list[dict[str, Any]]:
        sql = _sql()
        where, values = self._where({})
        tx.cur.execute(sql.SQL("SELECT * FROM {} WHERE {} AND {} > %s ORDER BY {} LIMIT %s").format(
            self._name(), where, sql.Identifier(self.order), sql.Identifier(self.order)), [*values, number, limit])
        return self._rows(tx.cur)


class Queue(Records):
    """F4: an outbox claimed with SKIP LOCKED, so two workers never take the same row."""

    def claim(self, tx: Any, *, state: str, ready: Iterable[str], taken: str, order: tuple[str, ...],
              due: str | None = None, lease: tuple[str, int] | None = None, limit: int = 1) -> list[dict[str, Any]]:
        """Move up to `limit` rows whose `state` is in `ready` (and whose `due` time has come) to `taken`, and
        return them. `lease` is (column, seconds): the column gets now plus that. A row whose lease ran out comes
        back only if the caller puts `taken` in `ready` and names the lease column as `due`."""
        sql = _sql()
        where, values = self._where({})
        conditions = [where, sql.SQL("{} = ANY(%s)").format(sql.Identifier(state))]
        values.append(list(ready))
        if due:
            conditions.append(sql.SQL("{} <= now()").format(sql.Identifier(due)))
        keys = sql.SQL(", ").join(map(sql.Identifier, (*self.scope, *self.key)))
        sets = [sql.SQL("{} = %s").format(sql.Identifier(state))]
        first: list[Any] = [taken]
        if lease:
            sets.append(sql.SQL("{} = now() + make_interval(secs => %s)").format(sql.Identifier(lease[0])))
            first.append(lease[1])
        tx.cur.execute(sql.SQL(
            "UPDATE {0} SET {1} WHERE ({2}) IN (SELECT {2} FROM {0} WHERE {3} ORDER BY {4} LIMIT %s"
            " FOR UPDATE SKIP LOCKED) RETURNING *").format(
                self._name(), sql.SQL(", ").join(sets), keys, sql.SQL(" AND ").join(conditions),
                sql.SQL(", ").join(map(sql.Identifier, order))), [*first, *values, limit])
        rows = self._rows(tx.cur)
        return sorted(rows, key=lambda row: tuple(row[c] for c in order))  # RETURNING has no order of its own


class Payload:
    """F5: bytes in chunks, a hash for each chunk and one for the whole (`*_blob` and `*_chunk` tables, keyed by
    `digest`). The production artifact tables give the service and helper roles no direct access."""

    def __init__(self, blobs: str, chunks: str) -> None:
        self.blobs = Records(blobs, ("digest",))    # one row for each object
        self.chunks = Records(chunks, ("digest", "seq"))  # its pieces

    def put(self, tx: Any, data: bytes) -> str:
        """Store `data` once and return its digest."""
        if not data:
            raise ValueError("an empty payload is not stored")
        digest = hashlib.sha256(data).hexdigest()
        if self.blobs.get(tx, digest) is None:
            pieces = [data[i:i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)]
            self.blobs.add(tx, {"digest": digest, "byte_length": len(data), "chunk_count": len(pieces)})
            for seq, piece in enumerate(pieces):
                self.chunks.add(tx, {"digest": digest, "seq": seq, "data": piece,
                                     "chunk_sha256": hashlib.sha256(piece).hexdigest()})
        return digest

    def get(self, tx: Any, digest: str) -> bytes | None:
        """The bytes, or None when nothing is stored under `digest`. A StoreError when they do not match it."""
        blob = self.blobs.get(tx, digest)
        if blob is None:
            return None
        rows = self.chunks.rows(tx, {"digest": digest}, order=("seq",))
        data = b"".join(bytes(r["data"]) for r in rows)
        if (len(rows) != blob["chunk_count"] or hashlib.sha256(data).hexdigest() != digest
                or any(hashlib.sha256(bytes(r["data"])).hexdigest() != r["chunk_sha256"] for r in rows)):
            raise StoreError(f"stored payload {digest} is damaged")
        return data

    def delete(self, tx: Any, digest: str) -> None:
        self.blobs.delete(tx, {"digest": digest})  # the chunks go with it (cascade)


class Sealed:
    """F6: the secrets of one store in `ops.sealed_secret`, sealed with the master key that is not in the database.
    The web role reads only the stores O16, O17, S08, S09 and C29."""

    def __init__(self, store: str) -> None:
        self.store = store                        # store code, one of the table's CHECK
        self.records = Records("ops.sealed_secret", ("key",), scope={"store": store})  # its rows

    def _name_of(self, key: str) -> str:
        return f"sealed:{self.store}:{key}"       # bound into the value: a row moved elsewhere does not open

    def put(self, tx: Any, key: str, value: str, *, actor: str) -> None:
        from ...secrets_store import encrypt_secret
        self.records.put(tx, {"key": key, "value_enc": encrypt_secret(self._name_of(key), value), "updated_by": actor})

    def get(self, tx: Any, key: str) -> str | None:
        from ...secrets_store import decrypt_secret
        row = self.records.get(tx, key)
        return None if row is None else decrypt_secret(self._name_of(key), row["value_enc"])

    def keys(self, tx: Any) -> list[str]:
        return [row["key"] for row in self.records.rows(tx)]

    def delete(self, tx: Any, key: str) -> None:
        self.records.delete(tx, {"key": key})
