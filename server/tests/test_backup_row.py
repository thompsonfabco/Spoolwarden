"""A failed backup is seen on every Hub: Checks and `status` name its reason and what to do."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from spoolwarden import backup, backup_io as bio, cli, datastore_mode as dm, events, hub_view, status
from spoolwarden.backup import __main__ as nightly, archive, policy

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


@pytest.mark.skipif(sys.platform == "win32", reason="runs backup.sh with a stand-in program")
@pytest.mark.parametrize("encrypt, suffix", [('echo header > "$2"', ".tar.gz.enc"), ("exit 2", ".tar.gz")],
                         ids=["with a password", "without"])
def test_the_script_never_takes_an_empty_archive_for_a_backup(tmp_path, encrypt, suffix):
    """A program that does not know this script's words (0.8.2) answers 0 and writes nothing."""
    dest, calls, python = tmp_path / "dest", tmp_path / "calls", tmp_path / "python"
    dest.mkdir()
    good = dest / f"{datetime.now():%Y-%m-%d}{suffix}"    # that day's good backup
    good.write_text("good")
    python.write_text(f'#!/bin/sh\nshift 3\ncmd=$1; shift\ncase $cmd in\nkeep-days) echo 14;;\nnightly-tar) exit 0;;\n'
                      f'encrypt) {encrypt};;\n*) echo "$cmd $@" >> "{calls}";;\nesac\n')
    python.chmod(0o700)
    text = re.sub(r"(?m)^DEST=.*$", f"DEST={dest}", SCRIPT.read_text(encoding="utf-8"))
    (tmp_path / "backup.sh").write_text(re.sub(r"(?m)^PYTHON=.*$", f"PYTHON={python}", text))
    done = subprocess.run(["bash", str(tmp_path / "backup.sh")], capture_output=True, text=True, timeout=60,
                          env=dict(os.environ))
    assert done.returncode == 1 and "backup written" not in done.stdout, done.stdout + done.stderr
    assert good.read_text() == "good" and list(dest.iterdir()) == [good]
    assert calls.read_text().splitlines() == ["event-failed the backup came out empty true"]


def _ago(seconds: float) -> str:
    """The time an event would carry that was recorded `seconds` ago."""
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _history(monkeypatch, *events_):
    """The event store holds these (kind, seconds ago, data), in the order of their numbers."""
    found = {"events": [{"kind": kind, "at": _ago(ago), "data": data} for kind, ago, data in events_]}
    monkeypatch.setattr(events, "read", lambda **_kw: found)


def _unit(monkeypatch, result="exit-code", code="1", ago=60):
    """systemd holds the backup service's last run, which ended `ago` seconds ago, with this result."""
    micro = str(int((time.monotonic() - ago) * 1e6))
    values = {"ActiveState": "failed", "Result": result, "ExecMainStatus": code,
              "ExecMainStartTimestampMonotonic": micro, "InactiveEnterTimestampMonotonic": micro}
    monkeypatch.setattr(status, "_unit_values", lambda unit, *names: values)


@pytest.mark.parametrize("name", [*NOT_MOVED, dm.ENTERPRISE_PG])
@pytest.mark.parametrize("result, code, why", [
    ("exit-code", "226", "the backup folder is missing"),
    ("signal", "9", "the backup run was stopped before it was done"),
    ("oom-kill", "9", "the backup run was stopped before it was done"),
    ("exit-code", "1", "the backup job ended with an error"),
])
def test_a_failed_run_that_recorded_nothing_is_shown(mode, monkeypatch, name, result, code, why):
    mode(name)
    _history(monkeypatch, ("backup.finished", 3600, {"nightly": "true"}))
    _unit(monkeypatch, result, code)
    row, = status.backup_rows()
    assert (row.state, row.text) == (status.FAIL, f"the last backup failed: {why}")


@pytest.mark.parametrize("later", ["backup.finished", "hub.restored"])
def test_a_later_backup_or_restore_clears_what_systemd_holds_and_what_was_recorded(mode, monkeypatch, later):
    _history(monkeypatch, ("backup.failed", 600, {"reason": "x"}), (later, 30, {}))
    _unit(monkeypatch, ago=600)
    assert not list(status.backup_rows())


def test_the_reason_the_failed_run_recorded_is_shown_and_an_older_one_is_not(mode, monkeypatch):
    _history(monkeypatch, ("backup.failed", 58, {"reason": "no space left on the disk", "nightly": "true"}))
    _unit(monkeypatch, ago=57)
    row, = status.backup_rows()
    assert row.text == "the last backup failed: no space left on the disk"
    _history(monkeypatch, ("backup.failed", 90000, {"reason": "no space left on the disk"}))
    row, = status.backup_rows()
    assert row.text == "the last backup failed: the backup job ended with an error"


