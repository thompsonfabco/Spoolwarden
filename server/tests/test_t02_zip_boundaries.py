"""A stable parent lock protects both audit origins across live-tree replacement."""
import errno
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar

import pytest
from test_backup import kit  # noqa: F401
from spoolwarden import backup, backup_io
from spoolwarden.enterprise.store import audit_spool as spool


class ReadyError(Exception):
    pass


def observe_windows_gate(monkeypatch, kit, report):
    """Windows uses the same one-byte operation for both sides of the gate."""
    from types import SimpleNamespace

    gate = spool._restore_gate
    crt = spool.msvcrt
    active = ContextVar("restore_operation", default=None)
    sibling = kit / "state.audit-restore.lock"

    @contextmanager
    def observed_gate(*, restoring):
        token = active.set(restoring)
        try:
            with gate(restoring=restoring) as admitted:
                yield admitted
        finally:
            active.reset(token)

    def locking(fd, op, length):
        if op != crt.LK_NBLCK or active.get() is None:
            return crt.locking(fd, op, length)
        assert length == 1 and os.lseek(fd, 0, os.SEEK_CUR) == 0
        assert os.path.samestat(os.fstat(fd), sibling.stat())
        try:
            result = crt.locking(fd, op, length)
        except OSError as exc:
            assert exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
            report(active.get(), "busy")
            raise
        report(active.get(), "admitted")
        return result

    monkeypatch.setattr(spool, "_restore_gate", observed_gate)
    monkeypatch.setattr(spool, "msvcrt", SimpleNamespace(
        locking=locking, LK_NBLCK=crt.LK_NBLCK, LK_LOCK=crt.LK_LOCK, LK_UNLCK=crt.LK_UNLCK))


@pytest.mark.parametrize("case", ["ok", "prebackup", "rollback", "apply", "not-ready", "warning", "raised"])
def test_restore_exclusion(kit, monkeypatch, case):
    flow = backup.restore_flow
    archive = backup.create()
    marker = kit / "state" / "local-only"
    marker.write_text("current")
    if case == "rollback":
        monkeypatch.setenv(flow.FAULT_ENV, flow.FAULT_POINT)
    modes, phases, messages = [], [], []

    def observe(fd, op):
        if os.path.samestat(os.fstat(fd), kit.stat()):
            modes.append(op)
        result = flock(fd, op)
        if op == shared and os.path.samestat(os.fstat(fd), kit.stat()):
            pytest.fail("shared drain admitted under exclusive restore")
        return result

    if os.name == "nt":
        exclusive, shared = (True, "admitted"), (False, "busy")
        observe_windows_gate(monkeypatch, kit, lambda restoring, outcome: modes.append((restoring, outcome)))
    else:
        flock = spool.fcntl.flock
        monkeypatch.setattr(spool.fcntl, "flock", observe)
        exclusive = spool.fcntl.LOCK_EX | spool.fcntl.LOCK_NB
        shared = spool.fcntl.LOCK_SH | spool.fcntl.LOCK_NB
    monkeypatch.setattr(spool, "_service_drain_due", False)

    def busy(phase):
        phases.append(phase)
        start = time.monotonic()
        with monkeypatch.context() as patch:
            def forbidden(*args, **kwargs):
                pytest.fail("drain entered replay during " + phase)
            patch.setattr(spool, "_drain_lock", forbidden)
            for call in (lambda: spool.drain(source="root"), lambda: spool.drain(source="service"),
                         spool.drain_service_spool):
                before = len(modes)
                assert call() == (0, 0)
                assert modes[before:] == [shared]
                assert not spool._service_drain_lock.locked()
            assert spool._service_drain_due
        elapsed = time.monotonic() - start
        assert elapsed < 1
        print("BUSY", case, phase, elapsed)

    create = flow.create
    def prebackup(**kwargs):
        assert modes == [exclusive]
        busy("prebackup")
        if case == "prebackup":
            raise OSError("test refused prebackup")
        return create(**kwargs)

    replace = backup_io.replace_folder
    def replace_folder(src, dest, **kwargs):
        if case == "rollback" and src.name == "state" + flow.OLD:
            busy("rollback")
        return replace(src, dest, **kwargs)

    scratch = backup_io.scratch_dir
    @contextmanager
    def workspace(parent, prefix):
        with scratch(parent, prefix) as folder:
            try:
                yield folder
            finally:
                if prefix == ".restore-dec-":
                    busy("unwind")

    def run(cmd):
        if cmd[:3] == [backup.WRAPPER, "modules", "apply"]:
            busy("apply")
            return int(case == "apply")
        if cmd == flow.HUB_READY:
            busy("ready")
            if case == "raised":
                raise ReadyError
            return int(case == "not-ready")
        assert cmd == [backup.WRAPPER, "status"]
        busy("status")
        return int(case == "warning")

    monkeypatch.setattr(flow, "create", prebackup)
    monkeypatch.setattr(backup_io, "replace_folder", replace_folder)
    monkeypatch.setattr(backup_io, "scratch_dir", workspace)
    if case == "raised":
        with pytest.raises(ReadyError):
            backup.restore(archive, yes=True, run=run, out=messages.append)
    else:
        rc = backup.restore(archive, yes=True, run=run, out=messages.append)
        assert rc == int(case in {"prebackup", "rollback", "apply", "not-ready"}), messages
    expected = ["prebackup"]
    if case == "rollback":
        expected.append("rollback")
    if case != "prebackup":
        expected.append("apply")
    if case not in {"prebackup", "rollback", "apply"}:
        expected.append("ready")
        if case != "raised":
            expected.append("status")
    assert phases == expected + ["unwind"]
    assert modes.count(exclusive) == 1
    assert marker.exists() == (case in {"prebackup", "rollback"})
    assert any("Some rows above need a look" in m for m in messages) == (case == "warning")
    with spool.restore_guard():
        assert modes.count(exclusive) == 2
    print("RELEASE", case, phases)
