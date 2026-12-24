"""The import of a conversion (T06-4, T06 plan 5.1 phase 5): the frozen source into the target tables, with a journal.

Every call takes an `sw_owner` connection in autocommit and makes its own transactions. The source is only read. One
adapter is one domain and one transaction: its rows and its journal entry are committed together, so an interrupted
import either has a domain whole or not at all. Only the helper's role may write `ops.sealed_secret`, so secrets
go through a second connection, after the journal holds their keys; writing one again is harmless. Rows for tables the running Enterprise also writes (`audit`,
`production`) and rows of seeded control tables are not put there; they wait in `sw_meta.import_pending` for the
activation. `drop` removes everything a run put in and leaves the tables as they were."""
from __future__ import annotations

import base64
import hashlib
import json
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from ... import datastore_mode as dm, datastore_status
from ...import_adapters import core
from ...import_adapters.events import names_database_head
from ...inventory import import_rows
from . import import_registry
from .inventory_repo import selection

STAGED_SCHEMAS = ("audit", "production")    # the running Enterprise's records: staged, never inserted before activation
PHASE_IMPORT = 5                            # sw_meta.migration_run.phase while rows are imported
SEQUENCES = "_sequences"                    # journal entry: the counters as they were before this run moved them
SECRETS = "_secrets"                        # journal entry: [store, key, domain] of every secret written or about to be
DROPPING = "_dropping"                      # journal entry: a drop has begun, so the run cannot be continued
SECRET_TABLE = "ops.sealed_secret"          # written by the helper's role only
REPORT = "_report"                          # journal entry: the collisions of the last check (conversion_validate)
IDENTITY_TABLE = "ops.inventory_selection"  # holds the identity an imported inventory keeps (I05)
ACTOR = "conversion"                        # updated_by of an imported secret
SNAPSHOT_MANIFEST = "snapshot.xml"          # conversion_freeze's list of the copies, beside the source folders


REMOVAL = "event_removal"       # the run's journal key of what the activation records as removed by the file store


class ImportStopped(Exception):
    """The import cannot go on; what is committed stays for `drop`. The text names no stored value. `done` is what the
    call had done and refused when it stopped."""
    done: "Imported | None" = None       # set by import_all


@dataclass
class Imported:
    """What one call did."""
    rows: dict[str, int] = field(default_factory=dict)      # domain -> rows imported or staged
    refused: list[core.Refused] = field(default_factory=list)   # records left out, for the report
    pruned: list[int] = field(default_factory=list)         # event ids below the retention anchor, not imported
    holes: list[str] = field(default_factory=list)          # recorded gaps of the event trail, to tell the owner


@dataclass(frozen=True)
class Run:
    run_id: str         # the run
    cutover_id: str     # reserved for its activation
    phase: int          # 1..7
    domains: dict       # the journal


def journalled_pruned(connection: Any, run_id: str) -> list[int]:
    """The event ids the run's journal lists as removed by retention, for a resume that imports nothing."""
    row = connection.execute("SELECT domains FROM sw_meta.migration_run WHERE run_id = %s", (run_id,)).fetchone()
    return [] if row is None else [i for d in row[0].values() if isinstance(d, dict) for i in d.get("pruned", ())]


def _direct_tables(adapters) -> list[str]:
    """The tables rows are inserted into, in import order."""
    control = {t for a in adapters for t in a.control}
    return list(dict.fromkeys(t for a in adapters for t in a.tables
                              if t not in control and t.split(".")[0] not in STAGED_SCHEMAS))


def _identifier(table: str):
    from psycopg import sql

    return sql.Identifier(*table.split("."))


def current_run(connection: Any) -> Run | None:
    """The run that is neither activated nor abandoned."""
    row = connection.execute("SELECT run_id, cutover_id, phase, domains FROM sw_meta.migration_run"
                             " WHERE state IN ('running', 'stopped')").fetchone()
    return None if row is None else Run(*row)


