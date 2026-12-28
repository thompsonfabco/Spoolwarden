"""A backup brought back into a database that the administrator of a PostgreSQL server made (T08-4).

The Hub creates, renames and drops no database here. `prepare` (`datastore migrate-schema`) brings an empty database to
the archive's schema and writes out what the administrator loads with pg_restore; `rebind` (`datastore rebind
--archive`) checks the loaded database, applies the restore's rules to it and binds the installation to it. Everything
is done as the database owner, which row security holds: a check that must see every row lifts FORCE for the length of
one transaction.
"""
from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ... import backup_crypt, backup_io as bio, datastore_mode as dm
from ...backup import policy, restore_flow, verifier
from ..auth import helper_client
from . import conninfo, datastore_rebind, migrate, remote, render
from .restore import (bound_live, bound_run, command, key_check, leftovers, live_state, load as restore_load, steps,
                      target)
from .restore import verifier as restore_verifier
from .restore.journal import Refused
from .restore.models import DumpManifest, _psycopg, find_pg_binary
from .restore.pg_dump_restore import _prepare_restore_load, dump_sha256

DUMP_NAME = "spoolwarden.dump"      # in the output folder: the database dump of the archive
LIST_NAME = "restore.list"          # in the output folder: the entries of the dump that are loaded
# beside the mode record: what a run is about to bind and its lines for the owner, until that run has ended
NOTES = "remote-restore-notes.txt"
_CHECKED = "spoolwarden remote-restore"      # database comment: this archive's data passed the check and was migrated
# the built-in roles this release ships, kept aside in the prepared database until the loaded rows were checked
_STASH = (("role", "restore_shipped_role"), ("role_grant", "restore_shipped_grant"))
# the comment of the database a connection is on
_COMMENT = ("SELECT pg_catalog.shobj_description(oid, 'pg_database') FROM pg_catalog.pg_database "
            "WHERE datname = pg_catalog.current_database()")
# the tables whose row security holds their owner too
_FORCED = ("SELECT n.nspname, c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
           "ON n.oid = c.relnamespace WHERE c.relforcerowsecurity ORDER BY 1, 2")
# whether a database holds any table, view or sequence of its own
_HAS_RELATIONS = ("SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
                  "ON n.oid = c.relnamespace WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_')")


@dataclass(frozen=True)
class Checked:
    """What `datastore rebind --archive` shows before it asks."""
    database: str      # the loaded database
    bound: str         # the database the record names
    disaster: bool     # the accounts stay as the backup had them


def _owner(database: str) -> Any:
    """The database owner's connection to `database`, on the server database.xml names; not in autocommit."""
    return datastore_rebind._connect(database)


@contextlib.contextmanager
def _whole(conn: Any) -> Iterator[Any]:
    """One transaction in which the owner sees and writes every row. FORCE is put back before it commits; a failure
    rolls the switches back with everything else."""
    sql = _psycopg()[1]
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SET LOCAL statement_timeout = 0")
        cur.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
        cur.execute("SET LOCAL lock_timeout = '10s'")
        cur.execute(_FORCED)
        forced = [sql.Identifier(*row) for row in cur.fetchall()]
        for table in forced:
            cur.execute(sql.SQL("ALTER TABLE {} NO FORCE ROW LEVEL SECURITY").format(table))
        yield cur
        cur.execute("SET CONSTRAINTS ALL IMMEDIATE")      # a table with a deferred check waiting cannot be altered
        for table in forced:
            cur.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(table))


def _record(database: str) -> dm.Record:
    """The record of a bound installation, for work on the database `database`."""
    try:      # the rule of database.xml for a remote server: what the settings refuse the Hub could not open
        remote._check_pg_ident(database, "dbname")
    except remote.RoleCheckError as e:
        raise Refused("name", f"not a database name: {e}; nothing was changed") from None
    state = dm.read_mode()
    record = state.record
    if record is None or state.mode not in (dm.ENTERPRISE_PG, dm.RECOVERY_REQUIRED):
        raise Refused("mode", f"this is for a Hub whose database is PostgreSQL; the record says {state.mode}. Nothing "
                      "was changed")
    if record.reason in (dm.RESTORE_INTERRUPTED, "migration_interrupted"):
        raise Refused("mode", f"{dm.action_text(record.reason)}. Nothing was changed")
    if not (record.cutover_id and record.system_identifier and record.database_name):
        raise Refused("mode", "the record holds no database binding to check the archive against; nothing was changed")
    return record


