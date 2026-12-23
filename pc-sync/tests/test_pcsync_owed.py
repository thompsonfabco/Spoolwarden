"""Further Bambu Studio folders: no download folder stays behind, a folder whose state can be read but not written
gets nothing, and an owed update is written only from the build it was accepted for."""
import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import studio_fixture
from sw_sync import __main__ as cli
from sw_sync import client, installer, statexml, store, studio, sync, sync_io
from test_both_studios import (A, BETA_KEY, NEW, STAMP, STAMP2, T0, UID, Client2, _both_have_build1, _bs, _build,  # noqa: F401
                               _build2, _cli, _live, _log, _p, _run, _sec, _state, _two, _zip, two)
from test_sync import INFO

STAMP3 = "20261104-010203"   # the build after STAMP2
HOUR = 3600                  # seconds; runs here are hours apart, past every retry wait
STABLE_KEY = f"BambuStudio-{UID}"  # the folder of the first Bambu Studio, once it is not the first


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


def _counting(stable, others, fail=()):
    """(installs, install): each folder an install went into, 0 the first folder; those in `fail` raise."""
    installs = []  # folder numbers, in the order installed

    def install(build_dir, folders, d, **kw):
        n = 0 if folders is stable else 1 + others.index(folders)
        if n in fail:
            raise OSError("disk full")
        installs.append(n)
        return installer.install(build_dir, folders, d, **kw)
    return installs, install


def _reports(c):
    return len([x for x in c.calls if x[0] == "installed"])


def _downloaded(c):
    return len([x for x in c.calls if x[0] == "build"])


UNSAVED = f"BambuStudio user {UID}: its record could not be written"  # the log's words for the first folder


@pytest.mark.parametrize("accepted", [[], [NEW]])
@pytest.mark.parametrize("further", [0, 2])
def test_a_first_folder_whose_state_cannot_be_written_gets_nothing(two, tmp_path, further, accepted):
    stable, others, dirs, secs = _three(two, tmp_path)
    others, secs = others[:further], secs[:further]
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, others) == "installed"
    _build2(c, stable, accepted)
    before = [_backups(d) for d in (dirs, *secs)]
    installs, install = _counting(stable, others)
    c.calls.clear()
    release = _lock(dirs)
    try:
        for i in range(1, 4):
            with pytest.raises(PermissionError):
                _run(c, stable, dirs, others, now=T0 + i * HOUR * 7, install=install)
        # the further folders need the first one's record only to note accepted updates
        assert installs == ([] if accepted else list(range(1, further + 1)))
        assert _downloaded(c) == (1 if installs else 0) and _reports(c) == 0
        assert _backups(dirs) == before[0]
        assert UNSAVED in _log(dirs)
        assert _downloads(dirs) == []
    finally:
        release()
    for i in range(4, 6):
        _run(c, stable, dirs, others, now=T0 + i * HOUR * 7, install=install)
        c.st["live_hash"] = _live(stable)
    assert sorted(installs) == list(range(further + 1))
    assert [_backups(d) - n for d, n in zip((dirs, *secs), before)] == [1] * (further + 1)
    assert _reports(c) == 1
    assert all(sync_io.load_state(d)["installed"]["stamp"] == STAMP2 for d in (dirs, *secs))


def test_a_further_folder_with_names_still_held_in_a_locked_first_folder_waits(two, tmp_path):
    stable, others, dirs, _secs = _three(two, tmp_path)
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, others) == "installed"
    _build2(c, stable, [])
    st = sync_io.load_state(dirs)
    st["owed_secondaries"] = {BETA_KEY: [NEW]}
    sync_io.save_state(dirs, st)
    installs, install = _counting(stable, others)
    release = _lock(dirs)
    try:
        with pytest.raises(PermissionError):
            _run(c, stable, dirs, others, now=T0 + HOUR, install=install)
    finally:
        release()
    assert installs == [2]
    assert f"BambuStudioBeta user {others[0].user_id}: its record" not in _log(dirs)  # its own record is fine


