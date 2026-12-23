"""F47's small points (D668): the words for a second name and for a link say what to remove and what must come back;
backquotes and "$(" in names are escaped; a change during the listing ends it in one line; harmless entries add no
words; the state folder is looked at for slot maps alone; a removal looks at one printer's folder, not at all."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest

from spoolwarden import safe_fs
from spoolwarden.enterprise.store import damaged_discard as dd
from spoolwarden.import_adapters import core
from test_w00_f47_r6 import (  # noqa: F401 - `source` is a fixture
    _SERVICE, AS_ROOT, FILES, PRINTER, _checks, _files, _five, _list, _sound, needs_root, source)
from test_w00_f47_r7 import _console, _maps, _text

pytestmark = pytest.mark.skipif(os.name == "nt", reason="owners, modes and folder descriptors are POSIX")   # every test here
LINK = re.compile(r"a link stands at (.+?): remove the link, never what it points to, and put the (file|folder) itself "
                  r"at .+?\. The link points to (.+?): put a copy of that")       # the words for a link
SECOND = re.compile(r"(?:^|: |; )([^;:]+?) has a second name, (.+?): remove (.+?) and keep ")    # the other name is named
UNFOUND = re.compile(r"(?:^|: |; )([^;:]+?) has a second name that cannot safely be removed")    # it is not
OWNER = re.compile(r"(?:^|; )([^;]+?) belongs to uid \d+, it should belong to")    # what a root-made copy gets
MODE = re.compile(r"(?:^|; )([^;]+?) has mode \d+, its owner needs at least (\d+)")    # a mode that is short


def _follow(words: str) -> None:
    """Only what the words say, one thing."""
    if found := LINK.search(words):
        where, kind, target = Path(found[1]), found[2], Path(found[3])
        where.unlink()
        (shutil.copytree if kind == "folder" else shutil.copy2)(target, where)
    elif found := SECOND.search(words):
        assert found[2] == found[3]
        Path(found[2]).unlink()
    elif found := UNFOUND.search(words):
        where = Path(found[1])
        fresh = where.with_name(where.name + ".new")
        shutil.copy2(where, fresh)
        os.replace(fresh, where)
    elif found := OWNER.search(words):
        os.chown(found[1], _SERVICE, _SERVICE)
    elif found := MODE.search(words):
        os.chmod(found[1], int(found[2], 8))
    else:
        raise AssertionError(f"nothing to do in: {words}")


def _until_usable(source, code: str, paths) -> dd.Plan:
    for _round in range(8):
        plan = _list(source, paths)[code]
        if not plan.fix:
            return plan
        _follow(plan.fix)
    raise AssertionError(plan.fix)


@pytest.mark.parametrize("how", ["link", "second name in the folders", "second name outside"])
@FILES
def test_following_the_words_keeps_the_store_and_its_records(source, tmp_path, code, how):
    paths = _five(source)
    target = _files(paths, code)[0]
    before, shown = target.read_bytes(), _list(source, paths)[code].shown
    if how == "link":
        moved = tmp_path / "moved away"
        target.rename(moved)
        os.symlink(moved, target)
    else:
        other = (source.etc if how.endswith("folders") else tmp_path) / "another name"
        os.link(target, other)
    plan = _until_usable(source, code, paths)
    info = os.lstat(target)
    assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    assert target.read_bytes() == before and plan.shown == shown
    if how.endswith("folders"):
        assert not other.exists()
    _sound(_list(source, paths))
    dd.discard(plan, source)


@pytest.mark.parametrize("part", ["printers", "printer"])
def test_following_the_words_for_a_linked_folder(source, tmp_path, part):
    paths = _five(source)
    target = source.state / "printers" if part == "printers" else paths["M03"]
    shown = _list(source, paths)["M03"].shown
    moved = tmp_path / "moved away"
    target.rename(moved)
    os.symlink(moved, target)
    for _round in range(12):           # a copy root made has root's owner on every part
        wrong = [p for p in dd.survey(source) if p.code == "M03" and p.fix]
        if not wrong:
            break
        _follow(wrong[0].fix)
    assert not target.is_symlink() and _list(source, paths)["M03"].shown == shown


def test_a_store_name_is_never_said_to_be_removed(source):
    paths = _five(source)
    paths["M14"].unlink()
    os.link(paths["M20"], paths["M14"])
    fix = _list(source, paths)["M20"].fix
    assert UNFOUND.search(fix) and "remove" not in fix.replace("cannot safely be removed", "")


@pytest.mark.parametrize("side", ["-journal", "-wal"])
def test_a_second_name_beside_a_database_is_named(source, side):
    paths = _five(source)
    beside = paths["M19"].with_name(paths["M19"].name + side)
    beside.write_bytes(b"x")
    os.link(beside, source.etc / "kept name")
    with pytest.raises(dd.Refused, match=re.escape(f"has a second name, {source.etc / 'kept name'}")):
        dd._named(source, paths["M19"])
    with pytest.raises(dd.Refused, match="has a second name"):
        dd._bytes(source, paths["M19"])


def test_backquotes_and_dollar_brackets_in_names_are_escaped(source, monkeypatch):
    paths = _five(source)
    folder = source.state / "printers" / "a`$(x)`"
    shutil.copytree(paths["M03"], folder)
    with closing(sqlite3.connect(paths["M19"])) as db, db:
        db.execute("UPDATE preferences SET authority = 'k`$(y)'")
    if AS_ROOT:
        for path in (folder, *folder.iterdir()):
            os.chown(path, _SERVICE, _SERVICE)
    rows = _text(_checks(source, monkeypatch))
    said = _console(source, monkeypatch, None)
    for text in (rows, said):
        assert "a`" not in text and "k`" not in text and "$(" not in text, text
        assert "\\x60\\x24(x)\\x60" in text, text
    assert "Removed 1 damaged records" in said


@pytest.mark.parametrize("where", ["a reader", "the mode guard"])
def test_a_change_during_the_listing_ends_it_in_one_line(source, monkeypatch, where):
    _five(source)

    def swapped(*_args, **_kwargs):
        if where == "a reader":
            raise core.Unreadable("cannot be listed")
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(dd, "_listed" if where == "a reader" else "allowed", swapped)
    said = _console(source, monkeypatch, None)
    assert "nothing was removed: the listing stopped" in " ".join(said.split()) and "Traceback" not in said, said
    assert not dd.KEEP.exists()


def test_harmless_entries_add_no_words_and_a_link_does(source, tmp_path, monkeypatch):
    _five(source)
    (source.state / "printers" / "note.txt").write_text("")
    os.symlink(tmp_path, source.state / "printers" / "linked")

    def failed(*_args):
        raise dd.Refused("the folders could not be listed")

    monkeypatch.setattr(dd, "_listed", failed)
    plan = next(p for p in dd.survey(source) if p.code == "M03")
    assert "note.txt" not in plan.fix and str(source.state / "printers" / "linked") in plan.fix, plan.fix


def test_the_state_folder_is_looked_at_for_slot_maps_alone(source):
    paths = _five(source)
    for code in ("M20", "M14", "M19"):
        paths[code].unlink()
    source.state.chmod(0o500)
    try:
        plan = next(p for p in dd.survey(source) if p.code == "M03")
        assert f"{source.state} has mode 0500" in plan.fix, plan.fix
    finally:
        source.state.chmod(0o700)


def test_removing_a_map_does_not_look_at_every_printer(source, monkeypatch):
    paths = _five(source)
    for number in range(20):
        shutil.copytree(paths["M03"], paths["M03"].with_name(f"EXAMPLE{number + 1000:05}"))
    if AS_ROOT:
        for path in (source.state / "printers").rglob("*"):
            os.chown(path, _SERVICE, _SERVICE)
    plan = next(p for p in dd.survey(source) if p.path == paths["M03"])
    looked, reads = [], []
    look, read = dd._look, dd._read
    monkeypatch.setattr(dd, "_look", lambda *a: looked.append(a) or look(*a))
    monkeypatch.setattr(dd, "_read", lambda *a, **kw: reads.append(a) or read(*a, **kw))
    dd.discard(plan, source)
    assert len(looked) == 2 and len(reads) == 2, (len(looked), len(reads))   # the folder and its parent; before, after
    assert not (paths["M03"] / "slotmap.json").exists()


# ---- the four parts no test held

def test_the_kept_folders_are_closed_after_the_checks(source, monkeypatch):
    _five(source)
    monkeypatch.setattr(dd, "allowed", lambda code, path: None)
    before = len(os.listdir("/proc/self/fd"))
    assert dd.check_plans(source)
    assert len(os.listdir("/proc/self/fd")) == before


def test_a_file_that_grew_while_it_was_read_is_read_whole(source, monkeypatch):
    _five(source)
    path = source.state / "shopping-list.json"
    real = os.fstat

    def shorter(fd):
        found = real(fd)
        if not stat.S_ISREG(found.st_mode):
            return found
        values = list(found)
        values[stat.ST_SIZE] = 3
        return os.stat_result(values)

    with core.anchored(source):
        monkeypatch.setattr(os, "fstat", shorter)
        data = core.read_bytes(path)
        monkeypatch.setattr(os, "fstat", real)
    assert data == path.read_bytes()


def test_a_name_that_only_begins_like_a_source_folder_is_outside(source):
    top = source.state.parent                   # itself a source folder: the parent of the inventory's
    with core.anchored(source), pytest.raises(core.Unreadable, match=core.OUTSIDE):
        core._root_of(top.with_name(top.name + "-other") / "file")


def test_as_root_a_look_that_fails_is_not_called_unread(source, monkeypatch):
    paths = _five(source)
    monkeypatch.setattr(safe_fs, "really_root", lambda: True)
    monkeypatch.setattr(dd, "_apart", lambda path: False)
    look, held = dd._look, core.held

    def failing(folder):
        raise OSError(5, "Input/output error")

    def broken(live, code, path):       # root's own look fails: the store counts as not seen, not as unread
        monkeypatch.setattr(core, "held", failing)
        try:
            return look(live, code, path)
        finally:
            monkeypatch.setattr(core, "held", held)

    monkeypatch.setattr(dd, "_look", broken)
    plan = next(p for p in dd.survey(source) if p.code == "M20" and p.fix)
    assert "cannot be looked at" in plan.fix and not plan.unread, (plan.fix, plan.unread, paths["M20"])