def _system(cur: Any) -> str:
    cur.execute("SELECT pg_catalog.has_function_privilege('pg_catalog.pg_control_system()', 'EXECUTE')")
    if not cur.fetchone()[0]:
        raise Refused("privilege", "the cluster identifier cannot be read: grant the database owner EXECUTE on "
                      "pg_control_system(). Nothing was changed")
    cur.execute("SELECT system_identifier::text FROM pg_catalog.pg_control_system()")
    return cur.fetchone()[0]


def _refuse_bound(system: str, database: str, record: dm.Record) -> None:
    if (system, database) == (record.system_identifier, record.database_name):
        raise Refused("bound", f"{database} is the database this Hub is bound to: name the new, separate one. Nothing "
                      "was changed")


def _open_archive(archive: Path, work: Path, record: dm.Record, *, yes: bool, ask: Callable[[str], str],
                  password_file: Path | None) -> tuple[DumpManifest, Path]:
    """The archive's dump manifest and its database dump in `work`, when the archive is this installation's, of a
    release this one can read, and its secrets open here."""
    try:
        opened = restore_flow._copy_in(Path(archive), work / "in.zip")
        if bio.is_encrypted(opened):
            opened, _password = restore_flow._open_encrypted_for_restore(opened, work, password_file=password_file,
                                                                         yes=yes, ask=ask)
        found = verifier.verify(opened)
    except OSError as e:
        raise Refused("archive", f"the backup cannot be read ({e.strerror or type(e).__name__}). Nothing was "
                      "changed") from None
    except (backup_crypt.WrongPasswordOrDamaged, policy.BackupError) as e:
        said = str(e).removesuffix(" Nothing was changed.").rstrip(".")      # it may say so itself
        raise Refused("archive", f"{said}. Nothing was changed") from None
    why = verifier.refusal(found)
    if why:
        raise Refused("release", f"{why}. Nothing was changed")
    manifest = command._manifest(found)
    if manifest is None:
        raise Refused("archive", "this is not the backup of a Hub on PostgreSQL; nothing was changed")
    if str(manifest.cutover_id).replace("-", "") != record.cutover_id.replace("-", ""):
        raise Refused("binding", bound_run.OTHER_INSTALLATION)
    dump_file = work / "database.dump"
    with bio.open_zip(opened) as zf:
        bio.extract_member(zf, command._DUMP_MEMBER, dump_file)
    if dump_sha256(dump_file) != manifest.sha256:
        raise Refused("archive", "the database dump is not the one its manifest records; nothing was changed")
    key_check.check_key(manifest)
    return manifest, dump_file


def _listing(manifest: DumpManifest, dump_file: Path, work: Path) -> tuple[Path, set[tuple[str, str]]]:
    pg_restore = find_pg_binary("pg_restore", preferred_major=manifest.pg_major)
    return _prepare_restore_load(pg_restore, dump_file, work, bound_allowed=True)


def prepare(database: str, archive: Path, out_dir: Path, *, to_version: int | None = None, yes: bool = False,
            ask: Callable[[str], str] = input, password_file: Path | None = None) -> None:
    """Bring the empty database `database` to the archive's schema, ready for a data-only load, and write the dump and
    its list to `out_dir`. The record, database.xml and the bound database are not touched."""
    helper_client.require_root("preparing a database")
    record = _record(database)
    with leftovers.work_folder() as work:
        manifest, dump_file = _open_archive(archive, work, record, yes=yes, ask=ask, password_file=password_file)
        if to_version is not None and to_version != manifest.schema_version:
            raise Refused("version", f"the archive's schema version is {manifest.schema_version}, not {to_version}; "
                          "nothing was changed")
        listing, tables = _listing(manifest, dump_file, work)
        try:
            os.mkdir(out_dir, 0o700)
        except FileExistsError:
            raise Refused("output", f"{out_dir} must be a folder that does not exist yet. If a stopped run of this "
                          "command made it, it may hold the database unencrypted: remove it, then run this again. "
                          "Nothing was changed") from None
        except OSError as e:
            raise Refused("output", f"{out_dir} must be a folder that does not exist yet ({e.strerror}); nothing was "
                          "changed") from None
        try:
            for source, name in ((dump_file, DUMP_NAME), (listing, LIST_NAME)):
                shutil.copyfile(source, Path(out_dir) / name)
                os.chmod(Path(out_dir) / name, 0o600)
            _bring_to_schema(database, record, manifest, tables)
        except BaseException:
            shutil.rmtree(out_dir, ignore_errors=True)
            raise


