"""A confirmed restore must allow an in-flight service drain time to finish."""
import errno
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_backup import Runner, kit  # noqa: F401

from spoolwarden import backup
from spoolwarden.enterprise.store import audit_spool as spool


@pytest.mark.skipif(spool.fcntl is None, reason="observes POSIX flock contention")
@pytest.mark.parametrize("mode", ["release", "sustained", "io-error"])
def test_service_first_restore_admission(kit, monkeypatch, mode):
    archive = backup.create()
    folder = spool.spool_dir("service")
    folder.mkdir(parents=True, exist_ok=True)
    state = kit / "state"
    marker = state / "live-only"
    marker.write_bytes(b"unchanged")
    scanning = threading.Event()
    busy = threading.Event()
    finish = threading.Event()
    attempts, stages, messages = [], [], []
    runner = Runner()
    flow = backup.restore_flow
    scan = spool._list_spool_files
    flock = spool.fcntl.flock
    monkeypatch.setattr(spool, "after_service_write", lambda: None)
    monkeypatch.setattr(spool, "_service_drain_due", True)

    def hold_scan(directory):
        assert directory == folder
        scanning.set()
        if mode == "release":
            assert busy.wait(10)
            time.sleep(0.1)
        else:
            assert finish.wait(15)
        return scan(directory)

    def observe_lock(fd, operation):
        if operation != (spool.fcntl.LOCK_EX | spool.fcntl.LOCK_NB) or not os.path.samestat(os.fstat(fd), kit.stat()):
            return flock(fd, operation)
        attempts.append(time.monotonic())
        if mode == "io-error":
            raise OSError(errno.EIO, "injected gate error")
        try:
            flock(fd, operation)
        except BlockingIOError:
            busy.set()
            raise
        stages.append("admitted")

    def observe_stage(name, original):
        def call(*args, **kwargs):
            stages.append(name)
            return original(*args, **kwargs)
        return call

    monkeypatch.setattr(spool, "_list_spool_files", hold_scan)
    monkeypatch.setattr(spool.fcntl, "flock", observe_lock)
    for name in ("create", "_swap_in_archive"):
        monkeypatch.setattr(flow, name, observe_stage(name, getattr(flow, name)))

    with ThreadPoolExecutor(max_workers=1) as worker:
        if mode != "io-error":
            drain = worker.submit(spool.drain_service_spool)
            assert scanning.wait(10)
        try:
            rc = backup.restore(archive, yes=True, run=runner, out=messages.append)
            end = time.monotonic()
            assert attempts
            elapsed = end - attempts[0]
            print(f"{mode} rc={rc} attempts={len(attempts)} lock_span={attempts[-1]-attempts[0]:.6f}s "
                  f"first_lock_to_return={elapsed:.6f}s stages={stages} errors={messages[-1:]}")
        finally:
            finish.set()
        if mode != "io-error":
            assert drain.result(timeout=10) == (0, 0)
            assert busy.is_set()

    if mode == "release":
        assert rc == 0
        assert stages == ["admitted", "create", "_swap_in_archive"]
        assert 0.09 <= attempts[-1] - attempts[0] < 10
    else:
        assert rc == 1
        assert any("cannot exclude an audit drain" in line for line in messages)
        assert not stages and not runner.cmds
        assert marker.read_bytes() == b"unchanged"
        if mode == "sustained":
            assert 1.9 <= elapsed < 10
        else:
            assert len(attempts) == 1 and elapsed < 0.5
