"""Further Bambu Studio folders: no download folder stays behind, a folder whose state can be read but not written
gets nothing, and an owed update is written only from the build it was accepted for."""
import os
from pathlib import Path

import pytest

import studio_fixture
from sw_sync import client, installer, statexml, studio, sync_io
from test_both_studios import (A, BETA_KEY, NEW, STAMP, STAMP2, T0, Client2, _both_have_build1, _bs, _build,  # noqa: F401
                               _build2, _live, _log, _p, _run, _sec, _state, _zip, two)
from test_sync import INFO

STAMP3 = "20261104-010203"   # the build after STAMP2
HOUR = 3600                  # seconds; runs here are hours apart, past every retry wait


def _lock(sd):
    """The state in `sd` can be read, not written; returns the release. Windows: its files are held by a handle that
    lets others only read them. Elsewhere, where no handle and no folder mode that the Sync leaves alone does that,
    every write of a file in the folder is refused."""
    if os.name != "nt":
        patch, write = pytest.MonkeyPatch(), statexml.atomic_write

        def refuse(path, *a, **kw):
            if Path(path).parent == sd.base:
                raise PermissionError(13, "Permission denied", str(path))
            return write(path, *a, **kw)
        patch.setattr(statexml, "atomic_write", refuse)
        return patch.undo
    import ctypes
    kernel = ctypes.windll.kernel32
    kernel.CreateFileW.restype = ctypes.c_void_p
    handles = []  # one per state file held
    for p in sd.base.iterdir():
        if p.is_file() and p.name.startswith("state."):
            handle = kernel.CreateFileW(str(p), 0x80000000, 1, None, 3, 0, None)  # read access, others may only read
            assert handle not in (None, ctypes.c_void_p(-1).value)
            handles.append(handle)
    assert handles
    return lambda: [kernel.CloseHandle(ctypes.c_void_p(h)) for h in handles]


def _three(two, tmp_path):
    """(primary, [further folders], dirs, their app dirs)."""
    stable, beta, dirs = two
    third = studio_fixture.make(tmp_path / "appdata", variant="BambuStudioBeta", user_id="2222222222",
                                base={A: (_p(A), INFO)})
    others = [beta, third]
    return stable, others, dirs, [_sec(dirs, studio.folder_key(f)) for f in others]


def _backups(sd):
    return len(list(sd.backups.iterdir())) if sd.backups.is_dir() else 0


def _downloads(dirs):
    return sorted(p.name for p in dirs.base.glob(".download.*"))


def test_a_failed_download_whose_note_cannot_be_saved_ends_the_downloads(two, tmp_path):
    stable, others, dirs, secs = _three(two, tmp_path)
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs) == "installed"
    c.st["live_hash"] = _live(stable)
    held, asked = [], []  # releases of the locks; the downloads tried

    def build(stamp):
        asked.append(stamp)
        held.append(_lock(secs[0]))  # taken between the folder's write test and the note of the failure
        raise client.Offline("gone")
    c.build = build
    try:
        with pytest.raises(PermissionError):
            _run(c, stable, dirs, others, now=T0 + HOUR)
    finally:
        for release in held:
            release()
    assert asked == [STAMP]
    assert _downloads(dirs) == []


def test_download_folders_of_an_ended_run_are_removed_and_nothing_else(two):
    stable, _beta, dirs = two
    ours = dirs.base / ".download.ab12_cd3.tmp"
    (ours / "build").mkdir(parents=True)
    (ours / "build" / "x.json").write_text("{}", encoding="utf-8")
    others = [dirs.base / ".download.mine.tmp", dirs.base / "download.ab12_cd3.tmp", dirs.base / ".partial.ab12_cd3.tmp"]
    for p in others:
        p.mkdir()
    a_file = dirs.base / ".download.zzzzzzzz.tmp"
    a_file.write_text("not ours", encoding="utf-8")
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs) == "installed"
    assert not ours.exists()
    assert all(p.is_dir() for p in others) and a_file.is_file()


