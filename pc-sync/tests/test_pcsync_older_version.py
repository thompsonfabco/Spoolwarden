"""A change of the first Bambu Studio folder that a locked file or a killed process stopped, with a run of the v0.8.2
Sync before this version goes on with it. v0.8.2 does not know the note of the unfinished change, and leaves it.

The v0.8.2 code is taken from SPOOLWARDEN_V082_TREE (a tree of the tag), else from `git archive` of the tag, else these
tests are skipped."""
import contextlib
import importlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from sw_sync import store, studio, sync_io
from test_both_studios import (NEW, T0, _build, _build2, _live, _p, _run, _sec,
                               _both_have_build1, _two, _zip)
from test_pcsync_owed import HOUR, STABLE_KEY, STAMP3, Killed, _lock, _stopped_change

TAG = "v0.8.2"  # the release a PC may go back to


@pytest.fixture(scope="module")
def old_sync(tmp_path_factory):
    """The v0.8.2 `sw_sync` modules by name, loaded beside this version's."""
    given = os.environ.get("SPOOLWARDEN_V082_TREE")
    if given:
        tree = Path(given)
    else:
        root, git = Path(__file__).resolve().parents[2], shutil.which("git")
        if git is None:
            pytest.skip("no git and no SPOOLWARDEN_V082_TREE")
        got = subprocess.run([git, "-C", str(root), "archive", "--format=tar", TAG, "pc-sync/sw_sync"],
                             capture_output=True)
        if got.returncode:
            pytest.skip(f"no tag {TAG} and no SPOOLWARDEN_V082_TREE")
        tree = tmp_path_factory.mktemp("v082")
        with tarfile.open(fileobj=io.BytesIO(got.stdout)) as tar:
            tar.extractall(tree)
    modules = {}  # module name -> the v0.8.2 module
    with _as(modules):
        sys.path.insert(0, str(tree / "pc-sync"))
        try:
            for name in ("sync", "store"):
                importlib.import_module(f"sw_sync.{name}")
        finally:
            sys.path.remove(str(tree / "pc-sync"))
    assert Path(modules["sw_sync.sync"].__file__).is_relative_to(tree)
    return modules


@contextlib.contextmanager
def _as(modules):
    """`sw_sync` is what `modules` holds; what is imported meanwhile stays in `modules`."""
    def ours():
        return [n for n in sys.modules if n == "sw_sync" or n.startswith("sw_sync.")]
    saved = {n: sys.modules.pop(n) for n in ours()}
    sys.modules.update(modules)
    try:
        yield
    finally:
        modules.update({n: sys.modules.pop(n) for n in ours()})
        sys.modules.update(saved)


def _older_run(old_sync, c, f, root, others, now):
    with _as(old_sync):
        dirs = old_sync["sw_sync.store"].data_dirs(root / "local")
        old_sync["sw_sync.sync"].run_once(c, f, dirs, running=lambda: False, now=now, others=others)


def _world(root):
    """Stable (the first folder) and Beta, both with build 2 and five labelled backups each."""
    stable, beta, dirs = _two(root)
    c = _both_have_build1((stable, beta, dirs))
    _build2(c, stable, [])
    _run(c, stable, dirs, [beta], now=T0 + HOUR)
    for label, sd in (("stable", dirs), ("beta", _sec(dirs))):
        for i in range(1, 4):
            (sd.backups / f"20250101-00000{i}").mkdir()
        for backup in sorted(sd.backups.iterdir()):
            (backup / "which.txt").write_text(f"{label} {backup.name}", encoding="utf-8")
        assert len(list(sd.backups.iterdir())) == 5
    return stable, beta, dirs, c


def _two_labelled(*folders):
    """Leave two labelled backups per folder, so that an install does not prune one that a stopped change recorded."""
    for sd in folders:
        for i in range(1, 4):
            shutil.rmtree(sd.backups / f"20250101-00000{i}")


def _kept(dirs):
    """Every labelled backup under the Sync's folder: {directory: [(name, content)]}."""
    found = {}
    for p in sorted(dirs.base.rglob("which.txt")):
        place = p.parent.parent.relative_to(dirs.base).as_posix()
        found.setdefault(place, []).append((p.parent.name, p.read_text(encoding="utf-8")))
    return found


