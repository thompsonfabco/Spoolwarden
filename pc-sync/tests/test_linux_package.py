"""Linux package files, checked as text (they run on Linux and on GitHub; the WSL run is in the LINUX report).
Repo files are found from this test file, never from the installed package."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LINUX = ROOT / "pc-sync" / "linux"


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_scripts_are_strict_bash():
    for name in ("build.sh", "install.sh", "uninstall.sh"):
        text = (LINUX / name).read_text(encoding="utf-8")
        assert text.startswith("#!/usr/bin/env bash\n"), name
        assert "set -euo pipefail" in text, name
        assert "\r" not in text, name


def test_install_is_per_user_with_the_timer():
    text = (LINUX / "install.sh").read_text(encoding="utf-8")
    assert 'opt="$HOME/.local/opt/spoolwarden-sync"' in text
    assert 'ln -sfn "$opt/spoolwarden-sync" "$bin/spoolwarden-sync"' in text
    assert '"$opt/spoolwarden-sync" install-timer' in text
    # a release from before the rename is replaced: its program goes (the new one stands aside while it is there)
    # and its command name points at the new program
    assert 'old_opt="$HOME/.local/opt/filament-kit-sync"' in text
    assert 'rm -rf "$old_opt"' in text
    assert 'ln -sfn "$opt/spoolwarden-sync" "$bin/filament-kit-sync"' in text
    assert "systemctl --user stop filament-kit-sync.service" in text
    assert "sudo " not in text.replace("'sudo spoolwarden pair --slicer-sync'", "")
    assert 'die "run this as your own user, not as root' in text


def test_uninstall_keeps_the_token_unless_purge():
    text = (LINUX / "uninstall.sh").read_text(encoding="utf-8")
    assert "systemctl --user disable --now \"$name.timer\"" in text
    assert "for name in spoolwarden-sync filament-kit-sync; do" in text
    assert 'share="${XDG_DATA_HOME:-$HOME/.local/share}"' in text
    assert 'data="$share/filament-kit-sync"' in text and 'mirror="$share/spoolwarden-sync"' in text
    purge = text[text.index('if [ "$PURGE" -eq 1 ]; then'):]
    assert 'rm -rf "$data" "$mirror"' in purge
    assert text.count('rm -rf "$data"') == 1             # only with --purge
    assert 'rm -rf "$opt" "$opt.old"' in text
    assert '"$state/systemd/timers/stamp-spoolwarden-sync.timer"' in text      # Persistent=true's stamp
    assert '"$state/systemd/timers/stamp-filament-kit-sync.timer"' in text


def _bash_runs() -> bool:
    bash = shutil.which("bash")
    if not bash:
        return False
    try:        # on Windows a plain `bash` can be WSL's, which cannot read these paths
        return subprocess.run([bash, str(LINUX / "uninstall.sh"), "--bogus"], capture_output=True, timeout=30).returncode == 2
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs uninstall.sh as on Linux (it makes a symlink)")
@pytest.mark.skipif(not _bash_runs(), reason="needs a bash that can run uninstall.sh")
def test_uninstall_run_keeps_the_data_unless_purge(tmp_path):
    """The text checks above cannot see where `rm -rf "$data"` sits; run the script against a temp HOME."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    systemctl = stub_bin / "systemctl"
    systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    systemctl.chmod(0o755)
    env["PATH"] = f"{stub_bin}{os.pathsep}{env.get('PATH', '')}"
    home = tmp_path / "home"
    env["HOME"] = str(home)
    data = home / ".local" / "share" / "filament-kit-sync"
    mirror = home / ".local" / "share" / "spoolwarden-sync"
    opt = home / ".local" / "opt" / "spoolwarden-sync"
    old_opt = home / ".local" / "opt" / "filament-kit-sync"
    old_link = home / ".local" / "bin" / "filament-kit-sync"
    cwd = tmp_path / "cwd"                               # run from a folder holding a file named n (a stray \n once
    cwd.mkdir()                                          # made rm delete it)
    (cwd / "n").write_text("keep", encoding="utf-8")

    def run(*args):
        old_opt.mkdir(parents=True, exist_ok=True)       # left by an upgrade whose timer was not switched on
        for folder in (data, mirror):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "token").write_text("secret", encoding="utf-8")
        opt.mkdir(parents=True, exist_ok=True)
        old_link.parent.mkdir(parents=True, exist_ok=True)
        if not old_link.is_symlink():
            old_link.symlink_to(opt / "spoolwarden-sync")
        return subprocess.run([shutil.which("bash"), str(LINUX / "uninstall.sh"), *args], env=env, capture_output=True,
                              text=True, timeout=60, cwd=cwd)

    kept = run()
    assert kept.returncode == 0, kept.stderr
    assert (cwd / "n").read_text(encoding="utf-8") == "keep"
    assert (data / "token").read_text(encoding="utf-8") == "secret" and not opt.exists() and not old_opt.exists()
    assert (mirror / "token").read_text(encoding="utf-8") == "secret"
    assert not old_link.is_symlink()                     # the old command's link goes with the program
    purged = run("--purge")
    assert purged.returncode == 0, purged.stderr
    assert not data.exists() and not mirror.exists() and not opt.exists()