def test_further_folders_go_on_when_the_locked_first_folder_already_has_the_build(two, tmp_path):
    stable, others, dirs, _secs = _three(two, tmp_path)
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs) == "installed"
    c.st["live_hash"] = _live(stable)
    installs, install = _counting(stable, others)
    release = _lock(dirs)
    try:
        with pytest.raises(PermissionError):
            _run(c, stable, dirs, others, now=T0 + HOUR, install=install)
    finally:
        release()
    assert installs == [1, 2]
    assert UNSAVED in _log(dirs)


@pytest.mark.parametrize("role", ["auto", "secondary"])
def test_nothing_is_downloaded_for_a_locked_first_folder(two, role):
    stable, _beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, role=role) == "installed"
    _build2(c, stable, [])
    c.calls.clear()
    release = _lock(dirs)
    try:
        with pytest.raises(PermissionError):
            _run(c, stable, dirs, now=T0 + HOUR, role=role)
    finally:
        release()
    assert _downloaded(c) == 0 and _downloads(dirs) == []


def test_an_interrupted_install_is_not_resumed_into_a_locked_first_folder(two):
    stable, _beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs) == "installed"
    sync_io.write_marker(dirs, STAMP, dirs.backups / "20261101-000000", False, T0)
    c.calls.clear()
    release = _lock(dirs)
    try:
        with pytest.raises(PermissionError):
            _run(c, stable, dirs, now=T0 + HOUR)
    finally:
        release()
    assert _downloaded(c) == 0


def _older_sync_installs(dirs, stamp):
    """What v0.8.2 does to Beta's record when it installs build `stamp`: it knows nothing of owed_build."""
    rec = sync_io.load_state(_sec(dirs))
    for key in ("owed_accept", "error", "error_stamp", "error_at"):
        rec.pop(key, None)
    rec["installed"] = {"stamp": stamp, "at": T0 + 2 * HOUR}
    sync_io.save_state(_sec(dirs), rec)


def _older_sync_fails(dirs, stamp, name):
    """What v0.8.2 does when `name` is accepted for build `stamp` and Beta's install of it fails."""
    rec = sync_io.load_state(_sec(dirs))
    rec.update(owed_accept=sorted({*rec.get("owed_accept", []), name}), error="disk full", error_stamp=stamp,
               error_at=T0 + 3 * HOUR)
    sync_io.save_state(_sec(dirs), rec)


@pytest.mark.parametrize("installed_first", [True, False])
def test_an_update_an_older_version_noted_again_is_written(two, installed_first):
    stable, beta, dirs = two
    c = _owed_at_build2(two, "failed")
    if installed_first:
        _older_sync_installs(dirs, STAMP2)
    _older_sync_fails(dirs, STAMP3, NEW)
    _build3(c, stable, [])
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 20)
    assert _bs(beta, NEW)["nozzle_temperature"] == ["260"]
    assert "accepted for an earlier build" not in _log(dirs)


def test_an_older_versions_note_is_not_given_the_build_the_first_folder_still_holds(two):
    stable, beta, dirs = two
    c = _owed_at_build2(two, "locked")
    rec = sync_io.load_state(_sec(dirs))
    rec["owed_accept"] = [NEW]  # noted by v0.8.2, for build 3
    sync_io.save_state(_sec(dirs), rec)
    _build3(c, stable, [])
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 20)
    assert _bs(beta, NEW)["nozzle_temperature"] == ["260"]


def test_an_install_clears_the_builds_of_the_owed_names(two):
    stable, beta, dirs = two
    c = _owed_at_build2(two, "failed")
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 20)
    rec = sync_io.load_state(_sec(dirs))
    assert _bs(beta, NEW)["nozzle_temperature"] == ["240"]
    assert not {"owed_accept", "owed_build", "owed_seen"} & set(rec)


def test_a_dropped_name_is_named_once_while_the_folder_waits(two):
    stable, beta, dirs = two
    c = _owed_at_build2(two, "failed")  # Beta waits some hours before build 2 is tried again
    rec = sync_io.load_state(_sec(dirs))
    rec.update(owed_accept=[NEW], owed_build={NEW: STAMP})
    sync._save_secondary(_sec(dirs), rec)
    for i in (2, 3):
        _run(c, stable, dirs, [beta], now=T0 + HOUR * i)
    assert _log(dirs).count("accepted for an earlier build") == 1
    assert "owed_accept" not in sync_io.load_state(_sec(dirs))


