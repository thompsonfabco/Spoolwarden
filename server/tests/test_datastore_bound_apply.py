"""Applying saved server settings after PostgreSQL takes ownership of the inventory."""
import hashlib
import json
import os
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing, nullcontext
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.testclient import TestClient

from fakes.hub_settings import NATIVE, hub_modules
from spoolwarden import api, apply, cli, config, datastore_mode as dm, output, pg_release
from spoolwarden import hostlayout, inventory_api_clients, inventory_migration, library, moonraker_takeover as takeover, updates
from spoolwarden.apply import executor, systemd_units
from spoolwarden.apply.plan import ENTERPRISE_PG_SKIPS, LISTENER_SOURCE, Action
from spoolwarden.cli import context
from spoolwarden.enterprise.store import cluster, event_import, migrate
from spoolwarden.inventory_backends import NATIVE_UNIT
from test_datastore_ready import bound_database  # noqa: F401 - shared PostgreSQL fixture

# These cases install a temporary Linux mode record and use its real transition lock.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name != "posix", reason="Linux apply")]


@pytest.fixture
def installation(tmp_path, monkeypatch, request):
    etc = tmp_path / "etc"
    xml = etc / "enterprise" / "database.xml"
    xml.parent.mkdir(parents=True)
    xml.write_text("<database/>", encoding="utf-8")
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    db = tmp_path / "inventory" / "inventory.db"
    db.parent.mkdir()
    meta = db.with_name("inventory-meta.db")
    for path in (db, meta):
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE existing (id INTEGER PRIMARY KEY)")
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(db))
    monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)
    record = tmp_path / "authority" / dm.RECORD_NAME
    record.parent.mkdir()
    monkeypatch.setattr(dm, "record_path", lambda: record)

    # Both the mode reader and the executor must see the same already-rooted fixture paths.
    def under(root, path):
        return Path(path) if Path(path).is_relative_to(root) else systemd_units._under(root, path)

    def write_mode(mode):
        rec = (dm.Record(mode, cutover_id="c1", database_name="hub", system_identifier="10", epoch=1)
               if mode == dm.ENTERPRISE_PG else dm.Record(mode))
        record.write_bytes(dm.render(rec))
        dm.forget_cache()
        assert dm.read_mode().mode == mode

    monkeypatch.setattr(executor, "_under", under)
    cfg = config._merge(config.DEFAULTS, {**NATIVE, "modules": hub_modules({"server", "enterprise"})})
    if module := getattr(request, "param", None):
        cfg["modules"][module] = True
        if module == "web":
            cfg["web"]["public_url"] = "https://hub.example.test"
    monkeypatch.setattr(config, "load_raw", lambda: deepcopy(cfg))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    save = Mock()
    monkeypatch.setattr(config, "save", save)
    write_mode(dm.LEGACY_SPLIT)
    # An action list can outlive the mode in which it was planned.
    with monkeypatch.context() as local:
        local.setattr(library, "load", lambda: SimpleNamespace(source="none"))
        prepared = apply.plan(cfg)
    write_mode(dm.ENTERPRISE_PG)
    before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in db.parent.iterdir()}
    connect = Mock(side_effect=AssertionError("apply opened a SQLite database"))
    monkeypatch.setattr(sqlite3, "connect", connect)
    try:
        yield cfg, prepared
    finally:
        dm.forget_cache()
        output.reset()
        save.assert_not_called()
        connect.assert_not_called()
        assert {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in db.parent.iterdir()} == before


def _install_probe(monkeypatch, request):
    monkeypatch.setattr(executor, "_is_tty", lambda: False)
    monkeypatch.setattr(executor, "SERVER_WAIT_NO_TERMINAL", 1)
    opener = SimpleNamespace(open=request)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: opener)


def test_finish_uses_the_mode_under_the_execution_root(installation, tmp_path, monkeypatch):
    cfg, _ = installation
    root = tmp_path / "preview"
    host = dm.record_path()
    preview = systemd_units._under(root, host)
    preview.parent.mkdir(parents=True)
    preview.write_bytes(host.read_bytes())
    host.write_bytes(dm.render(dm.Record(dm.HOME)))
    dm.forget_cache()
    assert dm.read_mode().mode == dm.HOME
    assert dm.read_mode(preview).mode == dm.ENTERPRISE_PG

    probe = Mock(return_value=True)
    monkeypatch.setattr(executor, "_https_local_ok", probe)
    monkeypatch.setattr(executor.demo, "stop", lambda: None)
    monkeypatch.setattr(apply, "_firewall_note", lambda *args: None)
    executor.finish(cfg, run=lambda cmd: None, pairing=False, root=root)
    probe.assert_called_once_with(f"https://127.0.0.1:{cfg.get('port', 8710)}/api/ready")


@pytest.mark.parametrize("failure", ["plain", "wrong-mode", "wrong-reason", "wrong-status", "timeout", "sealed", "empty",
                                     dm.HOME, dm.LEGACY_SPLIT])
