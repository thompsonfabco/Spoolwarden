"""The rename bridge: the old data folder stays the one in use and the new-named one is kept a copy of it; a
build from after the rename stands aside while a release from before it is installed (a rollback); the old units,
scheduled task and exes are removed when this release is installed again."""
import contextlib
import re
import sys
from pathlib import Path

import pytest

from sw_sync import __main__ as cli
from sw_sync import store, timer

INSTALLER = Path(__file__).resolve().parents[1] / "installer"  # the Windows installer and its task scripts
TOKEN = "fk_test_" + "q" * 40  # a made-up test value, not a real token


# --- data folders --------------------------------------------------------------------------------

def test_data_dirs_use_the_old_folder_and_mirror_to_the_new(tmp_path):
    d = store.data_dirs(tmp_path)
    assert d.base == tmp_path / "filament-kit-sync"
    assert d.mirror == tmp_path / "spoolwarden-sync"
    assert not d.base.exists() and not d.mirror.exists()     # nothing is made until a command writes


def test_data_dirs_copy_the_new_folder_back_when_the_old_one_is_gone(tmp_path):
    new = tmp_path / "spoolwarden-sync"
    (new / "backups").mkdir(parents=True)
    (new / "config.json").write_text('{"role": "auto"}', encoding="utf-8")
    (new / "backups" / "a.json").write_text("x", encoding="utf-8")
    (new / "sync.lock").write_text("", encoding="utf-8")
    d = store.data_dirs(tmp_path)
    assert (d.base / "config.json").read_text(encoding="utf-8") == '{"role": "auto"}'
    assert (d.base / "backups" / "a.json").read_text(encoding="utf-8") == "x"
    assert not (d.base / "sync.lock").exists()                # the lock belongs to the folder it is held in
    assert [p.name for p in tmp_path.iterdir() if ".restore-" in p.name] == []


def test_a_failed_copy_back_leaves_no_old_folder(tmp_path, monkeypatch):
    """A copy that fails part-way must not become the old folder (it would be the one in use, and the mirror would
    then lose what was not copied)."""
    parent = tmp_path / "local-data"                             # not the conftest's folders in tmp_path
    new = parent / "spoolwarden-sync"
    new.mkdir(parents=True)
    (new / "token.bin").write_bytes(b"t")
    real = store.shutil.copytree

    def fails_part_way(src, dst, **kw):
        real(src, dst, **kw)
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(store.shutil, "copytree", fails_part_way)
    with pytest.raises(OSError):
        store.data_dirs(parent)
    assert sorted(p.name for p in parent.iterdir()) == ["spoolwarden-sync"]     # no old folder, no temp copy
    assert (new / "token.bin").read_bytes() == b"t"


def test_mirror_copies_changes_and_removes_what_is_gone(tmp_path):
    d = store.data_dirs(tmp_path)
    d.ensure()
    store.save_token(d, TOKEN)
    (d.backups / "one").mkdir(parents=True)
    (d.backups / "one" / "p.json").write_text("1", encoding="utf-8")
    store.mirror(d)
    assert (d.mirror / "token.bin").read_bytes() == d.token.read_bytes()
    assert (d.mirror / "backups" / "one" / "p.json").read_text(encoding="utf-8") == "1"
    assert not (d.mirror / "sync.lock").exists()
    (d.backups / "one" / "p.json").write_text("22", encoding="utf-8")
    (d.mirror / "stray.txt").write_text("not in base", encoding="utf-8")
    d.token.unlink()
    store.mirror(d)
    assert (d.mirror / "backups" / "one" / "p.json").read_text(encoding="utf-8") == "22"
    assert not (d.mirror / "stray.txt").exists() and not (d.mirror / "token.bin").exists()


