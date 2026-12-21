"""T04-10 (AT04-10): a stale database is recorded by root, and only a confirmed re-bind returns it."""
from __future__ import annotations

import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

from spoolwarden import cli, datastore_mode as dm
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import datastore_copy, datastore_epoch, datastore_rebind
from spoolwarden.helper import server as helper_server
from test_datastore_conn import _epoch, _write, authority, bound  # noqa: F401 - fixtures: a bound ENTERPRISE_PG record

# Own temporary authority record, on the Linux Hub.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name == "nt", reason="Linux Hub authority")]


@pytest.fixture
def helper(monkeypatch):
    """The Hub is unprivileged; its helper calls are served in this process as root."""
    monkeypatch.setattr(helper_server, "_is_enterprise_request", lambda: False)
    monkeypatch.setattr(helper_server, "_audit_refusal", lambda *args: None)
    monkeypatch.setattr(helper_server._jobs, "_sweep_stale_reader_pending", lambda: None)
    monkeypatch.setattr(helper_client, "root_process", lambda: False)
    sent: list[str] = []        # the operations the Hub asked for

    def call(op, *args, **kwargs):
        sent.append(op)
        with monkeypatch.context() as root:
            root.setattr(helper_client, "root_process", lambda: True)
            return helper_server._handle({"op": op})

    monkeypatch.setattr(helper_client, "call", call)
    return sent


def test_the_hub_has_root_record_a_standby_that_missed_a_raise(bound, pg_role_conn, helper):
    _write(replace(bound, epoch=9))     # the record saw two raises this database never got
    with pytest.raises(dm.DatastoreRefused) as caught:
        datastore_epoch.record_epoch()
    assert caught.value.reason == "stale_dataset" and helper == ["datastore_mark_stale"]
    record = dm.read_mode().record
    assert (record.mode, record.reason, record.epoch) == (dm.RECOVERY_REQUIRED, "stale_dataset", 9)
    assert _epoch(pg_role_conn) == 7
    with pytest.raises(dm.DatastoreRefused, match="confirmed re-bind") as refused:
        dm.revalidate(probe=lambda _: (dm.DB_NO_ROW, ""), roots=())
    assert "datastore rebind" in refused.value.action
    assert dm.read_mode().record == record


def test_root_does_not_take_the_callers_word(bound, helper, monkeypatch):
    datastore_copy.mark_stale()         # the database is current
    assert helper == ["datastore_mark_stale"] and dm.read_mode().record == bound
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    assert not helper_server._handle({"op": "datastore_mark_stale", "epoch": 9000})["ok"]
    assert dm.read_mode().record == bound


@pytest.fixture
def stale(bound, pg_role_conn, monkeypatch):
    """Root's view of a standby two raises behind: database epoch 7, record 9, RECOVERY_REQUIRED."""
    with pg_role_conn("postgres") as conn:
        conn.execute("UPDATE sw_meta.datastore_singleton SET minimum_release = '0.0.1'")
    monkeypatch.setattr(datastore_rebind, "_connect", lambda name: pg_role_conn("sw_owner", dbname=name))
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(cli.context, "_require_root", lambda: True)
    _write(replace(bound, epoch=9))
    datastore_copy.mark_stale_root()
    return SimpleNamespace(bound=bound, record=dm.read_mode().record)


def _row(pg_role_conn):
    with pg_role_conn("postgres") as conn:
        return conn.execute("SELECT epoch, generation, minimum_release FROM sw_meta.datastore_singleton").fetchone()


def test_rebind_takes_an_epoch_above_both_and_none_from_the_caller(stale, pg_role_conn):
    seen = datastore_rebind.inspect()
    assert (seen.epoch, seen.record.epoch) == (7, 9) and dm.read_mode().record == stale.record
    with pytest.raises(dm.DatastoreRefused, match="since it was confirmed"):
        datastore_rebind.rebind(replace(seen, epoch=9000))         # not what the database holds
    assert dm.read_mode().record == stale.record and _epoch(pg_role_conn) == 7
    record = datastore_rebind.rebind(seen)
    assert dm.read_mode().record == record
    assert (record.mode, record.reason, record.epoch, record.generation) == (dm.ENTERPRISE_PG, "", 10, 1)
    assert record.cutover_id == stale.bound.cutover_id
    assert _row(pg_role_conn) == (10, 1, "0.0.1")


def test_rebind_refuses_a_database_whose_epoch_was_lowered_after_it_was_shown(stale, pg_role_conn):
    seen = datastore_rebind.inspect()
    with pg_role_conn("postgres") as conn:      # an older copy now answers at the same address
        conn.execute("UPDATE sw_meta.datastore_singleton SET epoch = 6")
    with pytest.raises(dm.DatastoreRefused, match="since it was confirmed"):
        datastore_rebind.rebind(seen)
    assert dm.read_mode().record == stale.record and _epoch(pg_role_conn) == 6


def test_bind_above_takes_a_swapped_in_copy_with_an_older_row(stale, pg_role_conn):
    restored = replace(stale.bound, epoch=30, system_identifier="42", generation=8)     # as before the swap
    _write(restored)
    with dm.transition_lock():
        record = datastore_rebind.bind_above(restored.database_name, restored)
    assert (record.mode, record.epoch, record.generation) == (dm.ENTERPRISE_PG, 31, 1)
    assert record.system_identifier == stale.bound.system_identifier
    assert dm.read_mode().record == record and _epoch(pg_role_conn) == 31


