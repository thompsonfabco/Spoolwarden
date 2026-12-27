"""A helper whose role has every place taken waits for one inside its own time limit, then says the database is busy."""
from __future__ import annotations

import sys
import threading
import time
import types

import pytest

from spoolwarden.enterprise.store import conninfo, pool
from spoolwarden.enterprise.store.errors import StoreBusy, StoreUnavailable, busy_reason

SPEC = pool.PoolSpec(pooled=False, max_size=1, timeout=2.0)    # a helper's own


def _login():
    return pool._OnDemandConnector(conninfo.load_config(), "helper_r", SPEC)


@pytest.fixture
def taken(pg_db):
    """The role's four places, each held by a login of its own."""
    held = [_login() for _ in range(4)]
    try:
        for connector in held:
            with connector.connection() as conn:
                conn.rollback()
        yield held
    finally:
        for connector in held:
            connector.close()


def test_a_place_given_back_is_taken(taken):
    freed = threading.Timer(0.5, taken[0].close)
    freed.start()
    fifth = _login()
    try:
        with fifth.connection() as conn:
            assert conn.execute("SELECT 1").fetchone() == (1,)
            conn.rollback()
    finally:
        freed.join()
        fifth.close()


def test_no_place_in_time_is_busy_not_unavailable(taken):
    fifth = _login()
    began = time.monotonic()
    with pytest.raises(StoreBusy) as said, fifth.connection():
        pass
    assert busy_reason(said.value) == "pool_exhausted"
    assert time.monotonic() - began < SPEC.timeout + 0.5


@pytest.mark.parametrize("words", [
    'FATAL:  password authentication failed for user "sw_helper_r"',
    'FATAL:  role "sw_helper_r" is not permitted to log in',
    'FATAL:  permission denied for database "d"\nDETAIL:  User does not have CONNECT privilege.',
    "FATAL:  the database system is starting up",
    "FATAL:  the database system is shutting down",
])
def test_any_other_refusal_is_said_at_once(monkeypatch, words):
    asked = []

    def refuse(*_a, **_kw):
        asked.append(1)
        raise OSError(words)

    monkeypatch.setattr(pool, "_import_psycopg", lambda: (types.SimpleNamespace(connect=refuse), None))
    monkeypatch.setattr(pool, "_check_before_connect", lambda: None)
    monkeypatch.setattr(conninfo, "build_conninfo", lambda *_a: "")
    monkeypatch.setattr(conninfo, "build_connect_kwargs", lambda *_a, **_kw: {})
    cfg = types.SimpleNamespace(roles={"helper_r": "sw_helper_r"}, dbname="d")
    with pytest.raises(Exception) as said, pool._OnDemandConnector(cfg, "helper_r", SPEC).connection():
        pass
    assert len(asked) == 1 and not isinstance(said.value, StoreBusy), (asked, said.value)
    assert isinstance(said.value, (StoreUnavailable, sys.modules[StoreBusy.__module__].RoleCheckError))
