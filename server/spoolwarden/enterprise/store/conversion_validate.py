"""Check an import before anything is sealed (T06-5, T06 plan 5.1 phase 6 and 5.2).

The frozen source is read again and every record is looked up where the import put it: the target table, or
`sw_meta.import_pending` for what waits for the activation. PostgreSQL does the comparison, so a value is compared as
the column's own type. Nothing is changed but the revision and the list of the collisions in the run, which a choice is
bound to. The source is only read."""
from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from ...import_adapters import core
from ...import_adapters.events import names_database_head
from ...inventory import import_rows
from . import conversion_import as ci
from . import import_registry

PHASE_VALIDATE = 6                          # sw_meta.migration_run.phase while the import is checked
ACTIVATION_OWNS = ("audit.chain_head",)     # the activation sets these itself; a different row is not a collision
CHOICES = ("existing", "source")            # what `resolve` may keep


class ChoiceRefused(Exception):
    """The collision choice does not fit the report or the table."""


@dataclass(frozen=True)
class Finding:
    store: str          # the adapter's store codes
    table: str          # where the record belongs
    key: str            # the record's key in the source, as canonical JSON
    kind: str           # missing, differs, extra, collision, reference, sequence, chain or refused
    source: str = ""    # digest of the source's row
    target: str = ""    # digest of the database's row


@dataclass
class Report:
    revision: int = 0                                       # of this reading; `resolve` names it
    findings: list[Finding] = field(default_factory=list)     # what does not match
    left_out: list[Finding] = field(default_factory=list)     # records an adapter refuses that the owner accepted
    holes: list[str] = field(default_factory=list)            # recorded gaps of the trail, to tell the owner
    way_on: str = ""                                          # why the trail does not verify and what helps

    @property
    def ok(self) -> bool:
        return not self.findings


def refusal_line(refused: core.Refused) -> str:
    """How a record an adapter refuses is shown to the owner, who accepts it by this line (`run.accepted`)."""
    return f"{refused.code} {refused.place}: {refused.reason}"


def line_digest(line: str) -> str:
    """What the run keeps of an accepted line."""
    return hashlib.sha256(line.encode("utf-8", "surrogatepass")).hexdigest()


def _digest(values: Any) -> str:
    return hashlib.sha256(ci._canonical(values).encode("utf-8")).hexdigest()


class _Tables:
    """What the database says about the tables, read once per table."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection        # the owner connection
        self._types: dict[str, dict] = {}   # table -> {column: data type}
        self._keys: dict[str, list] = {}    # table -> primary key columns
        self._links: dict[str, list] = {}   # table -> [(columns, parent table, parent columns)]

    def types(self, table: str) -> dict:
        if table not in self._types:
            found = self.connection.execute(
                "SELECT a.attname, format_type(a.atttypid, NULL) FROM pg_attribute a"
                " WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped", (table,)).fetchall()
            self._types[table] = dict(found)
        return self._types[table]

    def key(self, table: str) -> list:
        if table not in self._keys:
            found = self.connection.execute(
                "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid"
                " AND a.attnum = ANY(i.indkey) WHERE i.indrelid = %s::regclass AND i.indisprimary", (table,)).fetchall()
            self._keys[table] = [r[0] for r in found]
        return self._keys[table]

    def links(self, table: str) -> list:
        if table not in self._links:
            found = self.connection.execute(
                "SELECT (SELECT array_agg(a.attname ORDER BY k.n) FROM unnest(c.conkey) WITH ORDINALITY k(num, n)"
                "          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num),"
                "       s.nspname || '.' || p.relname,"
                "       (SELECT array_agg(a.attname ORDER BY k.n) FROM unnest(c.confkey) WITH ORDINALITY k(num, n)"
                "          JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.num)"
                " FROM pg_constraint c JOIN pg_class p ON p.oid = c.confrelid"
                " JOIN pg_namespace s ON s.oid = p.relnamespace"
                " WHERE c.contype = 'f' AND c.conrelid = %s::regclass", (table,)).fetchall()
            self._links[table] = [(tuple(a), parent, tuple(b)) for a, parent, b in found]
        return self._links[table]

    def has(self, table: str, values: dict, columns) -> bool:
        """Whether a row holds exactly `values` in `columns`. `=` wherever a value is not NULL, so that the key's index
        finds the row."""
        from psycopg import sql
        from psycopg.types.json import Jsonb

        types = self.types(table)
        tests, parameters = [], []
        for column in columns:
            name, value = sql.Identifier(column), values[column]
            if value is None:
                tests.append(sql.SQL("{} IS NULL").format(name))
                continue
            if types.get(column) in ("json", "jsonb"):
                tests.append(sql.SQL("{}::jsonb = %s").format(name))
                value = Jsonb(value)
            elif types.get(column, "").endswith("[]"):
                # psycopg types a list by its values (smallint[] for a bigint[] column), so the column's type is named
                tests.append(sql.SQL("{} = %s::{}").format(name, sql.SQL(types[column])))
            else:
                tests.append(sql.SQL("{} = %s").format(name))
            parameters.append(value)
        query = sql.SQL("SELECT EXISTS (SELECT 1 FROM {} WHERE {})").format(ci._identifier(table),
                                                                           sql.SQL(" AND ").join(tests))
        return self.connection.execute(query, parameters).fetchone()[0]

    def row(self, table: str, values: dict) -> dict | None:
        """The database's row with the primary key of `values`, in the columns of `values`."""
        from psycopg import sql

        key = self.key(table)
        if not key or any(c not in values for c in key):
            return None
        query = sql.SQL("SELECT {} FROM {} WHERE {}").format(
            sql.SQL(", ").join(map(sql.Identifier, values)), ci._identifier(table),
            sql.SQL(" AND ").join(sql.SQL("{} = %s").format(sql.Identifier(c)) for c in key))
        found = self.connection.execute(query, [values[c] for c in key]).fetchone()
        return None if found is None else dict(zip(values, found))


