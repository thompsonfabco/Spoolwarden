"""The joint rework of the restore of a whole Hub: the admission hold on a new machine, the home backup there, and what
the owner reads when a restore ends."""
from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from spoolwarden import backup
from spoolwarden.backup import policy
from spoolwarden.enterprise.store.restore import bound_live, command, load as restore_load, situation
from spoolwarden.enterprise.store.restore import journal as restore_journal

from test_backup import Runner, kit  # noqa: F401 - `kit` is a fixture


@pytest.mark.parametrize("hosted, new_machine, epoch, prepared", [
    (False, False, 3, False), (False, True, 3, True), (False, True, None, False), (True, False, 3, True)])
def test_the_hold_of_a_new_machine(monkeypatch, tmp_path, hosted, new_machine, epoch, prepared):
    """Finding 7: a new machine has no anchor yet, and gets the hold all the same when its database admits prints."""
    calls = []      # what `prepare` was asked, one entry per call
    monkeypatch.setattr(bound_live.config, "paths", lambda: SimpleNamespace(etc=tmp_path))
    from spoolwarden.plugins.print_management import admission_anchor

    if hosted:
        monkeypatch.setattr(bound_live.os.path, "lexists", lambda _path: True)
    monkeypatch.setattr(admission_anchor, "prepare", lambda cur, **how: calls.append(how))
    monkeypatch.setattr(bound_live, "_as_owner", lambda cur: None)
    connection = MagicMock()
    connection.__enter__.return_value = connection
    cursor = connection.cursor.return_value.__enter__.return_value
    answers = [] if hosted else [(True,), None if epoch is None else (epoch,)]    # the table is there, then its epoch
    cursor.fetchone.side_effect = answers
    bound_live.fence(lambda *a: connection, "spool", new_machine=new_machine)
    assert calls == ([{"recover": True}] if prepared else [])


@pytest.mark.parametrize("running, cancelled", [(3, False), (0, True)])
def test_a_native_unit_that_is_not_there_does_not_cancel(kit, monkeypatch, capsys, running, cancelled):  # noqa: F811
    """Finding 5: on a new machine the stop fails because the unit does not exist yet."""
    archive = backup.create()
    monkeypatch.setattr(backup.restore_flow, "_no_systemd", lambda: False)

    class Unit(Runner):
        def __call__(self, cmd):
            if cmd[:2] == ["systemctl", "stop"] and "inventory" in cmd[-1]:
                return 1
            if cmd[:2] == ["systemctl", "is-active"] and "inventory" in cmd[-1]:
                return running
            return super().__call__(cmd)

    backup.restore(archive, yes=True, run=Unit())
    assert ("Could not stop the native inventory service" in capsys.readouterr().out) is cancelled


def test_a_note_without_a_restore_does_not_say_that_one_ended(monkeypatch, tmp_path):
    """Finding 8."""
    from spoolwarden.enterprise.store.restore import files

    monkeypatch.setattr(situation, "look", lambda connect: None)
    monkeypatch.setattr(situation, "decide", lambda seen: SimpleNamespace(none=False, ended=True, words=(situation.RESUME,)))
    monkeypatch.setattr(restore_journal, "path", lambda: tmp_path / "note")
    monkeypatch.setattr(files, "forget_closing", lambda: None)
    said, ended = situation.make_ready(None, situation.RESUME)
    assert ended and "had ended" not in said[0] and "run the restore again" in said[0]


def test_the_reason_of_a_failed_restore_is_the_last_line(monkeypatch):
    """Finding 14: after the many lines of the start."""
    told = []      # every line shown to the owner

    def fail():
        raise restore_journal.Refused("files", "a file could not be restored")

    monkeypatch.setattr(command.dm, "freeze_units", lambda: [])
    monkeypatch.setattr(command.dm, "stop_units", lambda *a: [])
    monkeypatch.setattr(command, "_start_services", lambda run, out: out("Done. Pair another phone") or True)
    monkeypatch.setattr(command.conversion_freeze, "_handled", lambda *a: nullcontext())
    assert command._reported(lambda: command._with_services_stopped(fail, lambda cmd: 0, told.append), told.append) == 1
    assert told[-1] == "error: a file could not be restored" and told.index(told[-1]) < told.index("Done. Pair another phone")


def test_a_database_newer_than_the_release_is_said_in_words():
    """Finding 15."""
    newest = restore_load.migrate.discover_migrations()[-1].version
    assert restore_load.newer_schema(SimpleNamespace(schema_version=newest)) == ""
    assert "newer than this Spoolwarden's" in restore_load.newer_schema(SimpleNamespace(schema_version=newest + 1))


def test_a_new_machine_keeps_the_password_that_opened_the_backup(monkeypatch):
    """Finding 9: without one every backup is refused."""
    kept = []      # the passwords written
    monkeypatch.setattr(policy, "backups_stalled", lambda: True)
    monkeypatch.setattr(policy, "write_password", kept.append)
    assert command._password_lines("a long password") == ["This backup's password is now this Hub's backup password."]
    assert kept == ["a long password"]
    assert "sudo spoolwarden backup password" in command._password_lines(None)[0]
    monkeypatch.setattr(policy, "backups_stalled", lambda: False)
    assert command._password_lines("another long one") == [] and kept == ["a long password"]


def test_a_wrong_password_says_once_that_nothing_was_changed(monkeypatch, tmp_path):
    """Finding 15: the reason may say it itself."""
    told = []      # every line shown to the owner

    def refuse(*a, **k):
        raise policy.BackupError("the password is wrong. Nothing was changed.")

    monkeypatch.setattr(command.demo, "is_on", lambda: False)
    monkeypatch.setattr(command, "database_hub", lambda: True)
    monkeypatch.setattr(command.leftovers, "remove", lambda: None)
    monkeypatch.setattr(command.leftovers, "work_folder", lambda: nullcontext(tmp_path))
    monkeypatch.setattr(command.restore_flow, "_take_job_password", lambda _path: None)
    monkeypatch.setattr(command.restore_flow, "_copy_in", lambda path, to: path)
    monkeypatch.setattr(command.restore_flow, "_open_encrypted_for_restore", refuse)
    monkeypatch.setattr(command.bio, "is_encrypted", lambda _path: True)
    monkeypatch.setattr(command.conversion_freeze, "_handled", lambda *a: nullcontext())
    command.restore(tmp_path / "b.zip", yes=True, ask=lambda _p: "", out=told.append)
    assert told == ["error: the password is wrong. Nothing was changed."]
