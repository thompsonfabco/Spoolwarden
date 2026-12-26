"""A reader that keeps its TLS connection open does not hold the tag service at its stop."""
from __future__ import annotations

import os
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from fakes import serving
from spoolwarden import pairing
from spoolwarden.inventory_database import import_inventory

SERVER = Path(__file__).resolve().parents[1]    # the folder that holds the product package


@pytest.mark.skipif(os.name != "posix", reason="stops the service with SIGTERM")
def test_an_idle_reader_connection_does_not_hold_the_stop(tmp_path):
    free_port = serving.free_port()
    database = tmp_path / "inventory.db"
    with closing(sqlite3.connect(database)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
    server, reader = tmp_path / "server", tmp_path / "reader"
    pairing.make_cert("inventory", [], server)
    pairing.make_cert("reader", [], reader)
    paths = [str(SERVER), os.environ.get("PYTHONPATH", "")]
    process = subprocess.Popen(
        [sys.executable, "-m", "spoolwarden.native_inventory_service", str(database), "--nfc-read-only",
         "--moonraker-bind", "127.0.0.1", "--port", str(free_port), "--server-cert", str(server / "cert.pem"),
         "--server-key", str(server / "key.pem"), "--client-ca", str(reader / "cert.pem")],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in paths if p)})
    try:
        context = ssl.create_default_context(cafile=str(server / "cert.pem"))
        context.load_cert_chain(reader / "cert.pem", reader / "key.pem")
        until = time.monotonic() + 30
        while True:
            try:
                connection = socket.create_connection(("127.0.0.1", free_port), timeout=10)
                break
            except ConnectionRefusedError:
                assert process.poll() is None and time.monotonic() < until
                time.sleep(0.1)
        with context.wrap_socket(connection, server_hostname="localhost") as channel:
            channel.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert channel.recv(4096).startswith(b"HTTP/1.1 4")    # any answer: the request is done
            started = time.monotonic()    # the connection stays open and unread, as a reader's pool leaves it
            process.send_signal(signal.SIGTERM)
            process.wait(timeout=60)
            assert time.monotonic() - started < 10
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