def test_mirror_is_skipped_without_raising_while_another_run_holds_the_lock(tmp_path, monkeypatch):
    d = store.data_dirs(tmp_path)
    d.ensure()

    def held(dirs):
        raise store.AlreadyRunning("another sync is running")
    monkeypatch.setattr(store, "single_instance", held)
    store.mirror(d)                                             # no exception
    assert not d.mirror.exists()
    assert "mirror to" in d.log_file.read_text(encoding="utf-8")


def test_mirror_without_a_base_folder_does_nothing(tmp_path):
    store.mirror(store.data_dirs(tmp_path))
    assert not (tmp_path / "spoolwarden-sync").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_mirror_keeps_the_private_folder_mode(tmp_path):
    d = store.data_dirs(tmp_path)
    d.ensure()
    store.mirror(d)
    assert d.mirror.stat().st_mode & 0o777 == 0o700


def test_dpapi_entropy_never_changes():
    """K8: tokens saved by a release from before the rename must still open."""
    assert store.ENTROPY == b"filament-kit-sync"


def test_a_command_refreshes_the_mirror(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli.store, "single_instance", lambda dirs: contextlib.nullcontext())
    calls = []
    monkeypatch.setattr(cli, "_dispatch", lambda args, dirs, appdata, layout: calls.append(dirs) or 0)
    assert cli.main(["--localappdata", str(tmp_path / "local"), "--appdata", str(tmp_path / "roam"), "status"]) == 0
    (dirs,) = calls
    assert dirs.base == tmp_path / "local" / "filament-kit-sync"
    assert dirs.mirror == tmp_path / "local" / "spoolwarden-sync"


# --- the rollback guard --------------------------------------------------------------------------

def test_old_program_found_beside_a_windows_build(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "win32")
    assert cli._old_program(tmp_path) is None
    (tmp_path / "filament-kit-sync.exe").write_bytes(b"MZ")
    assert cli._old_program(tmp_path) == tmp_path / "filament-kit-sync.exe"
    assert cli._old_program(None) is None                        # not frozen: never stands aside


def test_old_program_found_beside_a_linux_build(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    new_dir = tmp_path / "opt" / "spoolwarden-sync"
    new_dir.mkdir(parents=True)
    assert cli._old_program(new_dir) is None
    old = tmp_path / "opt" / "filament-kit-sync" / "filament-kit-sync"
    old.parent.mkdir()
    old.write_bytes(b"\x7fELF")
    assert cli._old_program(new_dir) == old


def test_a_frozen_build_stands_aside_after_a_rollback(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli.sys, "frozen", True, raising=False)
    monkeypatch.setattr(cli.sys, "executable", str(tmp_path / "spoolwarden-sync.exe"))
    (tmp_path / "filament-kit-sync.exe").write_bytes(b"MZ")
    monkeypatch.setattr(cli, "_dispatch", lambda *a: pytest.fail("a stood-aside build must not run a command"))
    local = tmp_path / "standing-aside"                           # not the conftest's LOCALAPPDATA, which exists
    assert cli.main(["--localappdata", str(local), "run"]) == 0
    assert "this one does nothing" in capsys.readouterr().out
    assert cli.main(["--localappdata", str(local), "run", "--quiet"]) == 0
    assert capsys.readouterr().out == ""
    assert not local.exists()                                    # no data folder made, no mark without a copy
    (local / "spoolwarden-sync").mkdir(parents=True)
    assert cli.main(["--localappdata", str(local), "run", "--quiet"]) == 0
    assert (local / "spoolwarden-sync" / ".rolled-back").exists()   # remembered outside {app}, which the old
    assert not (local / "filament-kit-sync").exists()                # uninstaller empties


def _rolled_back_then_old_uninstalled(tmp_path, monkeypatch, *, purged):
    """A frozen Windows build that stood aside for a rollback; the old release was then uninstalled (its exe gone),
    with its data folder (`purged`) or without."""
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli.sys, "frozen", True, raising=False)
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.setattr(cli.sys, "executable", str(app / "spoolwarden-sync.exe"))
    local = tmp_path / "local"
    (local / "spoolwarden-sync").mkdir(parents=True)
    (local / "spoolwarden-sync" / "token.bin").write_bytes(b"t")
    (local / "spoolwarden-sync" / ".rolled-back").write_bytes(b"")
    if not purged:
        (local / "filament-kit-sync").mkdir()
        (local / "filament-kit-sync" / "token.bin").write_bytes(b"t")
    monkeypatch.setattr(cli, "_dispatch", lambda *a: pytest.fail("the build must still stand aside"))
    return local


