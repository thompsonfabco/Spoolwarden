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

from ... import config, datastore_mode as dm
from . import event_import
from .conversion_freeze import FreezeRefused
from .conversion_import import _Tx
from .repos import intake_state_c

SEALED_PHASE = 7                                    # sw_meta.migration_run.phase once every source is sealed
SETTINGS_COPY = "config.before-conversion.json"     # in etc: the settings file as it was before the activation
HEAD = "audit.chain_head"                           # seeded: its one row is replaced, not added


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


def _check_seals(run: Any, seals: tuple[dict[str, str], ...]) -> None:
    for item in seals:
        store = Path(item["path"])
        if (item["run_id"], item["cutover_id"]) != (run.run_id, run.cutover_id) or not dm.is_sealed(store) \
                or dm.read_seal(store) != run.cutover_id:
            raise FreezeRefused("seal", f"{store} is not sealed for this run: run `sudo spoolwarden datastore migrate --resume`")


def _release_waiting(cur: Any, run_id: str) -> None:
    """Insert the waiting rows in the order they were made. A row the table holds already stays as it is: the check
    before the seals passed only identical rows and collisions the owner answered with "existing"."""
    from psycopg import sql
    from psycopg.types.json import Jsonb

    kinds: dict[str, set[str]] = {}     # table -> its json columns
    cur.execute("SELECT target_table, payload FROM sw_meta.import_pending WHERE run_id = %s ORDER BY seq", (run_id,))
    for table, payload in cur.fetchall():
        schema, name = table.split(".")
        row = _decode(json.loads(payload))
        if table not in kinds:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s"
                        " AND data_type IN ('json', 'jsonb')", (schema, name))
            kinds[table] = {r[0] for r in cur.fetchall()}
        if table == "audit.event" and row.get("stored_at") is not None:
            event_import._ensure_event_month_partition(cur, row["stored_at"], "sw_backup")
        columns = list(row)
        values = [Jsonb(row[c]) if c in kinds[table] and row[c] is not None else row[c] for c in columns]
        conflict = sql.SQL("ON CONFLICT DO NOTHING")
        if table == HEAD:       # never move the head back
            conflict = sql.SQL("ON CONFLICT (singleton) DO UPDATE SET {} WHERE excluded.last_id >= chain_head.last_id"
                               ).format(sql.SQL(", ").join(
                                   sql.SQL("{0} = excluded.{0}").format(sql.Identifier(c))
                                   for c in columns if c != "singleton"))
        statement = sql.SQL("INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE VALUES ({}) {}").format(
            sql.Identifier(schema, name), sql.SQL(", ").join(map(sql.Identifier, columns)),
            sql.SQL(", ").join(sql.Placeholder() * len(columns)), conflict)
        cur.execute(statement, values)
    cur.execute("DELETE FROM sw_meta.import_pending WHERE run_id = %s", (run_id,))


def _keep_settings_copy() -> dict:
    """The settings the database takes over; the file they came from is kept for a way back."""
    files = config.load_files_raw()
    source = config.paths().etc / "config.json"
    if source.is_file():
        target = config.paths().etc / SETTINGS_COPY
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
            handle.write(source.read_bytes())
            handle.flush()
            os.fsync(handle.fileno())
    return config.split_bootstrap(files)[1]


def commit(owner: Any, run: Any, seals: tuple[dict[str, str], ...]) -> None:
    """Steps 1 and 2. A run that is activated already is left alone; `publish` finishes it."""
    found = owner.execute("SELECT state, phase FROM sw_meta.migration_run WHERE run_id = %s AND cutover_id = %s",
                          (run.run_id, run.cutover_id)).fetchone()
    if found is None:
        raise FreezeRefused("run", "the database has no run with these ids")
    if found[0] == "activated":
        return
    if found[0] not in ("running", "stopped") or found[1] != SEALED_PHASE:
        raise FreezeRefused("run", "the run is not imported, checked and sealed: nothing is activated")
    _check_seals(run, seals)
    state = dm.read_mode()
    if state.mode != dm.MIGRATING or state.record is None:
        raise FreezeRefused("mode", f"activation runs only while the record says {dm.MIGRATING}, not {state.mode}")
    settings = _keep_settings_copy()
    run.set_phase("activate")      # the run file goes before the database commit of a phase
    with owner.transaction(), owner.cursor() as cur:
        _release_waiting(cur, run.run_id)
        intake_state_c.save(_Tx(cur), config.SETTINGS_DOCUMENT, settings)
        cur.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, %s, 1)",
                    (run.cutover_id, state.record.generation + 1))
        cur.execute("UPDATE sw_meta.migration_run SET state = 'activated', updated_at = clock_timestamp()"
                    " WHERE run_id = %s", (run.run_id,))


def publish(owner: Any, run: Any) -> None:
    """Steps 3 and 4: write the record the cutover row calls for. The caller holds the transition lock. Nothing is
    written without the row, for another run's row or over another installation's record."""
    row = owner.execute("SELECT cutover_id, generation, epoch FROM sw_meta.datastore_singleton").fetchone()
    if row is None or str(row[0]).replace("-", "") != run.cutover_id.replace("-", ""):
        raise FreezeRefused("binding", "the database does not hold this run's cutover row: the record is left as it is")
    database, system = owner.execute("SELECT current_database(), system_identifier::text FROM pg_control_system()").fetchone()
    dm.forget_cache()
    with dm.record_lock():
        current = dm.read_mode().record
        if current is not None and current.cutover_id and current.cutover_id != str(row[0]):
            raise FreezeRefused("binding", "the record names another installation: it is left as it is")
        marker = config.paths().etc / config.SPLIT_MARKER
        marker.write_bytes(b"split\n")          # from here on a missing settings row is refused, not defaulted
        if current is not None and current.mode == dm.ENTERPRISE_PG and current.generation == row[1]:
            return
        record = dm.transition(current, dm.ENTERPRISE_PG, database_name=database, system_identifier=system,
                               cutover_id=str(row[0]), epoch=max(row[2], current.epoch if current else 0))
        dm.write_record(replace(record, generation=row[1]))


def activate(handover: Any) -> None:
    """What `conversion_recovery.start` and `resume` call once the sources are sealed."""
    commit(handover.owner, handover.run, handover.seals)
    publish(handover.owner, handover.run)