def _all(dirs):
    return {row for rows in _kept(dirs).values() for row in rows}


def _one_more_build(c, beta, stable, dirs):
    c.st["live_hash"] = _live(beta)
    c.st["build"] = _build(STAMP3, beta)
    c.zip = _zip(STAMP3, _live(beta), {NEW: _p(NEW, nozzle_temperature=["260"])})
    _run(c, beta, dirs, [stable], now=T0 + HOUR * 40)
    assert sync_io.load_state(dirs)["installed"]["stamp"] == STAMP3
    assert sync_io.load_state(_sec(dirs, STABLE_KEY))["installed"]["stamp"] == STAMP3


def _back_up(old_sync, c, stable, beta, dirs, root, between):
    """v0.8.2 runs with each first folder in `between`, then this version with Beta."""
    for i, name in enumerate(between):
        first, other = (beta, stable) if name == "beta" else (stable, beta)
        c.st["live_hash"] = _live(first)
        _older_run(old_sync, c, first, root, [other], now=T0 + HOUR * (10 + i))
    c.st["live_hash"] = _live(beta)
    after_older = _all(dirs)
    _run(c, beta, dirs, [stable], now=T0 + HOUR * 20)
    st = sync_io.load_state(dirs)
    assert st["folder"]["key"] == studio.folder_key(beta) and "moving" not in st
    return after_older


@contextlib.contextmanager
def _held(backup):
    """The kept backup `backup` cannot be renamed. Windows: a file in it is open."""
    with pytest.MonkeyPatch.context() as patch:
        if os.name != "nt":
            replace = os.replace

            def refuse(src, dst, *a, **kw):
                if Path(src) == backup:
                    raise PermissionError(13, "Permission denied", str(src))
                return replace(src, dst, *a, **kw)
            patch.setattr(os, "replace", refuse)
            yield
        else:
            with open(backup / "which.txt", "rb"):
                yield


@contextlib.contextmanager
def _state_locked(sd):
    release = _lock(sd)
    try:
        yield
    finally:
        release()


def _locked(what, dirs):
    """The context in which `what` is held."""
    if what.endswith("state"):
        return _state_locked(dirs if what == "first state" else _sec(dirs))
    where, at = what.split()
    backups = dirs.backups if where == "old" else _sec(dirs).backups
    return _held(sorted(backups.iterdir())[int(at)])


LOCKS = ["first state", "new state", "old 0", "old 2", "old 4", "new 0", "new 2"]  # what a run finds held


@pytest.mark.parametrize("what,between", [
    pytest.param(what, between, id=f"{what}-{'there and back' if len(between) == 2 else 'beta'}")
    for between in (["beta"], ["beta", "stable"]) for what in LOCKS])
def test_a_locked_change_then_an_older_version_loses_no_more_than_it_does_alone(old_sync, tmp_path, what, between):
    stable, beta, dirs, c = _world(tmp_path / "alone")
    _back_up(old_sync, c, stable, beta, dirs, tmp_path / "alone", between)
    _one_more_build(c, beta, stable, dirs)
    alone = _kept(dirs)
    if between == ["beta"]:  # five each, one more build: only each folder's oldest is gone
        assert {k: len(v) for k, v in alone.items()} == {"backups": 4, f"folders/{STABLE_KEY}/backups": 4}

    stable, beta, dirs, c = _world(tmp_path / "stopped")
    with _locked(what, dirs):
        c.st["live_hash"] = _live(beta)
        with contextlib.suppress(OSError):
            _run(c, beta, dirs, [stable], now=T0 + HOUR * 2)
    _back_up(old_sync, c, stable, beta, dirs, tmp_path / "stopped", between)
    _one_more_build(c, beta, stable, dirs)
    assert _kept(dirs) == alone
    assert not list(dirs.base.glob(".incoming-*"))


