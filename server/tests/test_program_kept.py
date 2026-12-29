"""An update that fails late, or is cut, puts the program that ran before back without a download (D1119)."""
from __future__ import annotations

import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from spoolwarden import config, safe_fs, updates
from test_d1111_installer import _TEXT, _block, _function

pytestmark = pytest.mark.skipif(not safe_fs.supported(), reason="install.sh runs on a Linux Hub only")  # the whole file needs a Linux Hub


def _hub(tmp_path: Path) -> Path:
    """A whole program as it runs: a venv folder and the installed marker."""
    (tmp_path / "venv" / "lib").mkdir(parents=True)
    (tmp_path / "venv" / "lib" / "program").write_text("old", encoding="utf-8")
    (tmp_path / "installed").write_text("old release", encoding="utf-8")
    return tmp_path


def _keeping() -> str:
    found = _TEXT[_TEXT.index('PROGRAM_KEPT=""\n'):_TEXT.index('rm -f "$' + 'FK' + '_MARKER" "$OPT/uninstall.sh.sha256"')]
    assert "keep_program" in found
    return found


def _bash(opt: Path, body: str) -> subprocess.CompletedProcess:
    code = ('set -euo pipefail\ndie() { echo "$*" >&2; exit 1; }\nAGAIN=again; OPT="$1"; VENV="$1/venv"; '
            'MARKER="$1/installed"; rebuild=0; HELD_TIMERS=()\n' + _block("program kept") + body)
    return subprocess.run([shutil.which("bash"), "-c", code, "bash", str(opt)], capture_output=True, text=True,
                          timeout=60, check=False)


def _program(opt: Path) -> str:
    return (opt / "venv" / "lib" / "program").read_text(encoding="utf-8")


# what a new release does to the folder before it fails: the marker goes, the program is half the new one
_HALF_NEW = 'rm -f "$MARKER"; echo new > "$VENV/lib/program"; : > "$VENV/lib/added"\n'


@pytest.mark.parametrize("end", ["die late", "kill -TERM $$", "exit 0"])
def test_a_run_that_fails_late_puts_the_program_back_and_one_that_ends_well_drops_the_copy(tmp_path, end):
    opt = _hub(tmp_path)
    done = _bash(opt, _keeping() + 'HELD_TIMERS=()\n' + _block("timers on the way out") + _HALF_NEW + end + "\n")
    good = end == "exit 0"
    assert (done.returncode == 0) == good, done.stderr
    assert _program(opt).strip() == ("new" if good else "old"), done.stderr
    assert (opt / "venv" / "lib" / "added").exists() == good
    assert not list(opt.glob("program-before*")), done.stderr
    if not good:
        assert (opt / "installed").read_text(encoding="utf-8") == "old release"
        assert "without a download" in done.stderr


@pytest.mark.parametrize("cut", ["half new", "new marker written", "between the two moves", "copy unfinished"])
def test_the_next_run_of_the_installer_puts_back_what_a_cut_one_left(tmp_path, cut):
    opt = _hub(tmp_path)
    first = {"half new": _HALF_NEW, "new marker written": _HALF_NEW + 'echo new > "$MARKER"\n',
             "between the two moves": _HALF_NEW + 'rm -rf "$VENV"; mv "$KEPT" "$VENV"\n'}.get(cut)
    if first is None:    # cut while it copied: no marker of the copy, the program untouched
        (opt / "program-before").mkdir()
    else:    # a power cut: nothing runs on the way out
        assert _bash(opt, "keep_program\n" + first + "kill -KILL $$\n").returncode != 0
    start = _TEXT[_TEXT.index("# END program kept\n"):_TEXT.index("begin_program_files\nrebuild=0")]
    done = _bash(opt, start)
    assert done.returncode == 0, done.stderr
    new = cut == "new marker written"    # the new program is whole: the copy is removed, not put back
    assert _program(opt).strip() == ("new" if new else "old")
    assert (opt / "installed").read_text(encoding="utf-8").strip() == ("new" if new else "old release")
    assert not (opt / "program-before.marker").exists()