@pytest.mark.parametrize("fails", [False, True])
def test_names_in_an_earlier_builds_interrupted_marker_are_named(two, fails):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _build2(c, stable, [])
    sync_io.write_marker(_sec(dirs), STAMP, _sec(dirs).backups / "20261101-000000", False, T0, {"base": [NEW]})
    _installs, install = _counting(stable, [beta], fail={1} if fails else ())
    for i in (1, 8):
        _run(c, stable, dirs, [beta], now=T0 + HOUR * i, install=install)
        c.st["live_hash"] = _live(stable)
    lines = [ln for ln in _log(dirs).splitlines() if "accepted for an earlier build" in ln]
    assert len(lines) == 1 and NEW in lines[0]
    assert _bs(beta, NEW) == _p(NEW)


def test_a_new_first_folder_forgets_what_was_held_for_it(two):
    stable, beta, dirs = two
    st = {"owed_secondaries": {BETA_KEY: [NEW]}, "owed_secondaries_build": {BETA_KEY: {NEW: STAMP}}}
    sync_io.migrate_primary_records(dirs, st, studio.folder_key(stable), stable, beta, sync.Run._folder_rec(beta), T0)
    assert not st["owed_secondaries"] and not st["owed_secondaries_build"]


def test_only_real_download_folders_are_handed_to_the_removal(two, monkeypatch, tmp_path):
    _stable, _beta, dirs = two
    ours = dirs.base / ".download.ab12_cd3.tmp"
    ours.mkdir()
    (dirs.base / ".download.zzzzzzzz.tmp").write_text("not ours", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    try:
        os.symlink(elsewhere, dirs.base / ".download.yyyyyyyy.tmp", target_is_directory=True)
    except OSError:  # Windows without the right to make links: the file above is still checked
        pass
    handed = []  # names of what the removal was asked for
    monkeypatch.setattr(sync.shutil, "rmtree", lambda p, **kw: handed.append(Path(p).name))
    sync.drop_old_downloads(dirs)
    assert handed == [ours.name]


NAMES = [  # preset names that need quoting in a shell
    "Bob's PLA @BBL X1C", "Grün Müller „matt“ PETG", "two  spaces & 50% (x)", "Cost $env:TEMP `n ’ PLA",
    "--all", "-lead", "Mix %OS% PLA"]
if os.name != "nt":
    NAMES.append('say "hi" PLA')  # no Windows file has a double quote in its name


def _typed(command, shell, echo):
    """The arguments that `command`, typed into `shell`, hands the program (its name replaced by one that echoes them)."""
    program = "spoolwarden-sync "
    assert command.startswith(program)
    rest = command[len(program):]
    if shell == "cmd":
        line = f'cmd /d /s /c ""{sys.executable}" "{echo}" {rest}"'
    elif shell == "powershell":
        script = f"& '{sys.executable}' '{echo}' {rest}"
        line = ["powershell", "-NoProfile", "-EncodedCommand", base64.b64encode(script.encode("utf-16-le")).decode()]
    else:
        line = ["sh", "-c", f"'{sys.executable}' '{echo}' {rest}"]
    out = subprocess.run(line, capture_output=True, text=True, check=True, timeout=60).stdout
    return json.loads(out)


def test_the_command_in_the_message_names_each_preset_word_for_word(two, tmp_path):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _build2(c, stable, [])
    rec = sync_io.load_state(_sec(dirs))
    rec.update(owed_accept=NAMES, owed_build=dict.fromkeys(NAMES, STAMP))
    sync._save_secondary(_sec(dirs), rec)
    _run(c, stable, dirs, [beta], now=T0 + HOUR)
    echo = tmp_path / "echo.py"
    echo.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    seen = {}  # shell -> the preset names its commands handed over
    for line in _log(dirs).splitlines():
        at = line.find("spoolwarden-sync apply-updates")
        if at < 0:
            continue
        label, command = line[:at], line[at:]
        if os.name != "nt":
            shells = ["sh"]
        elif "(PowerShell)" in label:
            shells = ["powershell"]
        elif "(Command Prompt)" in label:
            shells = ["cmd"]
        else:
            shells = ["cmd", "powershell"]
        for shell in shells:
            args = _typed(command, shell, echo)
            assert args[:3] == ["apply-updates", "--folder", BETA_KEY] and len(args) == 4, args
            assert args[3].startswith("--name="), args
            seen.setdefault(shell, []).append(args[3][len("--name="):])
    expected = {s: sorted(NAMES) for s in (["cmd", "powershell"] if os.name == "nt" else ["sh"])}
    if os.name == "nt":
        expected["cmd"].remove("Mix %OS% PLA")  # Command Prompt would replace %OS%: no line is printed for it
    assert seen == expected


@pytest.mark.parametrize("name", ["--all", "-lead", "-lead PLA"])
def test_the_command_line_takes_a_name_that_starts_with_a_dash(two, capsys, name):
    _both_have_build1(two)
    capsys.readouterr()
    assert _cli(two, "apply-updates", "--folder", BETA_KEY, f"--name={name}") == 1
    assert f"Not listed as differing in {BETA_KEY}: {name}." in capsys.readouterr().out


def test_status_quotes_the_name_in_its_command(capsys):
    cli._differ_line("BambuStudioBeta", [NEW], BETA_KEY)
    assert '--name="<preset>"' in capsys.readouterr().out


def _older_sync_download_fails(dirs, stamp):
    """What v0.8.2 does to Beta's record when the download of build `stamp` fails."""
    rec = sync_io.load_state(_sec(dirs))
    rec.update(error="gone", error_stamp=stamp, error_at=T0 + 3 * HOUR)
    sync_io.save_state(_sec(dirs), rec)


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("how", ["failed", "locked", "stopped"])
def test_an_older_version_failing_again_on_the_same_build_does_not_free_the_name(two, how, offline):
    stable, beta, dirs = two
    c = _owed_at_build2(two, how)
    if offline:
        _older_sync_download_fails(dirs, STAMP2)
    else:
        _older_sync_fails(dirs, STAMP2, NEW)
    _build3(c, stable, [])
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 20)
    assert _bs(beta, NEW) == _p(NEW)
    assert _log(dirs).count("accepted for an earlier build") == 1


