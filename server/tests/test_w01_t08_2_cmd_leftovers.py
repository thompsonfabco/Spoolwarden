"""A killed restore leaves its work folder (D546): removed by resume, abandon, a new restore and a drill; only a folder
this program made, never a running one's, and none while a restore can still be resumed."""
from __future__ import annotations

import os

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.backup import policy
from spoolwarden.enterprise.store import drill
from spoolwarden.enterprise.store.restore import command, journal, leftovers

# the restore command does not run on Windows
pytestmark = pytest.mark.skipif(os.name == "nt", reason="the database restore runs on Linux only")


@pytest.fixture
def parent(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "_scratch_parent", lambda: tmp_path)
    monkeypatch.setattr(journal, "load", lambda *_a, **_k: None)
    return tmp_path


def _left(parent, name, *, mark=True, mode=0o700):
    folder = parent / name
    folder.mkdir(mode=0o700)
    (folder / "database.dump").write_bytes(b"x")
    if mark:
        (folder / leftovers.MARK).write_bytes(leftovers._MARK_TEXT)
    folder.chmod(mode)
    return folder


def test_only_a_dead_run_of_this_program_is_removed(parent):
    dead = _left(parent, ".restore-db-deadrun1")
    unmarked = _left(parent, ".restore-db-unmarked", mark=False)
    cut_short = _left(parent, ".restore-db-cutshort", mark=False)      # what a reset leaves of a mark not yet on the disk
    (cut_short / leftovers.MARK).write_bytes(b"")
    kept = [_left(parent, ".restore-db-openmode", mode=0o755), _left(parent, "other-name")]
    target = _left(parent / "other-name", "inner")
    (parent / ".restore-db-linkname").symlink_to(target)
    with leftovers.work_folder() as running:
        leftovers.remove()
        assert not dead.exists() and running.is_dir()
        assert not unmarked.exists() and not cut_short.exists()
        assert all((folder / "database.dump").is_file() for folder in [*kept, target])
    assert not running.exists()


@pytest.mark.parametrize("mark", [None, b"", b"spoolwarden data"])
def test_a_folder_without_a_sound_mark_is_named(parent, mark):
    left = _left(parent, ".restore-db-deadrun1", mark=False)
    if mark is not None:
        (left / leftovers.MARK).write_bytes(mark)
    assert str(left) in leftovers.notice()


def test_the_mark_is_on_the_disk_before_the_folder_is_used(parent, monkeypatch):
    synced = []
    real = os.fsync

    def fsync(fd):
        synced.append(os.readlink(f"/proc/self/fd/{fd}"))
        real(fd)

    monkeypatch.setattr(leftovers.os, "fsync", fsync)
    with leftovers.work_folder() as work:
        assert synced == [str(work / leftovers.MARK), str(work), str(work.parent)]


def test_a_resumable_restore_keeps_its_folder_and_check_start_names_it(parent, monkeypatch):
    dead = _left(parent, ".restore-db-deadrun1")
    monkeypatch.setattr(journal, "load", lambda *_a, **_k: object())
    leftovers.remove()
    assert dead.is_dir()
    assert str(dead) in dm._restore_leftovers()


@pytest.mark.parametrize("action", ["resume", "abandon"])
def test_the_ending_of_a_restore_removes_the_folder(parent, monkeypatch, action):
    dead = _left(parent, ".restore-db-deadrun1")
    monkeypatch.setattr(command, "_unfinished_restore", lambda: None)
    monkeypatch.setattr(command.files, "is_new_machine", lambda _journal: False)
    monkeypatch.setattr(command, "_with_services_stopped", lambda *_a: 0)
    assert getattr(command, action)(out=lambda _line: None) == 0
    assert not dead.exists()


def test_a_drill_removes_the_folder_before_it_starts(parent, monkeypatch):
    dead = _left(parent, ".restore-db-deadrun1")

    class Stop(Exception):
        pass

    def stop(*_a, **_k):
        raise Stop

    monkeypatch.setattr(drill, "last_result", lambda: None)
    monkeypatch.setattr(drill, "_drill_base_dir", lambda: parent / "drills")
    monkeypatch.setattr(drill, "_remove_earlier_drills", lambda _base: None)
    monkeypatch.setattr(drill.secrets, "token_hex", stop)          # the first step after the clean-up
    with pytest.raises(Stop):
        drill._drill(None)
    assert not dead.exists()


def test_a_folder_whose_name_mkdtemp_would_not_make_is_not_ours(parent):
    kept = [_left(parent, name) for name in (".restore-dec-keep", ".restore-db-by-hand1", ".restore-dec-KEEPTHIS")]
    dead = _left(parent, ".restore-dec-deadrun1")
    leftovers.remove()
    assert not dead.exists() and all((folder / "database.dump").is_file() for folder in kept)
    assert not any(str(folder) in leftovers.notice() for folder in kept)


@pytest.mark.parametrize("linked", [False, True], ids=["path", "link"])
def test_a_drill_keeps_the_folder_of_the_dump_it_was_given(parent, monkeypatch, linked):
    holding = _left(parent, ".restore-db-holding1")
    dead = _left(parent, ".restore-db-deadrun1")
    given = holding / "database.dump"
    if linked:
        (parent / "link.dump").symlink_to(given)
        given = parent / "link.dump"

    class Stop(Exception):
        pass

    def stop(*_a, **_k):
        raise Stop

    monkeypatch.setattr(drill, "last_result", lambda: None)
    monkeypatch.setattr(drill, "_drill_base_dir", lambda: parent / "drills")
    monkeypatch.setattr(drill, "_remove_earlier_drills", lambda _base: None)
    monkeypatch.setattr(drill.secrets, "token_hex", stop)          # the first step after the clean-up
    with pytest.raises(Stop):
        drill._drill(given)
    assert given.is_file() and not dead.exists()
