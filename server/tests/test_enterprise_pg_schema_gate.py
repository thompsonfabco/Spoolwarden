"""The schema gate: every migration above the base applies up, down and up again, on an empty and a seeded database."""
from __future__ import annotations

import subprocess

import pytest

from spoolwarden.enterprise.store import migrate
from spoolwarden.enterprise.store.restore import models, pg_dump_restore, steps
from test_enterprise_pg_migrations import _fresh_owner_db

BASE = 39  # the schema version the down steps lead back to
DOWN_DIR = migrate.MIGRATIONS_DIR.parent / "migrations_down"  # one undo file per migration above the base

# rows of tables that exist at the base; they must come through the round trip unchanged
SEED_BASE = "INSERT INTO ops.note (name, at, value) VALUES ('schema_gate', '2026-01-01T00:00:00Z', 'kept')"

# rows added once a version is reached, so every later down step runs against data in the tables below it
SEEDS = {
    40: ("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES ('schema-gate', 1, 1)",),
    41: ("INSERT INTO inventory.vendor (id, payload) VALUES (1, '{\"name\": \"Acme\"}')",
         "INSERT INTO inventory.filament (id, vendor_id, payload) VALUES (1, 1, '{}')",
         "INSERT INTO inventory.spool (id, filament_id, payload) VALUES (1, 1, '{}')",
         "INSERT INTO inventory.field (entity, key, name, field_type) VALUES ('spool', 'k', 'K', 'text')",
         "INSERT INTO inventory.setting (key, value) VALUES ('k', 'v')",
         "INSERT INTO inventory.meta (key, value) VALUES ('k', 'v')",
         "INSERT INTO inventory.tare_v1 (authority, spool, registered) VALUES ('a', 1, 'r')",
         "INSERT INTO inventory.rating_v1 (authority, entry) VALUES ('a', 'e')"),
    43: ("INSERT INTO inventory.usage_entry (source_kind, printer_id, id, month) VALUES ('bambu', 'p1', 'e1', '2026-01')",),
    44: ("INSERT INTO inventory.receipt (installation, producer, operation_id, operation_kind, request_digest,"
         " dataset_generation, outcome) VALUES ('i1', 'home-web', 'op1', 'debit_length', 'd', 1, 'committed')",),
    45: ("INSERT INTO inventory.save_intent (installation, producer, save_id, request_digest, dataset_generation, spool_id,"
         " pending_uid) VALUES ('i1', 'home-web', 's1', 'd', 1, 1, '04AABBCC')",),
    46: ("INSERT INTO inventory.import_report (kind, finished, source_kind, source_version, vendors, filaments, spools,"
         " fields, settings, anomalies) VALUES ('file', '2026-01-01T00:00:00Z', 'native', '1', 1, 1, 1, '{}', '{}', '{}')",),
    47: ("INSERT INTO ops.inventory_outbox (operation_id, producer, method, path, request_body, request_digest, dataset_id)"
         " VALUES ('op1', 'home-web', 'PUT', '/api/v1/spool/1/use', '{}', repeat('a', 64), repeat('b', 64))",),
    48: ("INSERT INTO ops.inventory_selection (selection_key, generation) VALUES (repeat('c', 64), 1)",),
    49: ("INSERT INTO sw_meta.migration_run (run_id, cutover_id) VALUES (repeat('1', 32), 'schema-gate')",),
    50: ("INSERT INTO sw_meta.import_pending (run_id, target_table, source_key, seq, payload, digest)"
         " VALUES (repeat('1', 32), 'audit.event', '1', 1, '{}', repeat('d', 64))",),
    51: ("UPDATE sw_meta.datastore_singleton SET minimum_release = '0.8.2'",),
}

# the rows the migrations themselves must leave, as (query, rows)
SEEDED_ROWS = (
    ("SELECT singleton_id, state, holder, started, expires, token FROM inventory.write_gate",
     [(1, "idle", None, None, None, None)]),
    ("SELECT selection_key, generation FROM ops.inventory_selection WHERE selection_key <> repeat('c', 64)",
     [("bed8cf0df73383473e11ddeaac9a8637acffddc5f022889e9db4e2a81fcb254e", 0)]),
)