def _bring_to_schema(database: str, record: dm.Record, manifest: DumpManifest, tables: set[tuple[str, str]]) -> None:
    sql = _psycopg()[1]
    with contextlib.closing(_owner(database)) as conn, conn.transaction():
        with conn.cursor() as cur:
            _refuse_bound(_system(cur), database, record)
            cur.execute(_HAS_RELATIONS)
            if cur.fetchone()[0]:
                raise Refused("data", f"the database {database} is not empty: drop it and make a new one. Nothing was "
                              "changed")
        migrate.run_migrations(conn, to_version=manifest.schema_version, render=False, pre_dump=False)
        with _whole(conn) as cur:
            steps._ensure_restore_partitions(cur, tables, manifest)
            for table, stash in _STASH:
                column = "builtin" if table == "role" else "role_id IN (SELECT id FROM policy.role WHERE builtin)"
                cur.execute(sql.SQL("CREATE TABLE sw_meta.{} AS SELECT * FROM policy.{} WHERE " + column).format(
                    sql.Identifier(stash), sql.Identifier(table)))
            with steps._triggers_off(cur, tables):
                steps._delete_migration_seeded_rows(cur, tables)


def _shipped_roles(cur: Any) -> tuple[list[str], list[tuple], list[str], list[tuple]]:
    """steps._read_builtin_roles, from what `prepare` kept aside."""
    sql = _psycopg()[1]
    found: list[Any] = []
    for (table, stash), order in zip(_STASH, ("id", "role_id")):
        columns = steps._secret_table_cols(cur, "policy", table)
        cur.execute(sql.SQL("SELECT {} FROM sw_meta.{} ORDER BY {}").format(
            sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(stash), sql.Identifier(order)))
        found += [columns, [tuple(row) for row in cur.fetchall()]]
    return tuple(found)


def _is_migrated(conn: Any, database: str, record: dm.Record, manifest: DumpManifest) -> bool:
    """True when an earlier run of this archive checked and migrated the database. Else it must be a prepared and loaded
    one, and its counts and digests must be the archive's: nothing is changed."""
    with _whole(conn) as cur:
        _refuse_bound(_system(cur), database, record)
        cur.execute(_COMMENT)
        if cur.fetchone()[0] == f"{_CHECKED} {manifest.sha256}":
            return True
        cur.execute("SELECT to_regclass('sw_meta.restore_shipped_role') IS NOT NULL")
        if not cur.fetchone()[0]:
            raise Refused("prepared", f"the database {database} was not prepared by `spoolwarden datastore "
                          "migrate-schema`; nothing was changed")
        cur.execute("SELECT version FROM ops.schema_state")
        found = cur.fetchone()
        if found is None or found[0] != manifest.schema_version:
            raise Refused("version", f"the database's schema version is {found and found[0]}, the archive's "
                          f"{manifest.schema_version}; nothing was changed")
        cur.execute("SELECT EXISTS (SELECT 1 FROM sw_meta.datastore_singleton)")
        if not cur.fetchone()[0]:      # the load brings the installation's own row
            raise Refused("contents", f"the database {database} holds no data: load it first. Nothing was changed")
    return False