class _Check:
    """One reading of the source against the database."""

    def __init__(self, connection: Any, run_id: str) -> None:
        self.connection = connection                # the owner connection
        self.run_id = run_id                        # the open run
        self.tables = _Tables(connection)           # column types, keys and references
        self.findings: list[Finding] = []           # what does not match
        self.store = ""                             # the adapter being read
        self.control: tuple[str, ...] = ()          # its seeded tables
        self.counts: dict[str, int] = {}            # direct table -> records the source has for it
        self.staged: dict[str, int] = {}            # table -> waiting rows that the source accounts for
        self.present: dict[tuple, set] = {}         # (table, columns) -> the values the source brings
        self.wanted: list[tuple] = []               # references to look up: (store, key, link values, parent, columns)

    def find(self, table: str, key: str, kind: str, source: str = "", target: str = "") -> None:
        self.findings.append(Finding(self.store, table, key, kind, source, target))

    def __call__(self, row: core.Row) -> None:
        if row.table == "audit.condition" and ci.condition_is_settled(self.connection, row):
            return                              # not imported: the database's own state answers
        key = ci._canonical(row.key)
        self._note_references(row, key)
        if core.SECRET_COLUMN in row.values:
            self._secret(row, key)
        elif row.table == ci.IDENTITY_TABLE and "imported_identity" in row.values:
            self._identity(row, key)
        elif row.table in self.control or row.table.split(".")[0] in ci.STAGED_SCHEMAS:
            self._staged(row, key)
        else:
            self.counts[row.table] = self.counts.get(row.table, 0) + 1
            self._direct(row, key)

    def _direct(self, row: core.Row, key: str) -> None:
        if self.tables.has(row.table, row.values, row.values):
            return
        there = self.tables.row(row.table, row.values)
        self.find(row.table, key, "missing" if there is None else "differs", _digest(row.values),
                  "" if there is None else _digest(there))

    def _staged(self, row: core.Row, key: str) -> None:
        wanted = _digest(row.values)
        staged = self.connection.execute(
            "SELECT payload, digest FROM sw_meta.import_pending WHERE run_id = %s AND target_table = %s"
            " AND source_key = %s", (self.run_id, row.table, key)).fetchone()
        if staged is None:
            self._not_staged(row, key, wanted)
            return
        self.staged[row.table] = self.staged.get(row.table, 0) + 1
        actual = hashlib.sha256(staged[0].encode("utf-8")).hexdigest()
        if actual != wanted or staged[1] != wanted:
            self.find(row.table, key, "differs", wanted, actual)
            return
        if row.table in ACTIVATION_OWNS or self.tables.has(row.table, row.values, row.values):
            return
        there = self._existing(row)
        # a condition's row under an earlier event is no collision: the activation puts the later state over it
        later = there is not None and row.table == "audit.condition" and there["event_id"] < row.values["event_id"]
        if there is not None and not later:
            self.find(row.table, key, "collision", wanted, _digest(there))

    def _not_staged(self, row: core.Row, key: str, wanted: str) -> None:
        """An event the database had before the import, or one that retention removed; anything else is missing."""
        if row.table != "audit.event":
            self.find(row.table, key, "missing", wanted)
            return
        if self.tables.has(row.table, row.values, row.values):
            return
        there = self._existing(row)
        from . import trail_word

        if int(row.values["id"]) in trail_word.passed_over(self.connection):
            return      # named in the trail as not taken
        head = self.connection.execute("SELECT last_id FROM audit.chain_head").fetchone()
        if there is not None:
            self.find(row.table, key, "collision", wanted, _digest(there))
        elif head is None or int(row.values["id"]) > head[0]:     # below it, the activation records name it
            self.find(row.table, key, "missing", wanted)

    def _existing(self, row: core.Row) -> dict | None:
        """The database's record with the same identity: an event by its id alone, whatever its month."""
        from psycopg import sql

        if row.table != "audit.event":
            return self.tables.row(row.table, row.values)
        found = self.connection.execute(
            sql.SQL("SELECT {} FROM audit.event WHERE id = %s").format(sql.SQL(", ").join(map(sql.Identifier, row.values))),
            (row.values["id"],)).fetchone()
        return None if found is None else dict(zip(row.values, found))

    def _identity(self, row: core.Row, key: str) -> None:
        found = self.connection.execute(
            "SELECT imported_identity, imported_generation = generation FROM ops.inventory_selection"
            " WHERE selection_key = %s", (row.values["selection_key"],)).fetchone()
        if found is None:
            self.find(row.table, key, "missing")
        elif found[0] != row.values["imported_identity"] or found[1] is not True:
            self.find(row.table, key, "differs")

    def _secret(self, row: core.Row, key: str) -> None:
        from .. import secrets_store

        store, name = row.values["store"], row.values["key"]
        found = self.connection.execute("SELECT value_enc FROM ops.sealed_secret WHERE store = %s AND key = %s",
                                        (store, name)).fetchone()
        if found is None:
            self.find(row.table, key, "missing")
            return
        try:
            opened = secrets_store.decrypt_secret(f"sealed:{store}:{name}", found[0])
        except secrets_store.SecretsError:
            opened = None
        if opened != row.values[core.SECRET_COLUMN]:
            self.find(row.table, key, "differs")     # no digest: the report never derives anything from a secret

    def _note_references(self, row: core.Row, key: str) -> None:
        for columns, parent, parent_columns in self.tables.links(row.table):
            values = [row.values.get(c) for c in columns]
            if all(v is not None for v in values):
                self.wanted.append((self.store, row.table, key, tuple(values), parent, parent_columns))
        for (table, columns), found in self.present.items():
            if table == row.table and all(c in row.values for c in columns):
                found.add(ci._canonical([row.values[c] for c in columns]))

    def watch_parents(self, adapters) -> None:
        """Before the reading: every table rows go into, and which parent values to remember."""
        self.counts = dict.fromkeys(ci._direct_tables(adapters), 0)
        for adapter in adapters:
            for table in adapter.tables:
                for _columns, parent, parent_columns in self.tables.links(table):
                    self.present.setdefault((parent, parent_columns), set())

    def references(self) -> None:
        """A reference must end in a record the source brings or in one the database has."""
        for store, table, key, values, parent, columns in self.wanted:
            if ci._canonical(list(values)) in self.present.get((parent, columns), ()):
                continue
            if not self.tables.has(parent, dict(zip(columns, values)), columns):
                self.findings.append(Finding(store, table, key, "reference"))

    def extra_rows(self) -> None:
        from psycopg import sql

        for table, expected in self.counts.items():
            if table in import_registry.SHARED_TABLES:
                continue
            found = self.connection.execute(
                sql.SQL("SELECT count(*) FROM {}").format(ci._identifier(table))).fetchone()[0]
            if found > expected:
                self.findings.append(Finding("", table, "", "extra", str(expected), str(found)))

    def extra_waiting(self) -> None:
        """The activation inserts what waits, so nothing may wait that the source does not have."""
        for table, found in self.connection.execute(
                "SELECT target_table, count(*) FROM sw_meta.import_pending WHERE run_id = %s GROUP BY target_table",
                (self.run_id,)).fetchall():
            expected = self.staged.get(table, 0)
            if found > expected:
                self.findings.append(Finding("", table, "", "extra", str(expected), str(found)))

    def sequences(self, source: core.Source) -> None:
        """Each counter is past the largest id in the table and the largest the source ever used."""
        from psycopg import sql

        used = import_rows.sequences(source)
        for table in self.counts:
            for column, sequence in ci._serial_columns(self.connection, table):
                last, called = self.connection.execute(
                    sql.SQL("SELECT last_value, is_called FROM {}").format(sql.SQL(sequence))).fetchone()
                top = self.connection.execute(sql.SQL("SELECT coalesce(max({}), 0) FROM {}").format(
                    sql.Identifier(column), ci._identifier(table))).fetchone()[0]
                top = max(int(top), used.get(table, 0))
                if (last if called else last - 1) < top:
                    self.findings.append(Finding("", table, column, "sequence", str(top), str(last)))