def test_unrelated_failures_do_not_count_as_server_start(installation, monkeypatch, failure):
    if failure in (dm.HOME, dm.LEGACY_SPLIT):
        dm.record_path().write_bytes(dm.render(dm.Record(failure)))
        dm.forget_cache()
        assert dm.read_mode().mode == failure
    fields = dm.refusal_fields(dm.DatastoreRefused("sealed_source", mode=dm.ENTERPRISE_PG))
    fields["error"] = fields.pop("code")
    if failure == "wrong-mode":
        fields["mode"] = dm.LEGACY_SPLIT
    if failure == "wrong-reason":
        fields["reason"] = "record_missing"
    body = b"service unavailable" if failure == "plain" else json.dumps(fields).encode()

    def fail(url, timeout):
        expected = "info" if failure in (dm.HOME, dm.LEGACY_SPLIT) else "ready"
        assert url == f"https://127.0.0.1:8710/api/{expected}"
        if failure == "empty":
            return nullcontext(SimpleNamespace(status=204))
        if failure == "timeout":
            raise TimeoutError()
        status = 502 if failure == "wrong-status" else 503
        raise urllib.error.HTTPError(url, status, "Unavailable", {"Content-Type": "application/json"}, BytesIO(body))

    _install_probe(monkeypatch, fail)
    monkeypatch.setattr(executor, "time", SimpleNamespace(sleep=lambda seconds: None))
    with pytest.raises(executor.ApplyError, match="did not answer"):
        executor._wait_for_server(8710)


@pytest.fixture
def installed_database(installation, request):
    """Bind the live database only after installation has written its initial settings and prepared the plan."""
    return request.getfixturevalue("bound_database")


@pytest.mark.parametrize("installation", [None, "library", "web"], indirect=True, ids=["server", "with-library", "with-web"])
def test_bound_server_can_plan_after_refused_disable(installation, installed_database, tmp_path, capsys, monkeypatch):
    cfg, prepared = installation
    with monkeypatch.context() as disable:
        execute = Mock()
        disable.setattr(context, "_run_apply", execute)
        assert cli.main(["modules", "disable", "enterprise", "--yes"]) == 1
        assert "uninstall flow" in " ".join(capsys.readouterr().err.split())
        execute.assert_not_called()
    assert config.load()["modules"]["enterprise"] is True

    # Use the live ASGI route and exception mapping. Only the loopback HTTPS transport is replaced.
    client = TestClient(api.create_app(sm=object()), base_url="https://127.0.0.1")
    replies = []

    def request_ready(url, timeout):
        assert url == f"https://127.0.0.1:{cfg['port']}/api/ready"
        response = client.get("/api/ready", follow_redirects=False)
        assert response.status_code == 200, response.json()
        replies.append(response.json())
        return nullcontext(SimpleNamespace(status=response.status_code))

    _install_probe(monkeypatch, request_ready)
    # Host provisioning is isolated. The owner and helper use the real disposable database.
    commands, actions = [], []
    guard = Mock(wraps=dm.guard_store)
    monkeypatch.setattr(dm, "guard_store", guard)
    read = Mock(side_effect=AssertionError("read retired client file"))
    imported = Mock(side_effect=AssertionError("read retired events"))
    monkeypatch.setattr(inventory_api_clients, "read_for_install", read)
    monkeypatch.setattr(event_import, "import_from_files", imported)
    # T04-3: the library state and the client list (I06) come from PostgreSQL; the listener is planned from them.
    catalog = Mock(return_value=SimpleNamespace(source="none"))
    monkeypatch.setattr(library, "load", catalog)
    clients = Mock(wraps=inventory_api_clients.load)
    monkeypatch.setattr(inventory_api_clients, "load", clients)
    listener = Mock(wraps=takeover.listener_actions)
    monkeypatch.setattr(takeover, "listener_actions", listener)
    web_state = Mock()
    monkeypatch.setattr(executor, "_web_state", web_state)
    monkeypatch.setattr(cluster, "provision_local_cluster", lambda **kw: (SimpleNamespace(major=16), False))
    owners = []

    def stub_run_migrations(connection):
        # The fixture singleton precedes its manifest entry. Only the migration gate is deferred.
        owners.append(connection.execute("SELECT current_database(), current_user").fetchone())
        return connection.execute("SELECT version FROM ops.schema_state WHERE singleton").fetchone()[0]

    monkeypatch.setattr(migrate, "run_migrations", stub_run_migrations)
    monkeypatch.setattr(executor, "_enterprise_db_was_off", lambda ex: False)
    for name in ("_enterprise_db_prep", "_server_setup", "_reader_fw", "_remote_off", "_enterprise_deps",
                 "_enterprise_key_mode", "_ensure_service_spool_parent", "_ensure_root_audit_spool",
                 "_write_enterprise_db_dropins", "_regrant_web_access", "_enterprise_egress_dropin"):
        monkeypatch.setattr(executor, name, Mock())
    monkeypatch.setattr(executor, "_wait_http", Mock())    # the native service answers from PostgreSQL
    monkeypatch.setattr(context, "_remember_network_lkg", Mock())
    monkeypatch.setattr(inventory_migration, "write_missing_report", lambda: False)
    monkeypatch.setattr(updates, "_read_state", lambda: {})
    monkeypatch.setattr(apply, "_firewall_note", Mock())
    original_cmd = systemd_units._Exec.cmd

    def host_command(ex, command):
        if command == [executor.WRAPPER, "status"]:
            commands.append(command)
        else:
            original_cmd(ex, command)

    monkeypatch.setattr(systemd_units._Exec, "cmd", host_command)

    def execute_plan(planned, **kwargs):
        actions.extend(planned)
        units = tmp_path / "resources" / "systemd"
        units.mkdir(parents=True)
        for action in planned:
            if action.kind == "install_unit":
                (units / action.arg).write_text("[Unit]\n", encoding="utf-8")
        executor.execute(planned, run=commands.append, root=tmp_path, resources=units.parent, **kwargs)

    monkeypatch.setattr(apply, "execute", execute_plan)
    assert cli.main(["modules", "apply", "--no-pair"]) == 0
    assert config.load_raw() == cfg and dm.read_mode().mode == dm.ENTERPRISE_PG
    assert owners == [(installed_database.database_name, "sw_owner")]
    assert replies == [{"ready": True, "mode": dm.ENTERPRISE_PG}]
    assert any(call.kwargs.get("backend") == "postgresql" for call in guard.call_args_list)
    assert [executor.WRAPPER, "status"] in commands
    read.assert_not_called()
    imported.assert_not_called()
    # T04-3 (changed ENTERPRISE_PG expectation): the library is read from PostgreSQL when it is on, never from files.
    assert catalog.called == bool(cfg["modules"]["library"])
    assert clients.called
    assert listener.called and all(call.args[1] == inventory_api_clients.EMPTY for call in listener.call_args_list)
    assert web_state.called == bool(cfg["modules"]["web"])
    # Stores that moved are guarded as PostgreSQL stores only; no retired file store is guarded or opened.
    retired = {"C12", "I01", "I02", "I06", "O01", "C09", "C10", "C11", "C17"}
    assert not [call for call in guard.call_args_list
                if call.args[0] in retired and call.kwargs.get("backend", "file") != "postgresql"]
    assert ["systemctl", "restart", NATIVE_UNIT] in commands

    # Every omitted local operation must have a reason. All unaffected actions keep their arguments and order.
    assert ENTERPRISE_PG_SKIPS == {
        "native_init": "I01", "native_meta_init": "I02", "ensure_fields": "I01", "import_from_files": "O01",
    }
    backup_units = apply._unit_files(hostlayout.BACKUP_TIMER)
    expected = []
    for a in prepared:
        if a.kind in ("native_init", "native_meta_init", "ensure_fields"):
            continue
        if a.kind == "disable" and a.arg in backup_units:
            continue
        if a == Action("disable", takeover.UNIT):
            # no listener: planned from the empty database list, marked, and its drop-in removed
            expected += [LISTENER_SOURCE, a, Action("remove_file", takeover.DROPIN)]
            continue
        if a == Action("install_unit", hostlayout.EGRESS_TIMER):
            expected += [Action("install_unit", u) for u in backup_units]
        if a == Action("enable", hostlayout.EGRESS_TIMER):
            expected.append(Action("enable", hostlayout.BACKUP_TIMER))
        expected.append(a)
    assert actions == expected


