"""D520: root copies a conversion's sources without following a link a service user puts in the way, in the last part,
in a folder of the path or after the listing, and refuses a file with a second name."""
from __future__ import annotations

import errno
import os
import shutil
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from spoolwarden import safe_fs
from spoolwarden.enterprise.store import conversion_files as files
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_preflight, conversion_recovery
from spoolwarden.import_adapters import core

pytestmark = pytest.mark.skipif(os.name == "nt", reason="folder descriptors are POSIX")   # every test here
SECRET = "root's own"    # what a planted link points at; it must appear in no copy


@pytest.fixture
def source(tmp_path):
    made = core.Source(*(tmp_path / name for name in ("etc", "state", "web", "inventory", "backups")))
    for folder in (made.etc, made.state / "sub", made.web, made.inventory, made.backups):
        folder.mkdir(parents=True)
    (made.state / "sub" / "a.xml").write_text("<a/>")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.xml").write_text(SECRET)
    return made


def _snapshot(source, tmp_path):
    return freezer.snapshot(SimpleNamespace(lock=None), source, tmp_path / "snapshot",
                            dump=lambda target, holder: target.write_bytes(b"dump"))


def _no_secret(folder) -> bool:
    return all(SECRET.encode() not in path.read_bytes() for path in folder.rglob("*")
               if path.is_file() and not path.is_symlink())


def _swap_folder(source, tmp_path) -> None:
    shutil.rmtree(source.state / "sub")
    (source.state / "sub").symlink_to(tmp_path / "outside")


def _swap_file(source, tmp_path) -> None:
    (source.state / "sub" / "a.xml").unlink()
    (source.state / "sub" / "a.xml").symlink_to(tmp_path / "outside" / "a.xml")


@pytest.mark.parametrize("plant", [_swap_file, _swap_folder])
def test_a_link_planted_before_the_listing_is_recorded_and_not_followed(source, tmp_path, plant):
    plant(source, tmp_path)
    _snapshot(source, tmp_path)
    assert _no_secret(tmp_path / "snapshot")


@pytest.mark.parametrize("plant", [_swap_file, _swap_folder])
def test_a_link_swapped_in_after_the_listing_is_refused(source, tmp_path, monkeypatch, plant):
    listed = freezer._walk

    def then_swap(src):
        found = list(listed(src))
        monkeypatch.setattr(freezer, "_walk", listed)
        plant(source, tmp_path)
        return found

    monkeypatch.setattr(freezer, "_walk", then_swap)
    with pytest.raises(freezer.FreezeRefused) as refused:
        _snapshot(source, tmp_path)
    assert refused.value.code == "link" and not (tmp_path / "snapshot").exists()


def _unwritten(source, tmp_path):
    """A database in the state folder whose row is still in its write-ahead log."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:    # root replays only as the folder's owner, never as root
        os.chown(source.state, 65534, 65534)
    made = tmp_path / "writer"
    made.mkdir()
    with closing(sqlite3.connect(made / "q.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        with db:
            db.execute("CREATE TABLE t (v)")
            db.execute("INSERT INTO t VALUES ('kept')")
        for name in ("q.db", "q.db-wal"):
            shutil.copy(made / name, source.state / name)
    return source.state / "q.db"


def test_the_log_is_moved_into_the_file_through_a_private_copy(source, tmp_path):
    database = _unwritten(source, tmp_path)
    _snapshot(source, tmp_path)
    assert not database.with_name("q.db-wal").exists()
    for path in (database, tmp_path / "snapshot" / "state" / "q.db"):
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
            assert db.execute("SELECT v FROM t").fetchall() == [("kept",)]


def test_a_link_for_the_log_is_refused(source, tmp_path):
    database = _unwritten(source, tmp_path)
    database.with_name("q.db-wal").unlink()
    database.with_name("q.db-wal").symlink_to(tmp_path / "outside" / "a.xml")
    with pytest.raises((freezer.FreezeRefused, safe_fs.Refused)):
        _snapshot(source, tmp_path)
    assert (tmp_path / "outside" / "a.xml").read_text() == SECRET


def test_a_second_name_is_refused_before_anything_stops_and_by_the_copy(source, tmp_path):
    os.link(tmp_path / "outside" / "a.xml", source.state / "b.xml")
    found = conversion_preflight.second_names(source)
    assert [r.code for r in found] == ["second_name"] and "b.xml" in found[0].message
    with pytest.raises(freezer.FreezeRefused) as refused:
        _snapshot(source, tmp_path)
    assert refused.value.code == "link"


def test_two_names_are_one_refusal_that_keeps_one_of_them(source):
    (source.state / "production" / "quarantine").mkdir(parents=True)
    (source.state / "production" / "artifacts").mkdir()
    (source.state / "production" / "quarantine" / "up").write_text("x")
    os.link(source.state / "production" / "quarantine" / "up", source.state / "production" / "artifacts" / "d")
    (found,) = conversion_preflight.second_names(source)
    assert "are one file" in found.message and f"remove {source.state / 'production' / 'quarantine' / 'up'}" in found.action


def test_a_file_of_a_user_who_is_not_listed_is_refused_before_anything_stops(source, monkeypatch):
    monkeypatch.setattr(files, "owners", lambda live: frozenset())
    assert {r.code for r in conversion_preflight.second_names(source)} == {"owner"}


def test_a_copy_that_fails_does_not_call_the_newer_source_damaged(source, tmp_path, monkeypatch):
    _snapshot(source, tmp_path)
    (source.state / "sub" / "a.xml").write_text("<newer/>")

    def full(*_args):
        raise OSError(errno.ENOSPC, "no space left")

    monkeypatch.setattr(conversion_recovery, "_private_copy", full)
    unchecked: list[str] = []
    assert conversion_recovery._lost(tmp_path / "snapshot", ["state/sub/a.xml"], source, unchecked) == []
    assert len(unchecked) == 1 and "a.xml" in unchecked[0] and "no space left" in unchecked[0]
    assert (source.state / "sub" / "a.xml").read_text() == "<newer/>"


def test_a_file_that_goes_after_the_listing_is_skipped(source, monkeypatch):
    listed = os.listdir

    def then_remove(folder):        # the preflight lists an opened folder
        names = listed(folder)
        if isinstance(folder, int) and "a.xml" in names:
            os.unlink("a.xml", dir_fd=folder)
        return names

    monkeypatch.setattr(os, "listdir", then_remove)
    assert conversion_preflight.second_names(source) == ()