def test_the_command_rebinds_only_after_confirmation(stale, pg_role_conn, capsys):
    assert cli.main(["datastore", "rebind"]) != 0                   # no terminal and no --yes
    assert dm.read_mode().record == stale.record and _epoch(pg_role_conn) == 7
    assert cli.main(["datastore", "revalidate"]) == 1
    assert cli.main(["datastore", "rebind", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "older than the one last used" in out and "Server: " in out
    assert dm.read_mode().record.epoch == _epoch(pg_role_conn) == 10


def test_a_stop_between_the_commit_and_the_record_leaves_rebind_repeatable(stale, pg_role_conn, monkeypatch):
    seen = datastore_rebind.inspect()

    def stop(record):
        raise dm.RecordWriteError("stopped")

    with monkeypatch.context() as broken:
        broken.setattr(dm, "write_record", stop)
        with pytest.raises(dm.RecordWriteError), dm.transition_lock():
            datastore_rebind.rebind(seen)
    assert dm.read_mode().record == stale.record and _epoch(pg_role_conn) == 10     # committed, not recorded
    again = datastore_rebind.inspect()
    assert again.epoch == 10
    with dm.transition_lock():
        record = datastore_rebind.rebind(again)
    assert (record.mode, record.epoch) == (dm.ENTERPRISE_PG, 11) and _epoch(pg_role_conn) == 11
    assert dm.read_mode().record == record


@pytest.mark.parametrize("wrong", [{"system_identifier": "42"}, {"cutover_id": "c-2"}])
def test_rebind_refuses_another_database(stale, pg_role_conn, wrong):
    other = replace(stale.record, **wrong)
    _write(other)
    with pytest.raises(dm.DatastoreRefused) as caught:
        datastore_rebind.inspect()
    assert caught.value.reason == "identity_mismatch"
    assert dm.read_mode().record == other and _epoch(pg_role_conn) == 7


def test_rebind_refuses_a_database_that_needs_a_newer_release(stale, pg_role_conn):
    with pg_role_conn("postgres") as conn:
        conn.execute("UPDATE sw_meta.datastore_singleton SET minimum_release = '999.0.0'")
    with pytest.raises(dm.DatastoreRefused, match="999.0.0"):
        datastore_rebind.inspect()
    assert dm.read_mode().record == stale.record and _epoch(pg_role_conn) == 7


@pytest.mark.parametrize("configured_is_new", [False, True])
def test_rebind_follows_a_database_that_only_changed_its_name(bound, pg_role_conn, monkeypatch, configured_is_new):
    real = datastore_rebind.conninfo.load_config()
    new = real.dbname                                               # the database that exists
    record = replace(bound, database_name="before_rename")
    _write(record)
    cfg = replace(real, dbname=new if configured_is_new else "before_rename")
    monkeypatch.setattr(datastore_rebind.conninfo, "load_config", lambda: cfg)
    written: list[str] = []                                         # names put into database.xml
    monkeypatch.setattr(datastore_rebind, "_write_database_name", written.append)
    monkeypatch.setattr(datastore_rebind, "_connect", lambda name: pg_role_conn("sw_owner", dbname=name))
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    seen = datastore_rebind.inspect("" if configured_is_new else new)
    assert (seen.database_name, seen.record) == (new, record) and dm.read_mode().record == record
    with dm.transition_lock():
        result = datastore_rebind.rebind(seen)
    assert (result.mode, result.database_name, result.epoch) == (dm.ENTERPRISE_PG, new, 8)
    assert written == ([] if configured_is_new else [new]) and _epoch(pg_role_conn) == 8


def test_rebind_refuses_a_copy_while_the_recorded_database_exists(bound, pg_role_conn, monkeypatch):
    real = datastore_rebind.conninfo.load_config()
    record = replace(bound, database_name="postgres")               # every cluster has it: the recorded name exists
    _write(record)
    written: list[str] = []                                         # names put into database.xml
    monkeypatch.setattr(datastore_rebind, "_write_database_name", written.append)
    monkeypatch.setattr(datastore_rebind, "_connect", lambda name: pg_role_conn("sw_owner", dbname=name))
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    before = _epoch(pg_role_conn)
    with pytest.raises(dm.DatastoreRefused, match="still exists"):
        datastore_rebind.inspect(real.dbname)
    with dm.transition_lock(), pytest.raises(dm.DatastoreRefused, match="still exists"):
        datastore_rebind.bind_above(real.dbname, record)            # and again in the binding transaction
    assert dm.read_mode().record == record and written == [] and _epoch(pg_role_conn) == before


def test_rebind_leaves_a_healthy_installation_alone(bound, monkeypatch):
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    with pytest.raises(dm.DatastoreRefused, match="ENTERPRISE_PG"):
        datastore_rebind.inspect()
    assert dm.read_mode().record == bound


def test_a_changed_database_name_is_written_to_database_xml(tmp_path, monkeypatch):
    path = tmp_path / "database.xml"
    path.write_text('<enterprise-database><server mode="local" dbname="old" port="5433"/></enterprise-database>',
                    encoding="utf-8")
    path.chmod(0o640)
    monkeypatch.setattr(datastore_rebind.conninfo, "database_xml_path", lambda: path)
    datastore_rebind._write_database_name("restored")
    written = datastore_rebind.conninfo.parse_database_xml(path.read_text(encoding="utf-8"))
    assert (written.dbname, written.port) == ("restored", 5433)
    assert path.stat().st_mode & 0o777 == 0o640 and list(tmp_path.iterdir()) == [path]
