"""The load of an archive into the scratch database (T08-2, DB-01-T08 5.2), by the restore's own steps.

Schema at the archive's version, the data, the proof that it is what was dumped, and only then what a restore changes:
built-in roles, gateway reviews, the forward migrations and the id sequences. `conn` is root's superuser connection to
the scratch database, not in autocommit; the schema and the data are the owner role's."""
from __future__ import annotations

from pathlib import Path

from .. import migrate
from ..types import DumpManifest
from . import steps, target
from .journal import Refused
from .models import _MONTH_PART_RE
from .pg_dump_restore import _prepare_restore_load, _psycopg, dump_sha256, find_pg_binary


def _parents(tables: set[tuple[str, str]]) -> set[str]:
    """"schema.table" of each, a monthly partition as its parent: the manifest names tables, not their partitions."""
    names = set()
    for schema, table in tables:
        month = _MONTH_PART_RE.match(table)
        names.add(f"{schema}.{month.group(1) if month else table}")
    return names


def _as_owner(cur) -> None:
    """For the rest of the transaction: what is made belongs to the owner role, and row security meets it as ever. The
    session user is changed, not only the role: the migrations issue RESET ROLE, which returns to the session user."""
    _psycopg_mod, sql, _ts = _psycopg()
    cur.execute(sql.SQL("SET LOCAL SESSION AUTHORIZATION {}").format(sql.Identifier(migrate._configured_roles()["owner"])))


def newer_schema(manifest: DumpManifest) -> str:
    """Why this release cannot load `manifest`'s database: a later release made it; "" when it can."""
    if getattr(manifest, "schema_version", 0) <= migrate.discover_migrations()[-1].version:
        return ""
    return (f"this backup's database (schema {manifest.schema_version}) is newer than this Spoolwarden's: install the "
            "Spoolwarden that made the backup, then restore")


def load(conn, dump_file: Path, manifest: DumpManifest, work_dir: Path, *,
         live_ids: dict[tuple[str, str, str], int] | None = None) -> None:
    """Refused (journal.Refused or StoreError) when the file or what was loaded is not the archive; the scratch database
    is then dropped by the caller. `dump_file` is already opened (not sealed). `live_ids`: the ids the live database
    gave out, None when it cannot be read."""
    if dump_sha256(dump_file) != manifest.sha256:
        raise Refused("archive", "the database dump is not the one its manifest records")
    pg_restore = find_pg_binary("pg_restore", preferred_major=manifest.pg_major)
    tables_list, tables = _prepare_restore_load(pg_restore, dump_file, work_dir, bound_allowed=True)
    with conn.transaction():
        with conn.cursor() as cur:
            _as_owner(cur)
            migrate.run_migrations(conn, to_version=manifest.schema_version, render=False, pre_dump=False)
            steps._ensure_restore_partitions(cur, tables, manifest)
            builtin_roles = steps._read_builtin_roles(cur)
        steps._load_data(conn, pg_restore, dump_file, tables_list, tables, bound=True)
    target.prove(conn, manifest, _parents(tables))      # before anything is changed
    with conn.transaction():
        with conn.cursor() as cur:
            _as_owner(cur)
            with steps._triggers_off(cur, steps._ROLE_TABLES):     # the built-in rows refuse every change
                steps._reset_builtin_roles(cur, builtin_roles)
            steps._refuse_schema_only_rows(cur)
            steps._clear_gateway_reviews(cur)
            migrate.run_migrations(conn, pre_dump=False)
            steps._sync_identity_sequences(cur, live_ids, 0 if live_ids is not None else steps.ID_GAP)
    conn.commit()
