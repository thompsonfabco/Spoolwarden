"""Activate a conversion (T07-1, plan DB-01-T07 5.1 steps 1-4).

One transaction puts the waiting rows into their tables, stores the settings, writes the cutover row and marks the run
activated. Its commit is the point of no return. The mode record is written after it and can be written again from the
database at any time (`publish`), so an interruption between the two is finished, never undone."""
from __future__ import annotations

import base64
import json
import os
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ... import __version__, config, datastore_mode as dm, release
from . import event_import
from .conversion_freeze import FreezeRefused
from .conversion_import import REMOVAL, _Tx
from .repos import intake_state_c

SEALED_PHASE = 7                                    # sw_meta.migration_run.phase once every source is sealed
SETTINGS_FILES = ("config.json", "config.xml")      # in etc: copied to <name>.before-conversion.<ext> once committed
# the files' head and the database's: the newest id, the newer chained event and the further prune of the two
HEAD_MERGE = ("ON CONFLICT (singleton) DO UPDATE SET last_id = greatest(chain_head.last_id, excluded.last_id),"
              " chain_id = greatest(chain_head.chain_id, excluded.chain_id), chain_hash = CASE WHEN excluded.chain_id >"
              " chain_head.chain_id THEN excluded.chain_hash ELSE chain_head.chain_hash END, pruned_below ="
              " greatest(chain_head.pruned_below, excluded.pruned_below), pruned_anchor_hash = CASE WHEN"
              " excluded.pruned_below > chain_head.pruned_below THEN excluded.pruned_anchor_hash ELSE"
              " chain_head.pruned_anchor_hash END")
WAITING_BATCH = 16                                  # waiting rows held at once; a print file's chunk is over 1 MiB
HEAD = "audit.chain_head"                           # seeded: its one row is replaced, not added
CONDITION = "audit.condition"                       # one row per key: a later event of the key replaces it


def _decode(value: Any) -> Any:
    """The reverse of the import's encoding of a waiting value."""
    if isinstance(value, dict):
        if set(value) == {"$bytes"}:
            return base64.b64decode(value["$bytes"])
        if set(value) == {"$time"}:
            return datetime.fromisoformat(value["$time"])
        if set(value) == {"$decimal"}:
            return Decimal(value["$decimal"])
        return {k: _decode(v) for k, v in value.items()}
    return [_decode(v) for v in value] if isinstance(value, list) else value


def _check_seals(run: Any, seals: tuple[dict[str, str], ...], recorded: list) -> None:
    key = lambda item: (item["path"], item["run_id"], item["cutover_id"])      # noqa: E731
    if sorted(map(key, seals)) != sorted(map(key, recorded)):
        raise FreezeRefused("seal", "the seals do not match those the run recorded: run "
                                    "`sudo spoolwarden datastore migrate --resume`")
    for item in seals:
        store = Path(item["path"])
        if (item["run_id"], item["cutover_id"]) != (run.run_id, run.cutover_id) or not dm.is_sealed(store) \
                or dm.read_seal(store) != run.cutover_id:
            raise FreezeRefused("seal", f"{store} is not sealed for this run: run `sudo spoolwarden datastore migrate --resume`")


def _waiting(connection: Any, run_id: str, only: str) -> Any:
    """(table, payload) of the waiting rows, read a batch at a time through a cursor the server holds: they are the
    whole Hub's print files and events, and do not fit in memory."""
    with connection.cursor(name="sw_waiting") as rows:
        rows.itersize = WAITING_BATCH
        rows.execute("SELECT target_table, payload FROM sw_meta.import_pending WHERE run_id = %s"
                     " AND starts_with(target_table, %s) ORDER BY seq", (run_id, only))
        yield from rows


def _release_waiting(cur: Any, run_id: str, only: str = "") -> None:
    """Insert the waiting rows in the order they were made. A row the table holds already stays as it is: the check
    before the seals passed only identical rows and collisions the owner answered with "existing"."""
    from psycopg import sql
    from psycopg.types.json import Jsonb

    kinds: dict[str, set[str]] = {}     # table -> its json columns
    months: set[tuple[int, int]] = set()    # event months whose partition is ensured
    # A switch off leaves the event trail shut. It opens with this transaction only: the rolled-back trial of the check
    # and a commit that fails leave it shut. The head's row lock first, as a writer takes it
    cur.execute("SELECT last_id FROM audit.chain_head FOR UPDATE")
    event_import.open_trail(cur.connection)
    for table, payload in _waiting(cur.connection, run_id, only):
        schema, name = table.split(".")
        row = _decode(json.loads(payload))
        if table not in kinds:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s"
                        " AND data_type IN ('json', 'jsonb')", (schema, name))
            kinds[table] = {r[0] for r in cur.fetchall()}
        stored = row.get("stored_at") if table == "audit.event" else None
        if stored is not None and (stored.year, stored.month) not in months:
            event_import._ensure_event_month_partition(cur, stored, event_import._backup_role_name(cur))
            months.add((stored.year, stored.month))
        columns = list(row)
        values = [Jsonb(row[c]) if c in kinds[table] and row[c] is not None else row[c] for c in columns]
        conflict = sql.SQL("ON CONFLICT DO NOTHING")
        if table == HEAD:       # never move the head back
            conflict = sql.SQL(HEAD_MERGE)
        elif table == CONDITION:    # the later event's state wins; under the same number the database's row stays
            moved = [sql.SQL("{0} = excluded.{0}").format(sql.Identifier(c)) for c in columns if c != "key"]
            conflict = sql.SQL("ON CONFLICT (key) DO UPDATE SET {}, raised_by = DEFAULT WHERE condition.event_id <"
                               " excluded.event_id").format(sql.SQL(", ").join(moved))
        statement = sql.SQL("INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE VALUES ({}) {}").format(
            sql.Identifier(schema, name), sql.SQL(", ").join(map(sql.Identifier, columns)),
            sql.SQL(", ").join(sql.Placeholder() * len(columns)), conflict)
        cur.execute(statement, values)
    # cleared by a later event, as the running Hub clears: the files hold no row for it, only the event
    cur.execute("DELETE FROM audit.condition c WHERE EXISTS (SELECT 1 FROM audit.event e WHERE e.condition_key = c.key"
                " AND e.condition_state = 'cleared' AND e.id > c.event_id)")
    cur.execute("SELECT domains->%s FROM sw_meta.migration_run WHERE run_id = %s", (REMOVAL, run_id))
    removed = (cur.fetchone() or [None])[0]
    for record in removed or []:    # what is not in the trail, on the head both trails now share
        event_import.append_pruned(cur, record, set(), event_import._backup_role_name(cur))
    cur.execute("DELETE FROM sw_meta.import_pending WHERE run_id = %s", (run_id,))