def test_bound_apply_leaves_existing_native_databases_alone(installation, tmp_path):
    _, prepared = installation
    kinds = [a.kind for a in prepared]
    prefix = prepared[:kinds.index("native_meta_init") + 1]
    assert [a.kind for a in prefix] == ["datastore_record", "user", "native_init", "native_meta_init"]
    commands = []
    apply.execute(prefix, run=commands.append, root=tmp_path, resources=tmp_path)
    assert all(cmd[0] == "id" for cmd in commands)
    assert dm.read_mode().mode == dm.ENTERPRISE_PG


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_local_plan_matches_original_actions(tmp_path, monkeypatch, mode):
    # Stable inventory path for this read-only plan. Only the temporary settings and record exist.
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", "/var/lib/spoolwarden-inventory/inventory.db")
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    record = tmp_path / dm.RECORD_NAME
    record.write_bytes(dm.render(dm.Record(mode)))
    monkeypatch.setattr(dm, "record_path", lambda: record)
    monkeypatch.setattr(pg_release, "package_major", lambda: 16)  # the hashes name 16, whatever this box runs
    dm.forget_cache()
    try:
        assert dm.read_mode().mode == mode
        cfg = config._merge(config.DEFAULTS, {**NATIVE, "modules": hub_modules({"server", "enterprise"})})
        actions = [(a.kind, a.arg) for a in apply.plan(cfg)]
        data = json.dumps(actions, sort_keys=True, separators=(",", ":")).replace(str(tmp_path), "<root>")
        expected = {  # SHA-256 of the canonical action list for each local mode
            dm.HOME: "4055adc81cb49c79604bb1a0549df96d65d71f8a82a46b4c84acafffb71ea787",
            dm.LEGACY_SPLIT: "33718079145f290bf2d72a229b9d435f2d81a90072fc0c6a1a38844697277f90",
        }
        assert hashlib.sha256(data.encode()).hexdigest() == expected[mode]
    finally:
        dm.forget_cache()
