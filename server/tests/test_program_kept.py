"""An update that fails late, or is cut, puts the program that ran before back without a download (D1119)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from spoolwarden import safe_fs
from test_d1111_installer import _TEXT, _block, _function

pytestmark = pytest.mark.skipif(not safe_fs.supported(), reason="install.sh runs on a Linux Hub only")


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
    assert _program(opt) == "old" and (opt / "installed").read_text(encoding="utf-8") == "old release"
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
    assert ("systemctl start" in done.stdout) == restores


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
