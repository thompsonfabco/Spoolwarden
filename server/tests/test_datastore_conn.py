"""PostgreSQL binding, epoch raise and independent record copy (DB-01-T02, section 4.4)."""
from __future__ import annotations

import os
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import datastore_copy, datastore_epoch, datastore_identity, pool
from spoolwarden.enterprise.store.restore import pg_dump_restore
from spoolwarden.helper import server as helper_server

# These checks use their own temporary, writable authority record on the Linux Hub.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name == "nt", reason="Linux Hub authority")]
# Apply the contract verbatim to each isolated database clone.
_SINGLETON = Path(__file__).resolve().parents[2] / "docs/architecture/datastore_singleton.sql"


def _write(record):
    with dm.record_lock():
        dm.write_record(record)


@pytest.fixture
def authority(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "authority" / dm.RECORD_NAME)
    dm.forget_cache()
    dm.ensure_folder()
    yield
    dm.forget_cache()


@pytest.fixture
def bound(authority, pg_db, pg_role_conn):
    with pg_role_conn("postgres") as conn:
        system = conn.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0]
        conn.execute(_SINGLETON.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) VALUES ('c-1', 1, 7)")
    rec = dm.transition(None, dm.ENTERPRISE_PG, database_name=pg_db, system_identifier=system,
                        cutover_id="c-1", epoch=7)
    _write(rec)
    return rec


def _epoch(pg_role_conn):
    with pg_role_conn("sw_service_r") as conn:
        return conn.execute("SELECT epoch FROM sw_meta.datastore_singleton").fetchone()[0]


@pytest.mark.parametrize("process", ["service", "helper"])
def test_new_and_reused_connections_refuse_stale_dataset(bound, process):
    with closing(pool.open_store(process)) as store:
        with store._read_connector.connection() as conn:
            assert conn.info.transaction_status.name == "IDLE"
        _write(replace(bound, epoch=8))
        with pytest.raises(dm.DatastoreRefused) as caught:
            with store._read_connector.connection():
                pytest.fail("reused stale connection")
        assert caught.value.reason == "stale_dataset"
    with pytest.raises(dm.DatastoreRefused) as caught:
        with closing(pool.open_store(process)) as fresh:
            with fresh._read_connector.connection():
                pytest.fail("new stale connection")
    assert caught.value.reason == "stale_dataset"


@pytest.mark.parametrize("field,value", [("database_name", "elsewhere"), ("system_identifier", "42"),
                                         ("cutover_id", "other"), ("generation", 2)])
def test_wrong_binding_refused_before_use(bound, pg_role_conn, field, value):
    with pg_role_conn("postgres") as conn, conn.cursor() as cur:
        target = datastore_identity.verify_target(cur)
        assert target.system_identifier == bound.system_identifier
        _write(replace(bound, **{field: value}))
        with pytest.raises(dm.DatastoreRefused) as caught:
            datastore_identity.verify_target(cur)
        assert caught.value.reason == "identity_mismatch"
        with pytest.raises(dm.DatastoreRefused):
            target.require_current(dm.read_mode())


def test_missing_or_unreadable_singleton_fails_closed(bound, pg_role_conn):
    with pg_role_conn("postgres") as admin:
        admin.execute("DELETE FROM sw_meta.datastore_singleton")
        admin.execute("REVOKE SELECT ON sw_meta.datastore_singleton FROM sw_service_r")
    for role, reason in [("sw_helper_r", "identity_mismatch"), ("sw_service_r", "cutover_unreadable")]:
        with pg_role_conn(role) as conn, conn.cursor() as cur:
            with pytest.raises(dm.DatastoreRefused) as caught:
                datastore_identity.verify_target(cur)
            assert caught.value.reason == reason


