"""The tests' socketpair (fakes/loopback_pair.py): a connection that never arrives ends in OSError, never in a wait
without end, and an asyncio self-pipe leaves no loopback port in TIME_WAIT."""
from __future__ import annotations

import asyncio
import socket
import struct
import sys
import threading
import time

import pytest

from fakes import loopback_pair


class _NeverConnects(socket.socket):
    """A client whose connect is "in progress" and never completes: what a connect that failed after it returned looks
    like to the listening side."""

    def connect(self, address):
        raise BlockingIOError


def _linger(sock: socket.socket) -> tuple[int, int]:
    fmt = loopback_pair.LINGER_FORMAT
    return struct.unpack(fmt, sock.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.calcsize(fmt)))


def _bounded(fn, limit: float):
    """fn() in a thread: (its result or exception, seconds), or a test failure when it is still running after limit."""
    out: list = []
    started = time.monotonic()

    def run():
        try:
            out.append(fn())
        except BaseException as exc:       # noqa: BLE001 - handed back to the test
            out.append(exc)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(limit)
    assert not t.is_alive(), f"still waiting after {limit:.0f} s: the socketpair wait has no end"
    return out[0], time.monotonic() - started


def test_a_connection_that_never_arrives_ends_in_oserror(monkeypatch):
    monkeypatch.setattr(loopback_pair, "ACCEPT_TIMEOUT", 0.2)
    monkeypatch.setattr(socket, "socket", _NeverConnects)
    got, took = _bounded(loopback_pair.socketpair, 30)
    assert isinstance(got, OSError) and "no loopback socket pair" in str(got), got
    assert took >= loopback_pair.ATTEMPTS * 0.2


@pytest.mark.skipif(sys.platform != "win32", reason="the library's socketpair is native outside Windows")
def test_on_windows_the_installed_socketpair_is_the_bounded_one(monkeypatch):
    """The suite's conftest installs it: an asyncio loop's self-pipe whose connection never arrives fails the test
    instead of stopping the worker (the stall at -n 32)."""
    assert socket.socketpair is loopback_pair.socketpair
    monkeypatch.setattr(loopback_pair, "ACCEPT_TIMEOUT", 0.2)
    monkeypatch.setattr(socket, "socket", _NeverConnects)
    got, _ = _bounded(asyncio.new_event_loop, 30)
    assert isinstance(got, OSError), got


def test_a_pair_carries_data_both_ways_and_closes_as_the_library_does():
    a, b = loopback_pair.socketpair()
    with a, b:
        a.sendall(b"ping")
        assert b.recv(4) == b"ping"
        b.sendall(b"pong")
        assert a.recv(4) == b"pong"
        for sock in (a, b):
            assert _linger(sock)[0] == 0        # anything but asyncio may send data before it closes: no reset


def test_an_asyncio_self_pipe_closes_with_a_reset():
    """Made from asyncio's own code, the pair closes without TIME_WAIT (SO_LINGER on, 0 s)."""
    scope = {"__name__": "asyncio.proactor_events", "lp": loopback_pair}
    exec("def make():\n    return lp.socketpair()\n", scope)
    a, b = scope["make"]()
    with a, b:
        for sock in (a, b):
            onoff, linger = _linger(sock)
            assert (bool(onoff), linger) == (True, 0)
