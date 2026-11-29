"""Invariant 12 Module-OFF proof (revision 5 §14.3).

Proves that when the Enterprise module is OFF:
1. A clean subprocess starting the Starlette app, serving `/api/hub` and `/api/info`, and running a
   scheduler/events pass never imports `psycopg`, `psycopg_pool`, or `jwt`.
2. When a PostgreSQL test cluster is running, `pg_stat_activity` shows zero `spoolwarden-*` connections
   opened by the Module-OFF subprocess.
3. `apply.plan(...)` emits zero PostgreSQL apt packages, zero `enterprise_db` actions, zero PG systemd
   drop-ins (`40-enterprise-db.conf`, `41-enterprise-db-remote.conf`), and zero `filament-kit-db-maint.timer`.
4. The base-install `setup_helper.store_reply_events` / `ReplySink` path stays completely intact and
   writes helper events into the base-install XML file store without touching PostgreSQL.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from filament_kit import apply, audit_read, config, event_sink, events, pairing, setup_code, setup_helper

SERVER_DIR = Path(__file__).resolve().parents[1]


def test_module_off_subprocess_never_imports_psycopg_or_connects_to_pg(tmp_path):
    """Subprocess check: start app, serve /api/hub & /api/info, run event write/read; psycopg not loaded."""
    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir(exist_ok=True)
    pairing.make_cert("fkhost", [], tmp_path / "etc")

    env = dict(os.environ)
    env["FK_ETC"] = str(tmp_path / "etc")
    env["FK_STATE"] = str(tmp_path / "state")
    env["FK_OPT"] = str(tmp_path / "opt")
    env["FK_BACKUPS"] = str(tmp_path / "backups")
    env["FK_NO_SYSTEMD"] = "1"
    env["PYTHONPATH"] = str(SERVER_DIR) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    script = r"""
import json, sys
from starlette.testclient import TestClient
from filament_kit import api, config, events, modules, pairing

config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
assert "enterprise" not in modules.enabled(config.load())

tok = pairing.redeem_code(pairing.issue("test-hub").code)
app = api.create_app()
c = TestClient(app)
r_hub = c.get("/api/hub", headers={"Authorization": f"Bearer {tok}"})
r_info = c.get("/api/info")
ev = events.write("hub.started", {"type": "hub"}, {"type": "hub"})
read_back = events.read()

out = {
    "hub_status": r_hub.status_code,
    "info_status": r_info.status_code,
    "enterprise_enabled": r_info.json().get("enterprise", {}).get("enabled"),
    "event_id": ev["id"],
    "event_count": len(read_back["events"]),
    "psycopg_loaded": "psycopg" in sys.modules,
    "psycopg_pool_loaded": "psycopg_pool" in sys.modules,
    "jwt_loaded": "jwt" in sys.modules,
}
print(json.dumps(out))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["hub_status"] == 200
    assert data["info_status"] == 200
    assert data["enterprise_enabled"] is False
    assert data["event_id"] == 1
    assert data["event_count"] == 1
    assert data["psycopg_loaded"] is False, "psycopg was imported while Enterprise module is OFF"
    assert data["psycopg_pool_loaded"] is False, "psycopg_pool was imported while Enterprise module is OFF"
    assert data["jwt_loaded"] is False, "PyJWT was imported while Enterprise module is OFF"
    # Base-install XML event store was used
    assert list((tmp_path / "state" / "events").glob("????-??.xml"))


def test_module_off_opens_zero_pg_connections_on_running_cluster(tmp_path, pg_cluster):
    """With a PostgreSQL cluster live, a Module-OFF Hub subprocess opens zero `spoolwarden-*` connections."""
    import psycopg

    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir(exist_ok=True)
    pairing.make_cert("fkhost", [], tmp_path / "etc")

    env = dict(os.environ)
    env["FK_ETC"] = str(tmp_path / "etc")
    env["FK_STATE"] = str(tmp_path / "state")
    env["FK_OPT"] = str(tmp_path / "opt")
    env["FK_BACKUPS"] = str(tmp_path / "backups")
    env["FK_NO_SYSTEMD"] = "1"
    env["PYTHONPATH"] = str(SERVER_DIR) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    script = r"""
import sys
from starlette.testclient import TestClient
from filament_kit import api, config, events, pairing
config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
tok = pairing.redeem_code(pairing.issue("test-hub").code)
c = TestClient(api.create_app())
assert c.get("/api/hub", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
assert c.get("/api/info").json()["enterprise"]["enabled"] is False
events.write("hub.started", {"type": "hub"}, {"type": "hub"})
assert "psycopg" not in sys.modules
"""
    proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr

    conninfo = f"host={pg_cluster.connect_host} port={pg_cluster.port} user=postgres dbname=postgres"
    with psycopg.connect(conninfo) as conn:
        rows = conn.execute(
            "SELECT application_name FROM pg_stat_activity WHERE application_name LIKE 'spoolwarden-%'"
        ).fetchall()
    assert rows == [], f"unexpected PG connections while Enterprise module is OFF: {rows}"


def test_module_off_apply_plan_has_zero_pg_actions_packages_or_units(tmp_path, monkeypatch):
    """Module OFF: apply.plan produces no enterprise_db action, no postgresql packages, and no db-maint timer."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    config.save({"placement": {"box_count": 2}, "modules": {"server": True, "spoolman": True}})

    actions = apply.plan(config.load())
    kinds = {a.kind for a in actions}
    assert "enterprise_db" not in kinds
    for a in actions:
        target = str(getattr(a, "target", "") or "")
        detail = str(getattr(a, "detail", "") or "")
        combined = f"{a.kind} {target} {detail}".lower()
        assert "postgresql" not in combined, f"unexpected PG package/action when Enterprise OFF: {a}"
        assert "filament-kit-db-maint" not in combined, f"unexpected db-maint timer when Enterprise OFF: {a}"
        assert "40-enterprise-db" not in combined, f"unexpected PG drop-in when Enterprise OFF: {a}"
        assert "41-enterprise-db-remote" not in combined, f"unexpected remote PG drop-in when Enterprise OFF: {a}"


def test_module_off_store_reply_events_remains_intact(tmp_path, monkeypatch):
    """Plan Review 2 Change 1: base-install Enterprise-OFF helper replies still carry events stored by store_reply_events."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
    setup_code.write("13572468")
    setup_helper._REPLY_EVENTS.clear()
    event_sink.set_sink(None)

    reply = setup_helper.handle({
        "op": "key_set",
        "code": "13572468",
        "client": "loopback",
        "key": "sk-ant-test-12345678",
    })
    assert reply.get("ok") is True
    assert reply.get("events"), "Enterprise-OFF helper reply must still carry base-install reply events"

    event_sink.set_sink(event_sink.StoreSink())
    try:
        setup_helper.store_reply_events(reply)
    finally:
        event_sink.set_sink(None)
    # a store read hides security events unless it carries a decision; with the module off nothing is hidden
    stored = events.read(audit=audit_read.decide(None, module_on=False))["events"]
    assert any(ev["kind"] == "settings.changed" for ev in stored), stored
    assert list((tmp_path / "state" / "events").glob("????-??.xml"))