def test_epoch_execute_grants_and_no_direct_service_updates(bound, pg_role_conn):
    for role in ("sw_service_r", "sw_web_r", "sw_helper_r", "sw_backup"):
        with pg_role_conn(role) as conn:
            conn.execute("SET TRANSACTION READ WRITE")
            assert conn.execute("SELECT epoch FROM sw_meta.datastore_singleton").fetchone() == (7,)
            with pytest.raises(Exception) as caught:
                conn.execute("SELECT sw_meta.raise_datastore_epoch()")
            assert caught.value.sqlstate == "42501"
    for expected, role in enumerate(("sw_owner", "sw_service_w", "sw_helper_w"), start=8):
        with pg_role_conn(role) as conn:
            assert conn.execute("SELECT sw_meta.raise_datastore_epoch()").fetchone() == (expected,)
    with pg_role_conn("sw_service_w") as conn:
        with pytest.raises(Exception) as caught:
            conn.execute("UPDATE sw_meta.datastore_singleton SET epoch=999")
        assert caught.value.sqlstate == "42501"
    assert _epoch(pg_role_conn) == 10


@pytest.mark.parametrize("explicit", [False, True])
def test_dump_advances_live_source_after_snapshot(bound, pg_role_conn, tmp_path, monkeypatch, explicit):
    monkeypatch.setattr(helper_client, "call", Mock(side_effect=AssertionError("root must work offline")))
    out = tmp_path / "live.dump"
    conn = pg_role_conn("sw_backup", autocommit=True) if explicit else None
    pg_dump_restore.dump_to_file(out, conn=conn)
    assert out.stat().st_size and pg_dump_restore.manifest_sidecar_path(out).is_file()
    assert _epoch(pg_role_conn) == dm.read_mode().record.epoch == 8
    if explicit:
        assert conn.autocommit
    monkeypatch.setattr(pg_dump_restore, "write_dump_manifest", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        pg_dump_restore.dump_to_file(tmp_path / "failed.dump", conn=conn)
    assert _epoch(pg_role_conn) == 8


def test_explicit_wrong_database_cannot_raise_live_epoch(bound, pg_role_conn, tmp_path):
    with pg_role_conn("postgres", dbname="postgres") as conn:
        with pytest.raises(dm.DatastoreRefused):
            pg_dump_restore.dump_to_file(tmp_path / "other.dump", conn=conn)
    assert _epoch(pg_role_conn) == 7


def test_copy_after_commit_and_clear_failed_backup_warning(bound, pg_role_conn, tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(helper_client, "root_process", lambda: False)
        request = Mock(side_effect=OSError("helper stopped"))
        patch.setattr(helper_client, "call", request)
        with datastore_epoch.backup_name(tmp_path / "nightly.zip"):
            datastore_epoch.record_epoch(backup=tmp_path / "inner.dump")
        request.assert_called_once_with("datastore_copy_epoch")
        assert _epoch(pg_role_conn) == 8 and dm.read_mode().record == bound
        datastore_epoch.record_epoch()
        warning = datastore_epoch.epoch_warning()
        assert "epoch not recorded" in warning and "nightly.zip" in warning
    datastore_epoch.record_epoch()
    assert _epoch(pg_role_conn) == dm.read_mode().record.epoch == 10
    assert not datastore_epoch.epoch_warning()


@pytest.mark.parametrize("concurrent", [{"epoch": 12}, {"generation": 2}, {"system_identifier": "42"}])
def test_copy_rechecks_binding_and_keeps_highest_concurrent_epoch(bound, pg_role_conn, monkeypatch, concurrent):
    with pg_role_conn("sw_service_w") as conn:
        conn.execute("SELECT sw_meta.raise_datastore_epoch()")
    read = datastore_copy._read_target
    changed = replace(bound, **concurrent)

    def interleaved():
        target = read()
        assert target.epoch == 8
        _write(changed)
        return target

    monkeypatch.setattr(datastore_copy, "_read_target", interleaved)
    if "epoch" in concurrent:
        datastore_copy.copy_epoch_root()
    else:
        with pytest.raises(dm.DatastoreRefused) as caught:
            datastore_copy.copy_epoch_root()
        assert caught.value.reason == "identity_mismatch"
    assert dm.read_mode().record == changed


def test_helper_rejects_caller_epoch_and_reads_own_value_with_module_off(bound, pg_role_conn, monkeypatch):
    monkeypatch.setattr(helper_server, "_is_enterprise_request", lambda: False)
    monkeypatch.setattr(helper_server, "_audit_refusal", lambda *args: None)
    monkeypatch.setattr(helper_server._jobs, "_sweep_stale_reader_pending", lambda: None)
    with pg_role_conn("sw_helper_w") as conn:
        conn.execute("SELECT sw_meta.raise_datastore_epoch()")
    req = {"op": "datastore_copy_epoch"}
    assert not helper_server._handle({**req, "epoch": 9000})["ok"]
    assert dm.read_mode().record == bound
    assert helper_server._handle(req)["ok"]
    assert dm.read_mode().record == replace(bound, epoch=8)


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_no_epoch_raise_outside_enterprise_pg(authority, monkeypatch, mode):
    _write(dm.transition(None, mode))
    bump = Mock()
    monkeypatch.setattr(datastore_epoch, "_raise_epoch", bump)
    datastore_epoch.record_epoch()
    bump.assert_not_called()


def test_start_and_hourly_raise_survive_first_failure(monkeypatch):
    bump = Mock(side_effect=[OSError("offline"), None])
    monkeypatch.setattr(datastore_epoch, "record_epoch", bump)
    worker = datastore_epoch.EpochWorker()
    wait = Mock(side_effect=[False, True])
    monkeypatch.setattr(worker._stop, "wait", wait)
    worker.start()
    worker.stop()
    assert not worker._thread.is_alive()
    assert bump.call_count == 2
    assert [call.args for call in wait.call_args_list] == [(3600,), (3600,)]


def test_diagnostic_lock_timeout_preserves_original_refusal(bound, monkeypatch, caplog):
    refused = dm.DatastoreRefused("identity_mismatch")
    monkeypatch.setattr(datastore_epoch, "_raise_epoch", Mock(side_effect=refused))
    timeout = datastore_epoch.safe_fs.LockWaitExpired("warning lock held")
    lock = Mock(side_effect=timeout)
    monkeypatch.setattr(datastore_epoch.safe_fs, "flock", lock)
    with pytest.raises(dm.DatastoreRefused) as caught:
        datastore_epoch.record_epoch()
    assert caught.value is refused
    lock.assert_called_once()
    assert "warning lock held" in caplog.text


def test_copy_acknowledged_but_below_commit_keeps_warning(bound, pg_role_conn, tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(helper_client, "root_process", lambda: False)
        request = Mock(return_value={})
        patch.setattr(helper_client, "call", request)
        with pytest.raises(dm.DatastoreRefused) as caught:
            datastore_epoch.record_epoch(backup=tmp_path / "uncopied.dump")
        request.assert_called_once_with("datastore_copy_epoch")
        assert caught.value.reason == "stale_dataset"
        assert _epoch(pg_role_conn) == 8 and dm.read_mode().record == bound
        assert "uncopied.dump" in datastore_epoch.epoch_warning()
    datastore_epoch.record_epoch()
    assert dm.read_mode().record.epoch == 9
    assert not datastore_epoch.epoch_warning()


def test_remote_helper_probe_accepts_read_only_role_on_primary(bound, monkeypatch):
    # Exercise libpq's real session selection against the isolated primary without a remote TLS setup.
    config = datastore_copy.conninfo
    cfg = config.load_config()
    params = config.build_conninfo_params(cfg, "helper_r")
    params["target_session_attrs"] = "read-write"
    remote = replace(cfg, mode="remote")
    monkeypatch.setattr(config, "load_config", lambda: remote)
    build = Mock(return_value=params)
    monkeypatch.setattr(config, "build_conninfo_params", build)
    target = datastore_copy._read_target()
    build.assert_called_once_with(remote, "helper_r")
    assert params["target_session_attrs"] == "primary"
    assert target.epoch == bound.epoch


@pytest.mark.parametrize("mode,reason", [
    (None, "record_missing"), (dm.HOME, "recovery_required"), (dm.MIGRATING, "migrating"),
])
def test_store_and_dump_refuse_before_configuration_or_connection(authority, tmp_path, monkeypatch, mode, reason):
    if mode == dm.MIGRATING:
        _write(dm.transition(None, mode, earlier_mode=dm.LEGACY_SPLIT))
    elif mode:
        _write(dm.transition(None, mode))
    config = Mock(side_effect=AssertionError("configuration read before mode check"))
    monkeypatch.setattr(pool.conninfo, "require_config", config)
    monkeypatch.setattr(pg_dump_restore, "_build_conninfo_for_role", config)
    with pytest.raises(dm.DatastoreRefused) as opening:
        pool.open_store("service")
    with pytest.raises(dm.DatastoreRefused) as dumping:
        pg_dump_restore.dump_to_file(tmp_path / "refused.dump")
    assert opening.value.reason == dumping.value.reason == reason
    config.assert_not_called()


@pytest.mark.parametrize("process", ["service", "helper"])
def test_transition_refuses_before_checkout_or_reuse(bound, process, monkeypatch):
    with closing(pool.open_store(process)) as store:
        connector = store._read_connector
        with connector.connection():
            pass
        _write(dm.transition(bound, dm.MIGRATING, earlier_mode=bound.mode))
        access = Mock(side_effect=AssertionError("used a connection after migration started"))
        with monkeypatch.context() as patch:
            if process == "service":
                patch.setattr(connector._pool, "connection", access)
            else:
                cached = Mock(closed=False, cursor=access)
                patch.setattr(connector, "_conn", cached)
            with pytest.raises(dm.DatastoreRefused) as caught:
                with connector.connection():
                    pytest.fail("checkout allowed while migrating")
            assert caught.value.reason == "migrating"
        access.assert_not_called()


@pytest.mark.parametrize("during", ["connect", "query"])
def test_helper_epoch_outage_returns_unavailable_without_changing_record(bound, monkeypatch, during):
    psycopg, _ = pool._import_psycopg()
    failure = Mock(side_effect=psycopg.OperationalError("epoch probe unavailable"))
    with monkeypatch.context() as patch:
        if during == "connect":
            patch.setattr(psycopg, "connect", failure)
        else:
            patch.setattr(datastore_identity, "verify_target", failure)
        patch.setattr(helper_server, "_is_enterprise_request", lambda: False)
        patch.setattr(helper_server._jobs, "_sweep_stale_reader_pending", lambda: None)
        reply = helper_server._handle({"op": "datastore_copy_epoch"})
    failure.assert_called_once()
    assert not reply["ok"] and reply["status"] == 503 and reply["code"] == "ent_db_unavailable"
    assert dm.read_mode().record == bound


@pytest.mark.parametrize("mode,reason", [
    (dm.MIGRATING, "migrating"), (dm.RECOVERY_REQUIRED, "cutover_unreadable"),
])
def test_bound_dump_refuses_transition_before_epoch_raise(bound, pg_role_conn, tmp_path, monkeypatch, mode, reason):
    with pg_role_conn("sw_backup") as conn, conn.cursor() as cur:
        source = datastore_identity.verify_target(cur)
    if mode == dm.MIGRATING:
        _write(dm.transition(bound, mode, earlier_mode=bound.mode))
    else:
        _write(dm.transition(bound, mode, reason=reason))
    bump = Mock()
    monkeypatch.setattr(datastore_epoch, "_raise_epoch", bump)
    with pytest.raises(dm.DatastoreRefused) as caught:
        datastore_epoch.record_epoch(source=source, backup=tmp_path / "late.dump")
    assert caught.value.reason == reason
    bump.assert_not_called()
