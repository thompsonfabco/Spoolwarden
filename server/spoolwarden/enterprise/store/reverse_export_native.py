"""Every table of the database as a JSON file under native/, and the digest of each table (`reverse_export`). Rows come
from PostgreSQL as JSON text, one at a time: every value has a form there (an infinite time too), and the memory used
does not grow with what the tables hold."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator

from psycopg import sql

from . import conversion_import as ci
from .reverse_export_columns import ALLOWED, WITHHELD
from .reverse_export_files import Data, ExportRefused, Out

NATIVE_VERSION = 2                              # schema version of the files under native/
NATIVE = "native"                               # one JSON file for each database table
SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")    # PostgreSQL's own


def columns(data: Data) -> dict[str, tuple[str, ...]]:
    """Every table of the database and its columns, in the table's own order."""
    found: dict[str, list[str]] = {}
    for table, column in data.connection.execute(
            "SELECT n.nspname || '.' || c.relname, a.attname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " JOIN pg_attribute a ON a.attrelid = c.oid WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition"
            " AND a.attnum > 0 AND NOT a.attisdropped AND n.nspname <> ALL(%s) ORDER BY 1, a.attnum",
            (list(SYSTEM_SCHEMAS),)).fetchall():
        found.setdefault(table, []).append(column)
    return {table: tuple(names) for table, names in found.items()}


def rows(data: Data, table: str, names: tuple[str, ...]) -> Iterator[str]:
    """The named columns of the table's rows, each row as JSON text, sorted, one row at a time."""
    query = sql.SQL("SELECT row_to_json(r)::text FROM (SELECT {} FROM {}) r ORDER BY 1").format(
        sql.SQL(", ").join(sql.Identifier(n) for n in names), ci._identifier(table))
    with data.connection.transaction():
        data.connection.execute("SET LOCAL TimeZone = 'UTC'")      # one text for one time, whoever reads
        for (text,) in data.connection.cursor().stream(query):
            yield text


def digest(rows: Iterable[str]) -> str:
    """One digest of a table's rows. The export and whoever compares with it both join them here."""
    found = hashlib.sha256()
    for text in rows:
        found.update(text.encode("utf-8") + b"\n")
    return found.hexdigest()


def table_digests(data: Data) -> dict[str, str]:
    """A digest of each table's rows: what `check` compares to tell whether the database was written since."""
    return {table: digest(rows(data, table, names)) for table, names in columns(data).items()}


def native(data: Data, out: Out) -> dict[str, int]:
    """One versioned JSON file for every table: what no legacy file holds is here. Only the columns `ALLOWED` names are
    written; the file names the ones it leaves out."""
    written = {}
    for table, names in columns(data).items():
        unknown = sorted(set(names) - set(ALLOWED.get(table, ())) - set(WITHHELD.get(table, {})))
        if unknown:
            raise ExportRefused(f"this release does not say whether {table} ({', '.join(unknown)}) may be written")
        kept = tuple(n for n in names if n in ALLOWED.get(table, ()))
        if kept:
            out.file(f"{NATIVE}/{table}.json", _document(data, table, kept, names, written))
    return written


def _document(data: Data, table: str, kept: tuple[str, ...], names: tuple[str, ...], written: dict) -> Iterator[bytes]:
    head = {"schema_version": NATIVE_VERSION, "table": table, "omitted_columns": [n for n in names if n not in kept]}
    yield (json.dumps(head)[:-1] + ', "rows": [').encode("utf-8")
    count = 0
    for text in rows(data, table, kept):
        yield (",\n" if count else "\n").encode("utf-8") + text.encode("utf-8")
        count += 1
    written[table] = count
    yield b"\n]}\n"