@pytest.mark.parametrize("at", [0, 2, 4])
def test_held_incoming_backup_leaves_both_histories_in_place(tmp_path, at):
    stable, beta, dirs, c = _world(tmp_path)
    before = _kept(dirs)
    c.st["live_hash"] = _live(beta)
    with _locked(f"new {at}", dirs), pytest.raises(PermissionError):
        _run(c, beta, dirs, [stable], now=T0 + HOUR * 2)
    st = sync_io.load_state(dirs)
    assert st["folder"]["key"] == STABLE_KEY and st["moving"]["old_moved"] is False
    assert _kept(dirs) == before
    _run(c, beta, dirs, [stable], now=T0 + HOUR * 3)
    _one_more_build(c, beta, stable, dirs)
    assert _kept(dirs) == {"backups": before[f"folders/{studio.folder_key(beta)}/backups"][1:],
                           f"folders/{STABLE_KEY}/backups": before["backups"][1:]}


def test_an_unclaimed_incoming_directory_is_not_adopted(tmp_path):
    stable, beta, dirs, c = _world(tmp_path)
    pending = dirs.base / f".incoming-{studio.folder_key(beta)}"
    pending.mkdir()
    (pending / "other").write_bytes(b"unclaimed")
    before = _kept(dirs)
    c.st["live_hash"] = _live(beta)
    with pytest.raises(FileExistsError):
        _run(c, beta, dirs, [stable], now=T0 + HOUR * 2)
    assert (pending / "other").read_bytes() == b"unclaimed"
    assert "moving" not in sync_io.load_state(dirs)
    assert _kept(dirs) == before


def test_incoming_retry_keeps_a_divergent_backup_and_does_not_repeat_it(tmp_path):
    stable, beta, dirs, c = _world(tmp_path)
    name = "20250101-000002"
    original = _sec(dirs).backups / name
    before = _all(dirs)
    replace = os.replace

    def interrupt(src, dst, *args, **kwargs):
        replace(src, dst, *args, **kwargs)
        if store.plain_path(src) == original:
            raise Killed()

    c.st["live_hash"] = _live(beta)
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Killed):
        patch.setattr(os, "replace", interrupt)
        _run(c, beta, dirs, [stable], now=T0 + HOUR * 2)
    assert not original.exists() and _all(dirs) == before
    original.mkdir()
    (original / "which.txt").write_text("replacement", encoding="utf-8")
    for hour in (3, 4):
        _run(c, beta, dirs, [stable], now=T0 + HOUR * hour)
        assert (dirs.backups / name / "which.txt").read_text(encoding="utf-8") == "replacement"
        assert (dirs.backups / f"{name}-2" / "which.txt").read_text(encoding="utf-8") == f"beta {name}"
        assert len(list(dirs.base.rglob("which.txt"))) == len(before) + 1
        assert not list(dirs.base.glob(".incoming-*"))


def test_a_killed_change_then_an_older_version_keeps_every_backup_in_its_folder(old_sync, tmp_path):
    migrate, steps = sync_io.migrate_primary_records, 0
    while True:
        steps += 1
        root = tmp_path / str(steps)
        stable, beta, dirs, c = _world(root)
        before = _all(dirs)
        calls = []  # the changes to the disk so far in this change of folder

        def killed(*args):
            with pytest.MonkeyPatch.context() as patch:
                for module, name in ((os, "replace"), (shutil, "rmtree"), (shutil, "copytree")):
                    def step(*a, _real=getattr(module, name), **kw):
                        calls.append(1)
                        if len(calls) == steps:
                            raise Killed()
                        return _real(*a, **kw)
                    patch.setattr(module, name, step)
                migrate(*args)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sync_io, "migrate_primary_records", killed)
            c.st["live_hash"] = _live(beta)
            try:
                _run(c, beta, dirs, [stable], now=T0 + HOUR * 2)
            except Killed:
                pass
            else:
                break
        job = sync_io.load_state(dirs).get("moving")
        # v0.8.2 removes the old folder's directory first: what was moved there before the state said so is lost
        at_risk = set(_kept(dirs).get(f"folders/{STABLE_KEY}/backups", [])) if job and not job["old_moved"] else set()
        after_older = _back_up(old_sync, c, stable, beta, dirs, root, ["beta"])
        assert before - after_older <= at_risk, steps
        _one_more_build(c, beta, stable, dirs)
        expected = {place: sorted(row for row in after_older if row[1].startswith(label))[-4:]
                    for place, label in (("backups", "beta"), (f"folders/{STABLE_KEY}/backups", "stable"))}
        assert _kept(dirs) == {place: rows for place, rows in expected.items() if rows}, steps
    assert steps > 6  # the state writes, the moves and the removals were each a step