@pytest.fixture
def schtasks(monkeypatch):
    """The schtasks calls the build makes (none really runs)."""
    calls = []
    monkeypatch.setattr(cli.subprocess, "run", lambda args, **kw: calls.append([Path(args[0]).stem, *args[1:]]))
    return calls


def test_after_the_old_release_is_uninstalled_with_its_data_the_copy_goes_too(tmp_path, monkeypatch, capsys,
                                                                             schtasks):
    """The leftover task of this build must not copy back the data the owner deleted with the old release, and
    removes itself."""
    local = _rolled_back_then_old_uninstalled(tmp_path, monkeypatch, purged=True)
    assert cli.main(["--localappdata", str(local), "run", "--quiet"]) == 0
    assert capsys.readouterr().out == ""
    assert not (local / "spoolwarden-sync").exists() and not (local / "filament-kit-sync").exists()
    assert schtasks == [[cli.studio.system_tool("schtasks"), "/delete", "/tn", "Spoolwarden sync", "/f"]]
    runs = []
    monkeypatch.setattr(cli, "_dispatch", lambda args, dirs, *a: runs.append(dirs) or 0)
    assert cli.main(["--localappdata", str(local), "status"]) == 0   # nothing left to protect: it runs, unpaired
    assert len(runs) == 1 and not (local / "filament-kit-sync" / "token.bin").exists()


def test_a_left_behind_build_says_so(tmp_path, monkeypatch, capsys, schtasks):
    local = _rolled_back_then_old_uninstalled(tmp_path, monkeypatch, purged=False)
    assert cli.main(["--localappdata", str(local), "status"]) == 0
    assert "until it is installed again" in capsys.readouterr().out


def test_after_the_old_release_is_uninstalled_without_its_data_both_folders_stay(tmp_path, monkeypatch, schtasks):
    local = _rolled_back_then_old_uninstalled(tmp_path, monkeypatch, purged=False)
    assert cli.main(["--localappdata", str(local), "run", "--quiet"]) == 0
    assert (local / "spoolwarden-sync" / "token.bin").exists() and (local / "filament-kit-sync" / "token.bin").exists()
    assert schtasks == [[cli.studio.system_tool("schtasks"), "/delete", "/tn", "Spoolwarden sync", "/f"]]


def test_a_rolled_back_build_does_not_remove_its_task_while_the_old_release_is_there(tmp_path, monkeypatch,
                                                                                    schtasks):
    local = _rolled_back_then_old_uninstalled(tmp_path, monkeypatch, purged=False)
    (tmp_path / "app" / "filament-kit-sync.exe").write_bytes(b"MZ")
    assert cli.main(["--localappdata", str(local), "run", "--quiet"]) == 0
    assert schtasks == []