# every column of each new table in order: a round trip cannot see a column that was never made
COLUMNS = {
    "inventory.vendor": "id payload payload_json",
    "inventory.filament": "id vendor_id payload payload_json",
    "inventory.spool": "id filament_id payload payload_json",
    "inventory.field": "entity key name order unit field_type default_value choices multi_choice",
    "inventory.setting": "key value",
    "inventory.meta": "key value",
    "inventory.tare_v1": "authority spool registered vendor line construction revision grams uncertainty",
    "inventory.rating_v1": "authority product entry facts",
    "inventory.write_gate": "singleton_id state holder started expires token",
    "inventory.usage_entry": "source_kind printer_id id month at job file started ended status outcome filament_mm grams "
                             "spool_id slot observe material vendor name color_hex printer_name error inventory_authority "
                             "spool_registered price_amount price_weight_g price_currency price_source print_id print_row "
                             "run state attempt used_before event_published event_material undone_at credit_state",
    "inventory.receipt": "installation producer operation_id producer_binding operation_kind request_digest "
                         "dataset_generation outcome result_kind result_id response_status response ledger_printer_id "
                         "ledger_entry_id reversed_operation_id created_at completed_at compacted_at",
    "inventory.save_intent": "installation producer save_id request_digest dataset_generation spool_id spool_registered "
                             "pending_uid keep_sealed link_state created_at linked_at",
    "inventory.import_report": "id kind finished source_kind source_url source_version source_cert_sha256 "
                               "source_file_sha256 vendors filaments spools fields settings difference anomalies printers "
                               "printers_pending notes",
    "ops.inventory_outbox": "operation_id producer method path request_body request_digest dataset_id state created_at "
                            "updated_at",
    "ops.inventory_selection": "selection_key generation",
    "sw_meta.datastore_singleton": "singleton_id cutover_id generation epoch updated_at minimum_release",
    "sw_meta.migration_run": "run_id cutover_id earlier_mode state phase hashes_complete source_hashes domains "
                             "report_revision choices seals started_at updated_at",
    "sw_meta.import_pending": "run_id target_table source_key seq payload digest",
}

# tables whose rows record when and how the migrations ran, not what they made
LEDGER = {"ops.schema_migration", "ops.schema_state", "ctx.key"}


def _superuser(pg_cluster, dbname):
    import psycopg

    return psycopg.connect(pg_cluster.conninfo(dbname=dbname, user="postgres"), autocommit=False)


def _dump(pg_cluster, dbname) -> list[str]:
    """The schema as `pg_dump` lines, without the lines that differ from run to run."""
    out = subprocess.run(
        [str(pg_cluster.bin_dir / "pg_dump"), "--schema-only", "-h", pg_cluster.connect_host, "-p", str(pg_cluster.port),
         "-U", "postgres", "-d", dbname], check=True, capture_output=True, text=True, timeout=120).stdout
    return [x for x in out.splitlines() if x and not x.startswith(("--", "\\restrict", "\\unrestrict"))]


def _rows(pg_cluster, dbname) -> dict[str, list[str]]:
    """Every row of every table outside the ledger, without the times a row was made at."""
    from psycopg import sql

    found = {}
    with _superuser(pg_cluster, dbname) as db:
        tables = db.execute(
            "SELECT n.nspname, c.relname, array_agg(a.attname::text) FILTER (WHERE format_type(a.atttypid, NULL)"
            " LIKE 'timestamp%') FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a"
            " ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped WHERE c.relkind = 'r' AND n.nspname NOT LIKE"
            " 'pg\\_%' AND n.nspname <> 'information_schema' GROUP BY n.nspname, c.relname").fetchall()
        for schema, table, times in tables:
            if f"{schema}.{table}" in LEDGER:
                continue
            query = sql.SQL("SELECT (to_jsonb(t) - %s::text[])::text FROM {} t ORDER BY 1").format(
                sql.Identifier(schema, table))
            rows = [r[0] for r in db.execute(query, (times or [],)).fetchall()]
            if rows:
                found[f"{schema}.{table}"] = rows
    return found


def _state(pg_cluster, dbname):
    return _dump(pg_cluster, dbname), _rows(pg_cluster, dbname)


def _up(owner, version: int) -> None:
    assert migrate.run_migrations(owner, to_version=version, render=False, pre_dump=False) == version
    owner.commit()


def _down_one(pg_cluster, dbname, mig) -> None:
    """Undo one migration and take its ledger row, in one transaction."""
    with _superuser(pg_cluster, dbname) as db:
        db.execute((DOWN_DIR / mig.path.name).read_text(encoding="utf-8"))
        db.execute("DELETE FROM ops.schema_migration WHERE version = %s", (mig.version,))
        db.execute("UPDATE ops.schema_state SET version = %s WHERE singleton", (mig.version - 1,))


def _above_base():
    return [m for m in migrate.discover_migrations() if m.version > BASE]


def _seed(pg_cluster, dbname, statements) -> None:
    with _superuser(pg_cluster, dbname) as db:
        for statement in statements:
            db.execute(statement)


