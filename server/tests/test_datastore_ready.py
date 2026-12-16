"""Public readiness checks against local mode records and a disposable PostgreSQL database."""
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import api, datastore_mode as dm
from spoolwarden.enterprise import store

# Every test owns its Linux authority and checks the unauthenticated public route.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name != "posix", reason="Linux mode record")]


@pytest.fixture
def bound_database(tmp_path, monkeypatch, pg_cluster, pg_template_db):
    """Install the binding in a private database with the ordinary product roles and grants."""
    import psycopg
    import sw_pg

    name = "ready_" + uuid4().hex
    etc = tmp_path / "etc"
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "authority" / dm.RECORD_NAME)
    ddl = Path(__file__).resolve().parents[2] / "docs/architecture/datastore_singleton.sql"
    store.reset_for_tests()
    dm.forget_cache()
    sw_pg._clone_database(pg_cluster, pg_template_db, name, psycopg, psycopg.sql)
    try:
        sw_pg.write_database_xml(etc, pg_cluster, name)
        cutover = uuid4().hex
        with psycopg.connect(pg_cluster.conninfo(name)) as admin:
            system = admin.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0]
            admin.execute(ddl.read_text(encoding="utf-8"))
            admin.execute("SET ROLE sw_owner")
            admin.execute("INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) "
                          "VALUES (%s, 2, 1)", (cutover,))
        record = dm.Record(dm.ENTERPRISE_PG, generation=2, database_name=name, system_identifier=system,
                           cutover_id=cutover, epoch=1)
        dm.ensure_folder()
        with dm.record_lock():
            dm.write_record(record)
        assert dm.read_mode().record == record
        yield record
    finally:
        store.reset_for_tests()
        dm.forget_cache()
        if not pg_cluster.is_running():
            pg_cluster.start()
        sw_pg._drop_database(pg_cluster, name, psycopg, psycopg.sql)


def _ready(client, monkeypatch, mode, reason=None):
    guard = Mock(wraps=dm.guard_store)
    with monkeypatch.context() as patch:
        patch.setattr(dm, "guard_store", guard)
        response = client.get("/api/ready", follow_redirects=False)
    guard.assert_not_called()
    assert response.headers["cache-control"] == "no-store"
    assert response.status_code == (503 if reason else 200)
    body = response.json()
    if reason:
        assert set(body) == {"ready", "mode", "reason", "action"}
        assert body["ready"] is False and body["mode"] == mode and body["reason"] == reason
        assert isinstance(body["action"], str) and body["action"].strip()
        return body["action"]
    assert body == {"ready": True, "mode": mode} and body["ready"] is True


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT, dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_readiness_reports_mode_without_opening_stores(tmp_path, monkeypatch, mode):
    path = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)
    record = dm.Record(mode)
    if mode == dm.MIGRATING:
        record = replace(record, earlier_mode=dm.LEGACY_SPLIT, generation=2)
    elif mode == dm.RECOVERY_REQUIRED:
        record = replace(record, reason="cutover_row")
    path.write_bytes(dm.render(record))
    dm.forget_cache()
    try:
        fields = dm.health_fields()
        assert fields["mode"] == mode
        client = TestClient(api.create_app(sm=object()))
        if mode in (dm.HOME, dm.LEGACY_SPLIT):
            _ready(client, monkeypatch, mode)
        else:
            assert _ready(client, monkeypatch, mode, fields["reason"]) == fields["action"]
    finally:
        dm.forget_cache()


def test_readiness_checks_the_live_binding(bound_database, pg_cluster, monkeypatch):
    import psycopg

    client = TestClient(api.create_app(sm=object()))
    record = bound_database
    with psycopg.connect(pg_cluster.conninfo(record.database_name), autocommit=True) as admin:
        def snapshot():
            return admin.execute("SELECT xmin::text, epoch FROM sw_meta.datastore_singleton").fetchone()

        original = snapshot()
        _ready(client, monkeypatch, record.mode)
        assert snapshot() == original
        admin.execute("UPDATE sw_meta.datastore_singleton SET cutover_id = 'different'")
        _ready(client, monkeypatch, record.mode, "database_binding_mismatch")
        admin.execute("UPDATE sw_meta.datastore_singleton SET cutover_id = %s, generation = 3", (record.cutover_id,))
        _ready(client, monkeypatch, record.mode, "database_binding_mismatch")
        admin.execute("UPDATE sw_meta.datastore_singleton SET generation = 2")
    with dm.record_lock():
        dm.write_record(replace(record, system_identifier=str(int(record.system_identifier) + 1)))
    dm.forget_cache()
    _ready(client, monkeypatch, record.mode, "database_binding_mismatch")


def test_readiness_detects_stopped_cluster(bound_database, pg_cluster, monkeypatch):
    client = TestClient(api.create_app(sm=object()))
    _ready(client, monkeypatch, bound_database.mode)
    pg_cluster.stop(mode="fast")
    try:
        _ready(client, monkeypatch, bound_database.mode, "database_unreachable")
    finally:
        pg_cluster.start()
