"""A command that used the database closes its pools before the interpreter ends, however it ends (Python 3.14 cannot
join a pool's threads from the interpreter's own teardown), and quickly when the database no longer answers. A real
process each."""
from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("psycopg_pool")

# The command: it opens a store as a command does, uses the pool, says so, waits for a line and ends as told. Its first
# exit handler is registered before the product's, so it runs after it and sees what the product left open.
COMMAND = """
import atexit, sys
pools = []
atexit.register(lambda: print("closed", [p.closed for p in pools], flush=True))
from spoolwarden.enterprise import store
handle = store.get("web")
for connector in (handle._read_connector, handle._write_connector):
    if getattr(connector, "_pool", None) is not None:
        with connector.connection() as conn:
            conn.execute("SELECT 1")
        pools.append(connector._pool)
assert pools
print("open", flush=True)
sys.stdin.readline()
if sys.argv[1] == "exit":
    sys.exit(3)
if sys.argv[1] == "error":
    raise ValueError("the command failed")
if sys.argv[1] == "interrupt":
    raise KeyboardInterrupt
"""
QUICK = 8.0     # seconds a command may take to end once told to, database or none


class Relay:
    """A Unix socket in front of the cluster's, which can stop answering while it keeps every connection open."""

    def __init__(self, folder: Path, target: str):
        self.target, self.silent, self.sockets = target, threading.Event(), []
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(folder / Path(target).name))
        self.server.listen()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                near = self.server.accept()[0]
            except OSError:
                return
            self.sockets.append(near)
            if self.silent.is_set():
                continue
            far = socket.socket(socket.AF_UNIX)
            far.connect(self.target)
            self.sockets.append(far)
            for one, other in ((near, far), (far, near)):
                threading.Thread(target=self._copy, args=(one, other), daemon=True).start()

    def _copy(self, one: socket.socket, other: socket.socket) -> None:
        try:
            while data := one.recv(65536):
                if not self.silent.is_set():
                    other.sendall(data)
            other.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def close(self) -> None:
        for held in (self.server, *self.sockets):
            held.close()


@pytest.fixture
def relay(pg_cluster, pg_db):
    """The test's database reached over a Relay."""
    if pg_cluster.host:
        pytest.skip("the relay stands in front of the Unix socket (Linux)")
    from spoolwarden import config

    folder = Path(tempfile.mkdtemp(prefix="swr-", dir="/tmp"))       # a socket's path has a limit
    found = Relay(folder, f"{pg_cluster.socket_dir}/.s.PGSQL.{pg_cluster.port}")
    database = config.paths().etc / "enterprise" / "database.xml"
    text = database.read_text(encoding="utf-8")
    assert str(pg_cluster.socket_dir) in text
    database.write_text(text.replace(str(pg_cluster.socket_dir), str(folder)), encoding="utf-8")
    try:
        yield found
    finally:
        found.close()
        shutil.rmtree(folder, ignore_errors=True)


@pytest.mark.parametrize("silent", [False, True], ids=["answering", "not answering"])
@pytest.mark.parametrize("how", ["return", "exit", "error", "interrupt"])
def test_a_command_closes_its_pools_however_it_ends(relay, how, silent):
    child = subprocess.Popen([sys.executable, "-c", COMMAND, how], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    try:
        first = child.stdout.readline()
        assert first == "open\n", first + child.communicate("\n", timeout=30)[1]
        if silent:
            relay.silent.set()
        start = time.monotonic()
        out, err = child.communicate("\n", timeout=30)
        took = time.monotonic() - start
    finally:
        child.kill()
        child.wait()
    assert out.startswith("closed [True"), out + err
    assert "PythonFinalizationError" not in err and "couldn't stop" not in err, err
    assert took < QUICK, took
    assert (child.returncode == 0) is (how == "return"), (child.returncode, err)
