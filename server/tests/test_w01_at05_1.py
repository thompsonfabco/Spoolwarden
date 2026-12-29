"""AT05-1, the two points the inventory role tests leave open: root's `sw_helper_r` probe reads the singleton, and a
split installation stays split when root computes the mode again, as an update run does."""
from __future__ import annotations

import os

import pytest
from enterprise_no_skip import WIN_PG_SKIP
from moved_store_fixtures import moved_pg  # noqa: F401

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store import conninfo
from spoolwarden.enterprise.store.restore import command

pytestmark = pytest.mark.skipif(os.name == "nt", reason=WIN_PG_SKIP)     # the mode record and root's probe are Linux's


def test_roots_probe_finds_no_row_and_the_installation_stays_split(pg_cluster, pg_db, tmp_path, monkeypatch):
    import psycopg

    # without a record root also reads the restore marks, as superuser: the harness stands in for its socket
    monkeypatch.setattr(command, "connect", lambda name, autocommit: psycopg.connect(
        pg_cluster.conninfo(dbname=name, user="postgres"), autocommit=autocommit))
    assert dm.probe_database(conninfo.database_xml_path())[0] == dm.DB_NO_ROW
    record = tmp_path / "authority" / dm.RECORD_NAME
    for _run in ("first", "update"):
        outcome = dm.establish(recompute=True, path=record, roots=[tmp_path])
        assert (outcome.state.mode, outcome.state.reason) == (dm.LEGACY_SPLIT, "")


def test_roots_probe_reads_the_bound_row(moved_pg):
    assert dm.probe_database(conninfo.database_xml_path())[0] == dm.DB_ROW
