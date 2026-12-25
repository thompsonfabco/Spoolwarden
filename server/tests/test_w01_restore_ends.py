"""The loose ends of the restore of a Hub on PostgreSQL (D730): the refusal of another installation's archive says the
way that works, `restore --drop-kept` removes only what a finished restore kept, and after a restore onto a new machine
the accounts whose authenticator codes cannot work are named."""
from __future__ import annotations

import contextlib
import dataclasses
import os
import sys
import uuid
from types import SimpleNamespace

import pytest

from spoolwarden import cli, datastore_mode as dm
from spoolwarden.cli import cmd_backup
from spoolwarden.enterprise import root_mfa
from spoolwarden.enterprise.store.restore import command, files, kept, key_check, lost_key
from spoolwarden.enterprise.store.restore import journal as restore_journal
from test_w01_t08_2_files import _new_machine, host  # noqa: F401 - host is a fixture
from test_w01_t08_3_pg import OTHER_KEY, _broken, hub  # noqa: F401 - hub is a fixture

pytestmark = pytest.mark.datastore_record     # the hub fixture binds a record of its own
posix_only = pytest.mark.skipif(os.name == "nt", reason="needs os.geteuid: the Hub fixture names the test account as the trusted owner")    # the cases on the `hub` fixture
LINE = "Authenticator codes cannot work on this machine"    # how the line of the unreadable accounts begins


# ---------------------------------------------------------------- another installation (D730 1)

@posix_only
def test_another_installations_archive_says_which_way_works_before_a_key_is_asked_for(hub, monkeypatch):
    """A Hub set up by hand on a new machine has its own cutover id and its own master key."""
    path = hub.make()
    record = dm.read_mode().record
    with dm.record_lock():
        dm.write_record(dataclasses.replace(record, cutover_id=uuid.uuid4().hex))
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", OTHER_KEY)
    monkeypatch.setattr(command.dm, "stop_units", lambda *a, **k: pytest.fail("nothing is stopped"))
    rc, said = hub.restore(path)
    assert rc == 1 and "another installation" in said, said
    assert "sudo ./install.sh --modules server,enterprise --restore" in said, said
    assert "makes a database of its own there" in said and "master key" not in said, said


# ---------------------------------------------------------------- the database kept from before (D730 4)

def _restored(hub, monkeypatch) -> str:
    """A finished restore with the command closed again afterwards; the name of the kept database."""
    path = hub.make()
    hub.change_since()
    rc, said = hub.restore(path)
    assert rc == 0, said
    monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", False)    # --drop-kept does not wait for the command
    return f"{hub.epg.dbname}_before_restore"


def _drop(hub, monkeypatch, answer: str | None = "remove", *, yes: bool = False) -> tuple[int, str]:
    said: list[str] = []    # what the owner was shown
    monkeypatch.setattr(cmd_backup, "_restore_out", said.append)
    rc = command._reported(lambda: kept.drop(command.connect, yes=yes, out=said.append, ask=lambda _p: answer),
                           said.append)
    return rc, "\n".join(said)


def _sql(hub, database: str, statement: str) -> None:
    """One statement in a database that a rename left closed."""
    with contextlib.closing(hub.raw("postgres")) as admin:
        admin.execute(f'ALTER DATABASE "{database}" WITH ALLOW_CONNECTIONS true')
    with contextlib.closing(hub.raw(database)) as conn:
        conn.execute(statement)


@posix_only
def test_the_kept_database_is_shown_and_removed_only_on_the_word(hub, monkeypatch):
    name = _restored(hub, monkeypatch)
    rc, said = _drop(hub, monkeypatch, "yes")
    assert rc == 5 and name in hub.databases(), said
    assert f"Database {name}, " in said and "B." in said and "Kept by the restore of 20" in said, said
    assert "what the Hub held before that restore (database epoch " in said, said
    live = hub.rows()
    rc, said = _drop(hub, monkeypatch, " Remove ")
    assert rc == 0 and f"The database {name} is removed." in said, said
    assert hub.databases() == [hub.epg.dbname] and hub.rows() == live
    rc, said = _drop(hub, monkeypatch)
    assert rc == 0 and "No database is kept" in said, said


