"""A failed backup is seen on every Hub: Checks and `status` name its reason and what to do."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from spoolwarden import backup, backup_io as bio, cli, datastore_mode as dm, events, status
from spoolwarden.backup import __main__ as nightly, archive

SCRIPT = Path(__file__).resolve().parents[2] / "install" / "backup.sh"  # the nightly service's script
NOT_MOVED = [dm.HOME, dm.LEGACY_SPLIT]  # the modes of a Hub whose authority is not PostgreSQL


@pytest.fixture
def mode(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setattr(dm, "windows", lambda: False)

    def set_mode(name: str) -> None:
        monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(name, record=None))
    set_mode(dm.HOME)
    return set_mode


def _recorded(monkeypatch, *events_):
    """The event store holds these (kind, data), oldest first."""
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = {"events": [{"kind": kind, "at": at, "data": data} for kind, data in events_]}
    monkeypatch.setattr(events, "read", lambda **_kw: found)


def _emitted(monkeypatch) -> list:
    """Every backup event a writer records, as (kind, data)."""
    seen: list = []
    for module in (archive, nightly):
        monkeypatch.setattr(module, "_emit_event", lambda kind, actor, data: seen.append((kind, data)))
    return seen


@pytest.mark.parametrize("name", [*NOT_MOVED, dm.ENTERPRISE_PG])
@pytest.mark.parametrize("night", ["true", "false"], ids=["nightly", "by command"])
def test_a_failed_backup_shows_with_its_reason_and_what_to_do(mode, monkeypatch, name, night):
    mode(name)
    _recorded(monkeypatch, ("backup.failed", {"reason": "no space left on the disk", "nightly": night}))
    row, = status.backup_rows()
    assert (row.state, row.key, row.text) == (status.FAIL, "hub.backup", "the last backup failed: no space left on the disk")
    assert row.fix == "free space on the disk, then: sudo spoolwarden backup create"


@pytest.mark.parametrize("name", NOT_MOVED)
def test_a_hub_that_is_not_moved_says_nothing_without_a_failure_and_the_row_clears(mode, monkeypatch, name):
    mode(name)
    _recorded(monkeypatch)
    assert not list(status.backup_rows())
    _recorded(monkeypatch, ("backup.failed", {"reason": "x"}), ("backup.finished", {}))
    assert not list(status.backup_rows())


def test_a_pg_dump_that_is_too_old_names_the_package(mode, monkeypatch):
    mode(dm.ENTERPRISE_PG)
    said = "pg_dump major version 16 is older than server major version 18"
    _recorded(monkeypatch, ("backup.failed", {"reason": said, "nightly": "true"}))
    row, = status.backup_rows()
    assert row.text == "the last backup failed: pg_dump 16 is older than the database server 18"
    assert row.fix == "sudo apt install postgresql-client-18, then: sudo spoolwarden backup create"


@pytest.mark.parametrize("raw, kept", [
    ("[Errno 13] Permission denied: '/home/jane/labels/x.db'", "permission denied or the disk is read-only"),
    ('connection to server at "10.1.2.3", port 5432 failed: FATAL: password=hunter2',
     "the database did not answer or refused the sign-in"),
    ("Input/output error: '/var/lib/x/Jane Doe.db'", "Input/output error"),
    ("the file /srv/Jane Doe/a.db changed", "the file"),
    ("cannot send to nas.example.org: refused", "cannot send to"),
    ("password: hunter2 was not taken", "no plain reason was recorded"),
    ("pg_dump failed: host 192.168.7.9 said no", "pg_dump failed: host"),
])
def test_a_reason_never_shows_a_path_an_address_or_a_password(mode, monkeypatch, raw, kept):
    _recorded(monkeypatch, ("backup.failed", {"reason": raw}))        # as an older release recorded it
    row, = status.backup_rows()
    assert row.text == f"the last backup failed: {kept}"


def test_a_backup_by_command_into_a_folder_that_cannot_be_written_is_recorded_and_shown(mode, monkeypatch):
    def refuse(path, perm):
        raise PermissionError(13, "Permission denied", str(path))
    monkeypatch.setattr(bio, "make_dirs", refuse)
    with pytest.raises(PermissionError):
        backup.create()
    row, = status.backup_rows()
    assert row.text == "the last backup failed: permission denied or the disk is read-only"
    assert row.fix == "sudo spoolwarden backup create"


def test_status_prints_the_row_on_a_home_hub(mode, monkeypatch, capsys):
    _recorded(monkeypatch, ("backup.failed", {"reason": "the backup folder cannot be written", "nightly": "true"}))
    cli.main(["status"])
    said = " ".join(capsys.readouterr().out.split())          # the printer wraps long lines
    assert "the last backup failed: the backup folder cannot be written" in said and "sudo ls -ld " in said


def test_the_nightly_records_why_its_tar_or_its_encryption_failed(mode, monkeypatch, tmp_path):
    seen = _emitted(monkeypatch)

    def stop(*_a):
        raise RuntimeError("pg_dump major version 16 is older than server major version 18")
    monkeypatch.setattr(nightly, "nightly_tar", stop)
    assert nightly.main(["nightly-tar", str(tmp_path / "t"), str(tmp_path)]) == 3
    monkeypatch.setattr(archive, "_modules_here", lambda: ["server", "enterprise"])
    assert nightly.main(["encrypt", str(tmp_path / "t"), str(tmp_path / "e")]) == 3
    assert [(k, d["reason"], d["nightly"]) for k, d in seen] == [
        ("backup.failed", "pg_dump major version 16 is older than server major version 18", "true"),
        ("backup.failed", "a backup password is required while the Enterprise module is enabled", "true")]


@pytest.mark.skipif(sys.platform == "win32", reason="runs backup.sh with a stand-in program")
@pytest.mark.parametrize("fails, recorded", [
    ("folder", ["the backup folder cannot be written true"]),
    ("tar, not recorded", ["nightly backup failed true"]),
    ("tar, recorded", []),
    ("encrypt, recorded", []),
])
def test_the_script_records_a_failure_once_and_says_where(tmp_path, fails, recorded):
    dest, calls, python = tmp_path / "dest", tmp_path / "calls", tmp_path / "python"
    if fails == "folder":
        dest.write_text("a file, so no folder can be made here\n")
    tar = {"tar, not recorded": "exit 1", "tar, recorded": "exit 3"}.get(fails, 'echo data > "$1"')
    python.write_text(f'#!/bin/sh\nshift 3\ncmd=$1; shift\ncase $cmd in\nkeep-days) echo 14;;\nnightly-tar) {tar};;\n'
                      f'encrypt) exit 3;;\nevent-failed) echo "$@" >> "{calls}";;\nesac\n')
    python.chmod(0o700)
    text = re.sub(r"(?m)^DEST=.*$", f"DEST={dest}", SCRIPT.read_text(encoding="utf-8"))
    (tmp_path / "backup.sh").write_text(re.sub(r"(?m)^PYTHON=.*$", f"PYTHON={python}", text))
    done = subprocess.run(["bash", str(tmp_path / "backup.sh")], capture_output=True, text=True, timeout=60,
                          env=dict(os.environ))
    assert done.returncode == 1
    assert (calls.read_text().splitlines() if calls.exists() else []) == recorded
