"""Faults 12 of the first joined run that were the program's: a printer connection made after the demo was switched on,
and a status stream that ended because the database had no connection free."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from types import SimpleNamespace

from test_w01_t06_3 import posix_only
from test_w01_t09_1 import _listens

from spoolwarden.bridge import connection, registry
from spoolwarden.enterprise import store
from spoolwarden.plugins.print_management import gateway_status_api


def test_a_sync_that_the_demo_overtakes_makes_no_connection(monkeypatch):
    on = [False]        # the demo's switch

    def load():     # the demo is switched on while the registry is being read
        on[0] = True
        return {"S1": SimpleNamespace(configured=True, ip="192.0.2.1", access_code="x", model="X1C")}

    monkeypatch.setattr(connection.demo, "is_on", lambda: on[0])
    monkeypatch.setattr(registry, "load", load)
    made: list = []     # every client the manager asked for
    manager = connection.Manager(spoolman=object(), client_factory=lambda name: made.append(name), port=1)
    manager.sync()
    assert manager._conns == {} and made == []


def _stream(monkeypatch, answers: list, ticks: list) -> list:
    """The frames of a stream whose rights reads give `answers` in turn, at the clock's `ticks`."""
    def authorized(*_a):
        said = answers.pop(0)
        if said is None:
            return None
        raise store.StoreBusy()

    async def now(*_a):
        return None

    monkeypatch.setattr(gateway_status_api, "_authorized", authorized)
    monkeypatch.setattr(gateway_status_api.asyncio, "sleep", now)
    monkeypatch.setattr(gateway_status_api, "time", SimpleNamespace(monotonic=lambda: ticks.pop(0) if ticks else 99.0))
    monkeypatch.setattr(gateway_status_api, "get_providers",
                        lambda: SimpleNamespace(authorization=gateway_status_api.DefaultAuthorizationProvider()))

    async def read():
        return [frame async for frame in gateway_status_api._events(None, None, None, "", None, None, "")]

    return asyncio.run(read())


def test_a_busy_database_does_not_end_a_status_stream_and_nothing_is_sent_unchecked(monkeypatch):
    assert _stream(monkeypatch, ["busy", "busy", None], [0.0, 1.0, 2.0]) == [b": heartbeat\n\n"] * 2


def test_a_stream_whose_right_stays_unreadable_ends(monkeypatch):
    assert _stream(monkeypatch, ["busy"] * 9, [0.0, 1.0, 2.0, 3.0, 4.0]) == [b": heartbeat\n\n"] * 3


@posix_only
def test_a_web_unit_that_has_just_ended_is_one_that_does_not_listen():
    """The unit that found its port taken ends while the test is still asking: its folder of open files is then not
    this account's to read."""
    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        os.waitid(os.P_PID, ended.pid, os.WEXITED | os.WNOWAIT)     # ended and not yet collected
        assert _listens(ended.pid, 1) is False
    finally:
        ended.wait(20)