def open_run(connection: Any, run_id: str, cutover_id: str, adapters=import_registry.ADAPTERS) -> None:
    """Start a run. Refused while another is open or a table the import fills holds a row: `drop` empties those tables,
    so nothing that was there before may be in them."""
    from psycopg import sql

    with connection.transaction():
        if current_run(connection) is not None:
            raise ImportStopped("an earlier run is not finished")
        for table in _direct_tables(adapters):
            if table in import_registry.SHARED_TABLES:
                continue
            query = sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(_identifier(table))
            if connection.execute(query).fetchone()[0]:
                raise ImportStopped(f"{table} already holds rows")
        connection.execute("INSERT INTO sw_meta.migration_run (run_id, cutover_id) VALUES (%s, %s)",
                           (run_id, cutover_id))


def set_phase(connection: Any, run_id: str, phase: int) -> None:
    with connection.transaction():
        connection.execute("UPDATE sw_meta.migration_run SET phase = %s, updated_at = clock_timestamp()"
                           " WHERE run_id = %s", (phase, run_id))


def _note(connection: Any, run_id: str, domain: str, entry: dict) -> None:
    from psycopg.types.json import Jsonb

    connection.execute("UPDATE sw_meta.migration_run SET domains = domains || %s, updated_at = clock_timestamp()"
                       " WHERE run_id = %s", (Jsonb({domain: entry}), run_id))


def condition_is_settled(connection: Any, row: core.Row) -> bool:
    """A raised condition of an event the database's chain head already covers. Turning Enterprise on copied it, and
    since then the running Hub raises and clears conditions in the database only: the file's record is the old one, so
    it is neither imported nor compared (F120)."""
    head = connection.execute("SELECT last_id FROM audit.chain_head").fetchone()
    return head is not None and int(row.values["event_id"]) <= head[0]