def _bound_unfinished(conn: Any, database: str, record: dm.Record, manifest: DumpManifest) -> bool:
    """True when an earlier run of this archive bound the Hub to `database` and stopped before its end: the record
    names it, and it still carries that run's comment, which `_finish` takes off last."""
    if record.mode != dm.ENTERPRISE_PG:
        return False
    with conn.transaction(), conn.cursor() as cur:
        if (_system(cur), database) != (record.system_identifier, record.database_name):
            return False
        cur.execute(_COMMENT)
        return cur.fetchone()[0] == f"{_CHECKED} {manifest.sha256}"


def _notes() -> Path:
    return dm.record_path().parent / NOTES


def _address(database: str) -> str:
    """`database` and the server database.xml names for it, as one line."""
    cfg = conninfo.load_config()
    return "\t".join((cfg.host, cfg.hostaddr, str(cfg.port), database))


def _keep_notes(database: str, record: dm.Record, lines: list[str]) -> None:
    """Before the bind: where to, the record's epoch before it, and the lines a finishing run has to say again."""
    head = f"{record.epoch}\t{_address(database)}"
    _notes().write_text("".join(f"{line}\n" for line in (head, *lines)), encoding="utf-8")


def _kept_notes(database: str) -> tuple[int, list[str]] | None:
    """(the epoch before the bind, the lines) of an unended run that was about to bind `database` on the server
    database.xml names."""
    try:
        head, *lines = _notes().read_text(encoding="utf-8").splitlines()
        epoch, address = head.split("\t", 1)
        return (int(epoch), lines) if address == _address(database) else None
    except (OSError, ValueError):
        return None


def bound_by_a_run(database: str) -> bool:
    """True when the record names `database` on this server because an unended run bound it: a bind raises the epoch.
    The name alone does not say so, since a database on another server can have the old one's name."""
    record = dm.read_mode().record
    kept = _kept_notes(database)
    return bool(record and kept and record.database_name == database and record.epoch > kept[0])


def _finish(database: str) -> None:
    """What is left once the Hub is bound to `database`: the new admission epoch for prints, and then off with the
    comment that marks the run unfinished."""
    bound_live.fence(lambda _name, _autocommit: _owner(database), database)
    sql = _psycopg()[1]
    with contextlib.closing(_owner(database)) as conn, conn.transaction():
        conn.execute(sql.SQL("COMMENT ON DATABASE {} IS NULL").format(sql.Identifier(database)))
    _notes().unlink(missing_ok=True)


def _check_cutover(conn: Any, record: dm.Record) -> None:
    with _whole(conn) as cur:
        _system_id, cutover, _generation, _epoch = datastore_rebind._read(cur)
        datastore_rebind._same_dataset(cutover, record)


def _migrate_forward(conn: Any, database: str, manifest: DumpManifest) -> None:
    """The restore's steps after the check: built-in roles, gateway reviews, forward migrations, sequences."""
    sql = _psycopg()[1]
    with conn.transaction():
        with _whole(conn) as cur:
            shipped = _shipped_roles(cur)
            with steps._triggers_off(cur, steps._ROLE_TABLES):
                steps._reset_builtin_roles(cur, shipped)
            steps._refuse_schema_only_rows(cur)
            steps._clear_gateway_reviews(cur)
            for _table, stash in _STASH:
                cur.execute(sql.SQL("DROP TABLE sw_meta.{}").format(sql.Identifier(stash)))
        migrate.run_migrations(conn, pre_dump=False)
        with _whole(conn) as cur:
            steps._sync_identity_sequences(cur, None, steps.ID_GAP)
            cur.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                sql.Identifier(database), sql.Literal(f"{_CHECKED} {manifest.sha256}")))


class _Seen:
    """A connection for bound_run's and bound_live's readers that sees every row. Closing it rolls the switches back."""

    def __init__(self, database: str, _autocommit: bool) -> None:
        sql = _psycopg()[1]
        self._conn = _owner(database)      # not in autocommit, so nothing done on it outlives it
        with self._conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '10s'")
            cur.execute(_FORCED)
            for row in cur.fetchall():
                cur.execute(sql.SQL("ALTER TABLE {} NO FORCE ROW LEVEL SECURITY").format(sql.Identifier(*row)))

    def cursor(self) -> Any:
        return self._conn.cursor()

    def close(self) -> None:
        self._conn.close()