def test_build_names_the_tarball():
    text = (LINUX / "build.sh").read_text(encoding="utf-8")
    assert 'name="spoolwarden-sync-linux-x86_64-$version"' in text
    assert 'tar -C "$stage" --owner=0 --group=0 --numeric-owner -czf "dist/$name.tar.gz" "$name"' in text
    assert "pyinstaller --noconfirm pc-sync/sw_sync.spec" in text


def test_spec_builds_the_task_exe_on_windows_only():
    text = _read("pc-sync/sw_sync.spec")
    assert 'if sys.platform == "win32":\n    task = _analysis("task_entry.py")' in text


def test_pc_sync_workflow_runs_on_both():
    text = _read(".github/workflows/pc-sync.yml")
    assert ("os: [windows-2022, ubuntu-24.04]" in text or ("testbox-windows" in text and "testbox-linux" in text))
    assert "shellcheck pc-sync/linux/*.sh" in text
    assert "bash pc-sync/linux/build.sh" in text
    assert "--require-hashes" in text
    assert "-r tools/release-sync-requirements.txt" in text
    assert "-r tools/release-sync-linux-requirements.txt" in text


def test_pc_sync_windows_uses_job_local_python_and_builds_all_clients():
    text = _read(".github/workflows/pc-sync.yml")
    assert text.count("uses: actions/setup-python@") == 1
    assert re.search(r"uses: actions/setup-python@[^\n]+\n +if: runner.os == 'Linux'", text)
    windows = text.split("- name: Select Windows Python", 1)[1].split("- name: Install", 1)[0]
    assert "if: runner.os == 'Windows'" in windows
    assert "cpython-3.12.16%2B20261215-x86_64-pc-windows-msvc-install_only.tar.gz" in windows
    assert re.search(r"\$expected = '[a-f0-9]{64}'", windows)
    assert "-Algorithm SHA256).Hash -ne $expected" in windows
    assert '("cpython", (3, 12, 16), "win-amd64")' in windows
    assert "$env:RUNNER_TEMP" in windows
    assert windows.index("Get-FileHash") < windows.index("tar.exe") < windows.index("GITHUB_PATH")
    assert "venv.create(folder, with_pip=True)" in windows
    assert '"-m", "pip", "--version"' in windows
    assert "tkinter.Tcl()" not in windows
    assert re.search(
        r"root = tkinter\.Tk\(\)\s+try:\s+root\.withdraw\(\)\s+"
        r'print\(root\.tk\.call\("package", "require", "Tk"\)\)\s+'
        r"finally:\s+root\.destroy\(\)",
        windows,
    )
    assert 'subprocess.run([python, "-I", "-c", tk_check], check=True)' in windows
    smoke = text.split("- name: Smoke test\n", 1)[1].split("- name: shellcheck", 1)[0]
    for exe in ("spoolwarden-sync", "spoolwarden-sync-task", "spoolwarden-sync-config"):
        assert f"dist/spoolwarden-sync/{exe}.exe" in smoke


