"""Every state of an unfinished change of the first Bambu Studio folder against what the owner may do before the next
run: delete a kept backup of either folder, choose the old, the new or a third folder as the first one, or nothing.
Each case is compared with the same actions on a change that nothing stopped: every kept backup by folder, name and
content, and what each folder's next accepted update writes."""
import contextlib
import os
import shutil
from pathlib import Path

import pytest

import studio_fixture
from sw_sync import studio, sync, sync_io
from test_both_studios import (A, INFO, NEW, STAMP, T0, _bs, _build, _live, _log, _p, _run, _sec, _zip)
from test_pcsync_older_version import _held, _kept, _state_locked, _world
from test_pcsync_owed import BETA_KEY, HOUR, STABLE_KEY, STAMP3, Killed, _stopped_change

ONCE_MORE = "PC Sync must run once more"   # what a run says when it leaves a change unfinished
GONE = "20250101-000002"                   # the backup the owner deletes; each folder has one of this name
CHOICES = ["old", "new", "third"]          # the first folder at the next run
DELETED = [None, "stable", "beta"]         # whose backup the owner deletes before it


def _setup(root):
    """`_world` and a third folder."""
    stable, beta, dirs, c = _world(root)
    third = studio_fixture.make(root / "appdata", variant="BambuStudioBeta", user_id="2222222222",
                                base={A: (_p(A), INFO)})
    return {"old": stable, "new": beta, "third": third}, dirs, c


def _change(folders, dirs, c, now=T0 + HOUR * 2):
    """The run that changes the first folder from Stable to Beta."""
    c.st["live_hash"] = _live(folders["new"])
    _run(c, folders["new"], dirs, [folders["old"]], now=now)


def _delete(dirs, label):
    """The owner deletes the backup GONE of `label`, wherever it is by now."""
    for mark in list(dirs.base.rglob("which.txt")):
        if mark.read_text(encoding="utf-8") == f"{label} {GONE}":
            shutil.rmtree(mark.parent)


def _after(folders, dirs, c, choice):
    """The next run with `choice` as the first folder, then one more build with an accepted update; returns the kept
    backups and, per folder, what its copy of that preset holds."""
    first = folders[choice]
    others = [f for name, f in folders.items() if f is not first and (name != "third" or choice == "third")]
    c.st["live_hash"] = _live(first)
    _run(c, first, dirs, others, now=T0 + HOUR * 20)
    st = sync_io.load_state(dirs)
    assert st["folder"]["key"] == studio.folder_key(first) and "moving" not in st
    c.st["live_hash"] = _live(first)
    c.st["build"] = _build(STAMP3, first)
    c.zip = _zip(STAMP3, _live(first), {NEW: _p(NEW, nozzle_temperature=["260"])})
    c.st["accepted_updates"] = {"stamp": STAMP3, "base": [NEW]}
    _run(c, first, dirs, others, now=T0 + HOUR * 40)
    written = {name: _bs(f, NEW)["nozzle_temperature"] if (f.user_filament / "base" / f"{NEW}.json").is_file() else None
               for name, f in folders.items()}
    return _kept(dirs), written


def _undisturbed(root, choice, deleted, changed, prepare):
    """What the same actions give when nothing stops the change; `changed` False: it was never begun."""
    folders, dirs, c = _setup(root)
    prepare(dirs)
    if deleted:
        _delete(dirs, deleted)
    if changed:
        _change(folders, dirs, c)
    return _after(folders, dirs, c, choice)


@pytest.mark.parametrize("deleted", DELETED)
@pytest.mark.parametrize("choice", CHOICES)
def test_a_change_killed_at_any_step(tmp_path, choice, deleted):
    migrate, steps, want = sync_io.migrate_primary_records, 0, {}
    while True:
        steps += 1
        folders, dirs, c = _setup(tmp_path / str(steps))
        calls = []  # the changes to the disk so far in this change of folder

        def killed(*args):
            with pytest.MonkeyPatch.context() as patch:
                for module, name in ((os, "replace"), (shutil, "rmtree"), (shutil, "copytree"), (Path, "rename")):
                    def step(*a, _real=getattr(module, name), **kw):
                        calls.append(1)
                        if len(calls) == steps:
                            raise Killed()
                        return _real(*a, **kw)
                    patch.setattr(module, name, step)
                migrate(*args)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sync_io, "migrate_primary_records", killed)
            try:
                _change(folders, dirs, c)
            except Killed:
                pass
            else:
                break
        st = sync_io.load_state(dirs)
        changed = "moving" in st or st["folder"]["key"] == BETA_KEY
        if deleted:
            _delete(dirs, deleted)
        if changed not in want:
            want[changed] = _undisturbed(tmp_path / f"want-{changed}", choice, deleted, changed, lambda d: None)
        assert _after(folders, dirs, c, choice) == want[changed], steps
    assert steps > 8  # the state writes, the moves and the removals were each a step


