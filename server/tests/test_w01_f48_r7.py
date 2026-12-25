"""F48, seventh round: a store file of any name is given back, the client pair is a pair, a version changed while the
restore was held is kept, a database takes its log with it, an abandon gives back the latest version that was archived
and a removed folder is named with what to do. The Hubs and their stand-ins are those of test_w01_f48_abandon."""
from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

import test_w01_f48_abandon as hubs
from spoolwarden import safe_fs
from spoolwarden.enterprise.store.restore import command
from spoolwarden.enterprise.store.restore import files as restore_files
from spoolwarden.enterprise.store.restore import journal as restore_journal
from test_w01_f48_host_files import ETC, STATE, _write_archive, real_pair
from test_w01_f48_r5 import unbegun      # noqa: F401 - fixtures

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]

CLIENT = ("enterprise/mtls_client.pem", "enterprise/mtls_client.key")    # the client certificate and its key
OWNED = (STATE, "kept/own.sqlite3")    # a database no store registers
# a name that is no UTF-8, and one with a control character; Windows cannot decode the first, and runs no case here
ODD = [os.fsdecode(b"caf\xe9.txt"), "bell\x07.txt"] if safe_fs.supported() else []


def _database(path: Path, rows: list[str], *, log: bool) -> None:
    """A SQLite database holding `rows`; with `log`, as a program that was killed leaves it: all rows in its log."""
    scratch = path.parent / "scratch"
    scratch.mkdir(parents=True)
    conn = sqlite3.connect(scratch / path.name)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (v)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.executemany("INSERT INTO t VALUES (?)", [(row,) for row in rows])
        conn.commit()
        if not log:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("", "-wal", "-shm") if log else ("",):
            shutil.copyfile(scratch / (path.name + suffix), path.parent / (path.name + suffix))
    finally:
        conn.close()
        shutil.rmtree(scratch)


def _rows(path: Path) -> list[str]:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return [row[0] for row in conn.execute("SELECT v FROM t ORDER BY rowid")]


def _stop_once(monkeypatch, owner, name: str, when=lambda *a: True) -> None:
    hubs._raise_once(monkeypatch, owner, name, restore_journal.Refused("files", "stand-in"), when)


def _stopped(made) -> None:
    with pytest.raises(restore_journal.Refused):
        made.start()


def _done(word: str) -> str:
    rc, said = hubs._say(getattr(command, word))
    assert rc == 0, said
    assert restore_journal.load() is None and not restore_files._own_folder().exists()
    said.encode("utf-8")    # it can be printed
    return said


@pytest.fixture
def extra(monkeypatch, tmp_path):
    """The backup holds a client certificate pair and a database besides; the Hub holds another pair."""
    source = tmp_path / "source" / "own.sqlite3"    # the backup's database
    _database(source, ["backup"], log=False)
    new = dict(zip(CLIENT, real_pair("new client").values()))
    old = dict(zip(CLIENT, real_pair("old client").values()))

    def archive_of(host, dump: bytes) -> None:
        members = {(ETC, name): data for name, data in {**hubs.NEW, **new}.items()}
        members[OWNED] = source.read_bytes()
        _write_archive(host.work / restore_files.ARCHIVE, members, bootstrap=set(members), dump=dump)

    roots = hubs._roots    # the four roots with the old pair

    def with_client(monkeypatch_, where):
        host = roots(monkeypatch_, where)
        (host.etc / "enterprise").mkdir()
        for name, data in old.items():
            (host.etc / name).write_bytes(data)
        return host

    monkeypatch.setattr(hubs, "_roots", with_client)
    monkeypatch.setattr(hubs, "_archive_of", archive_of)


# ---------------------------------------------------------------- names

@pytest.mark.parametrize("word", ["resume", "abandon"])
@pytest.mark.parametrize("unbegun", ["new_machine"], indirect=True)
def test_a_store_file_of_any_name_never_holds_the_restore(unbegun, monkeypatch, word):
    events = unbegun.host.roots[STATE] / "events"
    for name in ODD:
        (events / name).write_bytes(b"own")
    _stop_once(monkeypatch, restore_files, "check_restored")    # its stores were archived by then
    _stopped(unbegun)
    if word == "abandon":
        (events / ODD[0]).mkdir(parents=True)    # in the file's place: named, in a line that can be printed
        rc, said = hubs._say(command.abandon)
        assert rc == 1 and "move it aside" in said, said
        said.encode("utf-8")
        (events / ODD[0]).rmdir()
    _done(word)
    if word == "abandon":
        assert [(events / name).read_bytes() for name in ODD] == [b"own", b"own"]


# ---------------------------------------------------------------- the client certificate and its key

@pytest.mark.parametrize("unbegun", ["same_hub", "new_machine"], indirect=True)
def test_the_owners_new_client_pair_stays_whole(extra, unbegun, monkeypatch):
    _stop_once(monkeypatch, restore_files, "_place", lambda _n, entry, *_a: entry["path"] == CLIENT[0])
    _stopped(unbegun)
    theirs = dict(zip(CLIENT, real_pair("owner client").values()))
    for name, data in theirs.items():
        (unbegun.host.etc / name).write_bytes(data)
    said = _done("resume")
    assert {name: (unbegun.host.etc / name).read_bytes() for name in CLIENT} == theirs, said
    assert all(str(unbegun.host.etc / f"{name}.from-backup") in said for name in CLIENT), said