def _verdict(connection: Any) -> Any:
    """The trail in the database, checked by the Hub's own verifier over this connection: the Hub's stores do not open
    while the record says MIGRATING."""
    from . import admin_ops
    from .tx import Tx

    @contextlib.contextmanager
    def helper():
        with connection.transaction(), connection.cursor() as cur:
            yield Tx(cur, read_only=True, context_kind="helper")

    store = SimpleNamespace(read=SimpleNamespace(helper=helper))
    return admin_ops.audit_verify(helper_store=store)


def _database_trail(connection: Any) -> bool:
    """Whether the trail already in the database verifies."""
    return bool(_verdict(connection).ok)


def _as_activated(connection: Any) -> Any:
    """The verifier's answer for the trail as the activation will leave it: the waiting `audit` rows are put in their
    tables by the activation's own step, checked, and rolled back."""
    import psycopg

    from . import activation

    with connection.transaction() as trial:
        with connection.cursor() as cur:
            activation._release_waiting(cur, ci.current_run(connection).run_id, "audit.")
        found = _verdict(connection)
        raise psycopg.Rollback(trial)
    return found


def _removal(connection: Any, source: core.Source, way: list) -> list[dict] | None:
    """What the activation records of the events that are not in the trail: what the file store's retention removed,
    then the breaks at a database head. `way`: see `event_import.removal`."""
    from ... import config, watch
    from ...import_adapters.events import _scan_folder, chain_gaps, file_trail
    from . import event_import, trail_word

    trail = file_trail(source.state / "events")    # None when anything of the files is refused: no gap is judged then
    with connection.transaction(), connection.cursor() as cur:
        hole = event_import.removal(cur, trail, watch.keep_days_now(config.load(), cur),
                                    lambda: _database_trail(connection), way)
        cur.execute("SELECT last_id, chain_id, chain_hash FROM audit.chain_head")
        row = cur.fetchone()
        last_id, before = 0, None       # the database's newest id, and its newest chained event as (id, hash)
        if row is not None:
            last_id = int(row[0])
            if int(row[1]) and (hole is None or hole["partition"] != "events-hole"):     # else that record links them
                before = (int(row[1]), bytes(row[2]).hex())
    gaps = [] if trail is None else chain_gaps((e for e in trail.chain if e[0] > last_id), trail.heads, trail.unchained,
                                               before, trail.old_until, trail.note)[0]
    with connection.transaction(), connection.cursor() as cur:
        files = [(ev["id"], ev.get("entry_hash"), ev["kind"], ev["at"])
                 for ev in _scan_folder(source.state / "events")[0]]
        named = trail_word.named_records(cur, files, trail_word.claimed_heads(source.state / "events"), last_id)
    return (([hole] if hole else []) + gaps + named) or None


