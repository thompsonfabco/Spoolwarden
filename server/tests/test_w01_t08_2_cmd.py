"""T08-2: the key check of a database restore (D540) and the restore command. Synthetic fingerprints only; no
PostgreSQL, no key file."""
from __future__ import annotations

import contextlib
import os
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store.restore import command, key_check, situation
from spoolwarden.enterprise.store.restore.journal import Refused

posix_only = pytest.mark.skipif(os.name == "nt", reason="a database restore runs on a Linux Hub only")  # the command
HERE = "a" * 64        # the fingerprint of the key this stand-in Hub holds


def _manifest(fingerprint: str = HERE, **rows: int) -> SimpleNamespace:
    return SimpleNamespace(key_fingerprint=fingerprint,
                           row_counts={name.replace("__", "."): count for name, count in rows.items()})


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setattr(secrets_store, "key_fingerprint", lambda: HERE)


@pytest.fixture
def no_key(monkeypatch):
    def missing() -> str:
        raise secrets_store.SecretsError("no key")

    monkeypatch.setattr(secrets_store, "key_fingerprint", missing)


def test_the_right_key_passes(key):
    key_check.check_key(_manifest())


def test_another_key_is_refused_with_the_way_on(key):
    with pytest.raises(Refused) as caught:
        key_check.check_key(_manifest("b" * 64))
    assert caught.value.code == "key" and "enterprise key-import" in caught.value.message


def test_no_key_is_refused(no_key):
    with pytest.raises(Refused) as caught:
        key_check.check_key(_manifest())
    assert "enterprise key-import" in caught.value.message


def test_an_archive_without_fingerprint_or_sealed_rows_needs_no_key(no_key):
    key_check.check_key(_manifest(""))


def test_without_sealed_secrets_is_never_the_default(no_key):
    manifest = _manifest(ops__sealed_secret=2)
    with pytest.raises(Refused):
        key_check.check_key(manifest)
    with key_check.without_sealed_secrets():
        key_check.check_key(manifest)
    with pytest.raises(Refused):
        key_check.check_key(manifest)


@pytest.mark.parametrize("held,refusal", [("1" * 64, None), ("2" * 64, "do not open"), (None, "no enterprise master")])
def test_the_loaded_database_opens_only_with_its_own_key(monkeypatch, tmp_path, held, refusal):
    value = secrets_store.encrypt_secret("name", "value", kek=bytes.fromhex("1" * 64))    # one sealed row
    monkeypatch.setattr(key_check.secrets_repo, "sealed_names", lambda tx: {value: "name"})
    monkeypatch.setattr(key_check.secrets_repo, "list_encrypted", lambda tx: [value])
    monkeypatch.setattr(secrets_store, "_master_key_path", lambda: tmp_path / "master.key")    # none there
    monkeypatch.setattr(secrets_store, "credential_configured", lambda: False)
    if held:
        monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", held)
    else:
        monkeypatch.delenv("SPOOLWARDEN_SECRETS_KEY", raising=False)
    conn = SimpleNamespace(transaction=contextlib.nullcontext, cursor=contextlib.nullcontext)    # stand-in scratch
    if refusal is None:
        key_check.check_key_opens(conn, _manifest())
        return
    with pytest.raises(Refused) as caught:
        key_check.check_key_opens(conn, _manifest())
    assert refusal in caught.value.message and not (tmp_path / "master.key").exists()


@pytest.mark.parametrize("readable", [(True, False, True), (True, False, False)], ids=["one bad", "one good"])
def test_one_unreadable_secret_among_others_is_refused(monkeypatch, tmp_path, readable):
    held, other = "1" * 64, "2" * 64        # the key this Hub has, and one it does not
    names = {secrets_store.encrypt_secret(f"name{i}", "value", kek=bytes.fromhex(held if good else other)): f"name{i}"
             for i, good in enumerate(readable)}
    monkeypatch.setattr(key_check.secrets_repo, "sealed_names", lambda tx: names)
    monkeypatch.setattr(key_check.secrets_repo, "list_encrypted", lambda tx: list(names))
    monkeypatch.setattr(secrets_store, "_master_key_path", lambda: tmp_path / "master.key")    # none there
    monkeypatch.setattr(secrets_store, "credential_configured", lambda: False)
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", held)
    conn = SimpleNamespace(transaction=contextlib.nullcontext, cursor=contextlib.nullcontext)    # stand-in scratch
    with pytest.raises(Refused) as caught:
        key_check.check_key_opens(conn, _manifest())
    assert "do not open" in caught.value.message