def _encode(value: Any) -> Any:
    """A staged value as JSON; bytes, times and decimals are tagged so that activation gets them back."""
    if isinstance(value, bytes):
        return {"$bytes": base64.b64encode(value).decode("ascii")}
    if isinstance(value, datetime):
        return {"$time": value.isoformat()}
    if isinstance(value, Decimal):
        return {"$decimal": str(value)}
    if isinstance(value, dict):
        return {k: _encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    return value


def _canonical(value: Any) -> str:
    return json.dumps(_encode(value), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class _Sink:
    """Where one domain's rows go, inside that domain's transaction."""

    def __init__(self, connection: Any, run_id: str, adapter: core.Adapter, done: Imported) -> None:
        self.connection = connection    # the owner connection
        self.run_id = run_id            # the open run
        self.adapter = adapter          # whose rows these are
        self.done = done                # the call's report
        self.count = 0                  # rows written or staged
        self.tables: list[str] = []     # tables inserted into
        self.shared: list[list] = []    # [table, {key column: value}] of rows in shared tables
        self.identities: list[list] = []    # [selection key, the columns before or None for a new row]
        self._json: dict[str, set] = {}     # table -> its json columns

    def __call__(self, row: core.Row) -> None:
        if row.table == "audit.event" and not self._event_is_missing(row):
            return
        if row.table == "audit.condition" and condition_is_settled(self.connection, row):
            return
        if row.table == "inventory.save_intent":    # of this installation, as the running Hub files its new saves
            row = core.Row(row.table, row.key, {"installation": current_run(self.connection).cutover_id, **row.values})
        if row.table == IDENTITY_TABLE and "imported_identity" in row.values:
            self._keep_identity(row)
        elif row.table in self.adapter.control or row.table.split(".")[0] in STAGED_SCHEMAS:
            self._stage(row)
        elif core.SECRET_COLUMN in row.values:
            pass        # written before this transaction, by the helper (_seal)
        else:
            self._insert(row)
        self.count += 1

    def _keep_identity(self, row: core.Row) -> None:
        """Through the store's own write, which binds the identity to the row's generation (`imported_generation`)."""
        key = row.values["selection_key"]
        with self.connection.cursor() as cur:
            cur.execute("SELECT imported_identity, imported_generation FROM ops.inventory_selection"
                        " WHERE selection_key = %s", (key,))
            before = cur.fetchone()
            selection.keep_imported(_Tx(cur), key, row.values["imported_identity"])
        self.identities.append([key, None if before is None else list(before)])

    def _event_is_missing(self, row: core.Row) -> bool:
        """Turning Enterprise on already copied the file events up to the chain head: only later ones are staged."""
        ident = int(row.values["id"])
        head = self.connection.execute("SELECT last_id FROM audit.chain_head").fetchone()
        if head is None or ident > head[0]:
            return True
        if self.connection.execute("SELECT 1 FROM audit.event WHERE id = %s", (ident,)).fetchone():
            return False
        anchor = self.connection.execute("SELECT coalesce(max(below_id), 0) FROM audit.prune_log").fetchone()[0]
        if ident <= anchor:     # below_id is the last id that retention removed
            self.done.pruned.append(ident)
        # above it: the validation's records name it as in the event files and not taken
        return False

    def _stage(self, row: core.Row) -> None:
        payload = _canonical(row.values)
        seq = self.connection.execute("SELECT coalesce(max(seq), 0) + 1 FROM sw_meta.import_pending"
                                      " WHERE run_id = %s", (self.run_id,)).fetchone()[0]
        self.connection.execute(
            "INSERT INTO sw_meta.import_pending (run_id, target_table, source_key, seq, payload, digest)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            (self.run_id, row.table, _canonical(row.key), seq, payload, hashlib.sha256(payload.encode()).hexdigest()))

    def _insert(self, row: core.Row) -> None:
        from psycopg import sql
        from psycopg.types.json import Jsonb

        if row.table not in self._json:
            found = self.connection.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s"
                " AND data_type IN ('json', 'jsonb')", row.table.split(".")).fetchall()
            self._json[row.table] = {r[0] for r in found}
        columns = list(row.values)
        values = [Jsonb(row.values[c]) if c in self._json[row.table] and row.values[c] is not None else row.values[c]
                  for c in columns]
        self.connection.execute(
            sql.SQL("INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE VALUES ({})").format(
                _identifier(row.table), sql.SQL(", ").join(map(sql.Identifier, columns)),
                sql.SQL(", ").join(sql.Placeholder() * len(columns))), values)
        if row.table not in self.tables:
            self.tables.append(row.table)
        if row.table in import_registry.SHARED_TABLES:
            self.shared.append([row.table, {c: row.values[c] for c in self._key_columns(row.table)}])

    def _key_columns(self, table: str) -> list[str]:
        found = self.connection.execute(
            "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)"
            " WHERE i.indrelid = %s::regclass AND i.indisprimary", (table,)).fetchall()
        return [r[0] for r in found]


@dataclass(frozen=True)
class _Tx:
    cur: Any    # what the store's repositories take


def _domain(adapter: core.Adapter) -> str:
    return " ".join(adapter.codes)


def _seal(connection, helper, run_id: str, source, adapter) -> None:
    """Write the domain's secrets: their keys are journalled first, so that `drop` finds them whatever happens next."""
    from .repos import forms

    secrets: list[core.Row] = []
    result = core.run(adapter, source, lambda row: secrets.append(row) if core.SECRET_COLUMN in row.values else None)
    if not secrets or any(r.stops for r in result.refused):
        return          # nothing to write; a stopping refusal is raised by the import itself
    if helper is None:
        raise ImportStopped("secrets can be written only by the helper's role")
    keys = current_run(connection).domains.get(SECRETS, [])
    owners = {(store, name): domain for store, name, domain in keys}
    mine, seen = _domain(adapter), set()
    for row in secrets:
        key = [row.values["store"], row.values["key"]]
        if tuple(key) in seen or owners.get(tuple(key), mine) != mine:
            raise ImportStopped(f"store {key[0]} has two secrets under one key")
        seen.add(tuple(key))
        if tuple(key) in owners:
            continue
        with helper.transaction():
            if helper.execute("SELECT 1 FROM ops.sealed_secret WHERE store = %s AND key = %s", key).fetchone():
                raise ImportStopped(f"a secret of store {key[0]} is in the database already")
        keys.append([*key, mine])
    with connection.transaction():
        _note(connection, run_id, SECRETS, keys)
    with helper.transaction(), helper.cursor() as cur:
        for row in secrets:
            forms.Sealed(row.values["store"]).put(_Tx(cur), row.values["key"], row.values[core.SECRET_COLUMN],
                                                  actor=ACTOR)


def _import_domain(connection, helper, run_id, source, adapter, journal, done: Imported) -> None:
    name = _domain(adapter)
    if name in journal:     # done before the interruption: the source must still say the same
        again = core.run(adapter, source, lambda row: None)
        if again.digest != journal[name]["source"]:
            raise ImportStopped(f"the source of {name} changed since it was imported")
        done.rows[name] = journal[name]["rows"]
        done.refused.extend(again.refused)
        done.pruned.extend(journal[name]["pruned"])
        return
    if SECRET_TABLE in adapter.tables:
        _seal(connection, helper, run_id, source, adapter)
    with connection.transaction():
        sink = _Sink(connection, run_id, adapter, done)
        pruned = len(done.pruned)
        result = core.run(adapter, source, sink)
        stopping = [r for r in result.refused if r.stops]
        if stopping:
            done.refused.extend(result.refused)
            raise ImportStopped(f"{stopping[0].place}: {stopping[0].reason}")
        _note(connection, run_id, name,
              {"rows": sink.count, "source": result.digest, "tables": sink.tables, "shared": sink.shared,
               "identities": sink.identities, "pruned": done.pruned[pruned:]})
    done.rows[name] = sink.count
    done.refused.extend(result.refused)


def _serial_columns(connection, table: str):
    """(column, sequence) of the table's columns that draw from a sequence."""
    schema, name = table.split(".")
    found = connection.execute(
        "SELECT column_name, pg_get_serial_sequence(%s, column_name) FROM information_schema.columns"
        " WHERE table_schema = %s AND table_name = %s", (table, schema, name)).fetchall()
    return [(column, sequence) for column, sequence in found if sequence]


def _advance(connection, run_id: str, source: core.Source, tables: Sequence[str]) -> None:
    """Move the counters past every imported id, and past ids the source used and deleted. The old positions are
    committed first: `setval` is never rolled back, and `drop` puts them back."""
    from psycopg import sql

    used = import_rows.sequences(source)
    found = [(table, column, sequence) for table in tables for column, sequence in _serial_columns(connection, table)]
    with connection.transaction():
        before = dict(current_run(connection).domains.get(SEQUENCES, {}))
        for _table, _column, sequence in found:
            before.setdefault(sequence, list(connection.execute(
                sql.SQL("SELECT last_value, is_called FROM {}").format(sql.SQL(sequence))).fetchone()))
        _note(connection, run_id, SEQUENCES, before)
    for table, column, sequence in found:
        top = connection.execute(sql.SQL("SELECT coalesce(max({}), 0) FROM {}").format(
            sql.Identifier(column), _identifier(table))).fetchone()[0]
        top = max(int(top), used.get(table, 0))
        if top:
            connection.execute("SELECT setval(%s, %s)", (sequence, top))


def import_all(connection: Any, helper: Any, run_id: str, source: core.Source, adapters=import_registry.ADAPTERS,
               progress: Callable[[int, int], None] | None = None) -> Imported:
    """Import every domain the journal does not have yet. `helper`: an autocommit connection as the helper's role. Call it again after an interruption. ImportStopped or a
    database error leaves the run open; SourceChanged means nothing of it can be used (`drop` it). `progress` is told
    how many of the adapters are through, each after its domain is committed."""
    run = current_run(connection)
    if run is None or run.run_id != run_id:
        raise ImportStopped("there is no open run with this id")
    if DROPPING in run.domains:
        raise ImportStopped("the run is being dropped: finish dropping it")
    set_phase(connection, run_id, PHASE_IMPORT)
    done = Imported()
    try:
        with core.unchanged(source):
            if progress:
                progress(0, len(adapters))
            for count, adapter in enumerate(adapters, 1):
                _import_domain(connection, helper, run_id, source, adapter, run.domains, done)
                if progress:
                    progress(count, len(adapters))
            _advance(connection, run_id, source, _direct_tables(adapters))
            done.refused = [r for r in done.refused if not names_database_head(connection, source, r)]
    except ImportStopped as e:
        e.done = done
        raise
    return done


def _record_hashes(connection, run_id: str, source: core.Source) -> None:
    """Keep the digests of the snapshot's manifest in the run."""
    from psycopg.types.json import Jsonb

    try:
        root = ET.parse(source.state.parent / SNAPSHOT_MANIFEST).getroot()
    except (OSError, ET.ParseError) as e:
        raise ImportStopped(f"the snapshot's manifest cannot be read ({type(e).__name__})") from None
    hashes = {e.get("name"): e.get("sha256") for tag in ("entry", "database") for e in root.findall(tag)
              if e.get("sha256")}
    with connection.transaction():
        connection.execute("UPDATE sw_meta.migration_run SET source_hashes = %s, hashes_complete = true,"
                           " updated_at = clock_timestamp() WHERE run_id = %s", (Jsonb(hashes), run_id))


def import_frozen(connection: Any, helper: Any, run: Any, adapters=import_registry.ADAPTERS) -> Imported:
    """The import inside `conversion_freeze.conversion(...)`: `run` is what it yields, the lock is held. Only a split
    installation is converted; the run file is written before the database says the phase."""
    if run.earlier != dm.LEGACY_SPLIT:
        raise ImportStopped(f"only a split installation is converted, not {run.earlier}")
    if not run.hashes_complete:
        raise ImportStopped("the snapshot is not complete")
    run.set_phase("import")
    found = current_run(connection)
    if found is None:
        open_run(connection, run.run_id, run.cutover_id, adapters)
    elif found.run_id != run.run_id:
        raise ImportStopped("an earlier run is not finished")
    _record_hashes(connection, run.run_id, run.source)
    def progress(done: int, total: int) -> None:
        datastore_status.publish("import", run=run.run_id, done=done, total=total, record=getattr(run, "record", None))

    return import_all(connection, helper, run.run_id, run.source, adapters, progress=progress)


def drop(connection: Any, helper: Any, run_id: str) -> None:
    """Remove everything the run put into the database, put the counters back and close the run as abandoned. The
    secrets go first, by the helper; the rest is one transaction. Nothing to do for a run that is already closed."""
    from psycopg import sql

    run = current_run(connection)
    if run is None or run.run_id != run_id:
        return
    secrets = run.domains.get(SECRETS, [])
    if secrets and helper is None:
        raise ImportStopped("secrets can be removed only by the helper's role")
    with connection.transaction():     # committed before anything goes: a resume would skip finished domains
        _note(connection, run_id, DROPPING, {})
    if secrets:
        with helper.transaction():
            for store, name, _domain_name in secrets:
                helper.execute("DELETE FROM ops.sealed_secret WHERE store = %s AND key = %s", (store, name))
    with connection.transaction():
        entries = [(name, entry) for name, entry in run.domains.items() if name not in (SEQUENCES, SECRETS, REPORT, REMOVAL, DROPPING)]
        for _name, entry in reversed(entries):
            for table, key in entry["shared"]:
                where = sql.SQL(" AND ").join(sql.SQL("{} = %s").format(sql.Identifier(c)) for c in key)
                connection.execute(sql.SQL("DELETE FROM {} WHERE {}").format(_identifier(table), where),
                                   list(key.values()))
        for _name, entry in entries:
            for key, before in entry["identities"]:
                if before is None:
                    connection.execute("DELETE FROM ops.inventory_selection WHERE selection_key = %s", (key,))
                else:
                    connection.execute("UPDATE ops.inventory_selection SET imported_identity = %s,"
                                       " imported_generation = %s WHERE selection_key = %s", (*before, key))
        tables = dict.fromkeys(t for _name, entry in entries for t in entry["tables"]
                               if t not in import_registry.SHARED_TABLES)
        for table in reversed(list(tables)):     # children before parents
            connection.execute(sql.SQL("DELETE FROM {}").format(_identifier(table)))
        for sequence, (value, called) in run.domains.get(SEQUENCES, {}).items():
            connection.execute("SELECT setval(%s, %s, %s)", (sequence, value, called))
        connection.execute("DELETE FROM sw_meta.import_pending WHERE run_id = %s", (run_id,))
        connection.execute("UPDATE sw_meta.migration_run SET state = 'abandoned', domains = '{}',"
                           " updated_at = clock_timestamp() WHERE run_id = %s", (run_id,))