# ---------------------------------------------------------------- changed while the restore was held

@pytest.mark.parametrize("word", ["resume", "abandon"])
@pytest.mark.parametrize("change", ["edited", "added", "removed"])
@pytest.mark.parametrize("unbegun", ["same_hub", "new_machine"], indirect=True)
def test_what_changed_while_the_restore_was_held_is_kept_and_named(unbegun, monkeypatch, change, word):
    path = unbegun.host.etc / "config.xml"
    if change != "added":
        path.write_bytes(b"own")
    _stop_once(monkeypatch, restore_files, "_keep_prior", lambda _n, entry, *_a: entry["path"] == "config.xml")
    _stopped(unbegun)
    if change == "removed":
        path.unlink()
    else:
        path.write_bytes(b"since")
    said = _done(word)
    kept = path.with_name("config.xml.before-restore")
    if word == "abandon":    # the owner's version is the one from before
        assert (path.read_bytes() if path.exists() else None) == (None if change == "removed" else b"since")
        assert not kept.exists()
        return
    assert path.read_bytes() == hubs.NEW["config.xml"]
    if change == "removed":
        assert "brought back" in said and str(path) in said, said
    else:
        assert kept.read_bytes() == b"since" and str(kept) in said, said


# ---------------------------------------------------------------- a database and its log

@pytest.mark.parametrize("word", ["resume", "abandon", "written"])
@pytest.mark.parametrize("unbegun", ["same_hub", "new_machine"], indirect=True)
def test_a_database_no_store_registers_takes_its_log_with_it(extra, unbegun, monkeypatch, word):
    path = unbegun.host.roots[OWNED[0]] / OWNED[1]
    _database(path, ["own"], log=True)
    _stop_once(monkeypatch, restore_files, "check_restored")
    _stopped(unbegun)
    aside = path.with_name(path.name + ".before-restore")
    if word == "resume":
        said = _done("resume")
        assert _rows(path) == ["backup"] and str(aside) in said, said
        assert _rows(aside) == ["own"]
    elif word == "abandon":
        _done("abandon")
        assert _rows(path) == ["own"] and not list(path.parent.glob("*.before-restore*"))
    else:    # written to since it was put there: the newer one stays, and the older is named
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("INSERT INTO t VALUES ('since')")
            conn.commit()
            said = _done("abandon")
        assert _rows(path) == ["backup", "since"] and str(aside) in said, said
        assert _rows(aside) == ["own"]


# ---------------------------------------------------------------- the latest version that was archived

@pytest.mark.parametrize("store", ["token", "database closed", "database with a log"])
@pytest.mark.parametrize("unbegun", ["new_machine"], indirect=True)
def test_an_abandon_gives_back_the_latest_version_that_was_archived(unbegun, monkeypatch, store):
    token = unbegun.host.etc / "github_token"
    database = unbegun.host.roots[STATE] / "inventory-health.sqlite3"
    _database(database, ["own"], log=True)
    changed = token if store == "token" else database
    # stopped before the first removal of the store that is changed below: copied and listed, still in place
    _stop_once(monkeypatch, safe_fs, "unlink_at", lambda _fd, name: name == changed.name)
    _stopped(unbegun)
    assert changed.exists()
    if store == "token":
        token.write_bytes(b"new token")
    else:
        for suffix in ("", "-wal", "-shm"):
            database.with_name(database.name + suffix).unlink(missing_ok=True)
        _database(database, ["own", "later"], log=store == "database with a log")
    _stop_once(monkeypatch, restore_files, "check_restored")    # the resume archives the later version
    assert hubs._say(command.resume)[0] == 1 and not changed.exists()
    said = _done("abandon")
    if store == "token":
        assert token.read_bytes() == b"new token", said
    else:
        assert _rows(database) == ["own", "later"], said
    assert "Other versions that were archived are kept at: " in said, said


# ---------------------------------------------------------------- a folder that is gone

@pytest.mark.parametrize("unbegun", ["new_machine"], indirect=True)
def test_a_removed_store_folder_is_named_with_what_to_do(unbegun, monkeypatch):
    events = unbegun.host.roots[STATE] / "events"
    _stop_once(monkeypatch, restore_files, "check_restored")
    _stopped(unbegun)
    _stop_once(monkeypatch, restore_files.conversion_files, "write", lambda _fd, name, *_a: name == "log")
    assert hubs._say(command.abandon)[0] == 1    # the folder is back, its file not yet
    events.rmdir()
    rc, said = hubs._say(command.abandon)
    assert rc == 1 and f"the folder {events} is gone" in said and "make the folder again" in said, said
    events.mkdir()
    _done("abandon")
    assert (events / "log").read_bytes() == b"own"
