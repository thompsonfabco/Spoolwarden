"""Test fixtures for the moved stores: the Hub in ENTERPRISE_PG on a fresh database.

Use `from moved_store_fixtures import moved_pg` and name the test file in
`datastore_harness/legacy_split_files.txt`."""
from __future__ import annotations

import pytest

from spoolwarden import datastore_mode


@pytest.fixture
def moved_pg(pg_store, monkeypatch, tmp_path):
    """The database-backed mode, with a master key of this test's own. Gives the process stores of `pg_store`."""
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode.ModeState(datastore_mode.ENTERPRISE_PG))
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", "A" * 43 + "=")
    return pg_store


@pytest.fixture
def moved_unreachable(monkeypatch):
    """The database-backed mode with a database that does not answer."""
    from spoolwarden.enterprise import store
    from spoolwarden.enterprise.store.errors import StoreUnavailable

    def _down(process="service"):
        raise StoreUnavailable("no database", reason="test")

    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode.ModeState(datastore_mode.ENTERPRISE_PG))
    monkeypatch.setattr(store, "get", _down)
