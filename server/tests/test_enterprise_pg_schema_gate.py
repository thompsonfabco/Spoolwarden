"""The schema gate: every migration above the base applies up, down and up again, on an empty and a seeded database."""
from __future__ import annotations

import subprocess

import pytest

from spoolwarden.enterprise.store import migrate
from test_enterprise_pg_migrations import _fresh_owner_db

BASE = 39  # the schema version the down steps lead back to
DOWN_DIR = migrate.MIGRATIONS_DIR.parent / "migrations_down"  # one undo file per migration above the base

# rows of tables that exist at the base; they must come through the round trip unchanged
SEED_BASE = "INSERT INTO ops.note (name, at, value) VALUES ('schema_gate', '2026-01-01T00:00:00Z', 'kept')"

# rows of the new tables, so the down steps run against tables that hold data
SEED_HEAD = (
    "INSERT INTO inventory.vendor (id, payload) VALUES (1, '{\"name\": \"Acme\"}')",
    "INSERT INTO inventory.filament (id, vendor_id, payload) VALUES (1, 1, '{}')",
    "INSERT INTO inventory.spool (id, filament_id, payload) VALUES (1, 1, '{}')",
    "INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch, minimum_release)"
    " VALUES ('schema-gate', 1, 1, '0.8.2')",
    "INSERT INTO inventory.usage_entry (source_kind, printer_id, id, month) VALUES ('bambu', 'p1', 'e1', '2026-01')",
    "INSERT INTO inventory.receipt (installation, producer, operation_id, operation_kind, request_digest, dataset_generation,"
    " outcome) VALUES ('i1', 'home-web', 'op1', 'debit_length', 'd', 1, 'committed')",
    "INSERT INTO inventory.save_intent (installation, producer, save_id, request_digest, dataset_generation, spool_id,"
    " pending_uid) VALUES ('i1', 'home-web', 's1', 'd', 1, 1, '04AABBCC')",
    "INSERT INTO inventory.import_report (kind, finished, source_kind, source_version, vendors, filaments, spools, fields,"
    " settings, anomalies) VALUES ('file', '2026-01-01T00:00:00Z', 'spoolman', '1', 1, 1, 1, '{}', '{}', '{}')",
    "INSERT INTO ops.inventory_outbox (operation_id, producer, method, path, request_body, request_digest, dataset_id)"
    " VALUES ('op1', 'home-web', 'PUT', '/api/v1/spool/1/use', '{}', repeat('a', 64), repeat('b', 64))",
    "INSERT INTO ops.inventory_selection (selection_key, generation) VALUES (repeat('c', 64), 1)",
    "INSERT INTO sw_meta.migration_run (run_id, cutover_id) VALUES (repeat('1', 32), 'schema-gate')",
    "INSERT INTO sw_meta.import_pending (run_id, target_table, source_key, seq, payload, digest)"
    " VALUES (repeat('1', 32), 'audit.event', '1', 1, '{}', repeat('d', 64))",
)


def _superuser(pg_cluster, dbname):
    import psycopg

    return psycopg.connect(pg_cluster.conninfo(dbname=dbname, user="postgres"), autocommit=False)


def _schema(pg_cluster, dbname) -> list[str]:
    """The schema as sorted `pg_dump` lines: the order of grants may differ, their set may not."""
    out = subprocess.run(
        [str(pg_cluster.bin_dir / "pg_dump"), "--schema-only", "-h", pg_cluster.connect_host, "-p", str(pg_cluster.port),
         "-U", "postgres", "-d", dbname], check=True, capture_output=True, text=True, timeout=120).stdout
    return sorted(x for x in out.splitlines() if x and not x.startswith(("--", "\\restrict", "\\unrestrict")))


def _down(pg_cluster, dbname) -> None:
    """Undo every migration above the base, newest first, one transaction each, with its ledger row."""
    for mig in reversed(migrate.discover_migrations()):
        if mig.version <= BASE:
            break
        with _superuser(pg_cluster, dbname) as db:
            db.execute((DOWN_DIR / mig.path.name).read_text(encoding="utf-8"))
            db.execute("DELETE FROM ops.schema_migration WHERE version = %s", (mig.version,))
            db.execute("UPDATE ops.schema_state SET version = %s WHERE singleton", (mig.version - 1,))


def test_every_migration_above_the_base_has_a_down_step():
    up = [m.path.name for m in migrate.discover_migrations() if m.version > BASE]
    assert up and sorted(p.name for p in DOWN_DIR.glob("*.sql")) == sorted(up)


@pytest.mark.parametrize("seeded", [False, True], ids=["empty", "seeded"])
def test_pg_migrations_go_up_down_and_up_again(pg_cluster, pg_template_db, seeded):
    head = migrate.discover_migrations()[-1].version
    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        assert migrate.run_migrations(owner, to_version=BASE, render=False, pre_dump=False) == BASE
        owner.commit()
        if seeded:
            with _superuser(pg_cluster, dbname) as db:
                db.execute(SEED_BASE)
        assert migrate.run_migrations(owner, pre_dump=False) == head
        owner.commit()
        first = _schema(pg_cluster, dbname)
        if seeded:
            with _superuser(pg_cluster, dbname) as db:
                for statement in SEED_HEAD:
                    db.execute(statement)

        _down(pg_cluster, dbname)
        with _superuser(pg_cluster, dbname) as db:
            assert db.execute("SELECT to_regnamespace('inventory'), to_regnamespace('sw_meta')").fetchone() == (None, None)
            assert db.execute("SELECT version FROM ops.schema_state").fetchone() == (BASE,)

        assert migrate.run_migrations(owner, pre_dump=False) == head
        owner.commit()
        assert _schema(pg_cluster, dbname) == first
        if seeded:
            with _superuser(pg_cluster, dbname) as db:
                assert db.execute("SELECT value FROM ops.note WHERE name = 'schema_gate'").fetchone() == ("kept",)
