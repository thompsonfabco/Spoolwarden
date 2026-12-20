"""Opening a database store may take 5 s, a request on an open pool 2 s, and a database that is down costs the longer
wait once, not for every request."""
from __future__ import annotations

import threading
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise.store import pool
from spoolwarden.enterprise.store.errors import StoreUnavailable

INFO = pool.SelfCheckInfo("role", 160000, "UTF8", 4, 4)  # what every self-check of the fake database answers


class PoolTimeout(Exception):
    """The pool's own error for a connection that did not come in time; the store knows it by this name and module."""
    __module__ = "psycopg_pool"


class Database:
    """A fake driver and pool on a fake clock. `needs` is how long each pool's first connection takes."""

    def __init__(self, monkeypatch, *needs):
        self.now, self.needs, self.asked, self.closed = 1000.0, list(needs), [], 0
        database = self

        class Pool:
            def __init__(self, **kwargs):
                self.default = kwargs["timeout"]
                self.need = database.needs.pop(0) if len(database.needs) > 1 else database.needs[0]

            def open(self, wait):
                assert wait is False

            @contextmanager
            def connection(self, timeout):
                database.asked.append(round(timeout, 3))
                database.now += min(self.need, timeout)
                if self.need > timeout:
                    raise PoolTimeout(f"couldn't get a connection after {timeout:.2f} sec")
                self.need = 0.0
                yield SimpleNamespace()

            def close(self):
                database.closed += 1

        monkeypatch.setattr(pool, "_import_psycopg", lambda: (
            SimpleNamespace(connect=lambda *a, **k: SimpleNamespace(close=lambda: None)), SimpleNamespace(ConnectionPool=Pool)))
        monkeypatch.setattr(pool, "_check_before_connect", lambda: None)
        monkeypatch.setattr(pool, "run_self_check", lambda conn, cfg, role: INFO)
        monkeypatch.setattr(pool.conninfo, "build_conninfo", lambda cfg, role: "")
        monkeypatch.setattr(pool.conninfo, "build_connect_kwargs", lambda *a, **k: {})
        monkeypatch.setattr(pool, "time", SimpleNamespace(monotonic=lambda: self.now))
        monkeypatch.setattr(pool._OpenWaits, "_ran_out_at", None)

    def open(self, process="web"):
        """Seconds that opening took, and the store or None."""
        began = self.now
        try:
            opened = pool.open_store(process, config=SimpleNamespace(mode="local"))
        except StoreUnavailable as exc:
            assert exc.reason == "PoolTimeout"
            opened = None
        return self.now - began, opened


@pytest.mark.parametrize("process,needs", [("web", (4.5,)), ("service", (2.2, 2.2)), ("service", (0.5, 4.0))])
def test_a_healthy_but_slow_database_opens(monkeypatch, process, needs):
    took, opened = Database(monkeypatch, *needs).open(process)
    assert opened is not None and took == pytest.approx(sum(needs))


def test_opening_both_pools_has_5_seconds_together(monkeypatch):
    database = Database(monkeypatch, 3.0, 3.0)
    took, opened = database.open("service")
    assert opened is None and took == pytest.approx(5.0) and database.asked == [5.0, 2.0]
    assert database.closed == 2                                         # neither pool stays behind
    assert database.open("service")[0] == pytest.approx(2.0)            # and the next request does not wait longer


def test_a_database_that_is_down_costs_the_longer_wait_once(monkeypatch):
    database = Database(monkeypatch, 1e9)
    assert [round(database.open(process)[0], 3) for process in ("web", "service", "web", "web")] == [5.0, 2.0, 2.0, 2.0]
    database.now += pool.LONG_OPEN_PAUSE
    assert database.open()[0] == pytest.approx(5.0)                     # a slow database gets its chance again
    assert database.open()[0] == pytest.approx(2.0)


def test_a_request_on_an_open_pool_keeps_2_seconds(monkeypatch):
    database = Database(monkeypatch, 4.5)
    _took, opened = database.open()
    with closing(opened):
        opened._read_connector._pool.need = 3.0
        began = database.now
        with pytest.raises(StoreUnavailable):
            with opened._read_connector.connection():
                pass
        assert database.now - began == pytest.approx(2.0) and database.asked[-1] == 2.0


def test_live_a_pool_connection_of_more_than_2_seconds_still_opens_the_store(pg_db, monkeypatch):
    """The real driver, pool and database; only the connections that the pool makes come late."""
    psycopg, _ = pool._import_psycopg()
    monkeypatch.setattr(pool._OpenWaits, "_ran_out_at", None)
    real = psycopg.Connection.connect.__func__

    def connect(cls, *args, **kwargs):
        if threading.current_thread().name.startswith("pool-"):
            time.sleep(2.2)
        return real(cls, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "connect", classmethod(connect))
    with closing(pool.open_store("web")) as opened:
        assert opened.health()["connected"] is True
