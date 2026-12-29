"""F47, seventh round (D654): the advice is words; a link is a mark of root's own look, not a text; the printers folder
is looked at like any store's; a run without rights counts no damaged record; a missing account is named."""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from spoolwarden import hostlayout, safe_fs, status
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise.store import damaged_discard as dd
from spoolwarden.import_adapters import core
from spoolwarden.profiles import statexml
from test_w00_f47_r6 import (  # noqa: F401 - `source` is a fixture
    _SERVICE, AS_ROOT, PRINTER, _as_user, _checks, _five, _list, _sound, _wordy, needs_root, not_root, source)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="owners, modes and folder descriptors are POSIX")   # every test here
NOTES = ("a link stands here, not a printer folder", "look again as root", "run `sudo chown -h x: -- /etc`",
         "a link instead of a folder")      # texts that look like the program's own notes
WRONG = {"0500": "has mode 0500", "0000": "has mode 0000", "link": "a link stands", "file": "not a plain folder"}     # a printers state -> what is said
OWNERS = {"root's": 0, "another's": 1}      # printers folders of a wrong owner, root runs only


def _console(source, monkeypatch, answer: int = 3) -> str:
    """`datastore discard-damaged` as root's console shows it, on a strict stream."""
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    out, err = (io.TextIOWrapper(io.BytesIO(), encoding="utf-8") for _ in range(2))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr("spoolwarden.cli.context._confirm", lambda *a, **kw: None if answer is None else answer)
    cmd_datastore._handle_discard_damaged(type("Args", (), {"yes": False})())
    out.flush()
    err.flush()
    return (out.buffer.getvalue() + err.buffer.getvalue()).decode()


def _text(rows) -> str:
    return "\n".join(f"{row.text} {row.fix or ''}" for row in rows)


def _break(source, how: str) -> None:
    """The printers folder in the wrong state `how`."""
    folder = source.state / "printers"
    if how in OWNERS:
        os.chown(folder, OWNERS[how], OWNERS[how])
        folder.chmod(0o755)
    elif how in ("link", "file"):
        folder.rename(source.state.parent / "moved")
        if how == "link":
            os.symlink(source.state.parent / "moved", folder)
        else:
            folder.write_text("")
    else:
        folder.chmod(int(how, 8))


def _mend(source) -> None:
    folder = source.state / "printers"
    if not folder.is_symlink() and folder.is_dir():
        folder.chmod(0o700)


def _maps(source, damaged: bool) -> None:
    """One printer with a slot map, sound or damaged."""
    if not damaged:
        folder = source.state / "printers" / PRINTER
        for path in folder.glob("slotmap*"):
            path.unlink()
        statexml.write(folder / "slotmap.json", {"slots": {}, "updated": 5.0}, mode=0o600)
        if AS_ROOT:
            for path in folder.glob("slotmap*"):
                os.chown(path, _SERVICE, _SERVICE)


def _printers_rows(source, monkeypatch, uid: int | None) -> tuple[list, str]:
    """([(code, fix, records, unread)] of the slot maps, the Checks' text), seen by this process or by `uid`."""
    monkeypatch.setattr(dd, "allowed", lambda code, path: None)

    def see():
        plans = [(p.code, p.fix, len(p.records), p.unread) for p in dd.survey(source) if p.code == "M03"]
        return plans, _text(_checks(source, monkeypatch))

    found = see() if uid is None else _as_user(uid, see)
    assert isinstance(found, (list, tuple)), found
    return found


@pytest.mark.parametrize("damaged", [False, True], ids=["sound", "damaged"])
@pytest.mark.parametrize("how", [*WRONG, *OWNERS])
def test_the_printers_folder_is_looked_at_in_the_list_and_the_checks(source, monkeypatch, how, damaged):
    if how in OWNERS and not AS_ROOT:
        pytest.skip("needs root")
    _five(source)
    for name in ("shopping-list.json", "inventory-recalls.json", "inventory-preferences.sqlite3"):
        (source.state / name).unlink()
    (source.inventory / "inventory-meta.db").unlink()
    _maps(source, damaged)
    _break(source, how)
    try:
        plans, checks = _printers_rows(source, monkeypatch, None)
        said = WRONG.get(how) or f"belongs to uid {OWNERS[how]}, it should belong to nobody"
        assert plans and all(not records for _c, _f, records, _u in plans), plans
        assert said in plans[0][1], plans
        _wordy(plans[0][1])
        assert str(source.state / "printers") in checks and "mapping that printer" not in checks, checks
        if AS_ROOT and how not in ("link", "file"):     # root sees into it
            if damaged:
                assert "1 damaged records" in checks, checks
            else:
                assert "cannot use" in checks and "damaged records" not in checks.lower(), checks
    finally:
        _mend(source)


