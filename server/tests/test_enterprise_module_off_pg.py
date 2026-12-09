"""Invariant 12 Module-OFF proof (revision 5 §14.3).

Proves that when the Enterprise module is OFF:
1. A clean subprocess starting the Starlette app, serving `/api/hub` and `/api/info`, and running a
   scheduler/events pass never imports `psycopg`, `psycopg_pool`, or `jwt`.
2. With the module turned off after use (the key `enterprise: false`, a `database.xml` naming a live PostgreSQL test
   cluster), a subprocess serving the kit API and the setup page, writing events, running the Enterprise scheduler's
   pass and the `modules apply` steps of its plan connects to nothing: no socket reaches the cluster, and
   `pg_stat_activity` shows zero `spoolwarden-*` connections.
3. `apply.plan(...)` of a never-configured module emits zero PostgreSQL apt packages, zero `enterprise_db` actions,
   zero PG systemd drop-ins (`40-enterprise-db.conf`, `41-enterprise-db-remote.conf`), and zero
   `filament-kit-db-maint.timer`; with the explicit `enterprise: false` its one `enterprise_db off` step carries
   nothing after the apply that turned the module off.
4. The base-install `setup_helper.store_reply_events` / `ReplySink` path stays completely intact and
   writes helper events into the base-install XML file store without touching PostgreSQL.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import apply, audit_read, config, event_sink, events, pairing, setup_code, helper as setup_helper
from spoolwarden.apply import executor as apply_executor

SERVER_DIR = Path(__file__).resolve().parents[1]
PROOF_APP_NAME = "fk-module-off-proof"     # libpq's default application_name in the proof's subprocess (PGAPPNAME)
HOLD = "\nsys.stdout.flush()\nsys.stdin.readline()\n"   # the subprocess's last step: wait, its connections still open


def _proof_connections(conninfo: str) -> list[tuple[int, str]]:
    """The cluster's connections from a proof subprocess: the kit names its own `spoolwarden-*`, and any other
    libpq connection in that process takes PGAPPNAME."""
    import psycopg

    with psycopg.connect(conninfo) as conn:
        return [(int(pid), str(name)) for pid, name in conn.execute(
            "SELECT pid, application_name FROM pg_stat_activity "
            "WHERE application_name LIKE 'spoolwarden-%%' OR application_name = %s", (PROOF_APP_NAME,)).fetchall()]


def _run_held(script: str, env: dict, conninfo: str, timeout: float = 120) -> tuple[subprocess.CompletedProcess, list]:
    """Run `script` (ending in HOLD) and read the cluster's connections from it while it is still alive, after its
    work and before it exits (a connection is gone once its process ends). Returns the finished process and them."""
    proc = subprocess.Popen([sys.executable, "-c", script], env={**env, "PGAPPNAME": PROOF_APP_NAME},
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        first = proc.stdout.readline()          # the script's result line, printed before HOLD
        alive = proc.poll() is None
        during = _proof_connections(conninfo) if alive else None
        out, err = proc.communicate(input="\n")
    finally:
        timer.cancel()
    assert alive, f"the subprocess ended before the check:\nSTDOUT:\n{first}{out}\nSTDERR:\n{err}"
    return subprocess.CompletedProcess(proc.args, proc.returncode, first + out, err), during


def test_module_off_subprocess_never_imports_psycopg_or_connects_to_pg(tmp_path):
    """Subprocess check: start app, serve /api/hub & /api/info, run event write/read; psycopg not loaded."""
    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir(exist_ok=True)
    pairing.make_cert("fkhost", [], tmp_path / "etc")

    env = dict(os.environ)
    env["SPOOLWARDEN_ETC"] = str(tmp_path / "etc")
    env["SPOOLWARDEN_STATE"] = str(tmp_path / "state")
    env["SPOOLWARDEN_OPT"] = str(tmp_path / "opt")
    env["SPOOLWARDEN_BACKUPS"] = str(tmp_path / "backups")
    env["SPOOLWARDEN_NO_SYSTEMD"] = "1"
    env["PYTHONPATH"] = str(SERVER_DIR) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    script = r"""
import json, sys
from starlette.testclient import TestClient
from spoolwarden import api, config, events, modules, pairing

