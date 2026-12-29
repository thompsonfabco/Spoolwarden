"""`spoolwarden datastore rebind`: root's confirmed way from RECOVERY_REQUIRED back to ENTERPRISE_PG.

`inspect` reads and checks; `rebind` checks again and calls `bind_above`, which raises the database's epoch above
its own and the record's and writes the record. A restore that swapped a database in calls `bind_above` itself. No
epoch is taken from a caller."""
from __future__ import annotations

import os
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from typing import Any

import defusedxml.ElementTree as DET

from ... import __version__, datastore_mode as dm, release, safe_fs
from ..auth import helper_client
from . import conninfo, datastore_copy, migrate

_DATABASE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}")    # what may be written into database.xml
_VERIFY_ACTION = "run `sudo spoolwarden datastore verify` and check which database database.xml names"    # wrong target


@dataclass(frozen=True)
class Binding:
    """What `inspect` found; the owner confirms this."""

    record: dm.Record        # the RECOVERY_REQUIRED record
    database_name: str       # the database to bind
    configured_name: str     # the database database.xml names now
    epoch: int               # the database's epoch
    generation: int          # the cutover row's generation, which the record takes
    server: str              # the host (remote) or socket folder (local) database.xml names
    port: int                # the port database.xml names


def _refuse(detail: str, *, reason: str = "identity_mismatch", action: str = _VERIFY_ACTION) -> dm.DatastoreRefused:
    return dm.DatastoreRefused(reason, detail, action=action)


def _record(database_name: str) -> dm.Record:
    """The record to re-bind to `database_name` ("" for the one database.xml names): a RECOVERY_REQUIRED one, or an
    ENTERPRISE_PG one that names another database (renamed; the caller checks cluster and cutover id on it)."""
    state = dm.read_mode()
    renamed = (state.mode == dm.ENTERPRISE_PG and state.record is not None
               and (database_name or conninfo.load_config().dbname) != state.record.database_name)
    if state.mode == dm.ENTERPRISE_PG and not renamed:
        datastore_copy.mark_stale_root()    # the Hub may not have reported it yet
        state = dm.read_mode()
    record = state.record
    if record is None or not (renamed or state.mode == dm.RECOVERY_REQUIRED):
        raise _refuse(f"the record says {state.mode}", reason="recovery_required",
                      action="only a RECOVERY_REQUIRED record is re-bound; nothing was changed")
    if record.reason == dm.RESTORE_INTERRUPTED:
        raise _refuse("a database restore is unfinished", reason=record.reason, action=dm.action_text(record.reason))
    if record.reason == "migration_interrupted":
        raise _refuse("a conversion stopped", reason="migration_interrupted",
                      action=state.action)
    if not (record.cutover_id and record.system_identifier and record.database_name):
        raise _refuse("the record holds no database binding to check against", reason="recovery_required",
                      action="this record cannot be re-bound; restore the Hub from a backup")
    return record


def _connect(database_name: str) -> Any:
    """The database owner's connection to `database_name`, on the cluster database.xml names."""
    import psycopg

    cfg = replace(conninfo.load_config(), dbname=database_name)
    return psycopg.connect(**conninfo.build_conninfo_params(cfg, "owner"), **dm.PROBE_KEEPALIVES)


def _read(cursor: Any) -> tuple[str, str, int, int]:
    """(system identifier, cutover id, generation, epoch) of the database behind `cursor`, which must be one the
    record can be bound to: on a primary, with one cutover row, and not needing a newer release."""
    cursor.execute("SELECT pg_catalog.pg_is_in_recovery(), "
                   "pg_catalog.has_function_privilege('pg_catalog.pg_control_system()', 'EXECUTE')")
    standby, may_read = cursor.fetchone()
    if standby:
        raise _refuse("the server is a standby", action="promote the server, then run this again")
    if not may_read:
        raise _refuse("the cluster identifier cannot be read",
                      action="grant the database owner EXECUTE on pg_control_system(), then run this again")
    cursor.execute("SELECT system_identifier::text FROM pg_catalog.pg_control_system()")
    system = cursor.fetchone()[0]
    cursor.execute("SELECT cutover_id, generation, epoch FROM sw_meta.datastore_singleton LIMIT 2")
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise _refuse("the database holds no cutover row")
    cutover, generation, epoch = rows[0]
    minimum = migrate.read_minimum_release(cursor)
    if minimum and release.parse_version(minimum) > release.parse_version(__version__):
        raise _refuse(f"the database needs release {minimum} or newer",
                      action=f"install release {minimum} or newer, then run this again")
    return system, cutover, generation, epoch


def _same_dataset(cutover: str, record: dm.Record) -> None:
    if cutover != record.cutover_id:
        raise _refuse("the database does not hold this installation's cutover row")


def _same_cluster(system: str, record: dm.Record) -> None:
    if system != record.system_identifier:
        raise _refuse("another PostgreSQL cluster")


def _renamed_away(cursor: Any, database_name: str, record: dm.Record) -> None:
    """A healthy ENTERPRISE_PG record moves to another name only when its own name is gone from the cluster: while a
    database still has it, the other one is a copy (the same cluster identifier and cutover id), not a rename."""
    if record.mode != dm.ENTERPRISE_PG or database_name == record.database_name:
        return
    cursor.execute("SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s", (record.database_name,))
    if cursor.fetchone() is not None:
        raise _refuse(f"the database {record.database_name} still exists, so {database_name} is a copy of it")