@contextlib.contextmanager
def _in_use(folder, inside):
    """`folder` can be neither renamed nor removed. Windows: the file `inside` it is open."""
    if os.name == "nt":
        with open(inside, "rb"):
            yield
        return
    with pytest.MonkeyPatch.context() as patch:
        for module, name in ((os, "replace"), (shutil, "rmtree"), (Path, "rename")):
            def refuse(path, *a, _real=getattr(module, name), **kw):
                if Path(path) in (folder, inside):
                    raise PermissionError(13, "Permission denied", str(path))
                return _real(path, *a, **kw)
            patch.setattr(module, name, refuse)
        yield


def _prepare(what):
    """What has to be there for `what` to be held."""
    def prepare(dirs):
        there = _sec(dirs, STABLE_KEY)
        if what == "old state":
            there.ensure()
            sync_io.save_state(there, {})
        elif what == "leftover snapshot":
            (there.installed / "base").mkdir(parents=True)
            (there.installed / "base" / "left.json").write_text("{}", encoding="utf-8")
        elif what == "marker":
            sync_io.write_marker(dirs, STAMP, dirs.backups / GONE, False, T0)
    return prepare


def _lock_of(what, dirs):
    there = _sec(dirs, STABLE_KEY)
    if what == "first state":
        return _state_locked(dirs)
    if what in ("new state", "old state"):
        return _state_locked(_sec(dirs) if what == "new state" else there)
    if what == "snapshot":
        base = dirs.installed / "base"
        return _in_use(dirs.installed, sorted(base.iterdir())[0])
    if what == "leftover snapshot":
        return _in_use(there.installed, there.installed / "base" / "left.json")
    if what == "marker":
        marker = next(p for p in dirs.base.glob("installing.*"))
        return _in_use(marker, marker)
    where, at = what.split()
    return _held(sorted((dirs.backups if where == "old" else _sec(dirs).backups).iterdir())[int(at)])


LOCKS = ["first state", "new state", "old state", "snapshot", "leftover snapshot", "marker",
         "old 0", "old 2", "old 4", "new 0", "new 2", "new 4"]  # one of each kind of file the change touches
# A locked first state: nothing is noted. A locked state of the new folder: it is only removed, which may fail.
BLOCKING = [w for w in LOCKS if w not in ("first state", "new state")]  # the change stays unfinished


@pytest.mark.parametrize("deleted", DELETED)
@pytest.mark.parametrize("choice", CHOICES)
@pytest.mark.parametrize("what", LOCKS)
def test_a_change_stopped_by_a_locked_file(tmp_path, what, choice, deleted):
    folders, dirs, c = _setup(tmp_path / "stopped")
    _prepare(what)(dirs)
    with _lock_of(what, dirs):
        with contextlib.suppress(OSError):
            _change(folders, dirs, c)
    st = sync_io.load_state(dirs)
    changed = "moving" in st or st["folder"]["key"] == BETA_KEY
    assert (ONCE_MORE in _log(dirs)) == (what in BLOCKING)
    if deleted:
        _delete(dirs, deleted)
    want = _undisturbed(tmp_path / "want", choice, deleted, changed, _prepare(what))
    assert _after(folders, dirs, c, choice) == want


@pytest.mark.parametrize("label,key", [("stable", STABLE_KEY), ("beta", BETA_KEY)])
def test_a_deleted_backup_is_named_once(tmp_path, label, key):
    folders, dirs, c = _setup(tmp_path)
    _stopped_change(dirs, folders["old"], folders["new"], T0 + HOUR, "noted")
    _delete(dirs, label)
    _change(folders, dirs, c)
    _change(folders, dirs, c, now=T0 + HOUR * 3)
    assert _log(dirs).count(f"so not moved: {GONE} ({key})") == 1