def test_a_left_behind_linux_build_removes_its_timer(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(cli.sys, "frozen", True, raising=False)
    app = tmp_path / "opt" / "spoolwarden-sync"
    app.mkdir(parents=True)
    (tmp_path / "share" / "spoolwarden-sync").mkdir(parents=True)
    (tmp_path / "share" / "spoolwarden-sync" / ".rolled-back").write_bytes(b"")
    monkeypatch.setattr(cli.sys, "executable", str(app / "spoolwarden-sync"))
    units = tmp_path / "units"
    units.mkdir()
    for unit in (timer.TIMER, timer.SERVICE):
        (units / unit).write_text("u", encoding="utf-8")
    calls = []
    monkeypatch.setattr(cli, "_timer_places", lambda: (_recorder(calls), {"HOME": str(tmp_path)}, units))
    assert cli._stands_aside(app, tmp_path / "share", quiet=True) is True
    assert ("disable", "--now", "spoolwarden-sync.timer") in calls
    assert list(units.iterdir()) == []


def test_install_timer_runs_while_the_build_stands_aside(tmp_path, monkeypatch):
    """A Linux upgrade whose timer could not be switched on keeps the old program; install-timer must still work."""
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(cli.sys, "frozen", True, raising=False)
    opt = tmp_path / "opt"
    (opt / "spoolwarden-sync").mkdir(parents=True)
    (opt / "filament-kit-sync").mkdir()
    (opt / "filament-kit-sync" / "filament-kit-sync").write_bytes(b"\x7fELF")
    monkeypatch.setattr(cli.sys, "executable", str(opt / "spoolwarden-sync" / "spoolwarden-sync"))
    calls = []
    monkeypatch.setattr(cli, "cmd_timer", lambda on: calls.append(on) or 0)
    monkeypatch.setattr(cli, "_dispatch", lambda *a: pytest.fail("not a timer command"))
    assert cli.main(["install-timer"]) == 0
    assert calls == [True]
    assert cli.main(["uninstall-timer"]) == 0                    # the old release's timer is not touched
    assert calls == [True]


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_retiring_the_old_program_moves_the_old_command(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.sys, "frozen", True, raising=False)
    home = tmp_path / "home"
    opt = home / ".local" / "opt"
    new_exe = opt / "spoolwarden-sync" / "spoolwarden-sync"
    old_exe = opt / "filament-kit-sync" / "filament-kit-sync"
    for exe in (new_exe, old_exe):
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"\x7fELF")
    mark = home / ".local" / "share" / "spoolwarden-sync" / ".rolled-back"
    mark.parent.mkdir(parents=True)
    mark.write_bytes(b"")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    link = home / ".local" / "bin" / "filament-kit-sync"
    link.parent.mkdir(parents=True)
    link.symlink_to(old_exe)
    monkeypatch.setattr(cli.sys, "executable", str(new_exe))
    monkeypatch.setenv("HOME", str(home))
    cli._retire_old_program()
    assert not old_exe.parent.exists() and not mark.exists()
    assert link.resolve() == new_exe.resolve()
    assert [p.name for p in opt.iterdir()] == ["spoolwarden-sync"]          # no .retired-* folder left


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl")
def test_a_timer_run_during_install_timer_never_sees_it_half_done(tmp_path, monkeypatch):
    """install-timer switches the new timer on, whose run starts at once, and then retires the old program. A run
    that lands while the old folder is being deleted must not leave the stand-aside mark behind (the sync would stay
    off) nor take this build for left behind (it would remove the timer just switched on)."""
    import threading
    monkeypatch.setattr(cli.sys, "frozen", True, raising=False)
    home = tmp_path / "home"
    opt = home / ".local" / "opt"
    new_exe = opt / "spoolwarden-sync" / "spoolwarden-sync"
    old_exe = opt / "filament-kit-sync" / "filament-kit-sync"
    for exe in (new_exe, old_exe):
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"\x7fELF")
    share = home / ".local" / "share"
    for folder in ("filament-kit-sync", "spoolwarden-sync"):
        (share / folder).mkdir(parents=True)
    mark = share / "spoolwarden-sync" / ".rolled-back"
    mark.write_bytes(b"")                                          # a run before install-timer stood aside
    monkeypatch.setattr(cli.sys, "executable", str(new_exe))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    dropped = []
    monkeypatch.setattr(cli, "_drop_schedule", lambda: dropped.append(True))
    results = []
    run = threading.Thread(target=lambda: results.append(cli._stands_aside(new_exe.parent, share, quiet=True)))
    real_rmtree = cli.shutil.rmtree

    def rmtree_with_a_run_in_the_gap(path, *a, **kw):
        run.start()                                               # the timer's first run, while the old folder goes
        run.join(0.5)
        assert run.is_alive(), "the run must wait for install-timer to finish"
        real_rmtree(path, *a, **kw)
    monkeypatch.setattr(cli.shutil, "rmtree", rmtree_with_a_run_in_the_gap)
    cli._retire_old_program()
    run.join(10)
    assert results == [False]                                     # it syncs
    assert not mark.exists() and dropped == [] and (share / "spoolwarden-sync").is_dir()
    assert not old_exe.parent.exists()