def test_the_lost_kinds_follow_the_archive():
    kinds = key_check.lost_kinds(_manifest(ops__acme_account=1, policy__config_secret=0))
    assert len(kinds) == 1 and "ACME" in kinds[0]


# ---------------------------------------------------------------- the command

@pytest.fixture
def closed(monkeypatch):
    """The command closed, with the engine replaced by a trap."""
    def reached(*_a, **_kw):
        raise AssertionError("the restore engine was called")

    monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", False)
    monkeypatch.setattr(command.bound_run, "start", reached)
    monkeypatch.setattr(command.bound_run, "resume", reached)
    monkeypatch.setattr(command.bound_run, "abandon", reached)
    monkeypatch.setattr(command.files, "restore_new", reached)
    monkeypatch.setattr(command.dm, "stop_units", reached)
    return []


@posix_only
@pytest.mark.parametrize("action", [command.resume, command.abandon])
def test_resume_and_abandon_refuse_while_closed(closed, action):
    assert action(out=closed.append) == 1
    assert "not finished" in closed[0]


@posix_only
def test_a_remote_server_is_refused_before_anything_is_checked_on_it(closed, monkeypatch, tmp_path):
    archive = tmp_path / "backup.zip"
    archive.write_bytes(b"stand-in")
    monkeypatch.setattr(command.demo, "is_on", lambda: False)
    monkeypatch.setattr(command, "database_hub", lambda: True)
    monkeypatch.setattr(command.policy, "_scratch_parent", lambda: tmp_path)
    monkeypatch.setattr(command.restore_flow, "_take_job_password", lambda _path: None)
    monkeypatch.setattr(command.verifier, "verify", lambda _path, **_kw: SimpleNamespace())
    monkeypatch.setattr(command, "_manifest", lambda _found: _manifest())
    monkeypatch.setattr(command, "_require_open", lambda: None)
    monkeypatch.setattr(command.conninfo, "load_config", lambda: SimpleNamespace(mode="remote"))
    rc = command.restore(archive, yes=True, ask=lambda _p: "", out=closed.append)
    assert rc == (1, None) and "restored by its operator" in closed[0]


@posix_only
def test_a_database_backup_is_refused_while_closed(closed, monkeypatch, tmp_path):
    archive = tmp_path / "backup.zip"
    archive.write_bytes(b"stand-in")
    monkeypatch.setattr(command.demo, "is_on", lambda: False)
    monkeypatch.setattr(command, "database_hub", lambda: True)
    monkeypatch.setattr(command.policy, "_scratch_parent", lambda: tmp_path)
    monkeypatch.setattr(command.restore_flow, "_take_job_password", lambda _path: None)
    monkeypatch.setattr(command.verifier, "verify", lambda _path, **_kw: SimpleNamespace())
    monkeypatch.setattr(command, "_manifest", lambda _found: _manifest())
    rc = command.restore(archive, yes=True, ask=lambda _p: "", out=closed.append)
    assert rc == (1, None) and "not finished" in closed[0]


@posix_only
def test_another_hub_leaves_the_backup_to_the_file_restore(closed, monkeypatch, tmp_path):
    monkeypatch.setattr(command.demo, "is_on", lambda: False)
    monkeypatch.setattr(command, "database_hub", lambda: False)
    assert command.restore(tmp_path / "b.zip", yes=True, ask=lambda _p: "", out=closed.append) == (None, None)
    rc = command.restore(tmp_path / "b.zip", yes=True, ask=lambda _p: "", out=closed.append,
                         without_sealed_secrets=True)
    assert rc == (1, None)