@needs_root
@pytest.mark.parametrize("damaged", [False, True], ids=["sound", "damaged"])
@pytest.mark.parametrize("how", [*WRONG, "root's"])
def test_the_hub_sees_a_wrong_printers_folder(source, monkeypatch, how, damaged):
    _five(source)
    _maps(source, damaged)
    _break(source, how)
    try:
        plans, checks = _printers_rows(source, monkeypatch, _SERVICE)
        assert plans and all(not records for _c, _f, records, _u in plans), plans
        assert str(source.state / "printers") in checks, checks
        if how == "0000":                               # the Hub cannot look into it: no record is counted for it
            assert "could not be looked for" in checks, checks
            assert all(unread for *_x, unread in plans), plans
        elif how in ("0500", "root's") and not damaged:
            assert "cannot use" in checks, checks
    finally:
        _mend(source)


@needs_root
@pytest.mark.parametrize("damaged", [False, True], ids=["sound", "damaged"])
@pytest.mark.parametrize("how", ["healthy", *WRONG, "root's"])
def test_a_user_without_rights_counts_no_damaged_record(source, monkeypatch, how, damaged):
    _five(source)
    for name in ("shopping-list.json", "inventory-recalls.json", "inventory-preferences.sqlite3"):
        (source.state / name).unlink()
    _maps(source, damaged)
    if how != "healthy":
        _break(source, how)
    try:
        monkeypatch.setattr(dd, "allowed", lambda code, path: None)
        monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
        checks = _as_user(1, lambda: _text(status.damaged_rows()))
        assert "could not be looked for" in checks, checks
        assert "damaged records would stop" not in checks, checks
    finally:
        _mend(source)


@pytest.mark.parametrize("code", ["M20", "M14", "M03"])
def test_a_sound_store_the_hub_cannot_use_is_listed_and_shown(source, monkeypatch, code):
    paths = _five(source)
    for name in ("shopping-list.json", "inventory-recalls.json"):
        (source.state / name).write_text("{}")
    _maps(source, damaged=False)
    path = paths[code] / "slotmap.json" if code == "M03" else paths[code]
    if AS_ROOT:
        os.chown(path, 0, 0)
    else:
        path.chmod(0o400)
    plan = next(p for p in dd.survey(source) if p.code == code)
    assert plan.fix and not plan.records and not plan.blocked and not plan.unread
    said = _console(source, monkeypatch)
    assert "Not changed: this file is not changed" in said and plan.fix in said, said
    rows = _checks(source, monkeypatch)
    assert "cannot use" in _text(rows) and str(paths[code]) in _text(rows), _text(rows)
    assert len({row.key for row in rows}) == len(rows)


@pytest.mark.parametrize("key", NOTES)
def test_a_key_that_looks_like_a_note_changes_no_advice(source, key):
    paths = _five(source)
    paths["M20"].write_text(json.dumps({"inv": {key: {"unit": "kg"}}}))
    with closing(sqlite3.connect(paths["M19"])) as db, db:
        db.execute("UPDATE preferences SET authority = ?", (key,))
    for code in ("M20", "M19"):
        paths[code].chmod(0o400)
    plans = _list(source, paths)
    for code in ("M20", "M19"):
        assert plans[code].blocked and not plans[code].link
        assert "has mode 0400" in plans[code].advice and "remove the link itself" not in plans[code].advice


def test_a_link_among_the_printer_folders_is_marked(source, tmp_path):
    paths = _five(source)
    os.symlink(tmp_path, source.state / "printers" / "linked")
    plans = dd.survey(source)
    plan = next(p for p in plans if p.link)
    assert plan.path == source.state / "printers" and plan.advice.startswith("remove the link itself")
    assert [p.code for p in plans if p.link] == ["M03"]
    assert any(p.path == paths["M03"] and p.records for p in plans)


@pytest.mark.parametrize("code", ["M20", "M19", "I02", "M03"])
def test_a_missing_service_account_is_named(source, monkeypatch, code):
    paths = _five(source)
    files = [paths[code] / "slotmap.json"] if code == "M03" else [paths[code]]
    monkeypatch.setattr(hostlayout, "HUB_USER", "no-such-account")
    monkeypatch.setattr(hostlayout, "INVENTORY_USER", "no-such-inventory")
    for path in files:
        if AS_ROOT:
            os.chown(path, 0, 0)
        else:
            path.chmod(0o400)
    plan = _list(source, paths)[code]
    name = "no-such-inventory" if code == "I02" else "no-such-account"
    assert f"the account {name}, which does not exist on this host" in plan.advice, plan.advice
    assert "it could not be looked into" not in plan.advice


