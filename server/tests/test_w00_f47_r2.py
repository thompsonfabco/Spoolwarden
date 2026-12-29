"""F47, second round: each part of the change that no test noticed when undone, and the database copies."""
from __future__ import annotations

import errno
import os
import shutil
from types import SimpleNamespace

import pytest

from spoolwarden import safe_fs
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_preflight as cp
from spoolwarden.enterprise.store import damaged_discard as dd
from spoolwarden.enterprise.store import import_registry
from spoolwarden.import_adapters import core, delivery, devices, events, intake, payload
from spoolwarden.inventory import import_rows

pytestmark = pytest.mark.skipif(os.name == "nt", reason="folder descriptors are POSIX")   # every test here


@pytest.fixture
def source(tmp_path):
    made = core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "up" / "inventory",
                       tmp_path / "backups")
    for folder in (made.etc, made.state / "sub" / "deeper", made.web, made.inventory, made.backups):
        folder.mkdir(parents=True)
    (made.state / "sub" / "a.db").write_bytes(b"bytes")
    return made


def _swap(folder, tmp_path) -> None:
    """Move `folder` outside the sources and leave a link to it in its place."""
    outside = tmp_path / "outside"      # where the link points
    shutil.move(folder, outside)
    folder.symlink_to(outside, target_is_directory=True)


def _adapter(read, codes=("X",)):
    return core.Adapter(codes, 1, ("s.data",), read)


def _reads(path, call):
    """An adapter's read that runs `call(path)` and yields nothing."""
    def read(_source):
        call(path)
        yield from ()
    return read


def _copy(path) -> None:
    with core.database_file(path):
        pass


# ---- group: entries, lstat, tree, journal_beside, the parent folder as a root

@pytest.mark.parametrize("call", [lambda s: core.entries(s.state / "sub" / "deeper"),
                                  lambda s: core.lstat(s.state / "sub" / "a.db")], ids=["entries", "lstat"])
def test_a_linked_folder_on_the_way_is_refused(source, tmp_path, call):
    _swap(source.state / "sub", tmp_path)
    with core.anchored(source), pytest.raises(core.Linked):
        call(source)


def test_tree_does_not_list_through_a_link(source, tmp_path):
    _swap(source.web, tmp_path)
    with core.anchored(source), pytest.raises(core.Linked):
        list(core.tree(source.web))


def test_a_linked_journal_is_refused(source, tmp_path):
    (source.state / "sub" / "a.db-wal").symlink_to(source.state / "sub" / "a.db")
    with core.anchored(source), pytest.raises(core.Linked):
        core.journal_beside(source.state / "sub" / "a.db", ("-wal",))


def test_the_folder_above_the_inventory_is_not_followed(source, tmp_path):
    _swap(source.inventory.parent, tmp_path)
    with core.anchored(source), pytest.raises(core.Linked):
        core.entries(source.inventory.parent)


# ---- group: the census' Linked, save records read by name, both changes of gather

def test_the_census_names_a_link_as_a_link(source):
    def read(_source):
        raise core.Linked(core.LINK_FILE, "/the/name")
        yield
    stopping = cp.read_sources(source, [_adapter(read)])[1]
    assert [(r.code, "/the/name" in r.message) for r in stopping] == [("link", True)]


def test_a_linked_save_record_is_not_read(source, tmp_path):
    folder = source.state / cp.save_records.FOLDER
    folder.mkdir()
    name = "0" * 64 + ".xml"            # a save's record
    (folder / name).symlink_to(source.state / "sub" / "a.db")
    with core.anchored(source):
        assert [r.code for r in cp.unfinished_saves(source.state)] == ["link"]


def _gather(source, monkeypatch, size=lambda _source: 0):
    monkeypatch.setattr(cp, "read_sources", lambda _source, **_kw: (False, (), ()))
    monkeypatch.setattr(cp, "unfinished_work", lambda _source: ())
    monkeypatch.setattr(cp, "source_size", size)
    monkeypatch.setattr(cp, "_database_facts", lambda: (False, None, ""))
    monkeypatch.setattr(cp, "newest_backup", lambda: None)
    monkeypatch.setattr(cp.dm, "find_seals", lambda: ())
    monkeypatch.setattr(cp.dm, "read_mode", lambda: SimpleNamespace(mode="split"))
    monkeypatch.setattr(cp.config, "load", lambda: {})
    return cp.gather(source)


def test_gather_names_the_link_the_size_met(source, monkeypatch):
    def size(_source):
        raise core.Linked(core.LINK_FOLDER, "/the/name")
    assert [r.code for r in _gather(source, monkeypatch, size).unfinished] == ["link"]


def test_gather_does_not_look_for_the_inventory_through_a_link(source, tmp_path, monkeypatch):
    _swap(source.inventory, tmp_path)
    facts = _gather(source, monkeypatch)
    assert facts.inventory_file and [r.code for r in facts.unfinished] == ["link"]


# ---- group: anchored in unfinished_work, second_names and source_size

@pytest.mark.parametrize("call", [cp.second_names, cp.source_size], ids=["second_names", "source_size"])
def test_a_linked_source_folder_is_not_walked(source, tmp_path, call):
    _swap(source.web, tmp_path)
    with pytest.raises(core.Linked):
        call(source)


def test_the_half_done_check_is_anchored_itself(source, tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "second_names", lambda _source: ())
    monkeypatch.setattr(cp, "refused_storage", lambda _source: ())
    monkeypatch.setattr(cp, "unfinished_renames", lambda _source: ())
    _swap(source.state, tmp_path)
    assert [r.code for r in cp.unfinished_work(source)] == ["link"]