@posix_only
@pytest.mark.parametrize("journal", [None, SimpleNamespace(abandoning=False)])
@pytest.mark.parametrize("kind", ["database", "file", "account", "run file", "timeout"])
def test_a_failure_is_told_plainly_with_the_way_on(monkeypatch, kind, journal):
    if kind == "database":
        error = pytest.importorskip("psycopg").OperationalError("connection refused\nsecond line")
    elif kind == "run file":
        error = command.conversion_freeze.FreezeRefused("run_file", "the run file cannot be read")
    elif kind == "timeout":
        error = command.subprocess.TimeoutExpired("pg_restore", 1)
    else:
        error = OSError(28, "No space left on device") if kind == "file" else KeyError("name not found: postgres")

    def fail() -> int:
        raise error

    said: list[str] = []
    monkeypatch.setattr(command.restore_journal, "load", lambda: journal)
    monkeypatch.setattr(situation, "decide_now", lambda *_a: situation.Verdict(("resume", "abandon")))
    assert command._reported(fail, said.append) == 1
    told = {"database": "connection refused", "file": "No space left", "account": "postgres",
            "run file": "run file cannot be read", "timeout": "did not finish in time"}[kind]
    assert said[0].startswith("error: ") and told in said[0] and "second line" not in said[0]
    assert ("--resume" in said[0] and "--abandon" in said[0]) is (journal is not None)


def test_the_lost_key_is_confirmed_by_hand_even_with_yes():
    manifest = _manifest(ops__sealed_secret=1)
    found = SimpleNamespace(host="", created="now", kit="0.0.0", summary=lambda: {"files": 1})
    asked: list[str] = []

    def answer(prompt: str) -> str:
        asked.append(prompt)
        return "restore"

    assert command._confirmed(manifest, found, yes=True, lost=True, ask=answer, out=lambda _t: None) is False
    assert "without secrets" in asked[0]
    assert command._confirmed(manifest, found, yes=True, lost=False, ask=answer, out=lambda _t: None) is True
    assert len(asked) == 1


# ---------------------------------------------------------------- install.sh --key-file

@pytest.fixture
def unused(monkeypatch, tmp_path):
    """A machine with no record, database or master key, with the command open."""
    paths = SimpleNamespace(database=tmp_path / "database.xml", key=tmp_path / "master.key",
                            new=tmp_path / "master.key.new", credential=tmp_path / "credential")
    monkeypatch.delenv("SPOOLWARDEN_SECRETS_KEY", raising=False)
    monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", True)
    monkeypatch.setattr(command.dm, "read_mode", lambda: SimpleNamespace(record=None, reason="record_missing"))
    monkeypatch.setattr(command.conninfo, "database_xml_path", lambda: paths.database)
    monkeypatch.setattr(secrets_store, "_master_key_path", lambda: paths.key)
    monkeypatch.setattr(secrets_store, "_new_master_key_path", lambda: paths.new)
    monkeypatch.setattr(secrets_store, "credential_path", lambda: paths.credential)
    return paths


def test_a_key_file_is_accepted_on_an_unused_machine(unused):
    assert command.check_key_file() == 0


def test_a_key_file_is_refused_while_closed(unused, monkeypatch, capsys):
    monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", False)
    assert command.check_key_file() == 1 and "not finished" in capsys.readouterr().out


@pytest.mark.parametrize("held", ["database", "key", "new", "credential"])
def test_a_key_file_is_refused_where_a_database_or_key_is(unused, held):
    getattr(unused, held).write_bytes(b"stand-in")
    assert command.check_key_file() == 1


@pytest.mark.parametrize("record,reason", [
    (None, "record_unreadable"),
    (SimpleNamespace(mode="ENTERPRISE_PG", cutover_id="c", system_identifier="1"), ""),
    (SimpleNamespace(mode="LEGACY_SPLIT", cutover_id="", system_identifier="1"), ""),
])
def test_a_key_file_is_refused_on_a_bound_or_unknown_machine(unused, monkeypatch, record, reason):
    monkeypatch.setattr(command.dm, "read_mode", lambda: SimpleNamespace(record=record, reason=reason))
    assert command.check_key_file() == 1


def test_a_key_file_is_refused_when_the_machine_cannot_be_examined(unused, monkeypatch):
    def fail(_path):
        raise PermissionError("denied")

    monkeypatch.setattr(command, "_present", fail)
    assert command.check_key_file() == 1