def test_an_older_versions_install_alone_frees_the_name(two):
    stable, beta, dirs = two
    c = _owed_at_build2(two, "stopped")  # no failure is noted, before or after
    _older_sync_installs(dirs, STAMP2)
    sync_io.clear_marker(_sec(dirs))
    rec = sync_io.load_state(_sec(dirs))
    rec["owed_accept"] = [NEW]  # noted by v0.8.2, for build 3
    sync_io.save_state(_sec(dirs), rec)
    _build3(c, stable, [])
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 20)
    assert _bs(beta, NEW)["nozzle_temperature"] == ["260"]
    assert "accepted for an earlier build" not in _log(dirs)


@pytest.mark.parametrize("accepted", [[], [NEW]])
def test_what_is_told_of_a_name_in_an_older_versions_marker_is_what_is_written(two, accepted):
    stable, beta, dirs = two
    c = _owed_at_build2(two, "failed")
    sync_io.write_marker(_sec(dirs), STAMP3, _sec(dirs).backups / "20261104-000000", False, T0, {"base": [NEW]})
    _build3(c, stable, accepted)
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 20)
    told = "accepted for an earlier build" in _log(dirs)
    assert told == (not accepted)
    assert (_bs(beta, NEW) == _p(NEW)) == told


def test_a_marker_of_the_current_build_is_not_reported_as_lost(two):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _build2(c, stable, [])
    sync_io.write_marker(_sec(dirs), STAMP2, _sec(dirs).backups / "20261103-000000", False, T0, {"base": [NEW]})
    _run(c, stable, dirs, [beta], now=T0 + HOUR)
    assert _bs(beta, NEW)["nozzle_temperature"] == ["240"]
    assert "accepted for an earlier build" not in _log(dirs)


