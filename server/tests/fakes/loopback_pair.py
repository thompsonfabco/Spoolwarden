"""socket.socketpair for the tests on Windows, where the standard library builds it from a loopback TCP connection.

Every asyncio event loop on Windows makes one such pair (its self-pipe), and a Starlette TestClient used without
`with` starts a new loop for every request: a test walking every route makes thousands. Each closed pair leaves a
loopback port in TIME_WAIT for two minutes, so at -n 32 the box's 16,384 dynamic ports run out. The library's
version then waits in `accept` for a connection whose connect failed after it returned, and that wait has no end: the
Windows server suite stopped at 99% that way, in test_enterprise_fix_g3_kitapi.py and test_hub_start.py.

This version is the library's, with two changes:
- the wait for the connection is bounded (ACCEPT_TIMEOUT), and a pair whose connection did not come is made again,
  up to ATTEMPTS times, then OSError: a test fails with a reason instead of the run hanging;
- an asyncio loop's self-pipe closes with a reset (SO_LINGER 0), so it leaves no port in TIME_WAIT. A pair made by
  anything else closes as before: it may carry data that a reset would drop.
"""
from __future__ import annotations

import socket
import struct
import sys

ACCEPT_TIMEOUT = 5.0
ATTEMPTS = 5
LINGER_FORMAT = "HH" if sys.platform == "win32" else "ii"     # struct linger: two u_short on Windows, two int elsewhere
_LIBRARY = socket.socketpair


def _connected_pair(family: int) -> tuple[socket.socket, socket.socket] | None:
    """One try of the library's algorithm: (server side, client side), or None when the connection never arrived."""
    host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
    lsock = socket.socket(family, socket.SOCK_STREAM)
    try:
        lsock.bind((host, 0))
        lsock.listen()
        addr, port = lsock.getsockname()[:2]
        csock = socket.socket(family, socket.SOCK_STREAM)
        try:
            csock.setblocking(False)
            try:
                csock.connect((addr, port))
            except (BlockingIOError, InterruptedError):
                pass
            csock.setblocking(True)
            lsock.settimeout(ACCEPT_TIMEOUT)
            try:
                ssock, _ = lsock.accept()
            except TimeoutError:
                csock.close()
                return None
            ssock.settimeout(None)
        except BaseException:
            csock.close()
            raise
    finally:
        lsock.close()
    try:
        # as the library: the connection accepted must be our own client's
        if ssock.getsockname() != csock.getpeername() or csock.getsockname() != ssock.getpeername():
            raise ConnectionError("Unexpected peer connection")
    except BaseException:
        ssock.close()
        csock.close()
        raise
    return ssock, csock


def socketpair(family: int = socket.AF_INET, type: int = socket.SOCK_STREAM, proto: int = 0):
    if family not in (socket.AF_INET, socket.AF_INET6) or type != socket.SOCK_STREAM or proto != 0:
        return _LIBRARY(family, type, proto)
    for _ in range(ATTEMPTS):
        pair = _connected_pair(family)
        if pair is None:
            continue
        if str(sys._getframe(1).f_globals.get("__name__", "")).startswith("asyncio"):
            for sock in pair:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(LINGER_FORMAT, 1, 0))
        return pair
    raise OSError(f"no loopback socket pair after {ATTEMPTS} tries of {ACCEPT_TIMEOUT:.0f} s: the connection to the "
                  "listening socket never arrived (are the loopback ports used up?)")


def install() -> None:
    """Use this socketpair where the library has no native one (Windows); elsewhere nothing changes."""
    if getattr(socket, "_fallback_socketpair", None) is _LIBRARY:
        socket.socketpair = socketpair
