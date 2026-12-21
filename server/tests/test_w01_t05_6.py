"""AT05-6: readiness from a compatible schema and the declared write rights, without writing."""
from __future__ import annotations

from starlette.testclient import TestClient

from spoolwarden import api
from spoolwarden.enterprise.store import migrate
from test_datastore_ready import _ready, bound_database, clock  # noqa: F401 - fixtures

WRITER = "sw_service_w"                     # the Hub's write role
TABLE = "delivery.pm_webhook_subscription"  # the manifest declares insert and update for it


def _run(pg_cluster, record, statement, *values):
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(record.database_name)) as admin:
        return admin.execute(statement, values or None)


def _written(pg_cluster, record) -> int:
    """Rows inserted, updated or deleted in the database so far."""
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(record.database_name), autocommit=True) as admin:
        admin.execute("SELECT pg_stat_force_next_flush()")
        return admin.execute("SELECT tup_inserted + tup_updated + tup_deleted FROM pg_stat_database"
                             " WHERE datname = current_database()").fetchone()[0]


def test_the_schema_must_be_one_this_release_can_use(bound_database, pg_cluster, monkeypatch, clock):
    client = TestClient(api.create_app(sm=object()))
    required = migrate.schema_requirement()[0]
    set_version = "UPDATE ops.schema_state SET version = %s, compatible_from = LEAST(compatible_from, %s)"
    _ready(client, monkeypatch, bound_database.mode)
    _run(pg_cluster, bound_database, set_version, required - 1, required - 1)
    clock.return_value += 3
    _ready(client, monkeypatch, bound_database.mode, "schema_mismatch")
    _run(pg_cluster, bound_database, set_version, required + 1, required)
    clock.return_value += 3
    _ready(client, monkeypatch, bound_database.mode)


def test_a_revoked_write_right_is_found_without_writing(bound_database, pg_cluster, monkeypatch, clock):
    client = TestClient(api.create_app(sm=object()))
    _run(pg_cluster, bound_database, f"REVOKE UPDATE ON {TABLE} FROM {WRITER}")
    before = _written(pg_cluster, bound_database)
    _ready(client, monkeypatch, bound_database.mode, "privilege_missing")
    assert _written(pg_cluster, bound_database) == before
    _run(pg_cluster, bound_database, f"GRANT UPDATE ON {TABLE} TO {WRITER}")
    clock.return_value += 3
    _ready(client, monkeypatch, bound_database.mode)
