"""Paired store workload for the reference export and current AT02 build.

The release-wide suite result is a separate gate. Matching this workload alone cannot certify release-wide compatibility.
"""
from __future__ import annotations

from contextlib import contextmanager
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

from spoolwarden import config, enterprise, modules

# Keep the reference side independent of the candidate harness and its mode module.
_REFERENCE = importlib.util.find_spec("spoolwarden.datastore_mode") is None
pytestmark = [] if _REFERENCE else [pytest.mark.datastore_record]  # Candidate supplies its own authority.


@contextmanager
def _database(root, phase):
    """Use the real bootstrap without installing the cutover schema or touching a system cluster."""
    if phase == "home":
        yield
        return
    assert os.geteuid() != 0
    path = Path(os.environ["AT02_RIG_DIR"]) / "rig_lib.py"
    spec = importlib.util.spec_from_file_location("at02_legacy_rig", path)
    rig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rig)
    bins = rig._pg_bins()
    stage = root / "legacy"
    owner = uuid4().hex
    rig._init_stage_marker(stage, owner)
    try:
        pgdata = stage / "primary" / "pgdata"
        rig._init_cluster(bins["initdb"], pgdata)
        port = rig._start_cluster(bins["pg_ctl"], pgdata, pgdata.parent / "sock")
        rig._psql_file(bins["psql"], port, "postgres", rig._bootstrap_sql_path().read_text(encoding="utf-8"))
        assert rig._psql_query(bins["psql"], port, "spoolwarden", "SELECT 1", user="sw_helper_r") == "1"
        xml = config.paths().etc / "enterprise" / "database.xml"
        xml.parent.mkdir(exist_ok=True)
        xml.write_text(f'<enterprise-database><server mode="local" host="127.0.0.1" port="{port}" '
                       'dbname="spoolwarden"/></enterprise-database>', encoding="utf-8")
        def stop():    # for "stopped", once the record is written: with none, a stopped server holds the Hub (D667)
            rig._stop_cluster(bins["pg_ctl"], pgdata, mode="fast")
            assert not (pgdata / "postmaster.pid").exists()

        yield stop
    finally:
        rig.teardown_stage(stage, owner=owner)


def _snapshot(role, record, phase):
    """Run the same workload in fresh process caches on both sides of the comparison."""
    if not _REFERENCE:
        from spoolwarden import datastore_mode as dm
        dm.record_path = lambda: record
        assert dm.read_mode().mode == (dm.HOME if phase == "home" else dm.LEGACY_SPLIT)
    gate = getattr(enterprise, "auth_enabled", enterprise.is_enabled)
    assert gate(config.load()) == (phase != "home")
    if phase != "home":
        from spoolwarden.enterprise.store import conninfo
        import psycopg
        cfg = conninfo.load_config()
        params = conninfo.build_conninfo_params(cfg, "helper_r")
        assert params["host"] == "127.0.0.1"
        try:
            with psycopg.connect(**params) as conn:
                assert conn.execute("SELECT 1").fetchone() == (1,)
        except psycopg.OperationalError:
            assert phase == "stopped"
        else:
            assert phase == "legacy"

    if role == "hub":
        from spoolwarden.reader_tokens import TokenStore
        assert TokenStore().list()[0]["name"] == "fixture"
    elif role == "station":
        from spoolwarden import station_client
        assert station_client.pin_get("reader", "localhost") == "a" * 64
    elif role == "web":
        from spoolwarden.web.event_outbox import Outbox
        assert Outbox().pending()[0]["data"]["value"] == "fixture"
    elif role in ("inventory", "moonraker"):
        from spoolwarden.native_inventory_service import create_app
        from starlette.testclient import TestClient
        service = create_app(record.parent.parent / "native" / "inventory.db", moonraker_only=role == "moonraker")
        with TestClient(service, base_url="http://localhost") as client:
            response = client.get("/api/v1/spool/1")
            assert response.status_code == 404, response.status_code
    else:
        from spoolwarden import cli
        assert cli.main(["catalog", "status"]) == 0


@pytest.mark.parametrize("phase", ["home", "legacy", "stopped"])
def test_at02_10_11_store_parity(phase, tmp_path, monkeypatch, at02_trace, at02_paths, at02_apply_record):
    from spoolwarden import native_inventory_service, reader_tokens, station_client
    from spoolwarden.web.event_outbox import Outbox

    assert _REFERENCE == (os.environ["AT02_TRACE_MODE"] == "reference")
    for name in ("ETC", "STATE", "WEB_STATE", "OPT", "BACKUPS", "SETUP_RUN"):
        folder = tmp_path / name.lower()
        folder.mkdir()
        at02_paths(name, folder)
    at02_paths("NO_SYSTEMD", "1")
    at02_paths("FAILED_DIR", tmp_path / "state" / "failed")
    db = tmp_path / "native" / "inventory.db"
    db.parent.mkdir()
    at02_paths("NATIVE_INVENTORY_DB", db)
    cfg = {"modules": {"server": True, "enterprise": phase != "home"}}
    modules.native_settings(cfg)
    config.save(cfg)
    record = tmp_path / "authority" / "datastore-mode.xml"
    with _database(tmp_path, phase) as stop:
        if not _REFERENCE:
            from spoolwarden import datastore_mode as dm
            monkeypatch.setattr(dm, "record_path", lambda: record)
            monkeypatch.setattr(dm, "seal_roots", lambda: (config.paths().state, config.paths().etc,
                                                             config.paths().web, db.parent))
            if phase != "home":    # the record's writer asks as the account postgres; the case is no root
                import psycopg
                from spoolwarden.enterprise.store import conninfo
                from spoolwarden.enterprise.store.restore import command
                monkeypatch.setattr(command, "connect", lambda name, autocommit: psycopg.connect(
                    host="127.0.0.1", port=conninfo.load_config().port, dbname=name, user="postgres",
                    autocommit=autocommit, connect_timeout=5))
            dm.forget_cache()
            at02_apply_record()
            assert dm.parse(record.read_bytes()).mode == (dm.HOME if phase == "home" else dm.LEGACY_SPLIT)
        if phase == "stopped":
            stop()

        # Setup is outside the evidence window. Give every reader a real store to open.
        native_inventory_service.init_empty(db, db.with_name("inventory-meta.db"))
        reader_tokens.TokenStore().issue("fixture")
        station_client.pin_set("reader", "localhost", "a" * 64)
        Outbox().add("auth.denied", {}, None, {"value": "fixture"}, "2026-01-01T00:00:00Z")
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
        for role in ("hub", "station", "web", "inventory", "moonraker", "cli"):
            with at02_trace(profile="home" if phase == "home" else "legacy"):
                subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), role, str(record), phase],
                               env=env, stdin=subprocess.DEVNULL, check=True, timeout=45)


if __name__ == "__main__":
    _snapshot(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
