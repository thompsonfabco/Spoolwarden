"""AT02-AT04, the epoch copy over the setup socket. The real client (`helper_client.call`, no transport) talks to a
temporary Unix socket whose every connection is handed to one real helper process (`python -m spoolwarden.helper`,
as systemd does), in a user namespace where the test user is root. Linux only: the helper needs a Linux authority
record, SO_PEERCRED and PostgreSQL. Simulated: the namespace root (no host privileges), systemd's accept, and the
withheld reply of the lost-reply case (the helper really finishes its copy)."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import datastore_copy, datastore_epoch
from spoolwarden.helper.protocol import MAX_REQUEST
from test_datastore_conn import _epoch, authority, bound  # noqa: F401 - Linux PostgreSQL fixtures
from test_datastore_harness import HARNESS, SERVER
from test_datastore_pool_epoch_recovery import kit  # noqa: F401 - temporary kit folders for this process and children

# the record is the test's own; the helper needs a Linux authority
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(sys.platform != "linux", reason="Linux authority")]
ROOT_MAP = ("--map-root-user",)   # the caller's uid is root inside the helper's namespace: the allowed caller
OTHER_MAP = ("--map-user=4242",)  # the same caller appears as uid 4242 inside the helper: no longer allowed
# An older helper: the same entry point with the copy operation never registered.
OLDER = ("import sys; from spoolwarden.helper import dispatch, server; "
         "[table.pop('datastore_copy_epoch') for table in (dispatch.OPS, dispatch.OP_REGISTRY, dispatch._SCHEMAS)]; "
         "sys.exit(server.main([]))")
# A caller with another real uid: stdlib only, so it needs nothing of Spoolwarden.
NOBODY = ("import json, os, socket, sys; s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); "
          "s.sendall(b'{\"op\":\"datastore_copy_epoch\"}\\n'); s.shutdown(socket.SHUT_WR); "
          "print(json.dumps({'uid': os.getuid(), 'reply': json.loads(s.makefile().read())}))")
# A fresh Hub process: reads the record, raises the epoch and asks the helper to copy it.
FRESH = ("import json, os; from spoolwarden import datastore_mode as dm; "
         "from spoolwarden.enterprise.store import datastore_epoch as e; "
         "was = dm._read_uncached(dm.record_path()).record.epoch; e.record_epoch(); "
         "print('FRESH', json.dumps({'pid': os.getpid(), 'was': was, "
         "'now': dm._read_uncached(dm.record_path()).record.epoch}))")


class _Setup:
    """What systemd does for the setup socket: accept, and give each connection to one helper process."""

    def __init__(self, path: Path, env: dict) -> None:
        self.path = path                    # the socket file
        self.env = env                      # the helper's and a fresh Hub's environment (record hook, kit folders)
        self.userns = ROOT_MAP              # how `unshare` maps the caller's uid for the next helper
        self.older = False                  # serve with the copy operation removed
        self.drop = False                   # withhold the helper's reply from the caller
        self.served: list[tuple[int, str]] = []   # (exit code, stderr) of every helper, in order of exit
        self._cv = threading.Condition()    # wakes `done` when a helper has exited
        self._stop = threading.Event()      # ends the accept loop
        self._srv = socket.socket(socket.AF_UNIX)
        self._srv.bind(str(path))
        path.chmod(0o666)                   # another real user must be able to connect, for the foreign-caller case
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self._loop = threading.Thread(target=self._accept, daemon=True)  # the accept loop
        self._loop.start()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn, self.drop, self.older, self.userns), daemon=True).start()

    def _serve(self, conn, drop, older, userns) -> None:
        entry = ("-c", OLDER) if older else ("-m", "spoolwarden.helper")
        command = ["unshare", "--user", *userns, sys.executable, *entry]
        with subprocess.Popen(command, stdin=conn, stdout=subprocess.PIPE if drop else conn, stderr=subprocess.PIPE,
                              env=self.env, text=True) as helper:
            conn.close()
            _, err = helper.communicate(timeout=60)
            code = helper.returncode
        with self._cv:
            self.served.append((code, err))
            self._cv.notify_all()

    def done(self, count: int) -> list[int]:
        """Wait until `count` helpers have exited; all of them must exit 0 without a traceback."""
        with self._cv:
            self._cv.wait_for(lambda: len(self.served) >= count, timeout=30)
            served = list(self.served)
        assert len(served) == count and all("Traceback" not in err for _, err in served), served
        return [code for code, _ in served]

    def raise_epoch(self, pg_role_conn) -> int:
        """Raise the database's epoch as the helper's writer does; the record keeps its old value."""
        with pg_role_conn("sw_helper_w") as conn:
            conn.execute("SELECT sw_meta.raise_datastore_epoch()")
        return _epoch(pg_role_conn)

    def close(self) -> None:
        self._stop.set()
        self._loop.join(5)
        self._srv.close()


@contextmanager
def _short_folder():
    """A folder in /tmp, not in the test folder: the socket path stays short and another user can reach it. A small
    process waits for the end of its input and then removes the folder, so it also goes when this process is killed."""
    folder = Path(tempfile.mkdtemp(prefix="fkep-", dir="/tmp"))
    with subprocess.Popen(["sh", "-c", 'cat >/dev/null; rm -rf -- "$1"', "sh", str(folder)], stdin=subprocess.PIPE,
                          start_new_session=True):    # its own session: a kill of the test's process group spares it
        folder.chmod(0o711)
        yield folder


@pytest.fixture
def hub(bound, tmp_path, monkeypatch):
    with _short_folder() as folder:
        yield from _hub(folder, monkeypatch)


def _hub(folder, monkeypatch):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(HARNESS), str(SERVER))), PYTHONDONTWRITEBYTECODE="1",
               SPOOLWARDEN_TEST_DATASTORE_RECORD=str(dm.record_path()))
    for prefix in ("FK_", "SPOOLWARDEN_"):
        monkeypatch.setenv(prefix + "SETUP_SOCKET", str(folder / "s"))
        env[prefix + "SETUP_SOCKET"] = str(folder / "s")
    monkeypatch.setattr(helper_client, "root_process", lambda: False)    # this process is the Hub service, not root
    helper_client.set_transport(None)
    setup = _Setup(folder / "s", env)
    try:
        yield setup
    finally:
        setup.close()


def test_the_socket_folder_goes_when_the_test_process_is_killed():
    code = ("import os, signal, test_datastore_epoch_socket as t\n"
            "with t._short_folder() as folder:\n"
            "    (folder / 's').touch(); print(folder, flush=True); os.kill(os.getpid(), signal.SIGKILL)")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(HARNESS), str(SERVER), str(Path(__file__).parent))))
    run = subprocess.run([sys.executable, "-B", "-c", code], env=env, capture_output=True, text=True, timeout=60)
    folder = Path(run.stdout.strip())
    assert run.returncode == -signal.SIGKILL and folder.parent == Path("/tmp"), run.stderr
    deadline = time.monotonic() + 10
    while folder.exists():
        assert time.monotonic() < deadline, "the folder stayed behind"
        time.sleep(0.05)


def _record() -> dm.Record:
    state = dm._read_uncached(dm.record_path())
    assert state.ok and state.mode == dm.ENTERPRISE_PG
    return state.record


def _raw(path: Path, data: bytes, *, eof: bool = True, timeout: float = 20) -> dict | None:
    """One request sent as it is; the parsed reply, or None when no reply ended within `timeout` seconds."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(data)
        if eof:
            sock.shutdown(socket.SHUT_WR)
        buf = b""
        try:
            while chunk := sock.recv(65536):
                buf += chunk
        except socket.timeout:
            return None
    return json.loads(buf) if buf else {}