def test_release_builds_signs_and_publishes_the_tarball():
    text = _read(".github/workflows/release.yml")
    job = text[text.index("  sync-linux:"):text.index("  publish:")]
    assert "runs-on: [self-hosted, Linux, X64, testbox-linux]" in job and "bash pc-sync/linux/build.sh" in job
    assert 'pytest -n 16 --basetemp="$RUNNER_TEMP/pt" -rfEs pc-sync/tests' in job
    assert "secrets." not in job
    assert "needs: [version, tests, server, sync, sync-linux]" in text
    assert re.search(r'assets="[^"]*spoolwarden-sync-linux-x86_64-\$VERSION\.tar\.gz', text)


# --- fix round 1 ---------------------------------------------------------------------------------

def test_install_cleans_a_failed_copy_and_stops_a_running_sync():
    """M4: no $opt.new.* folder is left when the copy fails; a sync run is stopped before the swap."""
    text = (LINUX / "install.sh").read_text(encoding="utf-8")
    assert "trap 'rm -rf \"$new\"' ERR" in text
    i_new, i_swap = text.index('new=$(mktemp -d "$opt.new.XXXXXX")'), text.index('mv "$new" "$opt"')
    assert i_new < text.index("trap 'rm -rf \"$new\"' ERR") < i_swap
    stop = "systemctl --user stop spoolwarden-sync.service"
    assert stop in text and text.index(stop) < text.index('mv "$opt" "$opt.old"')
    assert "trap - ERR" in text[i_swap:]


def test_uninstall_removes_leftover_copies_and_both_xdg_places():
    """M4 + M1: leftover $opt.new.* go; units and stamp are removed from the shell's XDG folders and the defaults
    (the user manager may not see the shell's XDG_* values)."""
    text = (LINUX / "uninstall.sh").read_text(encoding="utf-8")
    assert 'rm -rf "$opt" "$opt.old" "$opt".new.*' in text
    assert 'for units in "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user" "$HOME/.config/systemd/user"; do' in text
    assert 'for state in "${XDG_DATA_HOME:-$HOME/.local/share}" "$HOME/.local/share"; do' in text


# a systemctl stub for the upgrade test: no user bus until $HOME/bus exists, every call logged
_NO_BUS_SYSTEMCTL = """#!/bin/sh
# systemctl --user without a user bus (an SSH session, no lingering) until $HOME/bus exists
echo "systemctl $*" >> "$HOME/systemctl.log"
[ -e "$HOME/bus" ] && exit 0
echo "Failed to connect to bus: No medium found" >&2
exit 1
"""