def test_a_failed_run_is_shown_when_the_events_cannot_be_read(mode, monkeypatch):
    def refuse(**_kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(events, "read", refuse)
    _unit(monkeypatch)
    row, = status.backup_rows()
    assert row.text == "the last backup failed: the backup job ended with an error"


@pytest.mark.parametrize("name", NOT_MOVED)
def test_two_days_without_a_backup_show_on_a_hub_that_made_a_nightly(mode, monkeypatch, name):
    mode(name)
    _history(monkeypatch, ("backup.finished", 3 * 86400, {"nightly": "true"}))
    row, = status.backup_rows()
    assert row.text.startswith("no backup was finished since ")
    _history(monkeypatch, ("backup.finished", 3 * 86400, {"nightly": "false"}))      # never a nightly
    assert not list(status.backup_rows())
    _history(monkeypatch, ("backup.finished", 3600, {"nightly": "true"}))
    assert not list(status.backup_rows())


def test_the_newest_result_is_the_one_of_the_latest_time(mode, monkeypatch):
    _history(monkeypatch, ("backup.finished", 60, {}), ("backup.failed", 600, {"reason": "x"}))  # handed in later
    assert not list(status.backup_rows())


@pytest.mark.parametrize("raw, kept", [
    ("/var/lib/x/inventory.db: cannot be copied, no room for the copy: 17 MB free are needed",
     "no space left on the disk"),
    ("/var/lib/x/inventory.db: the copy is not a database", "the copy is not a database"),
    ("pg_dump: Fehler bei Datenbank »Jane Doe«", "pg_dump: Fehler bei Datenbank"),
    ("table « Jane » broke", "table"),
    ("table „Jane“ broke", "table"),
    ("refused, api_token=abc123", "refused, api_"),
    ("refused, Passwort: abc123", "refused"),
    ("refused, пароль: abc123", "refused"),
])
def test_a_reason_keeps_what_follows_a_path_and_cuts_at_other_private_words(raw, kept):
    assert policy.plain_reason(raw) == kept


@pytest.mark.skipif(sys.platform == "win32", reason="runs backup.sh with a stand-in program")
@pytest.mark.parametrize("running", [False, True], ids=["dead", "another run lives"])
def test_a_nightly_removes_the_temporaries_of_a_dead_run_only(tmp_path, running):
    import fcntl
    dest, python = tmp_path / "dest", tmp_path / "python"
    dest.mkdir()
    left = [dest / ".nightly-AAAAAAAA.tar.gz.tmp", dest / ".nightly-AAAAAAAA.tar.gz.tmp.enc"]
    other = dest / ".nightly-notes.tmp"                                # not a name the nightly makes
    for path in (*left, other):
        path.write_text("x")
    python.write_text('#!/bin/sh\nshift 3\ncmd=$1; shift\ncase $cmd in\nkeep-days) echo 14;;\nnightly-tar) exit 3;;\nesac\n')
    python.chmod(0o700)
    text = re.sub(r"(?m)^DEST=.*$", f"DEST={dest}", SCRIPT.read_text(encoding="utf-8"))
    (tmp_path / "backup.sh").write_text(re.sub(r"(?m)^PYTHON=.*$", f"PYTHON={python}", text))
    held = os.open(dest, os.O_RDONLY)
    try:
        if running:
            fcntl.flock(held, fcntl.LOCK_SH)
        subprocess.run(["bash", str(tmp_path / "backup.sh")], capture_output=True, timeout=60, env=dict(os.environ))
    finally:
        os.close(held)
    assert [path.exists() for path in left] == [running, running] and other.exists()


@pytest.mark.parametrize("enabled, state", [(False, "inactive"), (True, "activating")], ids=["switched off", "it runs"])
def test_two_days_say_nothing_with_the_nightly_off_or_while_it_runs(mode, monkeypatch, enabled, state):
    monkeypatch.setattr(hub_view, "nightly_enabled", lambda cfg: enabled)
    monkeypatch.setattr(status, "_unit_values", lambda unit, *names: {"ActiveState": state, "Result": "success"})
    _history(monkeypatch, ("backup.finished", 3 * 86400, {"nightly": "true"}))
    assert not list(status.backup_rows())


def test_a_restore_in_the_real_event_store_clears_an_older_failure(mode, monkeypatch):
    policy._emit_event("backup.failed", "hub", {"reason": "x", "nightly": "true"})
    _unit(monkeypatch, ago=600)
    assert list(status.backup_rows())
    time.sleep(1.1)                                       # an event's time has whole seconds
    policy._emit_event("hub.restored", "hub", {"backup": "a.zip"})
    assert not list(status.backup_rows())