def test_a_deleted_backup_leaves_the_note_while_the_change_waits(tmp_path):
    folders, dirs, c = _setup(tmp_path)
    _stopped_change(dirs, folders["old"], folders["new"], T0 + HOUR, "noted")
    _delete(dirs, "stable")
    with _held(sorted(_sec(dirs).backups.iterdir())[0]):
        for i in (2, 3):
            with pytest.raises(PermissionError):
                _change(folders, dirs, c, now=T0 + HOUR * i)
    assert GONE not in sync_io.load_state(dirs)["moving"]["backups"]["old"]
    assert _log(dirs).count("so not moved: ") == 1


def test_a_deleted_backup_is_named_beside_an_unknown_folders_one_of_the_same_name(tmp_path):
    folders, dirs, c = _setup(tmp_path)     # an unknown old folder's backups stay, so Beta's get other names
    def killed(*args, **kw):
        raise Killed()
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Killed):
        patch.setattr(sync_io, "_move_backups", killed)     # the first backups moved here are Beta's
        sync_io.migrate_primary_records(dirs, sync_io.load_state(dirs), None, None, folders["new"],
                                        sync.Run._folder_rec(folders["new"]), T0 + HOUR)
    shutil.rmtree(_sec(dirs).backups / GONE)
    st = sync_io.load_state(dirs)
    assert st["moving"]["old_moved"]
    assert sync_io.forget_gone_backups(dirs, st) == [f"{GONE} ({BETA_KEY})"]
    assert sync_io.forget_gone_backups(dirs, st) == []


UNRELEASED = ("new", "old_key", "dest", "old", "old_moved")  # the fields an unreleased build's note has


@pytest.mark.parametrize("moved", [False, True])
@pytest.mark.parametrize("fields", [UNRELEASED, ("new", "old_key"), ("new",)])
def test_a_note_that_lacks_a_field_is_finished(tmp_path, fields, moved):
    folders, dirs, c = _setup(tmp_path)
    before = _kept(dirs)
    _stopped_change(dirs, folders["old"], folders["new"], T0 + HOUR, "old moved" if moved else "noted")
    st = sync_io.load_state(dirs)
    st["moving"] = {k: v for k, v in st["moving"].items() if k in fields}
    if moved and "old_moved" in fields:
        st["moving"]["old_moved"] = True    # as that build wrote it: the state still names the old folder
    sync_io.save_state(dirs, st)
    _change(folders, dirs, c)
    st = sync_io.load_state(dirs)
    assert st["folder"]["key"] == BETA_KEY and "moving" not in st and "installed" not in st
    after = _kept(dirs)
    assert {row for rows in after.values() for row in rows} == {row for rows in before.values() for row in rows}
    if "old_key" in fields:
        assert after == {"backups": before[f"folders/{BETA_KEY}/backups"],
                         f"folders/{STABLE_KEY}/backups": before["backups"]}
        assert (_sec(dirs, STABLE_KEY).installed / "base").is_dir()


def test_a_note_that_names_no_new_folder_is_dropped_once(tmp_path):
    folders, dirs, c = _setup(tmp_path)
    before = _kept(dirs)
    st = sync_io.load_state(dirs)
    sync_io.save_state(dirs, {**st, "moving": {"old_key": STABLE_KEY}})
    for i in (2, 3):
        _run(c, folders["old"], dirs, [folders["new"]], now=T0 + HOUR * i)
    assert "moving" not in sync_io.load_state(dirs) and _kept(dirs) == before
    assert _log(dirs).count("does not name the new folder; dropped") == 1


def test_a_note_whose_last_write_failed_is_still_reported(tmp_path, monkeypatch):
    folders, dirs, c = _setup(tmp_path)
    save = sync_io.save_state

    def stop(sd, st):
        if sd.base == dirs.base and "moving" not in st and st.get("fresh_owed"):
            raise PermissionError(13, "Permission denied", str(sd.state))
        save(sd, st)
    monkeypatch.setattr(sync_io, "save_state", stop)
    with pytest.raises(PermissionError):
        _change(folders, dirs, c)
    assert ONCE_MORE in _log(dirs)
