"""While a restore, an update or a move runs, `status` says to wait and gives no command that starts a service."""
from __future__ import annotations

import subprocess

import pytest

from spoolwarden import cli, datastore_status, safe_fs, status, updates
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
