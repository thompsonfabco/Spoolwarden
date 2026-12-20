"""The fake services read the whole request body before they answer, with every method and on every error path. A fake
that answers earlier closes the connection on a client that still sends, and a 404 becomes "unreachable"."""
from __future__ import annotations

import select
import socket

import pytest
from conftest import inventory_fake
from fakes import fake_moonraker, local_reader_fake, serving

EARLY = 0.3  # seconds in which a fake that does not wait for the body would have answered
BODY = b'{"name": "n"}'  # a JSON object that every writing route can read
INVENTORY = [  # request (path after the inventory base path) and the status that follows the body, per refusal of the fake
    ("GET", "info", 200), ("GET", "vendor", 200), ("POST", "vendor", 200),
    ("GET", "vendor/99", 404), ("PATCH", "vendor/99", 404), ("DELETE", "vendor/99", 404),
    ("PATCH", "filament/99", 404), ("DELETE", "filament/99", 404), ("PATCH", "spool/99", 404),
    ("PUT", "spool/99/use", 404), ("POST", "spool", 404), ("POST", "field/shelf/k", 404),
    ("POST", "setting/other", 405), ("DELETE", "spool/99", 405), ("PUT", "nothing", 404),
]
MOONRAKER = [  # the same for the fake Moonraker, with a key set and none sent in the first row of each kind
    ("POST", "/printer/gcode/script", 401), ("POST", "/printer/print/start", 401), ("POST", "/printer/restart", 401),
    ("DELETE", "/server/database/item", 401), ("POST", "/printer/info", 405), ("POST", "/nothing", 404),
]
READER = [  # the same for the fake label reader
    ("DELETE", "/v1/feedback/fb-9", 404), ("GET", "/v1/feedback/bundle.zip", 404), ("POST", "/v1/feedback", 400),
    ("POST", "/v1/health", 405), ("POST", "/v1/nothing", 404),
]


def status_after_late_body(port: int, method: str, path: str) -> int:
    """Send the headers and half of the body, see that no answer comes, send the rest and return the answer's status."""
    with socket.create_connection(("127.0.0.1", port), timeout=20) as sock:
        sock.sendall(f"{method} {path} HTTP/1.1\r\nHost: fake\r\nConnection: close\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {len(BODY)}\r\n\r\n".encode() + BODY[:5])
        assert not select.select([sock], [], [], EARLY)[0], f"{method} {path} was answered before its body had come"
        sock.sendall(BODY[5:])
        return int(sock.makefile("rb").readline().split()[1])


@pytest.mark.parametrize("method, path, status", INVENTORY)
def test_the_fake_inventory_waits_for_the_body(fake_inventory, inventory_api, method, path, status):
    assert status_after_late_body(int(fake_inventory.rsplit(":", 1)[1]), method, inventory_api + path) == status


@pytest.mark.parametrize("method, path, status", MOONRAKER)
def test_the_fake_moonraker_waits_for_the_body(method, path, status):
    fake = fake_moonraker.FakeMoonraker()
    fake.api_key = "k"
    _host, port, stop = fake.serve()
    try:
        assert status_after_late_body(port, method, path) == status
    finally:
        stop()


@pytest.mark.parametrize("method, path, status", READER)
def test_the_fake_label_reader_waits_for_the_body(fake_reader, method, path, status):
    assert status_after_late_body(int(fake_reader[0].rsplit(":", 1)[1]), method, path) == status


@pytest.mark.parametrize("make", [lambda: inventory_fake.app(), lambda: local_reader_fake.app(local_reader_fake.new_data())])
def test_a_client_that_leaves_before_its_body_does_not_stop_the_fake(make):
    running = serving.start(make())
    try:
        with socket.create_connection(("127.0.0.1", running.port), timeout=20) as sock:
            sock.sendall(b"POST /nothing HTTP/1.1\r\nHost: fake\r\nContent-Length: 100\r\n\r\n{")
        assert status_after_late_body(running.port, "PUT", "/nothing") == 404
    finally:
        running.stop()


def test_the_redirect_trap_of_the_dispatch_tests_waits_for_the_body():
    from test_print_management_pm213_dispatch_boundary import _TrapHTTPServer
    with _TrapHTTPServer(status_code=302, location="http://127.0.0.1:9/") as trap:
        assert status_after_late_body(trap.port, "POST", "/printer/print/start") == 302