# --- the old timer units -------------------------------------------------------------------------

def _recorder(calls):
    def systemctl(*args):
        calls.append(args)
        return 0, ""
    return systemctl


def test_install_timer_removes_the_old_units_and_their_stamp(tmp_path):
    units = tmp_path / "units"
    units.mkdir()
    for unit in timer.OLD_UNITS:
        (units / unit).write_text("old", encoding="utf-8")
    env = {"HOME": str(tmp_path / "h"), "XDG_DATA_HOME": str(tmp_path / "data")}
    old_stamp = timer.stamp_file(env, "filament-kit-sync.timer")
    old_stamp.parent.mkdir(parents=True)
    old_stamp.write_bytes(b"")
    calls = []
    assert timer.install(units, tmp_path / "exe", env=env, systemctl=_recorder(calls), echo=lambda s: None) == 0
    assert calls == [("daemon-reload",), ("enable", "--now", "spoolwarden-sync.timer"),     # the new timer first
                     ("disable", "--now", "filament-kit-sync.timer"), ("stop", "filament-kit-sync.service"),
                     ("daemon-reload",)]
    assert not any((units / unit).exists() for unit in timer.OLD_UNITS)
    assert not old_stamp.exists()
    assert (units / "spoolwarden-sync.timer").exists()


def test_install_timer_keeps_the_old_timer_when_the_new_one_cannot_be_switched_on(tmp_path):
    """No user bus (an SSH session without lingering): the old release's timer must go on syncing."""
    units = tmp_path / "units"
    units.mkdir()
    for unit in timer.OLD_UNITS:
        (units / unit).write_text("old", encoding="utf-8")
    old_stamp = tmp_path / "stamp-filament-kit-sync.timer"
    old_stamp.write_bytes(b"")
    calls = []

    def no_bus(*args):
        calls.append(args)
        return 1, "Failed to connect to bus: No medium found"
    assert timer.install(units, tmp_path / "exe", old_stamp=old_stamp, systemctl=no_bus, echo=lambda s: None) == 1
    assert calls == [("daemon-reload",)]
    assert all((units / unit).read_text(encoding="utf-8") == "old" for unit in timer.OLD_UNITS)
    assert old_stamp.exists()


def test_install_timer_without_old_units_calls_nothing_extra(tmp_path):
    calls = []
    assert timer.install(tmp_path / "units", tmp_path / "exe", systemctl=_recorder(calls), echo=lambda s: None) == 0
    assert calls == [("daemon-reload",), ("enable", "--now", "spoolwarden-sync.timer")]


def test_uninstall_timer_removes_both_names(tmp_path):
    units = tmp_path / "units"
    units.mkdir()
    for unit in (*timer.OLD_UNITS, timer.TIMER, timer.SERVICE):
        (units / unit).write_text("u", encoding="utf-8")
    stamps = tmp_path / "systemd" / "timers"
    stamps.mkdir(parents=True)
    stamp, old_stamp = stamps / "stamp-spoolwarden-sync.timer", stamps / "stamp-filament-kit-sync.timer"
    stamp.write_bytes(b"")
    old_stamp.write_bytes(b"")
    calls = []
    assert timer.uninstall(units, stamp=stamp, systemctl=_recorder(calls), echo=lambda s: None) == 0
    assert list(units.iterdir()) == []
    assert not stamp.exists() and not old_stamp.exists()
    assert ("disable", "--now", "filament-kit-sync.timer") in calls


