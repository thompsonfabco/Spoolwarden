"""A database connection that failed is closed at once, not when the garbage collector happens to run: a web unit's
role may have 4 sessions, and sessions nobody closes leave no room for a new one."""
from __future__ import annotations

import gc
import logging
import socket
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from spoolwarden import database_ask
from spoolwarden.enterprise.store import pool
from spoolwarden.enterprise.store.errors import StoreUnavailable

pytestmark = pytest.mark.datastore_legacy_split  # config.json and the database both hold settings here
CFG = SimpleNamespace(roles={"web_r": "sw_web_r"}, dbname="silent")  # what the connectors read of a configuration
WEB_R = pool.POOL_SPECS["web"][0]  # the web unit's read pool


@pytest.fixture
def no_collector():
    """An idle unit at its worst: no cyclic collection happens to run."""
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()
        gc.collect()


def _login(way, monkeypatch, dsn):
    """Connect to `dsn` the way named."""
    import psycopg

    monkeypatch.setattr(pool, "_check_before_connect", lambda: None)
    monkeypatch.setattr(pool.conninfo, "build_conninfo", lambda *a, **k: dsn)
    monkeypatch.setattr(pool.conninfo, "build_connect_kwargs", lambda *a, **k: {})
    monkeypatch.setattr(pool.conninfo, "require_config", lambda **k: CFG)
    if way == "pool":
        pool._PooledConnector(CFG, "web_r", WEB_R)._connection_class(psycopg).connect(dsn)
    elif way == "open":
        pool._PooledConnector(CFG, "web_r", WEB_R).open()
    elif way == "on_demand":
        with pool._OnDemandConnector(CFG, "web_r", WEB_R).connection():
            pass
    else:
        pool.ask_database("web")


@pytest.mark.parametrize("refused_first", [False, True], ids=["one-address", "refused-then-silent"])
@pytest.mark.parametrize("way", ["pool", "open", "on_demand", "ask"])
def test_a_login_that_times_out_is_closed(monkeypatch, no_collector, way, refused_first):
    with closing(socket.create_server(("127.0.0.1", 0))) as server, closing(socket.socket()) as shut:
        shut.bind(("127.0.0.1", 0))    # holds a port and does not listen: it refuses
        ports = [shut.getsockname()[1]] if refused_first else []
        ports.append(server.getsockname()[1])    # takes the connection and never answers
        dsn = (f"host={','.join(['127.0.0.1'] * len(ports))} port={','.join(map(str, ports))} "
               "dbname=silent user=sw_web_r "
               "sslmode=disable gssencmode=disable connect_timeout=2")
        why = ""  # what the error said; the error itself is not kept, as no caller keeps it
        try:
            _login(way, monkeypatch, dsn)
        except Exception as exc:  # noqa: BLE001 - psycopg's error or the store's
            why = str(exc)
        assert "timeout" in why
        server.settimeout(5)
        peer, _ = server.accept()
        with closing(peer):
            peer.settimeout(5)
            while peer.recv(4096):    # ends when the client closes; a kept connection times out here
                pass


@pytest.fixture
def web(pg_db, pg_cluster, no_collector):
    """(the web unit's open store, a superuser connection to its database, what counts the unit's sessions)."""
    import psycopg

    store = pool.open_store("web")
    try:
        with psycopg.connect(pg_cluster.conninfo(dbname=pg_db), autocommit=True) as admin:
            role = store.config.roles["web_r"]

            def sessions():
                return [row[0] for row in admin.execute(
                    "SELECT pid FROM pg_stat_activity WHERE usename = %s AND datname = %s", (role, pg_db))]

            yield store, admin, sessions
    finally:
        store.close()


def _ask(store):
    with store._read_connector.connection() as conn:
        conn.execute("SELECT 1").fetchone()


def _end_sessions(admin, sessions):
    """The unit has to connect anew."""
    for pid in sessions():
        admin.execute("SELECT pg_catalog.pg_terminate_backend(%s, 5000)", (pid,))


def _only_the_pools_own_sessions_stay(store, sessions):
    """A request works again, and the server holds no session that the pool does not know."""
    deadline = time.monotonic() + 20
    while True:
        try:
            _ask(store)
            break
        except StoreUnavailable:
            assert time.monotonic() < deadline, f"no connection; sessions: {len(sessions())}"
            time.sleep(0.5)
    while True:
        stats = store._read_connector._pool.get_stats()
        held, size = len(sessions()), stats["pool_size"]
        if held == size == stats["pool_available"]:
            return
        assert time.monotonic() < deadline, f"{held} sessions, the pool has {size}"
        time.sleep(0.2)


def _logged(caplog):
    """What the psycopg pool logged about connections it could not make."""
    return " ".join(r.getMessage() for r in caplog.records if "error connecting" in r.getMessage()).lower()


@pytest.mark.parametrize("limit,hold,words", [("lock", 1.0, "lock"), ("statement", 3.0, "statement timeout")])
def test_checks_that_cannot_finish_leave_no_session(web, pg_cluster, caplog, limit, hold, words):
    import psycopg

    store, admin, sessions = web
    role = store.config.roles["web_r"]
    caplog.set_level(logging.WARNING, logger="psycopg.pool")
    if limit == "statement":    # the lock wait stands in for a slow disk: statement_timeout ends it
        admin.execute(f"ALTER ROLE {role} SET lock_timeout = 0")
    try:
        with psycopg.connect(pg_cluster.conninfo(dbname=admin.info.dbname)) as holder:
            holder.execute("LOCK TABLE restore_state.restore_pending IN ACCESS EXCLUSIVE MODE")
            _end_sessions(admin, sessions)
            with pytest.raises(StoreUnavailable):
                _ask(store)
            time.sleep(hold)
            holder.rollback()
        _only_the_pools_own_sessions_stay(store, sessions)
        assert words in _logged(caplog)
    finally:
        if limit == "statement":
            admin.execute(f"ALTER ROLE {role} SET lock_timeout = '1s'")


def test_a_refused_schema_put_right_leaves_no_session(web, caplog):
    store, admin, sessions = web
    caplog.set_level(logging.WARNING, logger="psycopg.pool")
    right = admin.execute("SELECT version, compatible_from FROM ops.schema_state").fetchone()
    admin.execute("UPDATE ops.schema_state SET version = 9999, compatible_from = 9999")
    try:
        _end_sessions(admin, sessions)
        with pytest.raises(StoreUnavailable):
            _ask(store)
    finally:
        admin.execute("UPDATE ops.schema_state SET version = %s, compatible_from = %s", right)
    _only_the_pools_own_sessions_stay(store, sessions)
    assert "schema" in _logged(caplog)


@pytest.mark.parametrize("words,kept", [('FATAL:  password authentication failed for user "web"', True),
                                        ("FATAL:  the database system is starting up", False),
                                        ("connection timeout expired", False)])
def test_a_server_that_refuses_a_login_on_an_open_pool_is_not_taken_for_a_silent_one(words, kept):
    class Base:
        @classmethod
        def connect(cls, conninfo_str="", **kwargs):
            raise OSError(words)

    connector = pool._PooledConnector(CFG, "web_r", WEB_R)
    with pytest.raises(OSError):
        connector._connection_class(SimpleNamespace(Connection=Base)).connect("")
    assert (getattr(connector._refusal, "reason", None) == "login_refused") is kept
    if kept:
        assert database_ask.server_refused(connector._refusal) and not database_ask.unanswered(connector._refusal)