def _untouched(hub, bound, pg_role_conn, *, helpers: int = 1) -> None:
    """The helper ran, exited 0, and neither the record nor the database moved on from 7 and 8."""
    assert hub.done(helpers) == [0] * helpers
    assert _record() == bound and _epoch(pg_role_conn) == 8


def test_allowed_caller_copies_the_epoch_from_postgresql(hub, bound, pg_role_conn):
    assert helper_client._TRANSPORT is None and hub.raise_epoch(pg_role_conn) == 8 and _record() == bound
    datastore_copy.copy_epoch()
    assert _record() == replace(bound, epoch=8) and _epoch(pg_role_conn) == 8
    assert hub.done(1) == [0]
    # the request names no epoch: one chosen by the caller is refused on the wire and the record keeps its value
    refused = _raw(hub.path, b'{"op":"datastore_copy_epoch","epoch":9000}\n')
    assert refused["ok"] is False and refused["status"] == 400 and _record().epoch == 8
    assert hub.done(2) == [0, 0]


def test_foreign_user_gets_403_and_the_allowed_caller_still_copies(hub, bound, pg_role_conn):
    assert hub.raise_epoch(pg_role_conn) == 8
    run = subprocess.run(["sudo", "-n", "-u", "nobody", "/usr/bin/python3", "-c", NOBODY, str(hub.path)],
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    seen = json.loads(run.stdout)
    assert seen["uid"] not in (0, os.getuid())     # a really different OS user, not a changed lookup
    assert seen["reply"] == {"ok": False, "status": 403, "error": "not allowed"}, seen
    _untouched(hub, bound, pg_role_conn)
    datastore_copy.copy_epoch()                    # only the caller's uid differs
    assert _record() == replace(bound, epoch=8) and hub.done(2) == [0, 0]


@pytest.mark.parametrize("withdraw", ["socket", "user"])
def test_access_withdrawn_and_returned(hub, bound, pg_role_conn, withdraw):
    assert hub.raise_epoch(pg_role_conn) == 8
    if withdraw == "socket":
        hub.path.chmod(0)
    else:
        hub.userns = OTHER_MAP
    with pytest.raises(helper_client.HelperRefused) as gone:
        datastore_copy.copy_epoch()
    expected = ((503, "helper_unavailable", "the setup helper is unavailable") if withdraw == "socket"
                else (403, "", "not allowed"))
    assert (gone.value.status, gone.value.code, gone.value.error) == expected
    assert _record() == bound and _epoch(pg_role_conn) == 8
    hub.path.chmod(0o666)
    hub.userns = ROOT_MAP
    datastore_copy.copy_epoch()
    assert _record() == replace(bound, epoch=8)
    assert hub.done(1 if withdraw == "socket" else 2) == [0] * (1 if withdraw == "socket" else 2)


def test_oversize_request_gets_413(hub, bound, pg_role_conn):
    assert hub.raise_epoch(pg_role_conn) == 8
    line = json.dumps({"op": "datastore_copy_epoch", "pad": "x" * MAX_REQUEST}).encode() + b"\n"
    assert _raw(hub.path, line) == {"ok": False, "status": 413, "error": "request too large"}
    _untouched(hub, bound, pg_role_conn)


def test_short_request_gets_400(hub, bound, pg_role_conn):
    assert hub.raise_epoch(pg_role_conn) == 8
    for data in (b'{"op":"datastore_copy_epoch"', b"\n"):    # cut off before its closing brace; empty
        reply = _raw(hub.path, data)
        assert reply and reply["ok"] is False and reply["status"] == 400, (data, reply)
    _untouched(hub, bound, pg_role_conn, helpers=2)


def test_slow_request_gets_408(hub, bound, pg_role_conn):
    assert hub.raise_epoch(pg_role_conn) == 8
    reply = _raw(hub.path, b'{"op":"datastore_copy_epoch"', eof=False)    # no newline, no close: the line never ends
    assert reply is not None, "no reply within 20 s"
    assert reply == {"ok": False, "status": 408, "error": "no complete request in time"}
    _untouched(hub, bound, pg_role_conn)


def test_older_helper_answers_400_and_the_caller_refuses_without_changing_the_record(hub, bound, pg_role_conn,
                                                                                    tmp_path):
    hub.older = True
    assert hub.raise_epoch(pg_role_conn) == 8
    before = dm.record_path().read_bytes()
    with pytest.raises(helper_client.HelperRefused) as caught:
        datastore_copy.copy_epoch()
    assert caught.value.status == 400 and dm.record_path().read_bytes() == before
    datastore_epoch.record_epoch(backup=tmp_path / "older.dump")    # swallows the failure, leaves the diagnostic
    assert _epoch(pg_role_conn) == 9 and dm.record_path().read_bytes() == before
    assert "epoch not recorded" in datastore_epoch.epoch_warning()
    hub.older = False
    datastore_copy.copy_epoch()
    assert _record() == replace(bound, epoch=9) and hub.done(3) == [0, 0, 0]


def test_reply_dropped_after_the_copy_leaves_it_done_and_a_fresh_process_goes_8_8_to_9_9(hub, bound, pg_role_conn,
                                                                                         tmp_path, monkeypatch):
    assert _record() == bound and _epoch(pg_role_conn) == 7
    errors = []
    call = helper_client.call

    def observe(*args, **kwargs):
        try:
            return call(*args, **kwargs)
        except helper_client.HelperRefused as exc:
            errors.append((exc.status, exc.code))
            raise

    monkeypatch.setattr(helper_client, "call", observe)
    hub.drop = True
    datastore_epoch.record_epoch(backup=tmp_path / "lost.dump")
    assert errors == [(503, "ent_db_unconfirmed")]                     # no reply to a writing request
    assert hub.done(1) == [0]                                          # the helper finished its work
    assert _epoch(pg_role_conn) == 8 and _record() == replace(bound, epoch=8)
    assert "epoch not recorded" in datastore_epoch.epoch_warning()
    hub.drop = False
    run = subprocess.run([sys.executable, "-B", "-c", FRESH], env=hub.env, capture_output=True, text=True, timeout=90)
    assert run.returncode == 0 and "Traceback" not in run.stderr, run.stderr
    row, = [json.loads(line[6:]) for line in run.stdout.splitlines() if line.startswith("FRESH ")]
    assert row["pid"] != os.getpid() and (row["was"], row["now"]) == (8, 9)
    assert _epoch(pg_role_conn) == 9 and _record() == replace(bound, epoch=9) and hub.done(2) == [0, 0]
    assert datastore_epoch.epoch_warning() == ""