def test_a_full_disk_stops_the_run_before_the_program_is_touched(tmp_path):
    opt = _hub(tmp_path)
    done = _bash(opt, 'cp() { echo "No space left on device" >&2; return 1; }\n' + _keeping() + "echo went-on\n")
    assert done.returncode == 1 and "went-on" not in done.stdout and "nothing was changed" in done.stderr
    assert _program(opt) == "old" and (opt / "installed").exists() and not list(opt.glob("program-before*"))


@pytest.mark.parametrize("free, fits", [(150_000, True), (80_000, False)])
def test_the_space_check_counts_the_kept_copy(tmp_path, free, fits):
    opt = _hub(tmp_path)
    done = _bash(opt, f'du() {{ printf "20000\\tx\\n"; }}\ndf() {{ printf "h\\nd 1 1 {free} 1%% /\\n"; }}\n'
                 + _function("program_space_check") + "program_space_check\n")
    assert (done.returncode == 0) == fits, done.stderr


@pytest.mark.parametrize("command, restores", [("update", True), ("status", False)])
def test_update_puts_back_the_program_a_cut_run_left(tmp_path, command, restores):
    wrapper = (Path(__file__).resolve().parents[2] / "install" / "spoolwarden-cli.sh").read_text(encoding="utf-8")
    part = wrapper[wrapper.index("MARKER=\"$KIT_OPT/"):wrapper.index('if [ -d "$KIT_OPT" ] && [ ! -f "$MARKER" ]')]
    opt = _hub(tmp_path)
    assert _bash(opt, "keep_program\n" + _HALF_NEW).returncode == 0
    marker = opt / (".fk" + "-installed")
    code = ('set -euo pipefail\nKIT_OPT="$1"; set -- "$2"\nid() { echo 0; }\nkit_installing() { return 1; }\n'
            'systemctl() { echo "systemctl $*"; }\n' + part)
    done = subprocess.run([shutil.which("bash"), "-c", code, "bash", str(opt), command], capture_output=True, text=True,
                          timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert (_program(opt) == "old") == restores == marker.exists(), done.stderr
    assert ("systemctl restart" in done.stdout) == restores


@pytest.mark.parametrize("has, command, says", [("python3.12", "status", True), ("python3.14", "status", False),
                                                ("python3.12", "uninstall", False)])
def test_after_an_ubuntu_upgrade_a_command_says_to_run_the_installer(tmp_path, has, command, says):
    wrapper = (Path(__file__).resolve().parents[2] / "install" / "spoolwarden-cli.sh").read_text(encoding="utf-8")
    part = wrapper[wrapper.index("now=$(readlink"):wrapper.index("# The switches every command takes")]
    (tmp_path / "venv" / "bin").mkdir(parents=True)
    (tmp_path / "venv" / "lib" / has).mkdir(parents=True)
    (tmp_path / "python3.14").write_text("", encoding="utf-8")    # the system's Python now
    (tmp_path / "venv" / "bin" / "python").symlink_to(tmp_path / "python3.14")
    code = 'set -euo pipefail\nKIT_OPT="$1"; set -- "$2"\n' + part + "echo went-on\n"
    done = subprocess.run([shutil.which("bash"), "-c", code, "bash", str(tmp_path), command], capture_output=True,
                          text=True, timeout=60, check=False)
    assert ("went-on" not in done.stdout) == says == ("program needs to be set up again" in done.stderr), done.stderr


def _wrapper() -> str:
    return (Path(__file__).resolve().parents[2] / "install" / "spoolwarden-cli.sh").read_text(encoding="utf-8")


def _put_back(opt: Path, *words: str, before: str = "",
              systemctl: str = "systemctl() { :; }\n") -> subprocess.CompletedProcess:
    wrapper = _wrapper()
    part = wrapper[wrapper.index('MARKER="$KIT_OPT/'):wrapper.index('if [ -d "$KIT_OPT" ] && [ ! -f "$MARKER" ]')]
    code = ('set -euo pipefail\nKIT_OPT="$1"; shift\nid() { echo 0; }\nkit_installing() { return 1; }\n'
            + systemctl + before + part)
    return subprocess.run([shutil.which("bash"), "-c", code, "bash", str(opt), *words], capture_output=True, text=True,
                          timeout=60, check=False)


@pytest.mark.parametrize("words", [("update",), ("--color", "never", "update"), ("update", "--check"),
                                   ("catalog", "update")])
def test_a_whole_new_program_stays_and_only_the_update_command_acts(tmp_path, words):
    opt = _hub(tmp_path)
    assert _bash(opt, "keep_program\n" + _HALF_NEW + 'echo new > "$MARKER"\n').returncode == 0
    (opt / (".fk" + "-installed")).write_text("new release", encoding="utf-8")
    assert _put_back(opt, *words).returncode == 0
    acts = words[-1] == "update" and "catalog" not in words
    assert _program(opt).strip() == "new"
    assert (opt / "program-before.marker").exists() != acts


@pytest.mark.parametrize("words", [("update", "--check"), ("catalog", "update")])
def test_other_commands_leave_a_cut_program_alone(tmp_path, words):
    opt = _hub(tmp_path)
    assert _bash(opt, "keep_program\n" + _HALF_NEW).returncode == 0
    assert _put_back(opt, *words).returncode == 0
    assert _program(opt).strip() == "new" and (opt / "program-before.marker").exists()


def test_a_stop_during_the_put_back_of_the_command_does_not_end_it(tmp_path):
    opt = _hub(tmp_path)
    assert _bash(opt, "keep_program\n" + _HALF_NEW).returncode == 0
    done = _put_back(opt, "update", before='rm() { command rm "$@"; kill -TERM $$; kill -HUP $$; kill -INT $$; }\n')
    assert done.returncode == 0 and _program(opt) == "old", done.stderr


def test_a_second_stop_during_the_installers_put_back_does_not_end_it(tmp_path):
    opt = _hub(tmp_path)
    done = _bash(opt, _keeping() + 'HELD_TIMERS=()\n' + _block("timers on the way out") + _HALF_NEW
                 + 'rm() { command rm "$@"; kill -TERM $$; }\nexit 1\n')
    assert _program(opt) == "old" and (opt / "installed").exists(), done.stderr


@pytest.mark.parametrize("by", ["installer", "command"])
def test_a_put_back_brings_the_scripts_and_the_release_of_that_program(tmp_path, by):
    opt = _hub(tmp_path)
    names = ("uninstall.sh", "uninstall.sh.sha256", "installed-release", "backup.sh")
    for name in names:
        (opt / name).write_text("old", encoding="utf-8")
    assert _bash(opt, "keep_program\n" + _HALF_NEW).returncode == 0
    for name in names:
        (opt / name).write_text("new", encoding="utf-8")
    done = _bash(opt, "put_program_back\n") if by == "installer" else _put_back(opt, "update")
    assert done.returncode == 0, done.stderr
    assert [(opt / name).read_text(encoding="utf-8") for name in names] == ["old"] * 4
    assert not list(opt.glob("program-before*"))


@pytest.mark.parametrize("module, asked", [(True, True), (False, False)])
def test_a_program_without_the_credentials_module_runs_as_its_release_did(tmp_path, module, asked):
    wrapper = _wrapper()
    part = wrapper[wrapper.index("has_credentials() {"):wrapper.index("# The service user is not a member")]
    package = tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "spoolwarden"
    package.mkdir(parents=True)
    if module:
        (package / "cli_credentials.py").write_text("", encoding="utf-8")
    done = subprocess.run([shutil.which("bash"), "-c", 'KIT_OPT="$1"\n' + part + "has_credentials && echo asked\n",
                           "bash", str(tmp_path)], capture_output=True, text=True, timeout=60, check=False)
    assert ("asked" in done.stdout) == asked, done.stderr
    assert "&& has_credentials; then" in wrapper


@pytest.mark.parametrize("kept", [True, False])
def test_a_half_finished_hub_with_a_kept_program_is_told_the_update_command(tmp_path, monkeypatch, kept):
    monkeypatch.setattr(config, "paths", lambda: types.SimpleNamespace(opt=tmp_path))
    monkeypatch.setattr(updates, "_read_state", lambda: {})
    (tmp_path / "venv").mkdir()
    if kept:
        (tmp_path / "program-before.marker").write_text("x", encoding="utf-8")
    assert (updates.half_install() == "sudo spoolwarden update") == kept
    wrapper = _wrapper()
    assert 'repair="sudo spoolwarden update"' in wrapper


@pytest.mark.parametrize("by", ["installer", "command"])
@pytest.mark.parametrize("enabled", [True, False])
def test_a_put_back_restarts_the_hub_and_the_inventory_service_and_leaves_a_unit_off(tmp_path, by, enabled):
    opt = _hub(tmp_path)
    assert _bash(opt, "keep_program\n" + _HALF_NEW).returncode == 0
    # `is-enabled` answers as asked; every other call is written down
    stub = f'systemctl() {{ [ "$1" = is-enabled ] && return {0 if enabled else 1}; echo "systemctl $*" >> "{opt}/calls"; }}\n'
    if by == "installer":
        done = _bash(opt, stub + "put_program_back\n")
    else:
        done = _put_back(opt, "update", systemctl=stub)
    assert done.returncode == 0 and _program(opt) == "old", done.stderr
    calls = (opt / "calls").read_text(encoding="utf-8").splitlines()
    verb = "restart" if enabled else "try-restart"    # try-restart does nothing to a unit that is off
    unit = opt.name
    assert calls == [f"systemctl {verb} {unit}.service", f"systemctl {verb} {unit}-inventory.service"]


@pytest.mark.parametrize("by", ["installer", "command"])
def test_a_cut_while_the_kept_files_are_removed_keeps_the_removal_script(tmp_path, by):
    opt = _hub(tmp_path)
    (opt / "uninstall.sh").write_text("old", encoding="utf-8")
    assert _bash(opt, "keep_program\n" + _HALF_NEW).returncode == 0
    (opt / "uninstall.sh").write_text("new", encoding="utf-8")
    cut = ('rm() { case "${*: -1}" in *program-before.files*) command rm -f "${@: -1}/uninstall.sh"; kill -KILL $$ ;; '
           'esac; command rm "$@"; }\n')
    put = (lambda before: _bash(opt, before + "put_program_back\n")) if by == "installer" else (
        lambda before: _put_back(opt, "update", before=before))
    assert put(cut).returncode != 0
    assert put("").returncode == 0
    assert (opt / "uninstall.sh").read_text(encoding="utf-8") == "old"


@pytest.mark.parametrize("mode, custom, addr, sets, says", [
    ("custom", ",station", "", "", "--server"), ("station", "", "", "", "--server"),
    ("custom", ",server,station", "", "set station.allow=hub", "drop --set station.allow"),
    ("custom", ",nothing", "", "", "use feature names"), ("custom", ",station", "hub", "", "")])
def test_a_refused_word_stops_the_run_before_the_new_marker(tmp_path, mode, custom, addr, sets, says):
    opt = _hub(tmp_path)
    (opt / "venv" / "bin").mkdir()
    server = Path(__file__).resolve().parents[1]
    (opt / "venv" / "bin" / "python").write_text(
        f'#!/bin/sh\nshift\nPYTHONPATH="{server}" exec "{sys.executable}" "$@"\n', encoding="utf-8")
    (opt / "venv" / "bin" / "python").chmod(0o755)
    body = (f'MODE={mode}; CUSTOM="{custom}"; SERVER_ADDR="{addr}"; SETS="{sets}"\n'
            + _function("check_words") + _block("words checked early") + "echo went-on\n")
    done = _bash(opt, body)
    assert ("went-on" in done.stdout) == (not says), done.stderr
    assert says in done.stderr
    assert _TEXT.index("# END words checked early\n") < _TEXT.index("marker=$" + "FK" + "_MARKER\n")