# --- Windows: scheduled task and installer -------------------------------------------------------

def test_install_task_registers_the_new_task_and_removes_the_old():
    text = (INSTALLER / "install_task.ps1").read_text(encoding="utf-8")
    assert "$TaskName = 'Spoolwarden sync'" in text
    assert "$OldTaskName = 'filament-kit sync'" in text
    assert re.search(r"Unregister-ScheduledTask[^\n]*\$OldTaskName", text)
    assert cli.TASK_NAME == "Spoolwarden sync"


def test_uninstall_task_removes_both_tasks():
    text = (INSTALLER / "uninstall_task.ps1").read_text(encoding="utf-8")
    assert "foreach ($TaskName in @('Spoolwarden sync', 'filament-kit sync'))" in text


def test_installer_keeps_its_app_id_and_removes_the_old_exes():
    text = (INSTALLER / "spoolwarden-sync.iss").read_text(encoding="utf-8")
    assert "AppId={{B7461DED-A0F4-46B3-B2C9-C8F0EF762ABB}" in text       # K8: the same app to Windows
    section = re.search(r"(?ms)^\[InstallDelete\]\s*(.*?)(?=^\[)", text).group(1)
    for exe in ("filament-kit-sync.exe", "filament-kit-sync-task.exe"):
        assert f'Type: files; Name: "{{app}}\\{exe}"' in section, exe


def test_installer_reads_and_deletes_both_data_folders():
    text = (INSTALLER / "spoolwarden-sync.iss").read_text(encoding="utf-8")
    data_dir = re.search(r"(?ms)^function DataDir: string;\s*begin(.*?)^end;", text).group(1)
    assert r"Result := ExpandConstant('{localappdata}\filament-kit-sync');" in data_dir
    assert r"ExpandConstant('{localappdata}\spoolwarden-sync')" in data_dir
    ask = re.search(r"(?ms)^procedure AskDeleteData;(.*?)^end;", text).group(1)
    assert "Data := DataDir;" in ask
    for folder in ("filament-kit-sync", "spoolwarden-sync"):
        assert f"DelTree(ExpandConstant('{{localappdata}}\\{folder}'), True, True, True);" in ask, folder


def test_installer_keeps_the_old_command_as_a_cmd_file():
    """`filament-kit-sync` keeps working on Windows for one release line. It must not be an exe: an old exe beside
    this build makes it stand aside."""
    shim = (INSTALLER / "filament-kit-sync.cmd").read_text(encoding="utf-8")
    assert '"%~dp0spoolwarden-sync.exe" %*' in shim
    text = (INSTALLER / "spoolwarden-sync.iss").read_text(encoding="utf-8")
    files = re.search(r"(?ms)^\[Files\]\s*(.*?)(?=^\[)", text).group(1)
    assert 'Source: "filament-kit-sync.cmd"; DestDir: "{app}"' in files
    assert "filament-kit-sync.exe" not in files


def test_installer_acts_on_the_rolled_back_mark_before_installing():
    """The old release's uninstaller empties {app}, so the mark lives in the data copy; an install either drops the
    copy (the old data folder was deleted with that release) or just the mark."""
    text = (INSTALLER / "spoolwarden-sync.iss").read_text(encoding="utf-8")
    body = re.search(r"(?ms)^procedure ClearRolledBackMark;(.*?)^end;", text).group(1)
    assert "{localappdata}" in body and "spoolwarden-sync" in body and ".rolled-back" in body
    assert "DeleteFile(Mark)" in body and "DelTree(" in body
    assert re.search(r"if CurStep = ssInstall then\s+ClearRolledBackMark;", text)
    assert ".rolled-back" not in re.search(r"(?ms)^\[InstallDelete\]\s*(.*?)(?=^\[)", text).group(1)
    assert store.ROLLED_BACK == ".rolled-back"


