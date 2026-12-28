"""An update must not lose the database driver, and a missing driver is not an unfinished restore (D1106).

The installer's worker reads only what is defined outside `prepare_install`; a late worker never runs that function."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import datastore_mode as dm, safe_fs
from test_w01_held_update import _install, _record, _refused, _went_on, wheel    # noqa: F401 - the fixture

_ROOT = Path(__file__).resolve().parents[2]    # the checkout
_TEXT = (_ROOT / "install" / "install.sh").read_text(encoding="utf-8")    # the installer
_STOPPED = '<enterprise-database><server mode="local" port="1"/></enterprise-database>'    # no server answers
_ON = '{"modules": {"enterprise": true}}'    # settings with Enterprise on
_OFF = '{"modules": {"enterprise": false}}'    # settings with Enterprise off

# needs the safe file calls that install.sh relies on
pytestmark = pytest.mark.skipif(not safe_fs.supported(), reason="install.sh runs on a Linux Hub only")


def _worker_source() -> str:
    """What the worker's bash is given: the script without the owner's part, as the owner cuts it."""
    prefix, _, tail = _TEXT.partition("\n# BEGIN INSTALLER OWNER\n")
    _, _, ordinary = tail.partition("\n# END INSTALLER OWNER\n")
    return prefix + "\n" + ordinary


def _parts() -> tuple[str, str]:
    """(what every worker runs, the body of prepare_install, which only the early worker runs)."""
    prefix, _, ordinary = _worker_source().partition("\nprepare_install() {\n")
    body, _, after = ordinary.partition("\nfi\n}\n")    # the last lines of prepare_install
    assert after, "the end of prepare_install was not found"
    return prefix + "\n" + after, body


def _defined(text: str) -> set[str]:
    return set(re.findall(r"^\s*([A-Za-z_]\w*)\(\)", text, re.M))


def test_every_function_the_worker_calls_is_in_the_worker():
    always, body = _parts()
    only_early = _defined(body) - _defined(always) - {"prepare_install"}
    assert only_early, "nothing is defined inside prepare_install: this test looks at nothing"
    # the call of prepare_install itself is the early worker's
    code = "\n".join(line for line in always.splitlines() if not line.lstrip().startswith("#"))
    called = {name for name in only_early
              if re.search(rf"(?:^|[;&|({{!]|\bif|\bthen|\bdo|\belse)[ \t]*{name}(?![\w=(-])", code, re.M)}
    assert not called, f"called by the worker and defined only inside prepare_install: {sorted(called)}"


@pytest.mark.parametrize("marker, rebuild", [("Python 3.12.3", "0"), ("Python 3.11.9", "1"), (None, "1")])
def test_a_program_folder_of_this_python_is_kept(tmp_path, marker, rebuild):
    """The update over 0.8.2: the marker names this Python, so the folder, and the driver in it, stay."""
    always, _ = _parts()
    functions = "".join(m.group(0) for m in re.finditer(r"^[A-Za-z_]\w*\(\) \{(?:[^\n]*\}[ \t]*(?:#[^\n]*)?\n|\n.*?^\}\n)",
                                                          always, re.M | re.S))
    asked = re.search(r"^rebuild=0 .*?^venv_stays \|\| rebuild=1\n", always, re.M | re.S).group(0)
    if marker is not None:
        (tmp_path / "marker").write_text(marker + "\n", encoding="utf-8")
    code = f'{functions}\n' + "FK" + f'_MARKER="$1/marker"; PYVER="Python 3.12.3"\n{asked}echo "$rebuild"\n'
    done = subprocess.run([shutil.which("bash"), "-c", code, "bash", str(tmp_path)], capture_output=True, text=True,
                          timeout=60, check=False)
    assert done.stdout.strip() == rebuild, done.stderr


@pytest.mark.parametrize("rebuild", [1, 0])
def test_no_timer_fires_while_a_rebuilt_folder_has_no_driver(tmp_path, rebuild):
    block = _TEXT[_TEXT.index("# BEGIN timers held"):_TEXT.index("# END timers held")]
    resume = re.search(r"^for timer in \$\{HELD_TIMERS.*?^done\n", _TEXT, re.M | re.S).group(0)
    user = "filament" + "-kit"    # the service user, whose name the units carry
    running = [f"{user}-db-maint.timer", f"{user}-egress.timer"]    # the timers systemd says are at work
    code = (f'set -euo pipefail\ndie() {{ echo "$*" >&2; exit 1; }}\nAGAIN=again; SERVICE_USER={user}\n'
            'systemctl() { case "$1 ${!#}" in ' + " | ".join(f'"is-active {t}"' for t in running) + ') '
            'return 0 ;; is-active*) return 3 ;; esac; echo "$1 ${!#}"; }\n'
            f'rebuild={rebuild}\n{block}echo REBUILD\n{resume}')
    done = subprocess.run([shutil.which("bash"), "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    held = running if rebuild else []
    assert done.stdout.splitlines() == [f"stop {t}" for t in held] + ["REBUILD"] + [f"start {t}" for t in held]


def test_the_timers_are_held_from_before_the_folder_goes_until_the_record_is_in_place():
    order = ["# END timers held", 'rm -rf "$VENV"', "# END database driver", "datastore establish ||",
             "for timer in ${HELD_TIMERS"]
    assert [_TEXT.index(mark) for mark in order] == sorted(_TEXT.index(mark) for mark in order)


def _hub_files(etc: Path, settings: str, database: bool = True) -> None:
    etc.mkdir(exist_ok=True)
    if database:
        (etc / "enterprise").mkdir()
        (etc / "enterprise" / "database.xml").write_text(_STOPPED, encoding="utf-8")
    (etc / "config.json").write_text(settings, encoding="utf-8")


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT, dm.RECOVERY_REQUIRED])
@pytest.mark.parametrize("case, installs", [("on", True), ("off", False), ("no database", False), ("there", False)])
def test_a_folder_without_the_driver_gets_it_before_the_database_is_asked(tmp_path, mode, case, installs):
    block = _TEXT[_TEXT.index("# BEGIN database driver"):_TEXT.index("# END database driver")]
    etc = tmp_path / "etc"
    _hub_files(etc, _OFF if case == "off" else _ON, database=case != "no database")
    child = tmp_path / "child.py"    # the block's own question, asked of a Python without the driver
    child.write_text(f"import sys, types\nsys.path.insert(0, {str(_ROOT / 'server')!r})\nsys.modules['psycopg'] = "
                     + ("types.ModuleType('psycopg')" if case == "there" else "None")
                     + "\nexec(sys.argv[3])\n", encoding="utf-8")
    program = tmp_path / "venv" / "bin" / "python"
    program.parent.mkdir(parents=True)
    program.write_text(f'#!/bin/sh\ncase "$3" in *driver_missing*) exec "{sys.executable}" -I "{child}" "$@" ;; '
                       f'*unasked_hold*) exit 1 ;; *read_mode*) echo {mode} ;; *) echo driver >> "{tmp_path}/did" ;; '
                       'esac\n', encoding="utf-8")
    program.chmod(0o755)
    code = ('set -eu\ndie() { echo "$*" >&2; exit 1; }\nAGAIN=again; VENV="$1"; PG_ETC="$2"\n'
            'systemctl() { :; }\n' + block)
    done = subprocess.run([shutil.which("bash"), "-c", code, "bash", str(tmp_path / "venv"), str(tmp_path / "pgetc")],
                          capture_output=True, text=True, timeout=60, check=False,
                          env=os.environ | {"SPOOLWARDEN_ETC": str(etc)})
    assert done.returncode == 0, done.stderr
    did = tmp_path / "did"
    assert (did.read_text().split() if did.exists() else []) == (["driver"] if installs else []), done.stderr


@pytest.mark.datastore_record    # the record is this test's own
@pytest.mark.parametrize("driver", [False, True])
def test_a_missing_driver_writes_no_hold(tmp_path, monkeypatch, driver):
    """Without the driver nothing is written; with it, a server that does not answer still holds (D667)."""
    etc = tmp_path / "etc"
    _hub_files(etc, _ON)
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    if not driver:
        monkeypatch.setitem(sys.modules, "psycopg", None)
    record = tmp_path / "authority" / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: record)
    dm.forget_cache()
    out = dm.establish(path=record, roots=[], probe=lambda _xml: (dm.DB_NO_ANSWER, "no answer"))
    assert record.exists() == driver, out.message
    if driver:
        assert out.state.reason == dm.RESTORE_INTERRUPTED
    else:
        assert "PostgreSQL client is missing" in out.message


@pytest.mark.parametrize("record", ["held", "none"])
def test_a_hub_held_over_a_missing_driver_takes_the_installer_again(tmp_path, wheel, record):    # noqa: F811
    """What e40f0dfe4 left behind: Enterprise on, the hold of a first start, no driver."""
    authority, etc = tmp_path / "authority", tmp_path / "etc"
    authority.mkdir()
    if record == "held":
        _record(authority)
    _hub_files(etc, _ON)
    _went_on(_install(tmp_path, wheel, driver=False))


@pytest.mark.parametrize("case", ["journal", "restore files", "a restore's record", "damaged record",
                                  "no database.xml"])
def test_a_real_unfinished_restore_still_holds_without_the_driver(tmp_path, wheel, case):    # noqa: F811
    authority, etc = tmp_path / "authority", tmp_path / "etc"
    authority.mkdir()
    _record(authority, **({"earlier_mode": dm.LEGACY_SPLIT} if case == "a restore's record" else {}))
    _hub_files(etc, _ON, database=case != "no database.xml")
    if case == "journal":
        (authority / "restore-journal.xml").write_text("x", encoding="utf-8")
    elif case == "restore files":
        (authority / "restore-files").mkdir()
    elif case == "damaged record":
        (authority / dm.RECORD_NAME).write_text("<datastore-mode", encoding="utf-8")
    _refused(_install(tmp_path, wheel, driver=False))
