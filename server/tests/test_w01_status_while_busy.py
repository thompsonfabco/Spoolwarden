"""While a restore, an update or a move runs, `status` says to wait and gives no command that starts a service."""
from __future__ import annotations

import subprocess

import pytest

from spoolwarden import cli, datastore_status, hub_ready, safe_fs, status, updates
from spoolwarden.enterprise.store import audit_spool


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

    now = _clock(monkeypatch, back)
    with audit_spool.restore_guard(), audit_spool.restore_marked():
        assert hub_ready.main() == 0
    assert now[0] == 3 * hub_ready.POLL_SECONDS