def _unpacked_package(tmp_path):
    """(env, home, pkg): a temp HOME with the systemctl stub on PATH, and the unpacked tarball in pkg: install.sh,
    uninstall.sh and the program (here the sync's source, run as a frozen build)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
    home = tmp_path / "home"
    env["HOME"] = str(home)
    stub_bin = tmp_path / "stub"
    stub_bin.mkdir()
    (stub_bin / "systemctl").write_text(_NO_BUS_SYSTEMCTL, encoding="utf-8")
    (stub_bin / "systemctl").chmod(0o755)
    env["PATH"] = f"{stub_bin}{os.pathsep}{env.get('PATH', '')}"
    pkg = tmp_path / "pkg"
    (pkg / "spoolwarden-sync").mkdir(parents=True)
    for name in ("install.sh", "uninstall.sh"):
        shutil.copy(LINUX / name, pkg / name)
    program = pkg / "spoolwarden-sync" / "spoolwarden-sync"
    program.write_text(f"#!{sys.executable}\n"
                       "import os, sys\n"
                       "sys.frozen, sys.executable = True, os.path.abspath(__file__)\n"
                       f"sys.path.insert(0, {str(ROOT / 'pc-sync')!r})\n"
                       "from sw_sync.__main__ import main\n"
                       "sys.exit(main(sys.argv[1:]))\n", encoding="utf-8")
    program.chmod(0o755)
    return env, home, pkg


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs install.sh and the sync as on Linux")
def test_upgrade_without_a_user_bus_keeps_the_old_release_syncing(tmp_path):
    """An upgrade whose new timer cannot be switched on must leave the old release's program and timer as they are
    (they go on syncing; the new program stands aside), and a later install-timer completes the switch."""
    env, home, pkg = _unpacked_package(tmp_path)
    # the release from before the rename, as its install.sh left it
    old_exe = home / ".local" / "opt" / "filament-kit-sync" / "filament-kit-sync"
    old_exe.parent.mkdir(parents=True)
    old_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    old_exe.chmod(0o755)
    old_link = home / ".local" / "bin" / "filament-kit-sync"
    old_link.parent.mkdir(parents=True)
    old_link.symlink_to(old_exe)
    units = home / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    old_units = {name: f"[Unit]\n# {name} of the old release\n" for name in ("filament-kit-sync.timer",
                                                                            "filament-kit-sync.service")}
    for name, text in old_units.items():
        (units / name).write_text(text, encoding="utf-8")
    data = home / ".local" / "share" / "filament-kit-sync"
    data.mkdir(parents=True)
    (data / "token.bin").write_bytes(b"paired")

    r = subprocess.run(["bash", str(pkg / "install.sh")], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "keep syncing" in r.stderr
    new_exe = home / ".local" / "opt" / "spoolwarden-sync" / "spoolwarden-sync"
    assert new_exe.is_file()
    for name, text in old_units.items():                          # the old timer is still the one that runs
        assert (units / name).read_text(encoding="utf-8") == text, name
    assert old_exe.is_file() and old_link.resolve() == old_exe.resolve()
    assert "disable" not in (home / "systemctl.log").read_text(encoding="utf-8")
    # the new program stands aside while the old one syncs
    run = subprocess.run([str(new_exe), "run", "--quiet"], env=env, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0 and run.stdout == "", run.stdout + run.stderr
    assert not (home / ".local" / "share" / "spoolwarden-sync").exists()

    # later, from a desktop session: install-timer takes over
    (home / "bus").write_bytes(b"")
    r = subprocess.run([str(new_exe), "install-timer"], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not any((units / name).exists() for name in old_units)
    assert (units / "spoolwarden-sync.timer").is_file()
    assert not old_exe.parent.exists()
    assert old_link.resolve() == new_exe.resolve()
    assert not (home / ".local" / "share" / "spoolwarden-sync" / ".rolled-back").exists()
    assert (data / "token.bin").read_bytes() == b"paired"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs install.sh and the sync as on Linux")
@pytest.mark.parametrize("purged", [True, False])
def test_install_after_a_rollback_and_old_uninstall_keeps_deleted_data_deleted(tmp_path, purged):
    """After a rollback the new program marked its data copy; the old release was then uninstalled, with --purge or
    without. Installing this release again must not bring the purged data back, and must take over otherwise."""
    env, home, pkg = _unpacked_package(tmp_path)
    home.mkdir()
    (home / "bus").write_bytes(b"")                             # a desktop session: the timer can be switched on
    share = home / ".local" / "share"
    copy = share / "spoolwarden-sync"
    copy.mkdir(parents=True)
    (copy / "token.bin").write_bytes(b"deleted by the owner" if purged else b"paired")
    (copy / ".rolled-back").write_bytes(b"")
    if not purged:
        (share / "filament-kit-sync").mkdir()
        (share / "filament-kit-sync" / "token.bin").write_bytes(b"paired")
    r = subprocess.run(["bash", str(pkg / "install.sh")], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    new_exe = home / ".local" / "opt" / "spoolwarden-sync" / "spoolwarden-sync"
    run = subprocess.run([str(new_exe), "status"], env=env, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "does nothing" not in run.stdout
    if purged:
        for folder in (share / "filament-kit-sync", copy):          # status may make a fresh, empty one (its log)
            assert not (folder / "token.bin").exists(), folder
        assert "not paired" in run.stdout
    else:
        assert not (copy / ".rolled-back").exists()
        assert (copy / "token.bin").read_bytes() == b"paired"