def inspect(database_name: str = "") -> Binding:
    """Check the database `datastore rebind` would bind (database.xml's, or `database_name`). The database is not
    changed; a stale ENTERPRISE_PG record is first recorded as such. Under another name than the record's, only a
    database with the record's cluster and cutover id gets further."""
    helper_client.require_root("re-binding the database")
    if database_name and not _DATABASE_NAME.fullmatch(database_name):
        raise _refuse("not a database name", action="give the name of the database to bind")
    record = _record(database_name)
    cfg = conninfo.load_config()
    configured = cfg.dbname
    name = database_name or configured
    with _connect(name) as conn, conn.cursor() as cur:
        system, cutover, generation, epoch = _read(cur)
        _renamed_away(cur, name, record)
    _same_cluster(system, record)
    _same_dataset(cutover, record)
    server = cfg.host or cfg.hostaddr if cfg.mode == "remote" else cfg.socket_dir
    return Binding(record, name, configured, epoch, generation, server, cfg.port)


def _write_database_name(name: str) -> None:
    """Name `name` in database.xml, keeping the file's owner and rights."""
    path = conninfo.database_xml_path()
    root = DET.fromstring(path.read_bytes())
    root.find("server").set("dbname", name)
    before = os.stat(path)
    fd, pending = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n")
            handle.flush()
            os.fchown(handle.fileno(), before.st_uid, before.st_gid)
            os.fchmod(handle.fileno(), before.st_mode & 0o7777)
            os.fsync(handle.fileno())
        os.replace(pending, path)
    finally:
        if os.path.exists(pending):
            os.unlink(pending)
    safe_fs.fsync_dir(path.parent)


def bind_above(database_name: str, expected: dm.Record, *, same_cluster: bool = False,
               confirmed: tuple[int, int] | None = None, hold: bool = False, above: int = 0,
               mark: Any = None, replaced: bool = False) -> dm.Record:
    """Bind `database_name` as the dataset of the record `expected`: raise its epoch above the higher of its own and
    the record's, then write ENTERPRISE_PG with the row's generation and this cluster's system identifier; with `hold`
    (a restore) the record stays RECOVERY_REQUIRED instead, for the restore to release. A restore also gives `above`,
    the epoch of the database it keeps, and `mark` (restore/marks.Mark), set on the database in the transaction that raises its epoch.
    `replaced`: the database is a loaded backup that takes the record's place (remote_restore), not a renamed one, so the
    record's own database may still exist.

    The database may be older than the record (a restored or promoted copy). The caller holds the transition lock and
    has established that this database is the intended one; here only the cutover id must match the record's (and,
    with `same_cluster`, the system identifier). `confirmed` is the (epoch, generation) the owner was shown: a database
    that no longer has both is refused unchanged. The database is committed before the record is written, so a failure
    in between leaves the old record and the call can be repeated."""
    helper_client.require_root("re-binding the database")
    changed = _refuse("the record changed meanwhile", reason="recovery_required",
                      action="nothing was re-bound; run the command again")
    if expected.mode not in (dm.ENTERPRISE_PG, dm.RECOVERY_REQUIRED) or expected.reason == "migration_interrupted":
        raise _refuse(f"the record says {expected.mode}", reason="recovery_required",
                      action="only a bound installation's record is re-bound; nothing was changed")
    if dm.read_mode().record != expected:
        raise changed
    with _connect(database_name) as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '2s'")
        system, cutover, generation, found = _read(cur)
        _same_dataset(cutover, expected)
        if not replaced:
            _renamed_away(cur, database_name, expected)
        if confirmed is not None and (found, generation) != confirmed:
            raise _refuse("the database changed since it was confirmed",
                          action="nothing was re-bound; run `sudo spoolwarden datastore rebind` again")
        if same_cluster:
            _same_cluster(system, expected)
        # The function only adds one, so it is called once for every step up to the new epoch.
        cur.execute("SELECT max(sw_meta.raise_datastore_epoch()) FROM pg_catalog.generate_series(1, %s)",
                    (max(max(expected.epoch, above) - found, 0) + 1,))
        epoch = cur.fetchone()[0]
        if mark is not None:
            from .restore import marks

            cur.execute(marks.statement(database_name, mark))
    if database_name != conninfo.load_config().dbname:
        _write_database_name(database_name)
    with dm.record_lock():
        if dm.read_mode().record != expected:
            raise changed
        kept = ({"reason": dm.RESTORE_INTERRUPTED, "earlier_mode": expected.earlier_mode or dm.ENTERPRISE_PG}
                if hold else {})    # a restore binds, and releases the mode itself
        new = replace(dm.transition(expected, dm.RECOVERY_REQUIRED if hold else dm.ENTERPRISE_PG,
                                    database_name=database_name, epoch=epoch, system_identifier=system, **kept),
                      generation=generation)
        dm.write_record(new)
    return new


def rebind(seen: Binding) -> dm.Record:
    """Bind the database the owner confirmed: on the record's own cluster, with the epoch and generation shown. The
    caller holds the transition lock."""
    helper_client.require_root("re-binding the database")
    if _record(seen.database_name) != seen.record:
        raise _refuse("the record changed meanwhile", reason="recovery_required",
                      action="nothing was re-bound; run `sudo spoolwarden datastore rebind` again")
    return bind_above(seen.database_name, seen.record, same_cluster=True, confirmed=(seen.epoch, seen.generation))