def _check_new_schema(pg_cluster, dbname) -> None:
    """The seeded rows and the columns of the new tables."""
    with _superuser(pg_cluster, dbname) as db:
        for query, rows in SEEDED_ROWS:
            assert db.execute(query).fetchall() == rows, query
        for table, columns in COLUMNS.items():
            made = [r[0] for r in db.execute(
                "SELECT attname::text FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0"
                " AND NOT attisdropped ORDER BY attnum", (table,)).fetchall()]
            assert made == columns.split(), table


def test_every_migration_above_the_base_has_a_down_step():
    up = [m.path.name for m in _above_base()]
    assert up and sorted(p.name for p in DOWN_DIR.glob("*.sql")) == sorted(up)


def _climb(pg_cluster, dbname, owner, seeded) -> dict:
    """Go up one version at a time, seeding after each; return the schema and rows from before every step."""
    before = {}
    for mig in _above_base():
        before[mig.version] = _state(pg_cluster, dbname)
        _up(owner, mig.version)
        if seeded:
            _seed(pg_cluster, dbname, SEEDS.get(mig.version, ()))
    return before


@pytest.mark.parametrize("seeded", [False, True], ids=["empty", "seeded"])
def test_pg_each_down_step_returns_the_schema_and_rows_before_it(pg_cluster, pg_template_db, seeded):
    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        _up(owner, BASE)
        if seeded:
            _seed(pg_cluster, dbname, [SEED_BASE])
        before = _climb(pg_cluster, dbname, owner, seeded)
        head = _state(pg_cluster, dbname)

        for mig in reversed(_above_base()):
            _down_one(pg_cluster, dbname, mig)
            dump, rows = _state(pg_cluster, dbname)
            assert dump == before[mig.version][0], mig.path.name
            assert rows == before[mig.version][1], mig.path.name

        _climb(pg_cluster, dbname, owner, seeded)
        assert _state(pg_cluster, dbname) == head
        _check_new_schema(pg_cluster, dbname)


@pytest.mark.parametrize("seeded", [False, True], ids=["empty", "seeded"])
def test_pg_migrations_with_their_grants_go_up_down_and_up_again(pg_cluster, pg_template_db, seeded):
    """The same round trip with grants and policies rendered, as an installation runs it."""
    head = _above_base()[-1].version
    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        _up(owner, BASE)
        if seeded:
            _seed(pg_cluster, dbname, [SEED_BASE])
        assert migrate.run_migrations(owner, pre_dump=False) == head
        owner.commit()
        first = sorted(_dump(pg_cluster, dbname))  # the order of grants may differ, their set may not
        if seeded:
            _seed(pg_cluster, dbname, [x for version in sorted(SEEDS) for x in SEEDS[version]])

        for mig in reversed(_above_base()):
            _down_one(pg_cluster, dbname, mig)
        assert migrate.run_migrations(owner, pre_dump=False) == head
        owner.commit()
        assert sorted(_dump(pg_cluster, dbname)) == first
        _check_new_schema(pg_cluster, dbname)
        if seeded:
            with _superuser(pg_cluster, dbname) as db:
                assert db.execute("SELECT value FROM ops.note WHERE name = 'schema_gate'").fetchone() == ("kept",)


def test_pg_every_seeded_table_a_dump_carries_is_cleared_before_a_restore_loads_it(pg_cluster, pg_template_db):
    """A table a migration fills and a dump carries must be in `_SEEDED_TABLES`, or the restore's copy collides."""
    from psycopg import sql

    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        _up(owner, _above_base()[-1].version)
        with _superuser(pg_cluster, dbname) as db:
            filled = set()
            for name in pg_dump_restore.restore_data_tables():
                query = sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(sql.Identifier(*name.split(".", 1)))
                if db.execute(query).fetchone()[0]:
                    filled.add(name)
    assert filled - {f"{schema}.{table}" for schema, table in models._SEEDED_TABLES} == set()


def test_pg_every_identity_column_a_dump_carries_has_its_sequence_set_after_a_restore(pg_cluster, pg_template_db):
    """A restore loads ids without moving their sequence, so a table left out refuses the next insert."""
    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        _up(owner, _above_base()[-1].version)
        with _superuser(pg_cluster, dbname) as db:
            made = {(f"{schema}.{table}", column) for schema, table, column in db.execute(
                "SELECT n.nspname::text, c.relname::text, a.attname::text FROM pg_attribute a JOIN pg_class c"
                " ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE a.attidentity <> ''"
                " AND c.relkind IN ('r', 'p') AND NOT c.relispartition").fetchall()}
    carried = pg_dump_restore.restore_data_tables()
    listed = {(f"{schema}.{table}", column) for schema, table, column in steps._IDENTITY_COLUMNS}
    assert {x for x in made if x[0] in carried} - listed == set()
