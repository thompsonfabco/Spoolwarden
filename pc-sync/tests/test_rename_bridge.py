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
    assert not local.exists()                                    # neither data folder is touched
    assert (tmp_path / ".rolled-back").exists()                  # standing aside is remembered


def _rolled_back_then_old_uninstalled(tmp_path, monkeypatch, *, purged):
    """A frozen Windows build that stood aside for a rollback; the old release was then uninstalled (its exe gone),
    with its data folder (`purged`) or without."""
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli.sys, "frozen", True, raising=False)
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.setattr(cli.sys, "executable", str(app / "spoolwarden-sync.exe"))
    (app / ".rolled-back").write_bytes(b"")
    local = tmp_path / "local"
    (local / "spoolwarden-sync").mkdir(parents=True)
    (local / "spoolwarden-sync" / "token.bin").write_bytes(b"t")
    if not purged:
        (local / "filament-kit-sync").mkdir()
        (local / "filament-kit-sync" / "token.bin").write_bytes(b"t")
    monkeypatch.setattr(cli, "_dispatch", lambda *a: pytest.fail("the build must still stand aside"))
    return local


def test_after_the_old_release_is_uninstalled_with_its_data_the_copy_goes_too(tmp_path, monkeypatch, capsys):
    """The leftover task or timer of this build must not copy back the data the owner deleted with the old release."""
    local = _rolled_back_then_old_uninstalled(tmp_path, monkeypatch, purged=True)
    assert cli.main(["--localappdata", str(local), "run", "--quiet"]) == 0
    assert capsys.readouterr().out == ""
    assert not (local / "spoolwarden-sync").exists() and not (local / "filament-kit-sync").exists()
    assert cli.main(["--localappdata", str(local), "status"]) == 0
    assert "until it is installed again" in capsys.readouterr().out


def test_after_the_old_release_is_uninstalled_without_its_data_both_folders_stay(tmp_path, monkeypatch):
    local = _rolled_back_then_old_uninstalled(tmp_path, monkeypatch, purged=False)
    assert cli.main(["--localappdata", str(local), "run", "--quiet"]) == 0
    assert (local / "spoolwarden-sync" / "token.bin").exists() and (local / "filament-kit-sync" / "token.bin").exists()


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
    (new_exe.parent / ".rolled-back").write_bytes(b"")
    link = home / ".local" / "bin" / "filament-kit-sync"
    link.parent.mkdir(parents=True)
    link.symlink_to(old_exe)
    monkeypatch.setattr(cli.sys, "executable", str(new_exe))
    monkeypatch.setenv("HOME", str(home))
    cli._retire_old_program()
    assert not old_exe.parent.exists() and not (new_exe.parent / ".rolled-back").exists()
    assert link.resolve() == new_exe.resolve()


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


def test_installer_clears_the_rolled_back_mark():
    text = (INSTALLER / "spoolwarden-sync.iss").read_text(encoding="utf-8")
    for section in ("InstallDelete", "UninstallDelete"):
        body = re.search(rf"(?ms)^\[{section}\]\s*(.*?)(?=^\[|\Z)", text).group(1)
        assert 'Type: files; Name: "{app}\\.rolled-back"' in body, section
    assert cli.ROLLED_BACK == ".rolled-back"