def validate(connection: Any, run_id: str, source: core.Source, adapters=import_registry.ADAPTERS,
             trail: Callable[[Any], Any] = _as_activated, accepted: Collection[str] = ()) -> Report:
    """Compare the whole import with the source. Writes only the run's revision and collision list. A record an adapter
    refuses is named: left out when its line's digest is in `accepted` (the owner's yes), else a finding."""
    from psycopg.types.json import Jsonb

    run = ci.current_run(connection)
    if run is None or run.run_id != run_id:
        raise ci.ImportStopped("there is no open run with this id")
    ci.set_phase(connection, run_id, PHASE_VALIDATE)
    check = _Check(connection, run_id)
    check.watch_parents(adapters)
    left_out: list[Finding] = []
    with core.unchanged(source):
        for adapter in adapters:
            check.store, check.control = " ".join(adapter.codes), adapter.control
            for refused in core.run(adapter, source, check).refused:
                if names_database_head(connection, source, refused):
                    continue
                line = refusal_line(refused)
                named = Finding(refused.code, "", f"{refused.place}: {refused.reason}", "refused")
                (left_out if line_digest(line) in accepted else check.findings).append(named)
        check.references()
        check.extra_rows()
        check.extra_waiting()
        check.sequences(source)
    way: list = []       # filled when only waiting keeps a gap from being recorded
    from . import trail_word

    def keep(records: list | None) -> None:
        connection.execute("UPDATE sw_meta.migration_run SET domains = domains || %s WHERE run_id = %s",
                           (Jsonb({ci.REMOVAL: records}), run_id))

    removed = _removal(connection, source, way)
    keep(removed)
    way_on = ""          # what the owner is told when the trail does not verify
    verdict = trail(connection)         # the verifier's result, or a test's plain answer
    breaks = list(getattr(verdict, "breaks", ()))
    word, who = trail_word.given()
    if breaks and word == trail_word.code_of(breaks):      # the activation appends these with the rest, in one go
        keep((removed or []) + trail_word.records(breaks, word, who))
        verdict = trail(connection)
        breaks = list(getattr(verdict, "breaks", ()))
    if not getattr(verdict, "ok", verdict):
        broken = getattr(verdict, "broken_id", 0)
        check.findings.append(Finding("", "audit.event", ci._canonical([broken]) if broken else "", "chain"))
        from . import event_import

        way_on = (event_import.stop_words(broken or 0, way, bool(breaks))
                  + trail_word.listing(breaks, "datastore migrate --resume"))
    holes = [note for note in getattr(verdict, "notes", ()) if "the file store's record accounts for them" in note
             or "a removal looks the same here" in note or "not explained" in note
             or "are in the event files" in note or "are named by the event files" in note]
    chosen = {(c["table"], c["key"], c["source"], c["target"]) for c in connection.execute(
        "SELECT choices FROM sw_meta.migration_run WHERE run_id = %s", (run_id,)).fetchone()[0]}
    findings = [f for f in check.findings
                if f.kind != "collision" or (f.table, f.key, f.source, f.target) not in chosen]
    collisions = [[f.store, f.table, f.key, f.source, f.target] for f in findings if f.kind == "collision"]
    with connection.transaction():
        revision = connection.execute(
            "UPDATE sw_meta.migration_run SET report_revision = report_revision + 1, domains = domains || %s,"
            " updated_at = clock_timestamp() WHERE run_id = %s RETURNING report_revision",
            (Jsonb({ci.REPORT: collisions}), run_id)).fetchone()[0]
    return Report(revision, findings, left_out, holes, way_on)