@not_root
def test_an_own_store_that_may_not_be_read_is_not_counted(source, monkeypatch):
    paths = _five(source)
    paths["M20"].chmod(0o200)
    assert _list(source, paths)["M20"].unread
    assert "4 damaged records" in _text(_checks(source, monkeypatch))


@needs_root
def test_a_readable_store_of_another_run_says_it_may_not_be_read(source, monkeypatch):
    paths = _five(source)
    for folder in (source.state, source.state / "printers", paths["M03"]):
        folder.chmod(0o755)
    monkeypatch.setattr(dd, "allowed", lambda code, path: None)
    found = _as_user(1, lambda: [p.fix for p in dd.survey(source) if p.code == "M20"])
    assert "may not be read by this run; look again as root" in found[0], found


def test_the_console_and_the_checks_escape_every_path(source, monkeypatch):
    _five(source)
    folder = source.state / "printers" / "a\x1b[2Jb"
    folder.mkdir(mode=0o700)
    (folder / "slotmap.json").write_text("nonsense")
    (folder / "slotmap.json").chmod(0o600)
    if AS_ROOT:
        for path in (folder, folder / "slotmap.json"):
            os.chown(path, _SERVICE, _SERVICE)
    said = _console(source, monkeypatch, None)
    assert "Removed 1 damaged records from" in said and "\x1b" not in said, said
    (folder / "slotmap.json").write_text("nonsense")
    if AS_ROOT:
        os.chown(folder / "slotmap.json", _SERVICE, _SERVICE)

    def refuse(plan, *a, **kw):
        raise dd.Refused("not today")

    monkeypatch.setattr(dd, "discard", refuse)
    said = _console(source, monkeypatch, None)
    assert "not today" in said and "\x1b" not in said, said
    waiting = dd.Plan("M19", folder / "x", [dd.Record("a line", ("preferences", 1))], unfinished=True)
    monkeypatch.setattr(dd, "check_plans", lambda: [waiting])
    rows = _checks(source, monkeypatch)
    assert "left unfinished" in _text(rows) and "\x1b" not in _text(rows)


def test_a_key_with_a_backquote_is_removed_by_the_process(source, monkeypatch):
    paths = _five(source)
    with closing(sqlite3.connect(paths["M19"])) as db, db:
        db.execute("UPDATE preferences SET authority = 'a`b'")
    monkeypatch.setattr(dd, "_apart", lambda path: True)
    plan = _list(source, paths)["M19"]
    assert plan.records and "`" not in plan.records[0].line
    dd.discard(plan, source)


@pytest.mark.parametrize("damaged", [False, True], ids=["sound", "damaged"])
def test_four_hundred_printers_are_each_looked_at_once(source, monkeypatch, damaged):
    _five(source)
    _maps(source, damaged)
    first = source.state / "printers" / PRINTER
    for number in range(399):
        shutil.copytree(first, first.with_name(f"EXAMPLE{number + 1000:05}"))
    if AS_ROOT:
        for path in (source.state / "printers").rglob("*"):
            os.chown(path, _SERVICE, _SERVICE)
    looked: list[Path] = []
    walked: list[tuple] = []
    held, open_dir = core.held, safe_fs.open_dir
    monkeypatch.setattr(core, "held", lambda folder: looked.append(folder) or held(folder))
    monkeypatch.setattr(safe_fs, "open_dir", lambda *a, **kw: walked.append(a) or open_dir(*a, **kw))
    plans = [p for p in dd.check_plans(source) if p.code == "M03"]
    assert len(plans) == (400 if damaged else 0)
    assert len([f for f in looked if f.name == "printers" or f.parent.name == "printers"]) == 401
    assert len(walked) < 3 * 400, len(walked)       # a folder is walked once by the reader and once by the look


def test_a_removal_looks_at_the_printers_folder_again(source):
    _five(source)
    plan = next(p for p in dd.survey(source) if p.code == "M03" and p.records)
    (source.state / "printers").chmod(0o500)        # after the list was shown
    try:
        with pytest.raises(dd.Refused, match="printers has mode 0500"):
            dd.discard(plan, source)
        assert not dd.KEEP.exists()
    finally:
        _mend(source)