def _live(record: dm.Record, work: Path, *, disaster: bool) -> tuple[dict[str, Any], int]:
    """The live state the restored database must not be wider than, and the bound database's epoch."""
    path = work / bound_live.LIVE_XML
    if disaster:
        live_state._write_disaster_live_state(path)
        live = live_state._read_live_state(path)
        live["devices"] = None
        return live, 0
    psycopg = _psycopg()[0]

    try:
        bound_run._admit(_Seen, record)
        with contextlib.closing(_owner(record.database_name)) as conn, _whole(conn) as cur:
            epoch = datastore_rebind._read(cur)[3]
        cfg = replace(conninfo.load_config(), dbname=record.database_name)
        live_state._capture_live_state(psycopg.conninfo.make_conninfo(
            **conninfo.build_conninfo_params(cfg, "owner")), path)
        live = live_state._read_live_state(path)
        live["devices"] = bound_live.read_devices(_Seen, record.database_name)
    except psycopg.Error as e:      # no answer, or a damaged one: a table gone, a right taken
        raise Refused("live", f"the bound database {record.database_name} cannot be read ({str(e).strip()}). "
                      "`--disaster` binds the loaded database with the backup's accounts; nothing was changed") from None
    return live, epoch


def rebind(database: str, archive: Path, confirm: Callable[[Checked], int | None], *, disaster: bool = False,
           yes: bool = False, ask: Callable[[str], str] = input,
           password_file: Path | None = None) -> tuple[int, list[str], dm.Record | None]:
    """Check the loaded database `database` against `archive`, ask with `confirm` (None to go on), then apply the
    restore's rules to it and bind the installation to it: (0, lines for the owner, the new record), or `confirm`'s exit
    code. database.xml and the record change near the end; a stop before leaves the old binding, and after a stop past
    them the same call finishes the run."""
    helper_client.require_root("re-binding the database")
    with dm.transition_lock(), bound_run._drains_excluded():
        bound_run._services_stopped()
        record = _record(database)
        with leftovers.work_folder() as work:
            manifest, dump_file = _open_archive(archive, work, record, yes=yes, ask=ask, password_file=password_file)
            with contextlib.closing(_owner(database)) as conn:
                if _bound_unfinished(conn, database, record, manifest):
                    kept = _kept_notes(database)      # read before `_finish` removes them
                    _finish(database)
                    return 0, [f"An earlier run of this archive bound the Hub to {database} and stopped before its "
                               "end: it is now finished.", *(kept[1] if kept else ())], record
                migrated = _is_migrated(conn, database, record, manifest)
                _check_cutover(conn, record)
                if not disaster:
                    with _whole(conn) as cur:
                        if _system(cur) != record.system_identifier:
                            raise Refused("cluster", "the loaded database is on another PostgreSQL server than the "
                                          "bound one, whose accounts cannot be read: `--disaster` binds it with the "
                                          "backup's accounts. Nothing was changed")
                if not migrated:
                    _, tables = _listing(manifest, dump_file, work)
                    with _whole(conn):
                        target.prove(conn, manifest, restore_load._parents(tables))
                stop = confirm(Checked(database, record.database_name, disaster))
                if stop is not None:
                    return stop, [], None
                live, live_epoch = _live(record, work, disaster=disaster)
                if not migrated:
                    _migrate_forward(conn, database, manifest)
                lines = bound_live.apply(conn, live, manifest, dump_file, work)
                with _whole(conn) as cur:
                    key_check.check_key_opens(conn, manifest)
                    lines += target.make_inert(conn, work / "artifacts").lines()
                    restore_verifier.verify_audit_chain(cur)
                with conn.transaction():
                    render.check_rls_gate(conn)      # privileges and row security as this release has them
            _keep_notes(database, record, lines)
            new = datastore_rebind.bind_above(database, record, above=live_epoch, replaced=True)
            _finish(database)
    return 0, lines, new


def pg_restore_command(database: str) -> str:
    """What the administrator of the database server runs, in the folder `prepare` wrote."""
    return (f"pg_restore --data-only --disable-triggers --single-transaction --exit-on-error "
            f"--use-list={LIST_NAME} --dbname={database} {DUMP_NAME}")
