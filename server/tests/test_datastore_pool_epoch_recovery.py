"""Linux-only readmission and epoch acknowledgment on a disposable PostgreSQL clone."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from starlette.testclient import TestClient

from spoolwarden import api, config, datastore_mode as dm, moved_store, status
from spoolwarden.api import middleware
from spoolwarden.enterprise import store
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import cluster, conninfo, datastore_epoch as epoch, pool
from spoolwarden.helper import server as helper_server
from test_datastore_conn import _epoch, _write, authority, bound  # noqa: F401
from test_datastore_harness import HARNESS, SERVER

# Linux authority record only.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(sys.platform != "linux", reason="Linux authority")]
ROOTS = ("ETC", "STATE", "OPT", "WEB_STATE", "BACKUPS")  # folders that each test points at its own temporary copy
OP = "datastore_copy_epoch"  # the helper operation that copies the epoch


@pytest.fixture(autouse=True)
def kit(tmp_path, monkeypatch, _no_real_kit_paths):
    for name in ROOTS:
        folder = tmp_path / name.lower()
        folder.mkdir(exist_ok=True)
        for prefix in ("FK_", "SPOOLWARDEN_"):
            monkeypatch.setenv(prefix + name, str(folder))
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    store.reset_for_tests()
    yield
    store.reset_for_tests()


def _check_kit(root, database):
    assert Path(dm.__file__).resolve().is_relative_to(SERVER)
    assert dm.record_path() == root / "authority" / dm.RECORD_NAME
    assert config.paths().state == root / "state" and config.paths().etc == root / "etc"
    xml = conninfo.database_xml_path()
    assert xml.resolve(strict=True) == root / "etc" / "enterprise" / "database.xml"
    cfg = conninfo.load_config()
    assert cfg.mode == "local" and cfg.dbname == database


def _event(phase, **data):
    print("RECOVERY", json.dumps(dict(pid=os.getpid(), phase=phase, **data)), flush=True)


def _fresh(root, record, action, **options):
    env = {"HOME": str(root), "TMPDIR": str(root), "SPOOLWARDEN_TEST_DATASTORE_RECORD": str(dm.record_path())}
    env["LD_LIBRARY_PATH"] = os.path.join(sys.base_prefix, "lib")  # a Python outside the system folders needs it to start
    for key in ROOTS:
        for prefix in ("FK_", "SPOOLWARDEN_"):
            env[prefix + key] = str(root / key.lower())
    code = (
        f"import sys; sys.path.insert(0, {str(HARNESS)!r}); "
        "import spoolwarden_record_hook; spoolwarden_record_hook.install(); "
        f"sys.path.insert(0, {str(SERVER)!r}); sys.path.insert(1, {str(SERVER / 'tests')!r}); "
        "import test_datastore_pool_epoch_recovery as case; case._child()"
    )
    args = [sys.executable, "-I", "-B", "-c", code, str(root), record.database_name, action, json.dumps(options)]
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=60)
    lines = result.stdout.splitlines()
    for line in lines:
        if line.startswith("RECOVERY "):
            print(line, flush=True)
    if result.returncode:
        frames = [line.strip() for line in result.stderr.splitlines() if "test_datastore_pool_epoch_recovery.py" in line]
        error = result.stderr.splitlines()[-1].split(":")[0] if result.stderr else "no stderr"
        pytest.fail(f"child {action} exit {result.returncode}, {error}, {frames}")
    rows = [json.loads(line[7:]) for line in lines if line.startswith("RESULT ")]
    assert len(rows) == 1 and rows[0]["pid"] != os.getpid()
    return rows[0]


def _child():
    root, database, action, options = sys.argv[1:]
    _check_kit(Path(root), database)
    opts = json.loads(options)
    try:
        if action == "epoch":
            data = _restart()
        else:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(helper_client, "root_process", lambda: opts["role"] == "helper")
                data = _read(action, **opts)
        print("RESULT", json.dumps(dict(pid=os.getpid(), **data)), flush=True)
    finally:
        store.reset_for_tests()


def _seed_policy(pg_role_conn):
    with pg_role_conn("sw_owner") as conn:
        if not conn.execute("SELECT count(*) FROM policy.document").fetchone()[0]:
            doc = '<enterprise-policy version="1"/>'
            conn.execute(
                "INSERT INTO policy.document (actor_type, document, document_sha256, toggles_on, "
                "browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, sso_client_sliding_s, "
                "sso_client_abs_s, max_sessions_per_user, audit_keep_days) "
                "VALUES ('installer', %s, %s, '{}', 1800, 28800, 86400, 604800, 86400, 604800, 10, 400)",
                (doc, hashlib.sha256(doc.encode()).digest()),
            )


def _snapshot(pg_role_conn):
    with pg_role_conn("postgres") as conn:
        return [conn.execute(sql).fetchall() for sql in (
            "SELECT version, document_sha256 FROM policy.document ORDER BY version",
            "SELECT last_id FROM audit.chain_head",
            "SELECT singleton_id, cutover_id, generation, epoch FROM sw_meta.datastore_singleton",
        )]


@contextmanager
def _probe():
    """Forward every call. Keep worker-thread pool configuration out of caller attribution."""
    import psycopg
    import psycopg_pool

    owner = threading.get_ident()
    trace = dict(precheck=0, checkout=0, ondemand=0, binding=0, connect=0, sql=0, self_checks=[], sessions=[])

    def observe(module, name, label):
        original = getattr(module, name)

        def forward(*args, **kwargs):
            if threading.get_ident() == owner:
                trace[label] += 1
            return original(*args, **kwargs)

        patch.setattr(module, name, forward)

    check = pool.run_self_check
    binding = pool.check_binding

    def checked(*args, **kwargs):
        info = check(*args, **kwargs)
        if threading.get_ident() == owner:
            required = pool._required_schema_version()
            assert info.server_version_num >= 160000 and info.server_encoding == "UTF8"
            assert info.compatible_from <= required <= info.schema_version
            trace["self_checks"].append([info.role_name, info.server_version_num, info.server_encoding,
                                         info.compatible_from, required, info.schema_version])
        return info

    def bound_cursor(cur):
        if threading.get_ident() == owner:
            trace["binding"] += 1
            trace["sessions"].append((cur.connection.info.user, cur.connection.info.backend_pid))
        return binding(cur)

    with pytest.MonkeyPatch.context() as patch:
        observe(pool, "_check_before_connect", "precheck")
        observe(psycopg_pool.ConnectionPool, "connection", "checkout")
        observe(pool._OnDemandConnector, "_ensure_connected_locked", "ondemand")
        observe(psycopg, "connect", "connect")
        observe(psycopg.Cursor, "execute", "sql")
        patch.setattr(pool, "check_binding", bound_cursor)
        patch.setattr(pool, "run_self_check", checked)
        yield trace


def _outer_info(client, refused):
    # The Hub ID is in the database: a readmitted caller is answered, a refused one still gets 503 and its reason.
    hub_file = config.paths().state / "pairing_hub_id.xml"
    kept = hub_file.read_bytes() if hub_file.exists() else None
    with pytest.MonkeyPatch.context() as patch:
        from spoolwarden.api import routes_core
        reader = Mock(wraps=routes_core._enterprise_info)
        patch.setattr(routes_core, "_enterprise_info", reader)
        response = client.get("/api/info")
        reason = response.json().get("reason")
        _event("http", status=response.status_code, reason=reason, enterprise_calls=reader.call_count)
        if refused:
            assert response.status_code == 503
            assert reason == "migrating"
            assert reader.call_count == 0
        else:
            assert response.status_code == 200
            assert reader.call_count == 1
            with moved_store.reading() as tx:
                stored = moved_store.forms().Records("devices.hub", ("singleton",)).get(tx, True)
            assert response.json()["hub_id"] == stored["hub_id"]
    assert (hub_file.read_bytes() if hub_file.exists() else None) == kept        # no file is written


def _perform(role, original):
    if original:
        if role == "helper":
            cluster.check_helper_health()
            return "healthy"
        info = middleware._enterprise_info({}, frozenset({"enterprise"}))
        assert info["enabled"]
        return [info["login_required"], info["admins_local_only"], info["methods"]]
    st = store.get(role)
    if role == "service":
        policy = st.read.public_policy()
        assert policy.version >= 1
        return [policy.version, sorted(policy.toggles_on), policy.admins_local_only, policy.active_admin_exists]
    with st.read.helper() as tx:
        tx.cur.execute("SELECT ctx.task()")
        task = tx.cur.fetchone()[0]
        assert task == "maintenance"
        return task


def _read(phase, role, original, refused, client=None):
    state = dm.read_mode()
    assert state.mode == (dm.MIGRATING if refused else dm.ENTERPRISE_PG)
    result = None
    with _probe() as trace:
        if refused:
            with pytest.raises(dm.DatastoreRefused) as caught:
                _perform(role, original)
            result = caught.value.reason
        else:
            result = _perform(role, original)
    if role == "service" and original:  # after the probe: /api/info opens the pool, whose self-check the probe must see
        if client is None:
            with TestClient(api.create_app(sm=object(), enabled_modules=frozenset({"enterprise"}))) as local:
                _outer_info(local, refused)
        else:
            _outer_info(client, refused)
    st = store._STORES.get(role)
    _event(phase, role=role, original=original, mode=state.mode, generation=state.record.generation,
           store=id(st) if st else None, connector=id(st._read_connector) if st else None,
           closed=st.closed if st else None, result=result, **trace)
    if refused:
        assert result == "migrating" and trace["precheck"]
        assert not any(trace[k] for k in ("checkout", "binding", "connect", "sql", "self_checks"))
    else:
        assert trace["sql"] and ("sw_" + role + "_r") in [user for user, pid in trace["sessions"]]
        if phase in ("initial", "fresh"):
            assert trace["self_checks"]
        assert st.closed == (original and role == "helper")
    return {"result": result}


def _cycle(bound, tmp_path, pg_role_conn, role, original, client=None):
    _check_kit(tmp_path, bound.database_name)
    _seed_policy(pg_role_conn)
    before = _snapshot(pg_role_conn)
    assert before[0] and before[2] == [(1, "c-1", 1, 7)]
    store.reset_for_tests()  # create_app has read the settings: the probed call must be the one that opens the pool
    initial = _read("initial", role, original, False, client)["result"]
    saved = store._STORES[role]
    connector = saved._read_connector
    try:
        _write(dm.transition(bound, dm.MIGRATING, earlier_mode=bound.mode))
        _read("warm-denied", role, original, True, client)
        cold = _fresh(tmp_path, bound, "cold-denied", role=role, original=original, refused=True)
        assert cold["result"] == "migrating"
    finally:
        # Roll back only the fixture record. The database stayed at the original generation.
        _write(bound)
    assert _read("readmitted", role, original, False, client)["result"] == initial
    current = store._STORES[role]
    if original and role == "helper":
        assert current is not saved and saved.closed and current.closed
    else:
        assert current is saved and current._read_connector is connector
    fresh = _fresh(tmp_path, bound, "fresh", role=role, original=original, refused=False)
    assert fresh["pid"] != cold["pid"] and fresh["result"] == initial
    assert dm._read_uncached(dm.record_path()).record == bound
    assert _snapshot(pg_role_conn) == before
    _event("unchanged", policy_rows=len(before[0]), audit=before[1], singleton=before[2])


@pytest.mark.parametrize("role", ["service", "helper"])
def test_original_caller_readmission(bound, tmp_path, pg_role_conn, role, monkeypatch):
    monkeypatch.setattr(helper_client, "root_process", lambda: role == "helper")
    if role == "service":
        with TestClient(api.create_app(sm=object(), enabled_modules=frozenset({"enterprise"}))) as client:
            _cycle(bound, tmp_path, pg_role_conn, role, True, client)
    else:
        _cycle(bound, tmp_path, pg_role_conn, role, True)


@pytest.mark.parametrize("role", ["service", "helper"])
def test_retained_reader_readmission(bound, tmp_path, pg_role_conn, role, monkeypatch):
    monkeypatch.setattr(helper_client, "root_process", lambda: role == "helper")
    _cycle(bound, tmp_path, pg_role_conn, role, False)


def test_web_role_refused_with_stale_epoch_and_readmitted(bound, pg_role_conn):
    """Like `service` above, for the `web` process: the real pool, a stale epoch, and the same store readmitted."""
    _seed_policy(pg_role_conn)
    with closing(pool.open_store("web")) as web:
        connector = web._read_connector
        assert web.write is None and isinstance(connector, pool._PooledConnector)
        first = web.read.public_policy()
        with connector.connection() as conn:
            pid = conn.info.backend_pid
            assert conn.info.user == "sw_web_r"
        _write(replace(bound, epoch=bound.epoch + 1))
        try:
            with pytest.raises(dm.DatastoreRefused) as warm:
                web.read.public_policy()
            with pytest.raises(dm.DatastoreRefused) as cold:
                pool.open_store("web")
            assert warm.value.reason == cold.value.reason == "stale_dataset"
        finally:
            _write(bound)
        assert web.read.public_policy() == first
        with connector.connection() as conn:
            assert conn.info.backend_pid == pid, "the readmitted checkout must be the connection that was refused"
        assert web._read_connector is connector and not web.closed


def _record():
    state = dm._read_uncached(dm.record_path())
    assert state.ok and state.mode == dm.ENTERPRISE_PG
    return state.record


def _pair(label, base, live, recorded, reader):
    seen = _record()
    found = reader()
    _event(label, database=seen.database_name, system=seen.system_identifier, generation=seen.generation,
           cutover=seen.cutover_id, mode=seen.mode, live=found, recorded=seen.epoch)
    assert found == live and seen == replace(base, epoch=recorded)


def _fresh_epoch():
    with closing(pool.open_store("service")) as st:
        with st._read_connector.connection() as conn:
            rows = conn.execute(
                "SELECT current_database(), singleton_id, cutover_id, generation, epoch FROM sw_meta.datastore_singleton"
            ).fetchall()
            assert conn.info.user == "sw_service_r"
            assert len(rows) == 1 and rows[0][:4] == (_record().database_name, 1, "c-1", 1)
            _event("fresh-service", row=rows[0], backend=conn.info.backend_pid)
            conn.rollback()
            return rows[0][4]


def _checks(failed):
    warning = epoch.epoch_warning()
    row, = status.datastore_rows()
    _event("checks", key=row.key, warning=warning, state=row.state, fix=bool(row.fix))
    assert row.key == "hub.datastore-mode"
    if failed:
        assert "epoch not recorded" in warning and "outer.zip" in warning and "inner.dump" not in warning
        assert row.state == status.FAIL and warning in row.text and row.fix
    else:
        assert not warning and row.state == status.OK and not row.fix


@contextmanager
def _transport(base, live, reader, *, lose):
    requests, replies, failures = [], [], []

    def handle(req):
        requests.append(req.copy())
        try:
            assert requests == [{"op": OP}] and not helper_client.root_process()
            _pair("before-helper", base, live, live - 1, reader)
            with pytest.MonkeyPatch.context() as helper:
                # The same helper-role simulation as pg_db, confined to the handler.
                helper.setattr(helper_client, "root_process", lambda: True)
                reply = helper_server._handle(req)
            assert reply["ok"] is True and reply["status"] == 200
            replies.append(reply["status"])
            _pair("after-helper", base, live, live, reader)
            _event("handler", request=req, replies=replies, drop=lose)
        except BaseException as exc:
            failures.append(type(exc).__name__)
            raise
        if lose:
            raise OSError("reply lost after copy")
        return reply

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(helper_client, "root_process", lambda: False)
        patch.setattr(helper_server._jobs, "_sweep_stale_reader_pending", lambda: None)
        helper_client.set_transport(handle)
        try:
            yield
        finally:
            helper_client.set_transport(None)
            _event("transport", requests=len(requests), replies=replies, failures=failures)
        assert not failures and requests == [{"op": OP}] and replies == [200]


def _restart():
    base = _record()
    assert base.generation == 1 and base.cutover_id == "c-1"
    _pair("restart", base, 8, 8, _fresh_epoch)
    _checks(True)
    with _transport(base, 9, _fresh_epoch, lose=False):
        worker = epoch.EpochWorker()
        wait = Mock(return_value=True)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(worker._stop, "wait", wait)
            worker.start()
            worker._thread.join(30)
            worker.stop()
        assert not worker._thread.is_alive()
        wait.assert_called_once_with(3600)
    _pair("startup-ack", base, 9, 9, _fresh_epoch)
    _checks(False)
    return {"epoch": 9, "database": base.database_name, "system": base.system_identifier}


def test_copy_reply_lost_after_durable_copy(bound, tmp_path, pg_role_conn, monkeypatch):
    _check_kit(tmp_path, bound.database_name)
    assert bound.generation == 1 and bound.epoch == 7 and bound.cutover_id == "c-1"
    def reader():
        return _epoch(pg_role_conn)

    _pair("bound", bound, 7, 7, reader)
    _checks(False)
    errors = []
    call = helper_client.call

    def observe(*args, **kwargs):
        try:
            return call(*args, **kwargs)
        except helper_client.HelperRefused as exc:
            errors.append((exc.status, exc.code))
            raise

    monkeypatch.setattr(helper_client, "call", observe)
    with _transport(bound, 8, reader, lose=True), epoch.backup_name(tmp_path / "outer.zip"):
        epoch.record_epoch(backup=tmp_path / "inner.dump")
    assert errors == [(503, "helper_unavailable")]
    _event("consumer", errors=errors)
    _pair("lost", bound, 8, 8, reader)
    _checks(True)
    after = _fresh(tmp_path, bound, "epoch")
    assert after["epoch"] == 9 and after["database"] == bound.database_name and after["system"] == bound.system_identifier
    _pair("parent", bound, 9, 9, reader)
    _checks(False)
    data = dm.record_path().read_bytes()
    _pair("second-read", bound, 9, 9, reader)
    assert dm.record_path().read_bytes() == data