def test_a_name_still_owed_is_not_reported_as_lost_from_an_earlier_marker(two):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _build2(c, stable, [NEW])
    sync_io.write_marker(_sec(dirs), STAMP, _sec(dirs).backups / "20261101-000000", False, T0, {"base": [NEW]})
    _run(c, stable, dirs, [beta], now=T0 + HOUR)
    assert _bs(beta, NEW)["nozzle_temperature"] == ["240"]
    assert "accepted for an earlier build" not in _log(dirs)


def test_the_note_of_a_failed_download_is_dated_with_the_record(two):
    stable, beta, dirs = two
    c = _owed_at_build2(two, "stopped")

    def build(stamp):
        raise client.Offline("gone")
    c.build = build
    _run(c, stable, dirs, [beta], now=T0 + HOUR * 20)
    rec = sync_io.load_state(_sec(dirs))
    assert rec["error_stamp"] == STAMP2 and rec["owed_accept"] == [NEW]
    assert rec["owed_seen"]["error_stamp"] == STAMP2


def test_an_interrupted_install_of_a_locked_first_folder_gives_the_others_nothing_yet(two):
    stable, beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs) == "installed"
    sync_io.write_marker(dirs, STAMP, dirs.backups / "20261101-000000", False, T0)
    c.calls.clear()
    release = _lock(dirs)
    try:
        with pytest.raises(PermissionError):
            _run(c, stable, dirs, [beta], now=T0 + HOUR)
    finally:
        release()
    assert _downloaded(c) == 0 and not (beta.user_filament / "base" / f"{NEW}.json").exists()


def test_only_the_locked_first_folder_is_blamed_and_once(two, tmp_path):
    stable, others, dirs, _secs = _three(two, tmp_path)
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs) == "installed"
    c.st["live_hash"] = _live(stable)
    st = sync_io.load_state(dirs)
    st["owed_secondaries"] = {studio.folder_key(f): [NEW] for f in others}
    sync_io.save_state(dirs, st)
    release = _lock(dirs)
    try:
        with pytest.raises(PermissionError):
            _run(c, stable, dirs, others, now=T0 + HOUR)
    finally:
        release()
    assert _log(dirs).count("its record could not be written") == 1 and UNSAVED in _log(dirs)


def test_the_failure_that_ends_the_run_is_the_first_folders(two, tmp_path):
    stable, others, dirs, secs = _three(two, tmp_path)
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, others) == "installed"
    _build2(c, stable, [])
    releases = [_lock(dirs), _lock(secs[0])]
    try:
        with pytest.raises(PermissionError) as failed:
            _run(c, stable, dirs, others, now=T0 + HOUR)
    finally:
        for release in reversed(releases):
            release()
    assert store.plain_path(failed.value.filename).parent == dirs.base


# --- the first folder changes: no kept backup is lost ----------------------------------------

class Killed(BaseException):
    """The run ends here, as when its process is killed."""


def _world(root):
    """Stable (the first folder) and Beta as `two` makes them, both with build 2 and two labelled backups each."""
    stable, beta, dirs = _two(root)
    c = _both_have_build1((stable, beta, dirs))
    _build2(c, stable, [])
    _run(c, stable, dirs, [beta], now=T0 + HOUR)
    for label, sd in (("stable", dirs), ("beta", _sec(dirs))):
        for backup in sorted(sd.backups.iterdir()):
            (backup / "which.txt").write_text(f"{label} {backup.name}", encoding="utf-8")
    return stable, beta, dirs, c


def _labelled(sd):
    """(name, label) of each labelled backup kept in `sd`."""
    found = sorted(sd.backups.glob("*/which.txt")) if sd.backups.is_dir() else []
    return [(p.parent.name, p.read_text(encoding="utf-8")) for p in found]