@posix_only
def test_the_command_line_removes_it_with_yes(hub, monkeypatch):
    name = _restored(hub, monkeypatch)
    said: list[str] = []
    monkeypatch.setattr(cmd_backup, "_restore_out", said.append)
    monkeypatch.setattr(cmd_backup.context, "_is_root", lambda: True)
    assert cli.main(["restore", "--drop-kept", "--yes"]) == 0, said
    assert name not in hub.databases()


@posix_only
def test_the_next_restore_names_the_command(hub, monkeypatch):
    _restored(hub, monkeypatch)
    monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", True)
    rc, said = hub.restore(hub.make("again"))
    assert rc == 1 and "`sudo spoolwarden restore --drop-kept`" in said, said


@posix_only
def test_nothing_is_removed_while_a_restore_is_unfinished(hub, monkeypatch):
    _broken(hub, monkeypatch, sorted(_breaks())[0])
    before = hub.databases()
    assert restore_journal.load() is not None
    rc, said = _drop(hub, monkeypatch, yes=True)
    assert rc == 1 and "Nothing was removed" in said, said
    assert hub.databases() == before


def _breaks() -> dict:
    from test_w01_t08_3_pg import _BREAKS

    return _BREAKS


@posix_only
def test_nothing_is_removed_while_the_hub_is_held(hub, monkeypatch):
    name = _restored(hub, monkeypatch)
    monkeypatch.setattr(kept.dm, "restore_held_text", lambda: "A restore of the database is not finished")
    rc, said = _drop(hub, monkeypatch, yes=True)
    assert rc == 1 and name in hub.databases(), said


@posix_only
@pytest.mark.parametrize("change", [
    {"cutover_id": uuid.uuid4().hex},
    {"system_identifier": "1"},
    {"epoch": 10 ** 9},
    {"database_name": "postgres"},
], ids=["another installation", "another cluster", "an older copy", "another name"])
def test_nothing_is_removed_while_the_live_database_is_not_proven(hub, monkeypatch, change):
    name = _restored(hub, monkeypatch)
    record = dm.read_mode().record
    with dm.record_lock():
        dm.write_record(dataclasses.replace(record, **change))
    rc, said = _drop(hub, monkeypatch, yes=True)
    # a record that names another database has no kept one of that name: there is nothing to take for it
    assert (rc == 1 or "No database is kept" in said) and name in hub.databases(), said


@posix_only
@pytest.mark.parametrize("statement", [
    "UPDATE sw_meta.datastore_singleton SET cutover_id = gen_random_uuid()::text",
    "UPDATE sw_meta.datastore_singleton SET epoch = epoch + 1000000",
    "DROP SCHEMA sw_meta CASCADE",
], ids=["another installation", "a newer one", "not Spoolwarden's"])
def test_the_name_alone_removes_nothing(hub, monkeypatch, statement):
    name = _restored(hub, monkeypatch)
    _sql(hub, name, statement)
    rc, said = _drop(hub, monkeypatch, yes=True)
    assert rc == 1 and "nothing was removed" in said and name in hub.databases(), said


@posix_only
def test_the_empty_database_of_a_new_machine_is_removed(hub, monkeypatch):
    name = _restored(hub, monkeypatch)
    # as the install's own: never bound
    _sql(hub, name, "ALTER TABLE sw_meta.datastore_singleton DISABLE TRIGGER USER; "
                    "DELETE FROM sw_meta.datastore_singleton")
    rc, said = _drop(hub, monkeypatch, yes=True)
    assert rc == 0 and "the empty database of the installation" in said, said
    assert name not in hub.databases()


@posix_only
def test_the_live_database_is_never_taken_for_the_kept_one(hub, monkeypatch):
    _restored(hub, monkeypatch)
    with pytest.raises(restore_journal.Refused, match="not the kept database"):
        kept.facts(command.connect, hub.epg.dbname)


def test_the_parser_takes_drop_kept_alone(monkeypatch):
    called = []
    monkeypatch.setattr(command, "drop_kept", lambda **kw: called.append(kw["yes"]) or 0)
    monkeypatch.setattr(cmd_backup.context, "_is_root", lambda: True)
    assert cli.main(["restore", "--drop-kept"]) == 0 and called == [False]
    with pytest.raises(SystemExit):
        cli.main(["restore", "--drop-kept", "--resume"])
    assert cli.main(["restore", "--drop-kept", "--disaster"]) != 0 and called == [False]