def test_the_copy_is_not_brought_back_after_the_owner_deleted_the_data(tmp_path):
    parent = tmp_path / "local-data"
    (parent / "spoolwarden-sync").mkdir(parents=True)
    (parent / "spoolwarden-sync" / "token.bin").write_bytes(b"t")
    (parent / "spoolwarden-sync" / ".rolled-back").write_bytes(b"")
    d = store.data_dirs(parent)
    assert not d.base.exists() and not d.mirror.exists()


def test_installer_and_spec_keep_this_builds_runtime_apart_from_the_old_release():
    """After a rollback, uninstalling the old release deletes the files it installed in `_internal`; this build's
    runtime must not be among them, or its left-behind task could no longer start to remove itself."""
    spec = (INSTALLER.parent / "sw_sync.spec").read_text(encoding="utf-8")
    assert 'CONTENTS = "_spoolwarden"' in spec
    assert spec.count("contents_directory=CONTENTS") == 1                    # in _exe, so for every exe
    text = (INSTALLER / "spoolwarden-sync.iss").read_text(encoding="utf-8")
    section = re.search(r"(?ms)^\[InstallDelete\]\s*(.*?)(?=^\[)", text).group(1)
    for folder in ("_spoolwarden", "_internal"):
        assert f'Type: filesandordirs; Name: "{{app}}\\{folder}"' in section, folder


def test_a_copy_back_left_by_a_killed_run_is_removed_later(tmp_path):
    import os
    import time
    parent = tmp_path / "local-data"
    stale, young = parent / "filament-kit-sync.restore-aaaa", parent / "filament-kit-sync.restore-bbbb"
    for folder in (stale, young):
        folder.mkdir(parents=True)
        (folder / "token.bin").write_bytes(b"t")
    day_ago = time.time() - 2 * 24 * 3600
    os.utime(stale, (day_ago, day_ago))
    store.data_dirs(parent)
    assert not stale.exists() and young.exists()                 # a young one may be another run's copy in progress


def test_refreshing_the_copy_keeps_the_stand_aside_mark(tmp_path):
    """The mark is only in the new-named folder; a mirror run must not delete it as a file the old folder lacks."""
    d = store.data_dirs(tmp_path / "local-data")
    d.ensure()
    store.save_token(d, TOKEN)
    store.mirror(d)
    (d.mirror / ".rolled-back").write_bytes(b"")
    store.mirror(d)
    assert (d.mirror / ".rolled-back").exists()
    assert not (d.base / ".rolled-back").exists()


def test_the_settings_window_stands_aside_after_a_rollback(tmp_path, monkeypatch):
    """Opening spoolwarden-sync-config during a rollback must not touch the data folders (it would mirror the mark
    away, and the data the owner deletes with the old release could come back)."""
    from sw_sync import config_gui
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(config_gui.sys, "frozen", True, raising=False)
    app = tmp_path / "app"
    app.mkdir()
    (app / "filament-kit-sync.exe").write_bytes(b"MZ")
    monkeypatch.setattr(config_gui.sys, "executable", str(app / "spoolwarden-sync-config.exe"))
    local = tmp_path / "local"
    for folder in ("filament-kit-sync", "spoolwarden-sync"):
        (local / folder).mkdir(parents=True)
    (local / "spoolwarden-sync" / ".rolled-back").write_bytes(b"")
    monkeypatch.setattr(config_gui, "_run", lambda *a: pytest.fail("the window must stand aside"))
    monkeypatch.setattr(config_gui.store, "mirror", lambda dirs: pytest.fail("no mirror run while standing aside"))
    told = []
    monkeypatch.setattr(config_gui, "_tell_standing_aside", lambda: told.append(True))
    assert config_gui.main(["--localappdata", str(local), "--list-json"]) == 0
    assert config_gui.main(["--localappdata", str(local)]) == 0
    assert told == [True]                                        # the window says so; --list-json stays silent
    assert (local / "spoolwarden-sync" / ".rolled-back").exists()
