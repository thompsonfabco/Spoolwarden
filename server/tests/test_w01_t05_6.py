"""AT05-6: readiness from a compatible schema and the declared write rights, without writing."""
from __future__ import annotations

import os

import pytest
from starlette.testclient import TestClient

from spoolwarden import api
from spoolwarden.enterprise.store import migrate
from test_datastore_ready import _ready, bound_database, clock  # noqa: F401 - fixtures

pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name != "posix", reason="Linux mode record")]  # own record
WRITER = "sw_service_w"                     # the Hub's write role
TABLE = "delivery.pm_webhook_subscription"  # the manifest declares insert and update for it


def _run(pg_cluster, record, statement, *values):
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(record.database_name)) as admin:
        return admin.execute(statement, values or None)


def _next_write(pg_cluster, record) -> str:
    """The first transaction id not yet used: unchanged while nothing writes."""
    return str(_run(pg_cluster, record, "SELECT pg_snapshot_xmax(pg_current_snapshot())::text").fetchone()[0])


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
    before = _next_write(pg_cluster, bound_database)
    _ready(client, monkeypatch, bound_database.mode, "privilege_missing")
    assert _next_write(pg_cluster, bound_database) == before
    _run(pg_cluster, bound_database, f"GRANT UPDATE ON {TABLE} TO {WRITER}")
    clock.return_value += 3
    _ready(client, monkeypatch, bound_database.mode)


@pytest.mark.parametrize("statement, reason", [
    ("INSERT INTO restore_state.restore_pending (singleton, restore_id, step, dump_sha256, started_at)"
     " VALUES (true, 'r', 'loaded', decode(repeat('00', 32), 'hex'), clock_timestamp())", "restore_pending"),
    (f"ALTER ROLE {WRITER} SET default_transaction_read_only = on", "write_unavailable"),
    (f"REVOKE USAGE ON SCHEMA delivery FROM {WRITER}", "privilege_missing"),
    (f"REVOKE EXECUTE ON FUNCTION ctx.begin_task(text) FROM {WRITER}, PUBLIC", "privilege_missing"),
])
def test_what_stops_every_write_is_not_ready(bound_database, pg_cluster, monkeypatch, clock, statement, reason):
    client = TestClient(api.create_app(sm=object()))
    _run(pg_cluster, bound_database, statement)
    try:
        _ready(client, monkeypatch, bound_database.mode, reason)
    finally:
        if statement.startswith("ALTER ROLE"):      # a role setting outlives the test's database
            _run(pg_cluster, bound_database, f"ALTER ROLE {WRITER} RESET default_transaction_read_only")