def test_a_folder_whose_state_cannot_be_written_gets_nothing(two, tmp_path):
    stable, others, dirs, secs = _three(two, tmp_path)
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, others) == "installed"
    _build2(c, stable, [])  # nothing owed: nothing is written for the folder before its install
    before = [_backups(d) for d in secs]
    installs = []  # which further folder each install went into

    def install(build_dir, folders, d, **kw):
        if folders is not stable:
            installs.append(others.index(folders))
        return installer.install(build_dir, folders, d, **kw)
    c.calls.clear()
    release = _lock(secs[0])
    try:
        for i in range(1, 4):
            with pytest.raises(PermissionError):
                _run(c, stable, dirs, others, now=T0 + i * HOUR * 7, install=install)
            c.st["live_hash"] = _live(stable)
        assert installs == [1] and _backups(secs[0]) == before[0]
        assert f"BambuStudioBeta user {others[0].user_id}: its record could not be written" in _log(dirs)
    finally:
        release()
    for i in range(4, 6):
        _run(c, stable, dirs, others, now=T0 + i * HOUR * 7, install=install)
    assert installs == [1, 0]
    assert [_backups(d) - n for d, n in zip(secs, before)] == [1, 1]
    assert sync_io.load_state(secs[0])["installed"]["stamp"] == STAMP2
    assert len([x for x in c.calls if x[0] == "installed"]) == 1


def _build3(c, stable, accepted):
    """Build STAMP3 changes NEW again."""
    c.st["live_hash"] = _live(stable)
    c.st["build"] = _build(STAMP3, stable)
    c.zip = _zip(STAMP3, _live(stable), {A: _p(A, nozzle_temperature=["260"]), NEW: _p(NEW, nozzle_temperature=["260"])})
    c.st["accepted_updates"] = {"stamp": STAMP3, "base": list(accepted)}


def _owed_at_build2(two, how):
    """Build STAMP2 with NEW accepted, which does not reach Beta. how: its install fails, its state cannot be written
    (the name stays in the primary's state), or the run is stopped inside its install (the marker holds the name)."""
    stable, beta, dirs = two

    class Stop(BaseException):
        pass

    def install(build_dir, folders, d, **kw):
        if folders is beta and how == "failed":
            raise OSError("disk full")
        if folders is beta and how == "stopped":
            write = kw["before_write"]

            def stop(backup):
                write(backup)
                raise Stop()
            kw["before_write"] = stop
        return installer.install(build_dir, folders, d, **kw)

    c = _both_have_build1(two)
    _build2(c, stable, [NEW])
    release = _lock(_sec(dirs)) if how == "locked" else None
    try:
        _run(c, stable, dirs, [beta], now=T0 + HOUR, install=install)
    except (Stop, PermissionError):
        pass
    finally:
        if release:
            release()
    assert _bs(beta, NEW) == _p(NEW)  # still build 1's
    return c


@pytest.mark.parametrize("how", ["failed", "locked", "stopped"])
def test_an_update_owed_for_an_earlier_build_is_not_written_from_the_next(two, how):
    stable, beta, dirs = two
    c = _owed_at_build2(two, how)
    _build3(c, stable, [])
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 20)
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 30)
    rec = sync_io.load_state(_sec(dirs))
    assert rec["installed"]["stamp"] == STAMP3
    assert _bs(beta, NEW) == _p(NEW)
    assert not rec.get("owed_accept") and not rec.get("owed_build")
    assert not sync_io.load_state(dirs).get("owed_secondaries")
    assert not sync_io.load_state(dirs).get("owed_secondaries_build", {}).get(BETA_KEY)
    lines = [ln for ln in _log(dirs).splitlines() if "accepted for an earlier build" in ln]
    assert len(lines) == 1 and NEW in lines[0] and f"apply-updates --folder {BETA_KEY}" in lines[0]


@pytest.mark.parametrize("how", ["failed", "locked", "stopped"])
def test_an_update_accepted_again_for_the_next_build_is_written(two, how):
    stable, beta, dirs = two
    c = _owed_at_build2(two, how)
    _build3(c, stable, [NEW])
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 20)
    assert _bs(beta, NEW)["nozzle_temperature"] == ["260"]


def test_names_in_the_primarys_state_without_a_build_are_written_as_before(two):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _build2(c, stable, [])
    st = sync_io.load_state(dirs)
    st["owed_secondaries"] = {BETA_KEY: [NEW]}  # noted by a Sync without owed_secondaries_build
    sync_io.save_state(dirs, st)
    _run(c, stable, dirs, [beta], now=T0 + HOUR)
    assert _bs(beta, NEW)["nozzle_temperature"] == ["240"]