def test_a_change_an_older_version_finished_takes_nothing_from_the_new_folder(old_sync, tmp_path):
    stable, beta, dirs, c = _world(tmp_path)
    _two_labelled(dirs)
    shutil.rmtree(_sec(dirs).backups)  # no kept backup of the new folder could show that the change was made
    stable_rows = _kept(dirs)["backups"]
    _stopped_change(dirs, stable, beta, T0 + HOUR * 2, "noted")
    c.st["live_hash"] = _live(beta)
    _older_run(old_sync, c, beta, tmp_path, [stable], now=T0 + HOUR * 10)
    c.st["build"] = _build(STAMP3, beta)
    c.zip = _zip(STAMP3, _live(beta), {NEW: _p(NEW, nozzle_temperature=["260"])})
    _older_run(old_sync, c, beta, tmp_path, [stable], now=T0 + HOUR * 11)
    own = sorted(p.name for p in dirs.backups.iterdir())  # made by v0.8.2's install into Beta
    record = sync_io.load_state(_sec(dirs, STABLE_KEY))
    assert own and record["installed"]["stamp"]
    _run(c, beta, dirs, [stable], now=T0 + HOUR * 20)
    assert sorted(p.name for p in dirs.backups.iterdir()) == own
    assert _kept(dirs) == {f"folders/{STABLE_KEY}/backups": stable_rows}
    assert sync_io.load_state(_sec(dirs, STABLE_KEY))["installed"] == record["installed"]


def test_a_change_an_older_version_undid_is_not_finished(old_sync, tmp_path):
    stable, beta, dirs, c = _world(tmp_path)
    _two_labelled(dirs, _sec(dirs))
    before = _kept(dirs)
    _stopped_change(dirs, stable, beta, T0 + HOUR * 2, "end")  # all moved, the note still there
    c.st["live_hash"] = _live(stable)
    _older_run(old_sync, c, stable, tmp_path, [beta], now=T0 + HOUR * 10)
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 20)
    st = sync_io.load_state(dirs)
    assert st["folder"]["key"] == STABLE_KEY and "moving" not in st
    assert _kept(dirs) == before


def test_resume_refuses_redirected_incoming_backups(tmp_path):
    stable, beta, dirs, c = _world(tmp_path)
    def histories():
        return {p.relative_to(dirs.base): p.read_bytes() if p.is_file() else None
                for root in (dirs.backups, _sec(dirs).backups) for p in root.rglob("*")}

    before = histories()
    _stopped_change(dirs, stable, beta, T0 + HOUR * 2, "noted")
    state = sync_io.load_state(dirs)
    key = studio.folder_key(beta)
    assert state["moving"]["new"]["key"] == key
    assert sync_io.move_still_holds(state) and not state["moving"]["old_moved"]
    assert histories() == before

    pending = dirs.base / f".incoming-{key}"
    assert not os.path.lexists(pending)
    target = tmp_path / "unrelated"
    backup = target / "20250101-000002"
    backup.mkdir(parents=True)
    marker = backup / "which.txt"
    marker.write_bytes(b"unrelated backup")
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(pending))
    else:
        pending.symlink_to(target, target_is_directory=True)
    try:
        assert pending.samefile(target)
        c.st["live_hash"] = _live(beta)
        with pytest.raises(OSError, match="redirected backup folder") as refused:
            _run(c, beta, dirs, [stable], now=T0 + HOUR * 3)
        assert str(refused.value) == f"redirected backup folder: {pending}"
        assert pending.samefile(target)
    finally:
        if os.name == "nt":
            if pending.is_junction():
                pending.rmdir()
        elif pending.is_symlink():
            pending.unlink()

    assert not os.path.lexists(pending)
    assert list(target.iterdir()) == [backup]
    assert list(backup.iterdir()) == [marker]
    assert marker.read_bytes() == b"unrelated backup"
    resumed = sync_io.load_state(dirs)
    assert resumed["moving"] == state["moving"]
    assert resumed["folder"] == state["folder"]
    assert histories() == before
