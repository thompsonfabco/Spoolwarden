"""RTA-X0139: the Weigh Station's listener answers a non-ASCII digit in a photo number with 404 and keeps a 0.0 g
last weight in /state.

http.py checked a photo number with str.isdigit(), which also passes "²" (superscript two), then int() raised:
the handler died and the caller got no answer at all. And `if s["last"]` dropped a last weight of 0.0 g from
/state. A real listener on loopback with the real handler; the caller is on the allow-list (the Hub)."""
from __future__ import annotations

import http.client
import json
import socket
import threading
from http.server import ThreadingHTTPServer

import pytest

from spoolwarden.station import http as station_http


def view():
    return {"tag": None, "tag_at": None, "scale": None, "scale_at": None, "last": 0.0, "last_at": None, "held": None,
            "held_at": None, "air": None, "air_at": 0, "photo": b"\xff\xd8one", "photos": [b"\xff\xd8one", b"\xff\xd8two"],
            "photo_at": None, "panel": None, "panel_version": None, "panel_nfc": None,
            "flow": {"step": "idle", "message": "", "spool": None, "filament": None}}


@pytest.fixture
def station():
    server = ThreadingHTTPServer(("127.0.0.1", 0), station_http.make_handler(view, {"127.0.0.1"}))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def _get(port, path):
    if not path.isascii():  # http.client sends ASCII only: the raw request line, byte 0xB2 as the server reads it
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(b"GET " + path.encode("latin-1") + b" HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            data = b""
            while chunk := sock.recv(65536):
                data += chunk
        return (int(data.split(b" ", 2)[1]) if data else None), data
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request("GET", path)
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


@pytest.mark.parametrize("path", ["/photo?idx=%C2%B2", "/photo/\u00b2"])
def test_a_superscript_digit_is_a_404_not_a_dead_handler(station, path):
    status, _ = _get(station, path)
    assert status == 404


def test_ascii_photo_numbers_still_work(station):
    assert _get(station, "/photo/1") == (200, b"\xff\xd8two")
    assert _get(station, "/photo?idx=0") == (200, b"\xff\xd8one")
    assert _get(station, "/photo/2")[0] == 404


def test_a_zero_last_weight_is_kept(station):
    status, body = _get(station, "/state")
    assert status == 200
    assert json.loads(body)["last_weight"] == {"grams": 0.0, "age_seconds": None, "held": False}
