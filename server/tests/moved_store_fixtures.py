"""Test fixtures for the moved stores: the Hub in ENTERPRISE_PG on a fresh database.

Use `from moved_store_fixtures import moved_pg` and name the test file in
`datastore_harness/legacy_split_files.txt`."""
from __future__ import annotations

import pytest

from spoolwarden import datastore_mode


@pytest.fixture
def moved_pg(pg_store, pg_cluster, pg_db, monkeypatch, tmp_path_factory):
    """The database-backed mode, with a host record and cutover row and a master key of this test's own. Gives the
    process stores of `pg_store`. The record has a folder of its own: the test's `tmp_path` holds only what the code
    under test writes."""
    import psycopg
    import sw_epg

    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", "A" * 43 + "=")
    bound = pytest.MonkeyPatch()    # the host record's patches: undone after the harness's own check
    try:
        with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as connection:
            sw_epg._bind(connection, pg_db, tmp_path_factory.mktemp("host-record"), bound)
        yield pg_store
    finally:
        bound.undo()


@pytest.fixture
def moved_unreachable(monkeypatch):
    """The database-backed mode with a database that does not answer."""
    from spoolwarden.enterprise import store
    from spoolwarden.enterprise.store.errors import StoreUnavailable

    def _down(process="service"):
        raise StoreUnavailable("no database", reason="test")

    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode.ModeState(datastore_mode.ENTERPRISE_PG))
    monkeypatch.setattr(store, "get", _down)