def validate_frozen(connection: Any, run: Any, adapters=import_registry.ADAPTERS,
                    trail: Callable[[Any], Any] = _as_activated) -> Report:
    """`validate` inside `conversion_freeze.conversion(...)`; the run file is written first."""
    run.set_phase("check")
    return validate(connection, run.run_id, run.source, adapters, trail, accepted=tuple(run.accepted))


def resolve(connection: Any, run_id: str, revision: int, table: str, key: str, keep: str) -> None:
    """Record what to keep for one collision of report `revision`. The choice is bound to the run, the store, the row's
    key, both digests and the revision; the activation applies it. The source is never changed."""
    from psycopg.types.json import Jsonb

    if keep not in CHOICES:
        raise ChoiceRefused(f"keep must be one of {', '.join(CHOICES)}")
    if keep == "source" and table.split(".")[0] in ci.STAGED_SCHEMAS:
        raise ChoiceRefused(f"{table} only takes new records: keep the existing one, or abandon the conversion")
    with connection.transaction():
        found = connection.execute(
            "SELECT report_revision, domains, choices FROM sw_meta.migration_run"
            " WHERE run_id = %s AND state IN ('running', 'stopped') FOR UPDATE", (run_id,)).fetchone()
        if found is None or found[0] != revision:
            raise ChoiceRefused("the report is not the current one; check again")
        listed = [c for c in found[1].get(ci.REPORT, []) if c[1] == table and c[2] == key]
        if len(listed) != 1:
            raise ChoiceRefused("the report has no such collision")
        store, _table, _key, source, target = listed[0]
        choices = [c for c in found[2] if (c["table"], c["key"]) != (table, key)]
        choices.append({"store": store, "table": table, "key": key, "source": source, "target": target,
                        "revision": revision, "keep": keep})
        connection.execute("UPDATE sw_meta.migration_run SET choices = %s, updated_at = clock_timestamp()"
                           " WHERE run_id = %s", (Jsonb(choices), run_id))


def describe(report: Report) -> str:
    """The report as JSON, for the command to show or save. It holds keys and digests, no values."""
    return json.dumps({"revision": report.revision, "findings": [vars(f) for f in report.findings],
                       "left_out": [vars(f) for f in report.left_out]}, indent=2)