def test_a_first_folder_changed_while_the_state_is_locked_keeps_every_backup(tmp_path):
    stable, beta, dirs, c = _world(tmp_path)
    before = {"stable": _labelled(dirs), "beta": _labelled(_sec(dirs))}
    assert [len(v) for v in before.values()] == [2, 2]
    release = _lock(dirs)
    try:
        for i in range(2, 5):
            with pytest.raises(PermissionError):
                _run(c, beta, dirs, [stable], now=T0 + HOUR * i)
            assert {"stable": _labelled(dirs), "beta": _labelled(_sec(dirs))} == before
        assert f"BambuStudioBeta user {UID}: its record could not be written" in _log(dirs)
    finally:
        release()
    _run(c, beta, dirs, [stable], now=T0 + HOUR * 20)
    assert _labelled(dirs) == before["beta"] and _labelled(_sec(dirs, STABLE_KEY)) == before["stable"]


@pytest.mark.parametrize("back", [False, True])
def test_a_change_of_the_first_folder_killed_at_any_step_keeps_every_backup(tmp_path, back):
    migrate, steps = sync_io.migrate_primary_records, 0
    while True:
        steps += 1
        stable, beta, dirs, c = _world(tmp_path / str(steps))
        before = {"stable": _labelled(dirs), "beta": _labelled(_sec(dirs))}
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
            try:
                _run(c, beta, dirs, [stable], now=T0 + HOUR * 2)
            except Killed:
                pass
            else:
                break
        first, other = (stable, beta) if back else (beta, stable)
        _run(c, first, dirs, [other], now=T0 + HOUR * 20)
        st = sync_io.load_state(dirs)
        assert st["folder"]["key"] == studio.folder_key(first) and "moving" not in st, steps
        here, there = ("stable", "beta") if back else ("beta", "stable")
        assert _labelled(dirs) == before[here], steps
        assert _labelled(_sec(dirs, studio.folder_key(other))) == before[there], steps
    assert steps > 6  # the state writes, the moves and the removals were each a step


def _backup_at(sd, label):
    (sd.backups / "20261101-000000").mkdir(parents=True)
    (sd.backups / "20261101-000000" / "which.txt").write_text(label, encoding="utf-8")


@pytest.mark.parametrize("old_known", [False, True])
def test_two_kept_backups_of_one_name_are_both_kept(two, old_known):
    stable, beta, dirs = two
    _backup_at(dirs, "own")
    there = _sec(dirs, STABLE_KEY) if old_known else _sec(dirs)  # whose backups the own ones join
    _backup_at(there, "there")
    old = (STABLE_KEY, stable) if old_known else (None, None)
    sync_io.migrate_primary_records(dirs, {}, *old, beta, sync.Run._folder_rec(beta), T0)
    kept = _labelled(there if old_known else dirs)
    assert [name for name, _ in kept] == ["20261101-000000", "20261101-000000-2"]
    assert sorted(label for _, label in kept) == ["own", "there"]


def test_a_change_of_the_first_folder_replaces_what_an_earlier_time_left_there(two):
    stable, beta, dirs = two
    there = _sec(dirs, STABLE_KEY)
    for sd in (dirs, there):
        (sd.installed / "base").mkdir(parents=True)
    (there.installed / "base" / "old.json").write_text("{}", encoding="utf-8")
    sync_io.held_dir(there).mkdir()
    sync_io.write_marker(there, STAMP, there.backups / "20261101-000000", False, T0)
    sync_io.migrate_primary_records(dirs, {}, STABLE_KEY, stable, beta, sync.Run._folder_rec(beta), T0)
    assert (there.installed / "base").is_dir() and not (there.installed / "base" / "old.json").exists()
    assert not sync_io.held_dir(there).exists() and sync_io.read_marker(there) is None