# ---- group: conversion_freeze.py; delivery.py, devices.py, events.py, intake.py, payload.py

def _freeze_findings(source, monkeypatch, read):
    monkeypatch.setattr(cp, "unfinished_work", lambda _source: ())
    monkeypatch.setattr(import_rows, "ADAPTERS", (_adapter(read, ("I27",)),))
    return freezer._unfinished(source)


def test_the_freeze_names_a_link(source, tmp_path, monkeypatch):
    _swap(source.state / "sub", tmp_path)
    found = _freeze_findings(source, monkeypatch, _reads(source.state / "sub" / "a.db", core.read_bytes))
    assert len(found) == 1 and core.LINK_FOLDER in found[0]


@pytest.mark.parametrize("call", [
    delivery._hook_tables,
    intake._mtime,
    payload._time,
    lambda path: list(payload._pieces(path)),
], ids=["delivery", "intake", "payload time", "payload bytes"])
def test_an_adapter_does_not_read_through_a_linked_folder(source, tmp_path, call):
    _swap(source.state / "sub", tmp_path)
    with core.anchored(source), pytest.raises(core.Linked):
        call(source.state / "sub" / "a.db")


@pytest.mark.parametrize("call", [devices._layout_rows, lambda path: events._sqlite_rows(path, "t", "SELECT 1")],
                         ids=["devices", "events"])
def test_a_database_is_not_opened_through_a_folder_swapped_after_its_first_read(source, tmp_path, monkeypatch, call):
    first = core.read_bytes     # both readers see the file there before they give its name to SQLite

    def read(path, *args):
        data = first(path, *args)
        _swap(source.state / "sub", tmp_path)
        return data

    monkeypatch.setattr(core, "read_bytes", read)
    with core.anchored(source), pytest.raises(core.Linked):
        call(source.state / "sub" / "a.db")


def test_the_discard_command_follows_no_link(source, tmp_path, monkeypatch):
    read = _reads(source.state / "sub" / "a.db", core.read_bytes)
    monkeypatch.setattr(import_registry, "ADAPTERS", (_adapter(read, ("M20",)),))
    _swap(source.state / "sub", tmp_path)
    with pytest.raises(dd.Refused, match=core.LINK_FOLDER):
        dd._read(source, "M20")


# ---- the database copies

def test_the_copy_lies_with_the_backups_and_a_killed_runs_copy_goes(source):
    left, held = (source.backups / (core.SCRATCH + name) for name in ("left", "held"))
    for folder in (left, held):
        folder.mkdir()
        (folder / "a.db").write_bytes(b"left")
    lock = core._folder_lock(held, wait=False)      # a run still at work
    try:
        with core.anchored(source), core.database_file(source.state / "sub" / "a.db") as copy:
            assert copy.parent.parent == source.backups and copy.read_bytes() == b"bytes"
    finally:
        os.close(lock)
    assert [p.name for p in source.backups.iterdir()] == [held.name]


def test_without_a_backups_folder_the_copy_goes_to_disk(source, tmp_path, monkeypatch):
    monkeypatch.setattr(core, "DISK_TMP", tmp_path)
    source.backups.rmdir()
    with core.anchored(source), core.database_file(source.state / "sub" / "a.db") as copy:
        assert copy.parent.parent == tmp_path


def _full_disk(monkeypatch) -> None:
    def full(*_args):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(core.shutil, "copyfileobj", full)


def test_a_full_disk_says_to_free_space_in_the_check(source, monkeypatch):
    _full_disk(monkeypatch)
    stopping = cp.read_sources(source, [_adapter(_reads(source.state / "sub" / "a.db", _copy))])[1]
    assert [(r.code, r.action.startswith("free space")) for r in stopping] == [("unreadable", True)]
    assert not list(source.backups.iterdir())


def test_a_full_disk_is_a_named_refusal_in_the_freeze(source, monkeypatch):
    _full_disk(monkeypatch)
    found = _freeze_findings(source, monkeypatch, _reads(source.state / "sub" / "a.db", _copy))
    assert len(found) == 1 and "free space" in found[0] and "a.db" in found[0]


# ---- findings 4 to 6

def test_the_freeze_names_an_unreadable_source(source, monkeypatch):
    def read(_source):
        raise core.Unreadable("cannot be listed")
        yield
    assert _freeze_findings(source, monkeypatch, read) == ["A source cannot be read: cannot be listed."]


@pytest.mark.parametrize("swaps", [1, 3])        # one replacement, and one for every try
def test_a_file_replaced_while_it_is_opened_is_read_again(source, monkeypatch, swaps):
    path = source.state / "sub" / "a.db"
    made = []       # one entry for each replacement

    def replace(step, _where):
        if step == "open_file" and len(made) < swaps:
            made.append(path.with_name("new"))
            made[-1].write_bytes(b"new")
            os.replace(made[-1], path)

    monkeypatch.setattr(safe_fs, "race_hook", replace)
    with core.anchored(source):
        if swaps < 3:
            assert core.read_bytes(path) == b"new"
        else:
            with pytest.raises(core.Unreadable):
                core.read_bytes(path)


def test_a_path_outside_the_source_folders_is_refused(source, tmp_path):
    (tmp_path / "other").write_bytes(b"x")
    with core.anchored(source), pytest.raises(core.Unreadable, match=core.OUTSIDE):
        core.read_bytes(tmp_path / "other")
