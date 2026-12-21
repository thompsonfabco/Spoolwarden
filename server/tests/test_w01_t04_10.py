"""T04-10 (AT04-10): a stale database is recorded by root, and only a confirmed re-bind returns it."""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import datastore_copy, datastore_epoch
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
