"""D508: get.sh and a directly run install.sh refuse a release older than the database allows."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]  # the repository
SCRIPTS = ("get.sh", "install/install.sh")  # both carry the check
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake installed program is a shell script")  # posix only


def check_source(name: str) -> str:
    text = (ROOT / name).read_text(encoding="utf-8")
    return re.search(r"<<'SW_MINIMUM_PY'\n(.*?)\nSW_MINIMUM_PY\n", text, re.S).group(1)


def test_both_scripts_carry_the_same_check():
    assert check_source(SCRIPTS[0]) == check_source(SCRIPTS[1])


def run_check(tmp_path, mode, target, *, installed="1.5.0", minimum="1.2.0", readable=True):
    record = tmp_path / "datastore-mode.xml"
    if mode is not None:
        record.write_text(mode if mode.startswith("<") else f"<datastore-mode><mode>{mode}</mode></datastore-mode>")
    venv = tmp_path / "venv"
    (venv / "lib" / "python3.12" / "site-packages" / f"spoolwarden-{installed}.dist-info").mkdir(parents=True)
    (venv / "bin").mkdir()
    program = venv / "bin" / "python"
    program.write_text(f"#!/bin/sh\necho {minimum}\n" if readable else "#!/bin/sh\necho 'no database' >&2\nexit 1\n")
    program.chmod(0o755)
    return subprocess.run([sys.executable, "-I", "-c", check_source(SCRIPTS[0]), str(record), str(venv), target],
                          capture_output=True, text=True, check=False)


@pytest.mark.parametrize("mode", ["ENTERPRISE_PG", "MIGRATING", "RECOVERY_REQUIRED"])
def test_a_release_older_than_the_minimum_is_refused(tmp_path, mode):
    done = run_check(tmp_path, mode, "1.1.0")
    assert done.returncode == 1 and "older than 1.2.0" in done.stderr


@pytest.mark.parametrize("mode, target, options", [
    (None, "1.0.0", {}), ("HOME", "1.0.0", {}), ("LEGACY_SPLIT", "1.0.0", {}),
    ("ENTERPRISE_PG", "1.3.0", {}), ("ENTERPRISE_PG", "1.5.0", {"readable": False}),
])
def test_other_releases_and_modes_go_on_silently(tmp_path, mode, target, options):
    done = run_check(tmp_path, mode, target, **options)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


@pytest.mark.parametrize("mode, options", [("<datastore-mode>", {}), ("SOMETHING", {}),
                                           ("ENTERPRISE_PG", {"readable": False})])
def test_what_cannot_be_read_is_refused_with_the_reason(tmp_path, mode, options):
    done = run_check(tmp_path, mode, "1.1.0", **options)
    assert done.returncode == 1 and "cannot" in done.stderr


def test_an_older_release_is_refused_while_the_database_names_no_minimum(tmp_path):
    done = run_check(tmp_path, "ENTERPRISE_PG", "1.3.0", minimum="")
    assert done.returncode == 1 and "names no oldest release" in done.stderr


@pytest.mark.parametrize("kept, target, code", [("1.5.0", "1.5.0", 0), ("1.5.0", "1.1.0", 1), (None, "1.5.0", 0)])
def test_a_venv_without_the_program_can_be_repaired(tmp_path, kept, target, code):
    record = tmp_path / "datastore-mode.xml"
    record.write_text("<datastore-mode><mode>ENTERPRISE_PG</mode></datastore-mode>")
    if kept:
        (tmp_path / "installed-release").write_text(kept + "\n")
    done = subprocess.run([sys.executable, "-I", "-c", check_source(SCRIPTS[0]), str(record), str(tmp_path / "venv"),
                           target, "unknown-goes-on"], capture_output=True, text=True, check=False)
    assert done.returncode == code


@pytest.mark.parametrize("role, code", [("early", 0), ("standalone", 1)])
def test_the_updater_run_of_install_sh_is_not_checked_again(tmp_path, role, code):
    """A failed update leaves the database stopped; putting the old version back must not ask it."""
    text = (ROOT / SCRIPTS[1]).read_text(encoding="utf-8")
    function = re.search(r"^refuse_older_release\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
    (tmp_path / "datastore-mode.xml").write_text("<datastore-mode><mode>ENTERPRISE_PG</mode></datastore-mode>")
    site = tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "spoolwarden-1.5.0.dist-info"
    site.mkdir(parents=True)  # and no python in the venv: the database cannot be asked
    script = (f'die() {{ exit 1; }}\nAUTHORITY_DIR="{tmp_path}"\nVENV="{tmp_path}/venv"\n'
              f'WHEEL=spoolwarden-1.1.0-py3-none-any.whl\nINSTALL_ROLE={role}\n{function}refuse_older_release\n')
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert done.returncode == code
