"""A backup and what grows with it ends for want of progress, never for its length (F113)."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import backup  # noqa: F401 - before backup_source, which it and backup_io import from each other
from spoolwarden import backup_source, progress
from spoolwarden.cli import cmd_core
from spoolwarden.enterprise.store.restore import lost_key, stall
from spoolwarden.enterprise.store.restore.journal import Refused
from spoolwarden.helper import _jobs, server
from spoolwarden.setup_page.proxy import HelperClient

posix = pytest.mark.skipif(not Path("/proc/self/io").exists(), reason="needs /proc")  # the marks are read there
SYSTEMD = Path(__file__).resolve().parents[2] / "install" / "systemd"  # the shipped units
# writes 4 MiB ten times, a quarter of a second apart, into the file it is given
_BUSY = "import sys, time\nwith open(sys.argv[1], 'wb') as f:\n    for _ in range(10):\n        f.write(bytes(4 << 20)); f.flush(); time.sleep(0.25)\n"


@pytest.fixture
def quick(monkeypatch):
    """Both limits at one second, and a step of progress small enough for a test."""
    monkeypatch.setattr(progress, "LIMIT_S", 1.0)
    monkeypatch.setattr(stall, "LIMIT_S", 1.0)
    monkeypatch.setattr(progress, "_STEP_BYTES", 1 << 20)


@pytest.fixture
def notify(tmp_path, monkeypatch):
    """A notify socket of our own; calling it gives the messages received."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    name = f"\0sw-test-{uuid.uuid4().hex}"  # abstract: no file, and no path too long
    sock.bind(name)
    sock.setblocking(False)
    monkeypatch.setenv("NOTIFY_SOCKET", "@" + name[1:])

    def received() -> list[bytes]:
        got = []  # the datagrams waiting
        with contextlib.suppress(BlockingIOError):
            while True:
                got.append(sock.recv(200))
        return got

    yield received
    sock.close()


@posix
def test_a_change_asks_for_more_time_and_no_change_does_not(notify):
    clock = stall._Clock()
    clock.stalled(1)
    assert notify() == [b"EXTEND_TIMEOUT_USEC=300000000"]
    clock.stalled(1)
    assert notify() == []


@posix
def test_work_of_a_child_is_seen_and_standing_still_is_not(quick, notify, tmp_path):
    moved = []  # calls of the hook
    with progress.while_working(lambda: moved.append(1)):
        time.sleep(1.0)
    assert not moved and not notify()
    with progress.while_working(lambda: moved.append(1)):
        subprocess.run([sys.executable, "-c", _BUSY, str(tmp_path / "f")], check=True)
    assert moved and notify()


@posix
def test_a_child_that_moves_outlasts_the_limit_and_one_that_stands_still_does_not(quick, tmp_path):
    with open(tmp_path / "out", "wb") as out:
        busy = "import time\nfor _ in range(12):\n    print('x' * 100, flush=True); time.sleep(0.25)\n"
        backup_source._run([sys.executable, "-c", busy], stdout=out, out=out.fileno(), stderr=subprocess.PIPE)
    assert (tmp_path / "out").stat().st_size == 12 * 101
    began = time.monotonic()
    with open(tmp_path / "out", "wb") as out, pytest.raises(subprocess.TimeoutExpired) as ended:
        backup_source._run([sys.executable, "-c", "import time; time.sleep(30)"], stdout=out, out=out.fileno())
    assert time.monotonic() - began < 10
    assert backup_source._reason(ended.value) == "no progress for 1 s"