@pytest.mark.parametrize("at", ["old moved", "end"])  # the state write that does not happen
def test_an_unfinished_change_keeps_the_orca_part_of_an_interrupted_install(two, monkeypatch, at):
    stable, beta, dirs = two
    (dirs.installed / "base").mkdir(parents=True)
    installer.save_record(dirs, {"stamps": {"orca": STAMP}, "edits": {}}, snapshot=True)
    statexml.unlink(dirs.edits)  # only the copy in the snapshot, which moves away
    sync_io.write_marker(dirs, STAMP, dirs.backups / "20261101-000000", True, T0)
    save = sync_io.save_state

    def stop(sd, st):
        job = st.get("moving")
        if sd.base == dirs.base and (job is None if at == "end" else job and job["old_moved"]):
            raise Killed()
        save(sd, st)
    monkeypatch.setattr(sync_io, "save_state", stop)
    with pytest.raises(Killed):
        sync_io.migrate_primary_records(dirs, {}, STABLE_KEY, stable, beta, sync.Run._folder_rec(beta), T0)
    monkeypatch.undo()
    sync_io.migrate_primary_records(dirs, sync_io.load_state(dirs), None, None, beta, {}, T0 + HOUR)
    assert sync_io.read_marker(dirs)["trees"] == ["orca"]
    there = sync_io.read_marker(_sec(dirs, STABLE_KEY))
    assert there["stamp"] == STAMP and "trees" not in there     # split once: the old folder's part stays whole
    st = sync_io.load_state(dirs)
    assert st["folder"]["key"] == BETA_KEY and "moving" not in st
    assert installer.read_record(dirs)["stamps"] == {"orca": STAMP}


def _stopped_change(dirs, old, new, now, at):
    """Begin a change of the first folder that is killed: `at` "noted" before anything is moved, "old moved" at the
    state write that says so, "end" at the last one."""
    st = sync_io.load_state(dirs)
    save = sync_io.save_state

    def stop(sd, state):
        job = state.get("moving")
        if sd.base == dirs.base and (job is None if at == "end" else job and job["old_moved"]):
            raise Killed()
        save(sd, state)

    def killed(*args):
        raise Killed()
    with pytest.MonkeyPatch.context() as patch:
        if at == "noted":
            patch.setattr(sync_io, "_move_snapshot", killed)
        else:
            patch.setattr(sync_io, "save_state", stop)
        with pytest.raises(Killed):
            sync_io.migrate_primary_records(dirs, st, studio.folder_key(old) if old else None, old, new,
                                            sync.Run._folder_rec(new), now)


def test_the_new_first_folders_old_directory_is_removed(two):
    stable, beta, dirs = two
    _backup_at(_sec(dirs), "beta")
    sync_io.migrate_primary_records(dirs, {}, STABLE_KEY, stable, beta, sync.Run._folder_rec(beta), T0)
    assert not _sec(dirs).base.exists()


def test_an_unknown_old_folders_change_is_finished_in_the_directory_it_began(two):
    stable, beta, dirs = two
    (dirs.installed / "base").mkdir(parents=True)
    _stopped_change(dirs, None, beta, T0, "noted")
    sync_io.migrate_primary_records(dirs, sync_io.load_state(dirs), None, None, beta, {}, T0 + HOUR * 30)
    unknown = sorted(p.name for p in (dirs.base / "folders").glob("unknown-*"))
    assert unknown == [f"unknown-{sync_io.format_backup_stamp(T0)}"]
    assert (dirs.base / "folders" / unknown[0] / "installed" / "base").is_dir()


def test_a_change_finished_by_a_later_run_is_logged_and_blames_a_locked_record(two):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _stopped_change(dirs, stable, beta, T0 + HOUR, "noted")
    release = _lock(dirs)
    try:
        with pytest.raises(PermissionError):
            _run(c, beta, dirs, [stable], now=T0 + HOUR * 2)
        assert f"BambuStudioBeta user {UID}: its record could not be written" in _log(dirs)
    finally:
        release()
    _run(c, beta, dirs, [stable], now=T0 + HOUR * 3)
    assert f"changed to BambuStudioBeta user {UID} (begun by an earlier run)" in _log(dirs)


@pytest.mark.parametrize("at", ["noted", "old moved", "end"])
def test_a_marker_finished_by_an_orca_slicer_run_is_not_written_again(two, at):
    stable, beta, dirs = two
    (dirs.installed / "base").mkdir(parents=True)
    sync_io.write_marker(dirs, STAMP, dirs.backups / "20261101-000000", True, T0)
    _stopped_change(dirs, stable, beta, T0, at)
    sync_io.clear_marker(dirs)  # as a run with Orca Slicer only does once it has finished the install
    sync_io.migrate_primary_records(dirs, sync_io.load_state(dirs), None, None, beta, {}, T0 + HOUR)
    assert sync_io.read_marker(dirs) is None
    assert "moving" not in sync_io.load_state(dirs)


