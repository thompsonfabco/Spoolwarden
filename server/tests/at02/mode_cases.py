"""Explicit AT02 acceptance cases. Only AT02-12 applies to the Windows Hub."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import weakref
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode as dm, moved_store

pytestmark = pytest.mark.datastore_record  # All processes in a case see the same temporary authority.
linux = pytest.mark.skipif(os.name == "nt", reason="The Windows Hub has a fixed HOME reader")  # POSIX record cases.
_ROLES = ("hub", "web", "inventory", "moonraker", "station", "cli")  # Six independent process caches.


@pytest.fixture
def site(tmp_path, monkeypatch, at02_paths):
    for key in ("ETC", "STATE", "WEB_STATE", "BACKUPS", "OPT", "SETUP_RUN"):
        folder = tmp_path / key.lower()
        folder.mkdir()
        at02_paths(key, folder)
    at02_paths("NO_SYSTEMD", "1")
    at02_paths("NATIVE_INVENTORY_DB", tmp_path / "state" / "inventory.db")
    at02_paths("FAILED_DIR", tmp_path / "state" / "failed")
    assert config.paths().etc == tmp_path / "etc" and config.paths().state == tmp_path / "state"
    authority = tmp_path / "authority"
    authority.mkdir()
    monkeypatch.setattr(dm, "record_path", lambda: authority / dm.RECORD_NAME)
    monkeypatch.setattr(dm, "seal_roots", lambda: (config.paths().etc, config.paths().state, config.paths().web))
    dm.forget_cache()
    yield tmp_path
    dm.forget_cache()


def _install(record):
    with dm.record_lock():
        dm.write_record(record)


def _child(role, path, expect):
    """Each role imports its own entry boundary and reads the same record without inheriting a warm cache."""
    dm.record_path = lambda: path
    mode = dm.health_fields()
    assert mode["mode"] == expect, (role, mode)
    denied = expect in (dm.MIGRATING, dm.RECOVERY_REQUIRED, dm.ENTERPRISE_PG)
    if role == "cli":
        from spoolwarden import cli
        # 1 also on PostgreSQL: no Hub runs here
        assert cli.main(["datastore", "show"]) == int(expect == dm.ENTERPRISE_PG or not dm.read_mode().ok)
        if denied:
            assert cli.main(["catalog", "rollback", "--yes", "--json"]) == 1
    elif role in ("inventory", "moonraker"):
        from starlette.testclient import TestClient
        from spoolwarden.native_inventory_service import create_app
        db = config.paths().state / "inventory.db"
        app = create_app(db, moonraker_only=role == "moonraker")
        with TestClient(app, base_url="http://localhost") as client:
            if denied:
                r = client.get("/api/v1/spool/1")
                assert r.status_code == 503 and r.json()["mode"] == expect, r.text
                assert r.json()["code"] == dm.REFUSAL_CODE and r.json()["action"]
            else:
                assert dm.guard_store("I01", db).mode == expect
    else:
        if role == "hub":
            from spoolwarden.reader_tokens import TokenStore
            operation = TokenStore().list
        elif role == "web":
            from spoolwarden.web.event_outbox import Outbox
            operation = Outbox().pending
            if expect == dm.ENTERPRISE_PG:  # the outbox stays a file there (PG_FILE_EXCEPTIONS); push.xml has moved
                from spoolwarden.web import push
                operation()
                operation = push.Store(push.state_dir() / "push.xml").subs
        else:
            from spoolwarden import station_client
            operation = lambda: station_client.pin_get("reader", "localhost")
        if role in ("hub", "station") and expect == dm.ENTERPRISE_PG:    # their store is in the database: none answers
            with pytest.raises(moved_store.Unreachable):
                operation()
        elif denied:
            with pytest.raises(dm.DatastoreRefused) as refusal:
                operation()
            assert refusal.value.mode == expect
        else:
            operation()
    print(json.dumps(mode))


def _command(role, expect):
    return [sys.executable, "-B", str(Path(__file__).resolve()), role, str(dm.record_path()), expect]


def _env():
    return {**os.environ, "PYTHONPATH": os.pathsep.join(
        (str(Path(__file__).resolve().parents[2]), os.environ.get("PYTHONPATH", "")))}


def _agree(expected):
    state = dm.health_fields()
    assert state["mode"] == expected

    def probe(role):
        result = subprocess.run(_command(role, expected), env=_env(), capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=45)
        assert result.returncode == 0, (role, result.stdout, result.stderr)
        assert json.loads(result.stdout.splitlines()[-1]) == state, role

    # Keep the six processes separate but bound parallel cold imports even under xdist.
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(probe, _ROLES))


@linux
@pytest.mark.parametrize("damage", ["checksum", "mode", "version", "short", "unreadable", "missing"])
def test_at02_3_and_14_damaged_record(site, damage, at02_trace):
    rec = dm.Record(dm.ENTERPRISE_PG, cutover_id="cut", database_name="hub", system_identifier="10", epoch=2)
    raw = dm.render(rec)
    path = dm.record_path()
    if damage == "unreadable":
        # An unprivileged reader gets EACCES. Root can read mode 000, so use the no-follow refusal there.
        if os.geteuid() == 0:
            target = site / "private"
            target.write_bytes(raw)
            path.symlink_to(target)
        else:
            path.write_bytes(raw)
            path.chmod(0)
    elif damage == "mode":
        # Recompute the checksum over the unknown mode so the mode check fails independently.
        unknown = replace(rec, mode="UNKNOWN")
        path.write_bytes(dm.render(unknown))
        assert dm.checksum(unknown).encode() in path.read_bytes()
        with pytest.raises(dm.RecordDamaged, match="unknown mode"):
            dm.parse(path.read_bytes())
    elif damage != "missing":
        path.write_bytes({
            "checksum": raw.replace(b"<epoch>2<", b"<epoch>3<"),
            "version": raw.replace(b'version="1"', b'version="99"'),
            "short": raw[:len(raw) // 2],
        }[damage])
    assert dm.read_mode().reason == ("record_missing" if damage == "missing" else "record_unreadable")
    with at02_trace():
        _agree(dm.RECOVERY_REQUIRED)


@linux
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT, dm.ENTERPRISE_PG, dm.RECOVERY_REQUIRED])
def test_at02_14_valid_record(site, mode):
    rec = dm.Record(mode)
    if mode == dm.ENTERPRISE_PG:
        rec = dm.Record(mode, cutover_id="cut", database_name="hub", system_identifier="10", epoch=2)
    _install(rec)
    _agree(mode)


@linux
def test_at02_5_and_14_lost_record_with_seals(site, at02_trace, at02_apply_record):
    _install(dm.Record(dm.ENTERPRISE_PG, cutover_id="cut", database_name="hub", system_identifier="10", epoch=2))
    assert dm.read_mode().mode == dm.ENTERPRISE_PG
    dm.seal_path(config.paths().state / "inventory.db").write_text("cut", encoding="utf-8")
    dm.record_path().unlink()
    with at02_trace():
        _agree(dm.RECOVERY_REQUIRED)
    at02_apply_record()
    assert dm.parse(dm.record_path().read_bytes()).reason == "sealed_source"
    with at02_trace():
        _agree(dm.RECOVERY_REQUIRED)


@linux
@pytest.mark.parametrize("fact,expected", [
    ("settings-denied", None), ("folder-denied", None), ("absent", dm.HOME),
    (dm.DB_ROW, dm.RECOVERY_REQUIRED), (dm.DB_UNREADABLE, dm.RECOVERY_REQUIRED),
    (dm.DB_NO_ROW, dm.LEGACY_SPLIT), (dm.DB_NO_ANSWER, dm.LEGACY_SPLIT),
])
def test_at02_14_root_rules(site, monkeypatch, fact, expected, at02_apply_record):
    # Only the database's reply or an OS access failure is injected. Scan, decision and publication are real.
    etc = config.paths().etc
    if fact.endswith("-denied"):
        denied = etc / ("config.xml" if fact == "settings-denied" else "enterprise")
        read = dm._readable
        monkeypatch.setattr(dm, "_readable", lambda p: "Permission denied" if p == denied else read(p))
    elif fact != "absent":
        (etc / "enterprise").mkdir()
        (etc / "enterprise" / "database.xml").write_text("<database/>", encoding="utf-8")
        monkeypatch.setattr(dm, "probe_database", lambda p: (fact, "fixture"))
    at02_apply_record()
    if expected is None:
        assert not dm.record_path().exists() and dm.read_mode().reason == "record_missing"
    else:
        assert dm.parse(dm.record_path().read_bytes()).mode == expected
    _agree(expected or dm.RECOVERY_REQUIRED)


@linux
def test_at02_13_maintenance(site, monkeypatch, at02_trace, capsys):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden import cli, reader_tokens, status
    from spoolwarden.api import routes_core
    from spoolwarden.helper import _jobs
    from spoolwarden.web import app as web

    with Path(os.environ["AT02_GUARD_LIST"]).open(encoding="utf-8-sig", newline="") as fh:
        codes = {row["code"] for row in csv.DictReader(fh)}
    assert {"I01", "I02", "C17", "C29", "O01", "E10", dm.GUARD_GENERIC} <= codes
    _install(dm.Record(dm.LEGACY_SPLIT))
    warm = reader_tokens.TokenStore()
    assert warm.list() == []
    with dm.transition_lock() as held:
        dm.enter_migrating(held)
        with at02_trace():
            _agree(dm.MIGRATING)
            with pytest.raises(dm.DatastoreRefused) as hot:
                warm.list()
            assert hot.value.reason == "migrating"
            # The mode gate is common to all rows. The group suites additionally drive each writer.
            for code in sorted(codes):
                with pytest.raises(dm.DatastoreRefused) as refused:
                    dm.guard_store(code, None if code == dm.GUARD_GENERIC else site / "state" / code)
                assert refused.value.reason == "migrating"
            for backend in ("sqlite", "postgresql"):
                with pytest.raises(dm.DatastoreRefused) as refused:
                    dm.guard_store("O01", site / "state" / "events", backend=backend)
                assert refused.value.reason == "migrating"
            row, = status.datastore_rows()
            assert row.state == status.FAIL and "maintenance" in row.text and row.fix == dm.ACTIONS["migrating"]
            routes = [Route("/api/health", routes_core.health_get), Route("/health", web.health)]
            with TestClient(Starlette(routes=routes)) as client:
                response = client.get("/api/health")
                assert response.status_code == 503
                assert response.json()["datastore"]["state"] == "maintenance"
                assert response.json()["reason"] == "migrating"
                response = client.get("/health")
                assert response.status_code == 200 and response.text == "ok"
                assert response.headers["x-spoolwarden-datastore-state"] == "maintenance"

            capsys.readouterr()
            assert cli.main(["catalog", "rollback", "--yes", "--json"]) == 1
            assert json.loads(capsys.readouterr().out)["reason"] == "migrating"

        # The setup wrapper writes a job log as usual. Its only command is the same guarded CLI writer.
        monkeypatch.setenv("PYTHONPATH", _env()["PYTHONPATH"])
        cmd = _command("job", dm.MIGRATING)
        assert _jobs.run_dir() == site / "setup_run"
        if os.geteuid() == 0:
            # A bare testbox may lack the installed setup group. Keep the log private to the fixture.
            with _jobs.job_log().open("w", encoding="utf-8") as fh:
                rc = _jobs._exec_job_cmd("library_rollback", cmd, fh)
        else:
            rc = _jobs.run_job("library_rollback", cmd=cmd)
        log = _jobs.job_log().read_text(encoding="utf-8")
        assert rc == 1 and "migrating" in log and dm.REFUSAL_CODE in log
        assert not (config.paths().state / "profiles" / "rebuild-request").exists()
        assert dm.check_start()[0] == 0 and dm.read_mode().mode == dm.MIGRATING

    assert cli.main(["datastore", "check-start"]) == 0
    restored = dm.read_mode()
    assert restored.mode == dm.LEGACY_SPLIT and restored.record.generation == 3
    assert warm.list() == []


def test_at02_12_demo_and_windows_home(site, mountable, monkeypatch):
    from spoolwarden import demo, event_sink
    from spoolwarden.demo import printers
    from spoolwarden.inventory_client import InventoryClient

    if dm.windows():
        dm.record_path().write_bytes(dm.render(dm.Record(dm.MIGRATING, earlier_mode=dm.HOME)))
        assert dm.read_mode().mode == dm.HOME
        assert dm.guard_store("I01", site / "never-opened.db").mode == dm.HOME
        assert not dm.enterprise_auth_forced()
        assert dm.establish().state.mode == dm.HOME
        assert dm.parse(dm.record_path().read_bytes()).mode == dm.MIGRATING
        return

    _install(dm.Record(dm.HOME))
    before = dm.record_path().read_bytes()
    sign_in = dm.enterprise_auth_forced()
    monkeypatch.setattr(event_sink, "runs", event_sink.RunBook())
    monkeypatch.setattr(printers, "_switches", weakref.WeakSet())
    monkeypatch.setattr(printers, "_made", weakref.WeakSet())
    demo.start(spoolman=SimpleNamespace(get=lambda path: []), registry_load=lambda: {})
    try:
        target = demo.where(config.paths().state / "inventory.xml", "inventory.xml")
        assert target == config.paths().state / "demo" / "inventory.xml"
        baseline = target.read_bytes()

        def outside_demo():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in site.rglob("*")
                    if p.is_file() and demo.folder() not in p.parents}

        saved = outside_demo()
        client = InventoryClient("http://127.0.0.1:1")
        company = client.post("vendor", {"name": "AT02 demo", "empty_spool_weight": 120})
        assert company["name"] == "AT02 demo" and target.read_bytes() != baseline
        assert outside_demo() == saved
        assert dm.record_path().read_bytes() == before and dm.read_mode().mode == dm.HOME
        assert dm.enterprise_auth_forced() == sign_in
    finally:
        demo.leave()


if __name__ == "__main__":
    if sys.argv[1] == "job":
        from spoolwarden import cli
        dm.record_path = lambda: Path(sys.argv[2])
        raise SystemExit(cli.main(["catalog", "rollback", "--yes", "--json"]))
    _child(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
