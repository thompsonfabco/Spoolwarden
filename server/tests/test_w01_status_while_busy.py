"""While a restore, an update or a move runs, `status` says to wait and gives no command that starts a service."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import types

import pytest

from spoolwarden import cli, database_ask, datastore_mode, datastore_status, hub_ready, safe_fs, status, updates
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import admin_ops, audit_spool

_Popen = subprocess.Popen    # the real one: the fixture replaces subprocess.run only


@pytest.fixture
def stopped(tmp_path, monkeypatch):
    """A Hub under systemd with every unit stopped."""
    for name in ("etc", "state", "backups", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(cli, "_no_systemd", lambda: False)
    monkeypatch.setattr(subprocess, "run",
                        lambda args, **kw: subprocess.CompletedProcess(args, 3, "inactive\n", ""))
    monkeypatch.setattr(cli, "_api_answers", lambda port: (False, f"https://127.0.0.1:{port}"))


def _services():
    return [r for r in status.rows(live_key=False) if r.key.startswith(("hub.service.", "hub.api", "hub.busy"))]


def _says_wait(word):
    rows = _services()
    assert rows[0].key == "hub.busy" and word in rows[0].text and "Wait" in rows[0].text, rows
    assert all(r.state == status.INFO and not r.fix for r in rows), rows
    assert all(r.unread for r in rows[1:]), rows    # the watcher keeps its alerts as they are


@pytest.mark.skipif(not safe_fs.supported(), reason="a restore's lock is a Linux Hub's")
def test_while_a_restore_runs(stopped):
    with audit_spool.restore_guard():
        _says_wait("restore")
    after = _services()
    assert any(r.fix.startswith("sudo systemctl start ") for r in after), after


@pytest.mark.parametrize("module, name, word", [(updates, "install_lock_held", "update"),
                                               (datastore_status, "is_running", "moved")])
def test_while_an_update_or_a_move_runs(stopped, monkeypatch, module, name, word):
    monkeypatch.setattr(module, name, lambda *a: True)
    _says_wait(word)


@pytest.mark.skipif(not safe_fs.supported(), reason="a restore's lock is a Linux Hub's")
def test_while_a_restore_has_the_services_stopped(stopped):
    with audit_spool.restore_marked():    # an Enterprise restore, between its stop and its start
        _says_wait("restore")
    assert not audit_spool.restore_running()


@pytest.mark.skipif(not safe_fs.supported(), reason="the upgrade's lock is a Linux Hub's")
def test_while_the_database_is_upgraded(stopped):
    with admin_ops._upgrade_marked():
        _says_wait("upgraded")
    after = _services()                             # the mark's file stays; only a held lock says "wait"
    assert any(r.fix.startswith("sudo systemctl start ") for r in after), after


@pytest.mark.skipif(not safe_fs.supported(), reason="the upgrade's lock is a Linux Hub's")
def test_a_killed_upgrade_does_not_leave_status_at_wait(stopped):
    record = datastore_mode.record_path()           # the harness's folder, not the computer's own
    script = ("from pathlib import Path\nfrom spoolwarden import datastore_mode\n"
              f"datastore_mode.record_path = lambda: Path({str(record)!r})\n"
              "from spoolwarden.enterprise.store import admin_ops\n"
              "with admin_ops._upgrade_marked():\n"
              "    print('held', flush=True); __import__('time').sleep(60)\n")
    child = _Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline() == "held\n"
        assert admin_ops.upgrade_running()
    finally:
        child.kill()
        child.wait(timeout=30)
    assert not admin_ops.upgrade_running()
    assert _services()[0].key != "hub.busy"


def _clock(monkeypatch, on_sleep=lambda now: None):
    """`hub_ready`'s clock, moved on by its own sleeps only."""
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds
        on_sleep(now[0])

    monkeypatch.setattr(hub_ready.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(hub_ready.time, "sleep", sleep)
    return now


@pytest.mark.skipif(not safe_fs.supported(), reason="a restore's lock is a Linux Hub's")
def test_a_restore_whose_hub_stays_down_is_not_told_as_back(stopped, monkeypatch, capsys):
    now = _clock(monkeypatch)
    with audit_spool.restore_guard(), audit_spool.restore_marked():
        assert hub_ready.main() == 1
    assert now[0] >= hub_ready.WAIT_SECONDS
    out = capsys.readouterr().out
    assert "not answering after 90 s: service " in out and "Fix: sudo systemctl start " in out, out


@pytest.mark.skipif(not safe_fs.supported(), reason="a restore's lock is a Linux Hub's")
def test_a_restore_waits_for_services_that_come_back_late(stopped, monkeypatch):
    def back(now):
        if now >= 3 * hub_ready.POLL_SECONDS:
            monkeypatch.setattr(subprocess, "run",
                                lambda args, **kw: subprocess.CompletedProcess(args, 0, "active\n", ""))
            monkeypatch.setattr(cli, "_api_answers", lambda port: (True, f"https://127.0.0.1:{port}"))
            monkeypatch.setattr(status, "configured_client",
                                lambda cfg, **kw: types.SimpleNamespace(ping=lambda: "1"))

    now = _clock(monkeypatch, back)
    with audit_spool.restore_guard(), audit_spool.restore_marked():
        assert hub_ready.main() == 0
    assert now[0] == 3 * hub_ready.POLL_SECONDS


@pytest.mark.skipif(not safe_fs.supported(), reason="a restore's lock is a Linux Hub's")
def test_while_a_restore_runs_no_row_offers_its_commands(stopped, monkeypatch):
    held = datastore_mode.DatastoreRefused(datastore_mode.RESTORE_INTERRUPTED, "held", mode=datastore_mode.RECOVERY_REQUIRED)
    why, fix = database_ask._UNREAD["restore_incomplete"]
    made = [status._refusal_row(held, "hub.saves", "Hub"),
            status.Row(status.FAIL, f"Print records could not be read ({why}).", fix, group="Printers",
                       key="printers.settlement"),
            status.Row(status.FAIL, "an Enterprise database restore has not finished: sudo spoolwarden enterprise db "
                       "restore --resume (or --abandon)", group="Hub", key="hub.datastore-mode")]
    monkeypatch.setattr(status, "_rows", lambda *a, **k: iter(made))
    assert [r for r in status.rows(live_key=False)] == made    # nothing runs: the way on is offered
    with audit_spool.restore_guard():
        during = list(status.rows(live_key=False))
    assert [r.key for r in during] == ["hub.busy", "hub.saves", "printers.settlement", "hub.datastore-mode"]
    for row in during[1:]:
        assert row.state == status.INFO and not row.fix and row.unread, row
        assert "--resume" not in row.text and "--abandon" not in row.text, row
    monkeypatch.setattr(updates, "install_lock_held", lambda: True)
    assert list(status.rows(live_key=False))[-2:] == made[-2:]    # an update is no restore: the way on stays


@pytest.mark.skipif(not safe_fs.supported(), reason="a restore's lock is a Linux Hub's")
def test_a_status_that_asks_just_then_does_not_take_the_mark_away(stopped):
    import fcntl
    asking = os.open(audit_spool._restore_marks()[1], os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(asking, fcntl.LOCK_SH)
    done = threading.Timer(0.2, os.close, [asking])
    done.start()
    try:
        with audit_spool.restore_marked():
            assert audit_spool.restore_running()
    finally:
        done.join()


def _shown_by(seen):
    """A runner whose `spoolwarden status` collects the rows the command would print, with the environment it inherits."""
    def run(cmd):
        if cmd[-1] == "status":
            seen.extend(status.rows(live_key=False))
        return 0

    return run


def test_the_installers_own_status_names_a_dead_service(stopped, monkeypatch):
    monkeypatch.setattr(updates, "install_lock_held", lambda: True)    # the installer still holds its lock
    monkeypatch.setattr(executor, "_wait_for_server", lambda *a, **k: None)
    monkeypatch.setattr(executor.demo, "stop", lambda: None)
    monkeypatch.setattr(executor, "_guided", lambda: True)
    monkeypatch.setattr(executor, "_keep_service_spool_parent", lambda: None)
    seen = []
    executor.finish({"modules": {"server": True}}, run=_shown_by(seen), pairing=False)
    assert seen and not any(r.key == "hub.busy" for r in seen), seen
    assert any(r.key.startswith("hub.service.") and r.state == status.FAIL and r.fix for r in seen), seen
    assert any(r.key == "hub.busy" for r in status.rows(live_key=False))    # and only for that one look