hub = {"placement": {"box_count": 2}, "modules": {"enterprise": False}}
modules.native_settings(hub)      # the settings a 0.8.0 Hub has: the built-in inventory
config.save(hub)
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
    """With a PostgreSQL cluster live and named by database.xml (the module was on once), a Module-OFF subprocess
    opens zero connections to it, whatever it serves or runs."""
    from sw_pg import write_database_xml

    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir(exist_ok=True)
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    write_database_xml(tmp_path / "etc", pg_cluster, "postgres")

    env = dict(os.environ)
    env["SPOOLWARDEN_ETC"] = str(tmp_path / "etc")
    env["SPOOLWARDEN_STATE"] = str(tmp_path / "state")
    env["SPOOLWARDEN_OPT"] = str(tmp_path / "opt")
    env["SPOOLWARDEN_BACKUPS"] = str(tmp_path / "backups")
    env["SPOOLWARDEN_NO_SYSTEMD"] = "1"
    env["PYTHONPATH"] = str(SERVER_DIR) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    env["SPOOLWARDEN_TEST_APPLY_ROOT"] = str(tmp_path / "root")
    # libpq connects below Python's socket layer, so the proof is that its driver is never loaded: with no psycopg
    # in the process, nothing in it can have connected to the cluster that database.xml names
    script = r"""
import json, os, sys
from pathlib import Path
from starlette.testclient import TestClient
from spoolwarden import api, apply, config, events, helper, modules, pairing, setup_page
from spoolwarden.apply import executor as apply_executor
from spoolwarden.enterprise import scheduler
hub = {"placement": {"box_count": 2}, "modules": {"server": True, "enterprise": False}}
modules.native_settings(hub)      # the settings a 0.8.0 Hub has: the built-in inventory
config.save(hub)
tok = pairing.redeem_code(pairing.issue("test-hub").code)
c = TestClient(api.create_app())
assert c.get("/api/hub", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
assert c.get("/api/info").json()["enterprise"]["enabled"] is False
page = setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"})
from starlette.applications import Starlette
s = TestClient(Starlette(routes=page.routes()), base_url="https://workshop-hub:8710")
assert s.get("/setup").status_code < 500
events.write("hub.started", {"type": "hub"}, {"type": "hub"})
assert scheduler.run_once() == {"skipped": "module_off"}
assert "psycopg" not in sys.modules
ex = apply._Exec(lambda cmd, **kw: apply.run_checked(["true"], capture_output=True), Path("."), Path(os.environ["SPOOLWARDEN_TEST_APPLY_ROOT"]))
ex.dry = False
steps = [a for a in apply.plan(config.load()) if a.kind in ("enterprise_db", "enterprise_egress_dropin")]
assert ("enterprise_db", "off") in [(a.kind, a.arg) for a in steps], steps
for _ in range(2):
    for a in steps:
        apply_executor._step(ex, a)
print(json.dumps({"psycopg_loaded": sorted(m for m in sys.modules
                                            if m.split(".")[0] in ("psycopg", "psycopg_c", "psycopg_binary"))}))
""" + HOLD
    (tmp_path / "root").mkdir(exist_ok=True)
    conninfo = f"host={pg_cluster.connect_host} port={pg_cluster.port} user=postgres dbname=postgres"
    proc, during = _run_held(script, env, conninfo)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[0])["psycopg_loaded"] == [], proc.stdout
    # read while the subprocess still runs: a connection it held would show here
    assert during == [], f"unexpected PG connections while Enterprise module is OFF: {during}"


def test_rg060_the_connection_check_sees_a_connection_the_subprocess_holds(pg_cluster):
    """The check above can fail: a subprocess holding a connection shows while it runs, and a query made only after
    it exited (what the check did before) finds nothing."""
    conninfo = f"host={pg_cluster.connect_host} port={pg_cluster.port} user=postgres dbname=postgres"
    env = dict(os.environ, SPOOLWARDEN_PROOF_CONNINFO=conninfo)
    script = r"""
import os, sys, psycopg
conn = psycopg.connect(os.environ["SPOOLWARDEN_PROOF_CONNINFO"])
print("held")
""" + HOLD
    proc, during = _run_held(script, env, conninfo)
    assert proc.returncode == 0, proc.stderr
    assert [name for _pid, name in during] == [PROOF_APP_NAME]
    deadline = time.monotonic() + 10                # the server ends the backend just after the client exits
    while _proof_connections(conninfo) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _proof_connections(conninfo) == []


def test_module_off_apply_plan_has_zero_pg_actions_packages_or_units(tmp_path, monkeypatch):
    """Module OFF: apply.plan produces no enterprise_db action, no postgresql packages, and no db-maint timer."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    config.save({**NATIVE, "placement": {"box_count": 2}, "modules": {"server": True}})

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


def test_module_off_explicit_false_key_plans_one_off_step_that_carries_nothing_later(tmp_path, monkeypatch):
    """`enterprise: false` (turned off once) keeps one `enterprise_db off` step in every plan; only the apply that
    turned the module off (its database drop-ins still there) carries the events."""
    from spoolwarden.enterprise.store import cluster
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    config.save({**NATIVE, "placement": {"box_count": 2}, "modules": {"server": True, "enterprise": False}})
    (tmp_path / "etc" / "enterprise").mkdir()
    (tmp_path / "etc" / "enterprise" / "database.xml").write_text('<enterprise-database version="1"/>\n',
                                                                    encoding="utf-8")
    actions = apply.plan(config.load())
    assert [(a.kind, a.arg) for a in actions if a.kind == "enterprise_db"] == [("enterprise_db", "off")]
    carried: list[int] = []
    monkeypatch.setattr(cluster, "carry_events_to_files", lambda **kw: carried.append(1) or 0)
    monkeypatch.setattr(cluster, "cluster_info", lambda **kw: None)
    ex = apply._Exec(lambda cmd: None, tmp_path, tmp_path / "root")
    ex.dry = False
    apply_executor._enterprise_db(ex, "off")
    assert carried == []


def test_module_off_store_reply_events_remains_intact(tmp_path, monkeypatch):
    """Plan Review 2 Change 1: base-install Enterprise-OFF helper replies still carry events stored by store_reply_events."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({**NATIVE, "placement": {"box_count": 2}, "modules": {"enterprise": False}})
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
