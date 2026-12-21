"""`MetaRepository` and `ObservationRepository` over schema inventory, on a caller-owned psycopg connection."""
from __future__ import annotations

from contextlib import contextmanager

from .. import named_lock
from .gate import write_transaction

# a field row in the order of the port; the keys order by their bytes, as in SQLite
_SELECT_FIELD = ('SELECT entity, key, name, "order", unit, field_type, default_value, choices, multi_choice '
                 "FROM inventory.field")


class _Connected:

    def __init__(self, connection):
        self.connection = connection    # the caller's connection, not in autocommit; the caller returns it

    @contextmanager
    def transaction(self):
        with write_transaction(self.connection):
            yield

    def _all(self, statement, values=()) -> list[tuple]:
        with self.connection.cursor() as cursor:
            cursor.execute(statement, values)
            return cursor.fetchall()

    def _one(self, statement, values=()) -> tuple | None:
        with self.connection.cursor() as cursor:
            cursor.execute(statement, values)
            return cursor.fetchone()

    def _run(self, statement, values) -> int:
        with self.connection.cursor() as cursor:
            cursor.execute(statement, values)
            return cursor.rowcount

    def _take_turns(self, name: str) -> None:
        """Hold other writers of `name` ("field" or "rating") back until this transaction ends, whether or not the
        row they write exists."""
        with self.connection.cursor() as cursor:
            named_lock.take(cursor, named_lock.INVENTORY, name)


class PostgresMetaRepository(_Connected):

    def fields(self, entity):
        return self._all(_SELECT_FIELD + ' WHERE entity = %s ORDER BY "order", key COLLATE "C"', (entity,))

    def field(self, entity, key):
        return self._one(_SELECT_FIELD + " WHERE entity = %s AND key = %s", (entity, key))

    def field_type(self, entity, key):
        self._take_turns("field")
        row = self._one("SELECT field_type FROM inventory.field WHERE entity = %s AND key = %s", (entity, key))
        return None if row is None else row[0]

    def add_field(self, entity, key, values):
        self._run('INSERT INTO inventory.field (entity, key, name, "order", unit, field_type, default_value, choices,'
                  " multi_choice) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                  (entity, key, values["name"], values["order"], values["unit"], values["field_type"],
                   values["default_value"], values["choices"], values["multi_choice"]))

    def change_field(self, entity, key, values):
        self._run('UPDATE inventory.field SET name = %s, "order" = %s, unit = %s, default_value = %s, choices = %s,'
                  " multi_choice = %s WHERE entity = %s AND key = %s",
                  (values["name"], values["order"], values["unit"], values["default_value"], values["choices"],
                   values["multi_choice"], entity, key))

    def setting(self, key):
        row = self._one("SELECT value FROM inventory.setting WHERE key = %s", (key,))
        return None if row is None else row[0]

    def put_setting(self, key, value):
        self._run("INSERT INTO inventory.setting (key, value) VALUES (%s, %s)"
                  " ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))


class PostgresObservations(_Connected):

    def lock(self):
        """Nothing to do: each rating entry takes its turn when it is read."""

    def add_tare(self, row):
        return self._run("INSERT INTO inventory.tare_v1 (authority, spool, registered, vendor, line, construction,"
                         " revision, grams, uncertainty) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
                         " ON CONFLICT DO NOTHING", row) == 1

    def tare_samples(self, authority, context):
        return self._all("SELECT spool, grams, uncertainty FROM inventory.tare_v1 WHERE authority = %s"
                         " AND vendor = %s AND line = %s AND construction = %s AND revision = %s ORDER BY spool",
                         (authority, *context))

    def rating(self, authority, entry):
        self._take_turns("rating")
        return self._one("SELECT product, facts FROM inventory.rating_v1 WHERE authority = %s AND entry = %s",
                         (authority, entry))

    def add_rating(self, authority, product, entry, facts):
        self._run("INSERT INTO inventory.rating_v1 (authority, product, entry, facts) VALUES (%s, %s, %s, %s)",
                  (authority, product, entry, facts))

    def ratings_of(self, authority, product):
        return [row[0] for row in self._all(
            "SELECT facts FROM inventory.rating_v1 WHERE authority = %s AND product = %s ORDER BY added DESC",
            (authority, product))]