def _fake_restore(tmp_path: Path, monkeypatch, body: str):
    """A pg_restore of our own: ``body`` runs with ``out`` as the file named after -f."""
    program = tmp_path / "pg_restore"
    program.write_text(f"#!{sys.executable}\nimport sys, time\nout = sys.argv[sys.argv.index('-f') + 1]\n"
                       + textwrap.dedent(body), encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setattr(lost_key, "find_pg_binary", lambda *a, **k: program)
    return lost_key.dump_rows(tmp_path / "x.dump", SimpleNamespace(pg_major=18))


@posix
def test_reading_a_table_of_the_dump_ends_only_when_it_stands_still(quick, tmp_path, monkeypatch):
    read = _fake_restore(tmp_path, monkeypatch, """
        with open(out, 'w') as f:
            f.write('COPY identity.user (id) FROM stdin;\\n')
            for n in range(10):
                f.write(f'{n}\\n'); f.flush(); time.sleep(0.25)
            f.write('\\\\.\\n')
    """)
    assert [row["id"] for row in read("identity.user")] == [str(n) for n in range(10)]
    read = _fake_restore(tmp_path, monkeypatch, "time.sleep(20)\n")
    with pytest.raises(Refused, match="made no progress|Nothing was changed"):
        read("identity.user")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["pg_restore"]


@posix
def test_a_long_job_says_so_to_the_unit_and_on_its_log(quick, notify, tmp_path, monkeypatch):
    monkeypatch.setattr(_jobs, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(_jobs, "job_log", lambda: tmp_path / "job.log")
    monkeypatch.setattr(_jobs, "_keep_log", lambda: None)
    monkeypatch.setattr(_jobs.shutil, "chown", lambda *a, **k: None)
    monkeypatch.setattr(_jobs.os, "fchown", lambda *a: None)
    monkeypatch.setattr(_jobs.setup_code, "_gid", lambda group: 0)
    times = []  # the log's time, as the job itself sees it once it has worked
    look = f"\nimport os\ntimes = os.stat({str(tmp_path / 'job.log')!r}).st_mtime\nprint('AT', times)\n"
    cmd = [sys.executable, "-c", f"import os, sys, time\nos.utime({str(tmp_path / 'job.log')!r}, (1, 1))\n"
           f"sys.argv.append({str(tmp_path / 'f')!r})\n" + _BUSY + look]
    assert _jobs.run_job("check", cmd) == 0
    times = [float(line.split()[1]) for line in (tmp_path / "job.log").read_text().splitlines() if line.startswith("AT ")]
    assert times[0] > 1 and notify()


@posix
def test_the_timers_update_runs_under_the_watch(monkeypatch):
    seen = []  # whether the watch stood when the update ran
    inside = []  # set while the watch stands

    @contextlib.contextmanager
    def watch(*_):
        inside.append(1)
        yield
        inside.clear()

    from spoolwarden import updates
    monkeypatch.setattr(progress, "while_working", watch)
    monkeypatch.setattr(updates, "update", lambda *a, **k: seen.append(bool(inside)) or 0)
    monkeypatch.setattr(cmd_core.config, "load", lambda: {})
    args = SimpleNamespace(check=False, feed=False, scheduled=True, rollback=False, yes=True, auto=None, status=False)
    cmd_core._handle_update(args)
    assert seen == [True]


@posix
def test_a_long_operation_of_the_helper_keeps_the_caller_waiting(quick, tmp_path, monkeypatch):
    ours, theirs = socket.socketpair()

    def work(req):
        subprocess.run([sys.executable, "-c", _BUSY, str(tmp_path / "f")], check=True)
        return {"ok": True}

    monkeypatch.setattr(server, "handle", work)
    with ours, theirs, ours.makefile("wb") as reply_to:
        theirs.settimeout(0.5)
        assert server._answer({"op": "backup_assurance"}, reply_to) == {"ok": True}
        assert theirs.recv(100).strip(b" ") == b""
        assert server._answer({"op": "backup_list"}, reply_to) == {"ok": True}
        with pytest.raises(TimeoutError):
            while theirs.recv(100):
                pass


@posix
def test_the_file_still_arrives_after_the_waiting(tmp_path):
    path = str(tmp_path / "s")
    content = tmp_path / "c"
    content.write_bytes(b"backup")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(1)

    def serve():
        conn, _ = listener.accept()
        with conn, content.open("rb") as fh:
            while conn.recv(1000):
                pass
            conn.sendall(b" ")
            time.sleep(0.2)
            socket.send_fds(conn, [json.dumps({"ok": True}).encode() + b"\n"], [fh.fileno()])

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    reply, got = HelperClient(path=path, timeout=5).open_file({"op": "backup_open"})
    listener.close()
    assert reply["ok"] and got is not None
    with got:
        assert got.read() == b"backup"


@pytest.mark.parametrize("unit, access", [("filament-kit-setup-job@.service", "all"),
                                          ("filament-kit-update.service", "all"),
                                          ("filament-kit-setup@.service", "main")])
def test_the_units_with_a_limit_listen(unit, access):
    assert f"\nNotifyAccess={access}\n" in (SYSTEMD / unit).read_text(encoding="utf-8")


@posix
@pytest.mark.parametrize("kind, limit", [("oneshot", "TimeoutStartSec"), ("simple", "RuntimeMaxSec")])
@pytest.mark.parametrize("works", [True, False])
def test_systemd_gives_the_time_that_is_asked_for(kind, limit, works, tmp_path):
    """On a real systemd: a unit past its limit lives on while it asks, and ends when it does not."""
    if not shutil.which("systemd-run") or subprocess.run(["systemctl", "--user", "show-environment"],
                                                         capture_output=True).returncode:
        pytest.skip("no systemd of this user")
    done = tmp_path / "done"
    code = ("import sys, time\nsys.path.insert(0, sys.argv[1])\nfrom spoolwarden import progress\n"
            "progress.LIMIT_S = 2.0\nfor n in range(16):\n    if sys.argv[3] == '1': progress.beat()\n"
            "    time.sleep(0.5)\nopen(sys.argv[2], 'w').close()\n")
    ran = subprocess.run(["systemd-run", "--user", "--wait", "--quiet", "--collect", f"--unit=sw-bp-{uuid.uuid4().hex}",
                          f"--property=Type={kind}", f"--property={limit}=3", "--property=NotifyAccess=all",
                          sys.executable, "-c", code, str(Path(__file__).resolve().parents[1]), str(done),
                          "1" if works else "0"], capture_output=True, timeout=60)
    assert (done.exists(), ran.returncode == 0) == (works, works), ran.stderr