# ---------------------------------------------------------------- authenticator codes on a new machine (D730 6)

def _account(hub, name: str, seed: str) -> None:
    hub.run(f"INSERT INTO identity.app_user (username, source, role_id) VALUES ('{name}', 'local', 'administrator')",
            "INSERT INTO identity.credential (user_id, type, state) SELECT id, 'totp', 'active' FROM identity.app_user "
            f"WHERE username = '{name}'",
            "INSERT INTO identity.credential_totp (credential_id, seed_enc) SELECT c.id, "
            f"'{seed}' FROM identity.credential c JOIN identity.app_user u ON u.id = c.user_id "
            f"WHERE u.username = '{name}' AND c.type = 'totp'")


@posix_only
def test_each_account_whose_seed_this_key_does_not_open_is_named_once(hub, monkeypatch):
    for name, seed in (("zoe", "enc:v2:" + "A" * 64), ("amy", "enc:v2:" + "B" * 64), ("kim", "enc:v2:" + "C" * 64)):
        _account(hub, name, seed)
    real = root_mfa.decrypt_seed

    def opens(user_id, blob, credential_id=""):
        if blob.endswith("C" * 64):
            return "SEEDSECRET"      # this one the Hub's key opens
        return real(user_id, blob, credential_id=credential_id)

    monkeypatch.setattr(lost_key.root_mfa, "decrypt_seed", opens)
    with contextlib.closing(hub.raw(hub.epg.dbname, autocommit=False)) as conn, conn.cursor() as cur:
        lines = lost_key.codes_lost(cur)
    assert len(lines) == 1 and lines[0].startswith(LINE) and "for: amy, zoe. " in lines[0], lines
    assert "sudo spoolwarden enterprise reset-mfa USERNAME" in lines[0]
    assert "kim" not in lines[0] and "SEEDSECRET" not in lines[0] and "enc:v2" not in lines[0]
    assert lost_key.codes_lost(SimpleNamespace(execute=lambda *_a: None, fetchall=lambda: [])) == []


def test_a_new_machine_restore_keeps_the_line_with_its_notes(host, monkeypatch):  # noqa: F811
    new = _new_machine(host, monkeypatch, {"spool"})
    monkeypatch.setattr(lost_key, "codes_lost", lambda cur: new.done.append("codes") or [f"{LINE} for: amy."])
    monkeypatch.setattr(files, "_forward_new", lambda *a: files.bound_run._notes().read_text(encoding="utf-8"))
    assert f"{LINE} for: amy." in new.run()
    assert new.done.index("audit") < new.done.index("codes") < new.done.index("owner")    # asked as the superuser


def test_the_finished_restore_writes_the_line_to_the_system_log(monkeypatch):
    written = []
    monkeypatch.setitem(sys.modules, "syslog", SimpleNamespace(
        openlog=lambda name: written.append(name), syslog=lambda _level, line: written.append(line),
        closelog=lambda: None, LOG_WARNING=4))
    lost_key.log_codes_lost(["Restored.", f"{LINE} for: amy."])
    assert written == ["spoolwarden-restore", f"{LINE} for: amy."]


def test_the_end_of_a_new_machine_restore_hands_its_notes_to_the_system_log(monkeypatch, tmp_path):
    notes = tmp_path / "notes"      # as the load left them
    notes.write_text(f"{LINE} for: amy.\n", encoding="utf-8")
    logged: list[str] = []          # what was handed to the system log
    for module, name in ((files.restore_journal, "hold"), (files.restore_journal, "release"),
                         (files.bound_run, "_proven_bound"), (files.bound_run, "_forget"), (files, "finish"), (files.marks, "put")):
        monkeypatch.setattr(module, name, lambda *_a: None)
    monkeypatch.setattr(files, "closing_lines", lambda *_a, **_k: [])
    monkeypatch.setattr(files.bound_run, "_notes", lambda: notes)
    monkeypatch.setattr(lost_key, "log_codes_lost", logged.extend)
    journal = SimpleNamespace(phase="rebound", done=True, restore_id="id", live_db="live", kept_db="kept")
    lines = files._forward_new(None, None, journal)
    assert logged == [f"{LINE} for: amy."] and logged[0] in lines