def _keep_settings_copy() -> None:
    """The settings files as they were, for a way back. Made only after the commit: before it, a new file in etc would
    count as a changed source. The files are unchanged here, as the Hub has not run since the freeze."""
    for name in SETTINGS_FILES:
        source = config.paths().etc / name
        stem, ext = name.split(".")
        target = source.with_name(f"{stem}.before-conversion.{ext}")
        if not source.is_file() or target.exists():
            continue
        pending = target.with_name(target.name + ".pending")      # a cut-off copy is never taken for the copy
        with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
            handle.write(source.read_bytes())
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(pending, target)


def _identity(owner: Any) -> tuple[str, str]:
    """(database name, cluster identifier): what the record is bound to."""
    database, allowed = owner.execute(
        "SELECT current_database(), has_function_privilege('pg_catalog.pg_control_system()', 'EXECUTE')").fetchone()
    if not allowed:
        raise FreezeRefused("identity", "the database owner may not read the cluster's identifier: grant it EXECUTE on "
                                        "pg_control_system()")
    return database, owner.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0]


def commit(owner: Any, run: Any, seals: tuple[dict[str, str], ...]) -> None:
    """Steps 1 and 2. A run that is activated already is left alone; `publish` finishes it."""
    found = owner.execute("SELECT state, phase, seals FROM sw_meta.migration_run WHERE run_id = %s AND cutover_id = %s",
                          (run.run_id, run.cutover_id)).fetchone()
    if found is None:
        raise FreezeRefused("run", "the database has no run with these ids")
    if found[0] == "activated":
        return
    if found[0] not in ("running", "stopped") or found[1] != SEALED_PHASE:
        raise FreezeRefused("run", "the run is not imported, checked and sealed: nothing is activated")
    _check_seals(run, seals, found[2] or [])
    state = dm.read_mode()
    if state.mode != dm.MIGRATING or state.record is None:
        raise FreezeRefused("mode", f"activation runs only while the record says {dm.MIGRATING}, not {state.mode}")
    _identity(owner)        # what `publish` needs must be readable before the point of no return
    settings = config.split_bootstrap(config.load_files_raw())[1]
    oldest = "%d.%d.%d" % release.parse_version(__version__)        # this release wrote the data
    run.set_phase("activate")      # the run file goes before the database commit of a phase
    with owner.transaction(), owner.cursor() as cur:
        _release_waiting(cur, run.run_id)
        intake_state_c.save(_Tx(cur), config.SETTINGS_DOCUMENT, settings)
        cur.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch, minimum_release)"
                    " VALUES (%s, %s, 1, %s)", (run.cutover_id, state.record.generation + 1, oldest))
        cur.execute("UPDATE sw_meta.migration_run SET state = 'activated', updated_at = clock_timestamp()"
                    " WHERE run_id = %s", (run.run_id,))


def publish(owner: Any, run: Any = None) -> None:
    """Steps 3 and 4: write the record the cutover row calls for. The caller holds the transition lock. Nothing is
    written without the row and its activated run, for another run's row or over another installation's record.
    `run`: None when its file is gone; the database alone then says which run it was."""
    row = owner.execute("SELECT s.cutover_id::text, s.generation, s.epoch FROM sw_meta.datastore_singleton s"
                        " JOIN sw_meta.migration_run r ON r.cutover_id = s.cutover_id WHERE r.state = 'activated'").fetchone()
    if row is None or (run is not None and row[0].replace("-", "") != run.cutover_id.replace("-", "")):
        raise FreezeRefused("binding", "the database does not hold this run's cutover row: the record is left as it is")
    database, system = _identity(owner)
    dm.forget_cache()
    with dm.record_lock():
        current = dm.read_mode().record
        refused = FreezeRefused("binding", "the record names another installation: it is left as it is")
        if current is not None and current.cutover_id and current.cutover_id.replace("-", "") != row[0].replace("-", ""):
            raise refused
        if current is not None and current.mode == dm.ENTERPRISE_PG:
            if (current.database_name, current.system_identifier, current.generation) != (database, system, row[1]):
                raise refused
            return
        _keep_settings_copy()
        marker = config.paths().etc / config.SPLIT_MARKER
        marker.write_bytes(b"split\n")          # from here on a missing settings row is refused, not defaulted
        record = dm.transition(current, dm.ENTERPRISE_PG, database_name=database, system_identifier=system,
                               cutover_id=run.cutover_id if run is not None else row[0],
                               epoch=max(row[2], current.epoch if current else 0))
        dm.write_record(replace(record, generation=row[1]))


def activate(handover: Any) -> None:
    """What `conversion_recovery.start` and `resume` call once the sources are sealed."""
    commit(handover.owner, handover.run, handover.seals)
    publish(handover.owner, handover.run)