def test_a_note_whose_backup_is_gone_is_finished_and_names_it_once(two):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _backup_at(dirs, "own")
    _stopped_change(dirs, stable, beta, T0 + HOUR, "noted")
    shutil.rmtree(dirs.backups / "20261101-000000")
    _run(c, beta, dirs, [stable], now=T0 + HOUR * 2)
    st = sync_io.load_state(dirs)
    assert "moving" not in st and st["folder"]["key"] == BETA_KEY
    assert _log(dirs).count(f"so not moved: 20261101-000000 ({STABLE_KEY})") == 1
    assert (_sec(dirs, STABLE_KEY).installed / "base").is_dir()


@pytest.mark.parametrize("orca", [False, True])
def test_a_change_waits_for_a_leftover_snapshot_that_cannot_be_removed(two, orca):
    stable, beta, dirs = two
    there = _sec(dirs, STABLE_KEY)
    (dirs.installed / "base").mkdir(parents=True)
    (dirs.installed / "base" / "own.json").write_text("{}", encoding="utf-8")
    if orca:
        (dirs.installed / "orca").mkdir()
    held = there.installed / "base" / "old.json"
    held.parent.mkdir(parents=True)
    held.write_text("{}", encoding="utf-8")
    statexml.write(there.installed / installer.KEPT, {"base": []}, 0o644, old_format={})
    def change():
        sync_io.migrate_primary_records(dirs, sync_io.load_state(dirs), STABLE_KEY, stable, beta,
                                        sync.Run._folder_rec(beta), T0)
    if os.name == "nt":
        with open(held, "rb"), pytest.raises(PermissionError):
            change()
    else:
        os.chmod(held.parent, 0o500)
        try:
            with pytest.raises(PermissionError):
                change()
        finally:
            os.chmod(held.parent, 0o700)
    assert [p.name for p in held.parent.iterdir()] == ["old.json"]
    assert (dirs.installed / "base" / "own.json").is_file()     # not given up
    assert sync_io.load_state(dirs)["moving"]["old_moved"] is False
    change()
    assert [p.name for p in held.parent.iterdir()] == ["own.json"]
    assert not (dirs.installed / "base").exists()


@pytest.mark.parametrize("orca", [False, True])
def test_a_leftover_snapshot_is_removed_before_the_old_one_is_put_there(two, orca):
    stable, beta, dirs = two
    there = _sec(dirs, STABLE_KEY)
    for sd, name in ((dirs, "own"), (there, "old")):
        (sd.installed / "base").mkdir(parents=True)
        (sd.installed / "base" / f"{name}.json").write_text("{}", encoding="utf-8")
    if orca:
        (dirs.installed / "orca").mkdir()
    sync_io.migrate_primary_records(dirs, {}, STABLE_KEY, stable, beta, sync.Run._folder_rec(beta), T0)
    assert [p.name for p in (there.installed / "base").iterdir()] == ["own.json"]


def test_a_marker_keeps_the_names_that_are_still_valid(two):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _build3(c, stable, [])
    sd = _sec(dirs)
    rec = sync_io.load_state(sd)
    sync_io.save_state(sd, {**rec, "owed_accept": [A], "owed_build": {A: STAMP2},
                            "owed_seen": {"installed": rec.get("installed"), "error_stamp": rec.get("error_stamp")}})
    sync_io.write_marker(sd, STAMP3, sd.backups / "20261104-000000", False, T0, {"base": [A, NEW]})
    handed = []  # the accepted names each install into Beta was given

    def install(build_dir, folders, d, **kw):
        if folders is beta:
            handed.append(kw.get("accept"))
        return installer.install(build_dir, folders, d, **kw)
    _run(c, stable, dirs, [beta], now=T0 + HOUR, install=install)
    assert handed == [{"base": [NEW]}]
