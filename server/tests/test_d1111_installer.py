"""The installer after D1106 (D1111): the marks are asked again, stopped timers come back or are named, the driver is
fetched before the installed marker goes, and a Hub whose system Python changed can still be asked."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import datastore_mode as dm, safe_fs
from test_w01_held_update import _AS_THIS_ACCOUNT, _record, wheel    # noqa: F401 - the fixture

_ROOT = Path(__file__).resolve().parents[2]    # the checkout
_TEXT = (_ROOT / "install" / "install.sh").read_text(encoding="utf-8")    # the installer
_USER = "filament" + "-kit"    # the service user, whose name the units carry

# the venv's Python after Ubuntu changed it: it says its new number and finds no program
_GONE = '#!/bin/sh\ncase "$*" in *version_info*) echo 3.99 ;; *) exit 1 ;; esac\n'

pytestmark = pytest.mark.skipif(not safe_fs.supported(), reason="install.sh runs on a Linux Hub only")  # the whole file needs a Linux Hub


def _block(name: str) -> str:
    assert f"# BEGIN {name}\n" in _TEXT, f"the installer has no '{name}' part"
    return _TEXT[_TEXT.index(f"# BEGIN {name}\n"):_TEXT.index(f"# END {name}\n")]


def _function(name: str) -> str:
    found = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", _TEXT, re.M | re.S)
    assert found, f"the installer has no {name}"
    return found.group(0)


def _stand_in(tmp_path: Path, setup: str) -> Path:
    """A venv Python that runs the installer's `-I -c` code with this checkout's program, after `setup`."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    child = tmp_path / "child.py"
    child.write_text(f"import sys\nsys.path.insert(0, {str(_ROOT / 'server')!r})\n{setup}\n"
                     "code, sys.argv = sys.argv[3], ['-c', *sys.argv[4:]]\nexec(code)\n", encoding="utf-8")
    program = tmp_path / "venv" / "bin" / "python"
    program.parent.mkdir(parents=True, exist_ok=True)
    program.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{child}" "$@"\n', encoding="utf-8")
    program.chmod(0o755)
    return program


def _run(code: str, *args: object, etc: Path | None = None) -> subprocess.CompletedProcess:
    env = os.environ | ({"SPOOLWARDEN_ETC": str(etc)} if etc else {})
    return subprocess.run([shutil.which("bash"), "-c", code, "bash", *map(str, args)], capture_output=True, text=True,
                          timeout=120, check=False, env=env)


def _etc(tmp_path: Path, enterprise: bool = True) -> Path:
    etc = tmp_path / "etc"
    (etc / "enterprise").mkdir(parents=True)
    (etc / "enterprise" / "database.xml").write_text(
        '<enterprise-database><server mode="local" port="1"/></enterprise-database>', encoding="utf-8")
    (etc / "config.json").write_text('{"modules": {"enterprise": %s}}' % str(enterprise).lower(), encoding="utf-8")
    return etc


@pytest.mark.parametrize("trace, enterprise, stops", [("restore", True, True), ("", True, False), ("kept", True, False),
                                                      ("unknown", True, True), ("restore", False, False)])
def test_a_restore_marked_in_the_database_stops_the_run_once_the_driver_is_in(tmp_path, trace, enterprise, stops):
    _stand_in(tmp_path, "from spoolwarden.enterprise.store.restore import situation\n"
              f"situation.database_trace = lambda: {trace!r}\nsituation.advice = lambda: 'run the word'")
    done = _run('set -eu\ndie() { echo "$*" >&2; exit 1; }\nAGAIN=again; VENV="$1"\n' + _block("marks asked again")
                + "echo went-on\n", tmp_path / "venv", etc=_etc(tmp_path, enterprise))
    assert (done.returncode, "went-on" in done.stdout) == ((1, False) if stops else (0, True)), done.stderr
    if stops and trace != "unknown":
        assert dm.REASONS[dm.RESTORE_INTERRUPTED] in done.stderr and "run the word" in done.stderr
    assert _TEXT.index("# END database driver") < _TEXT.index("# BEGIN marks asked again") < \
        _TEXT.index("datastore establish ||")


@pytest.mark.parametrize("driver, dies", [(True, True), (False, True), (True, False)])
def test_stopped_timers_come_back_or_are_named(tmp_path, driver, dies):
    _stand_in(tmp_path, "" if driver else "sys.modules['psycopg'] = None")
    running = [f"{_USER}-db-maint.timer", f"{_USER}-backup.timer"]
    resume = re.search(r"^for timer in \$\{HELD_TIMERS.*?^done\nHELD_TIMERS=\(\)\n", _TEXT, re.M | re.S)
    assert resume, "a finished run must not start the timers twice"
    code = (f'set -euo pipefail\ndie() {{ echo "$*" >&2; exit 1; }}\nAGAIN=again; SERVICE_USER={_USER}; VENV="$1"\n'
            'systemctl() { case "$1 ${!#}" in ' + " | ".join(f'"is-active {t}"' for t in running) + ') '
            'return 0 ;; is-active*) return 3 ;; esac; echo "$1 ${!#}"; }\n' + _block("timers on the way out")
            + f'rebuild=1\n{_block("timers held")}' + ('die stopped-here\n' if dies else resume.group(0)))
    done = _run(code, tmp_path / "venv", etc=_etc(tmp_path))
    assert done.returncode == (1 if dies else 0), done.stderr
    started = [line.split()[1] for line in done.stdout.splitlines() if line.startswith("start ")]
    assert sorted(started) == (sorted(running) if driver else []), done.stderr
    if not driver:
        assert all(timer in done.stderr for timer in running), done.stderr


@pytest.mark.parametrize("network, enterprise, driver", [(False, True, False), (True, True, False),
                                                         (False, False, False), (False, True, True)])
def test_a_kept_folder_gets_the_driver_before_the_marker_goes(tmp_path, wheel, network, enterprise,    # noqa: F811
                                                              driver):
    _stand_in(tmp_path, ("" if driver else "sys.modules['psycopg'] = None\n")
              + "import subprocess, types\n"
              f"def fetch(cmd, **kw):\n    open({str(tmp_path / 'fetched')!r}, 'a').write('x')\n"
              f"    return types.SimpleNamespace(returncode={0 if network else 1})\nsubprocess.run = fetch")
    done = _run('set -eu\ndie() { echo "$*" >&2; exit 1; }\nAGAIN=again; VENV="$1"; WHEEL="$2"; rebuild=0\n'
                + _block("kept folder driver") + "echo went-on\n", tmp_path / "venv", wheel,
                etc=_etc(tmp_path, enterprise))
    wanted = enterprise and not driver
    assert (tmp_path / "fetched").exists() == wanted, done.stderr
    assert (done.returncode == 0) == (network or not wanted), done.stderr
    if done.returncode:
        assert "nothing was changed" in done.stderr
    assert _TEXT.index("# BEGIN kept folder driver") < _TEXT.index('rm -f "$OPT/oldest-release"') < \
        _TEXT.index('rm -f "$' + 'FK' + '_MARKER"')


def _moved_python(tmp_path: Path, wheel: Path, *, setup: bool = True, asks: bool = True,
                  gone: bool = False) -> subprocess.CompletedProcess:
    """install.sh's refusal on a Hub whose venv was made with a Python that is gone: its program cannot start."""
    old = tmp_path / "venv" / "lib" / "python3.0" / "site-packages" / "spoolwarden"
    old.mkdir(parents=True)
    (old / "datastore_mode.py").write_text("", encoding="utf-8")
    program = tmp_path / "venv" / "bin" / "python"
    program.parent.mkdir()
    program.write_text(_GONE, encoding="utf-8")    # another Python now: no module is found
    program.chmod(0o755)
    if gone:    # the link to a Python that was removed
        program.unlink()
        program.symlink_to(tmp_path / "no-such-python")
    (tmp_path / "opt").mkdir()
    made = tmp_path / "made"    # what stands for the program set up to ask
    _stand_in(made, _AS_THIS_ACCOUNT.replace("\n    ", "\n") + "\nfrom spoolwarden import datastore_mode as dm\n"
              f"from pathlib import Path\ndm.AUTHORITY_DIR = Path({str(tmp_path / 'authority')!r})\n"
              + ("" if asks else "sys.modules['spoolwarden'] = None\n")
              + "if 'enterprise_pip_command' in sys.argv[3]:\n    raise SystemExit(0)")
    install = (f'cp "{made}/venv/bin/python" "$VENV/bin/python"' if setup else 'return 1')
    names = [_function(name) for name in ("held_for_an_unasked_database", "ask_with_this_release",
                                          "refuse_held_restore") if f"\n{name}() {{\n" in _TEXT]
    code = ('set -eu\nAUTHORITY_DIR="$1"; VENV="$2"; WHEEL="$3"; OPT="$4"; STUB_WHEEL=""; AGAIN=again\n'
            'die() { printf "error: %s\\n" "$*" >&2; exit 1; }\n'
            'python3() { case "$1 $2" in "-m venv") mkdir -p "$3/bin" ;; *) command python3 "$@" ;; esac; }\n'
            f'install_program() {{ {install}; }}\n' + "".join(names) + "refuse_held_restore\necho went-on\n")
    return _run(code, tmp_path / "authority", tmp_path / "venv", wheel, tmp_path / "opt",
                etc=tmp_path / "etc")


@pytest.mark.datastore_record    # the record is this test's own
@pytest.mark.parametrize("case", ["moved", "journal", "no setup", "cannot ask", "python gone"])
def test_a_moved_hub_whose_python_changed_is_asked_by_this_release(tmp_path, wheel, case):    # noqa: F811
    authority = tmp_path / "authority"
    authority.mkdir()
    _etc(tmp_path)
    dm.write_record(dm.transition(None, dm.LEGACY_SPLIT), authority / dm.RECORD_NAME)
    record = authority / dm.RECORD_NAME
    record.write_text(record.read_text(encoding="utf-8").replace(dm.LEGACY_SPLIT, dm.ENTERPRISE_PG), encoding="utf-8")
    gone = case == "python gone"    # with a restore unfinished
    if case == "journal" or gone:
        (authority / "restore-journal.xml").write_text("x", encoding="utf-8")
    before = record.read_bytes()
    done = _moved_python(tmp_path, wheel, setup=case != "no setup", asks=case != "cannot ask", gone=gone)
    assert (done.returncode == 0 and "went-on" in done.stdout) == (case == "moved"), done.stderr
    assert "datastore verify" not in done.stderr, done.stderr
    if case == "journal" or gone:
        assert dm.REASONS[dm.RESTORE_INTERRUPTED] in done.stderr and "Ubuntu was upgraded" in done.stderr
    elif case == "no setup":
        assert "network" in done.stderr and "nothing was changed" in done.stderr
    elif case == "cannot ask":
        assert "run the install command again" in done.stderr
    assert record.read_bytes() == before and list((tmp_path / "opt").iterdir()) == []
    assert gone or (tmp_path / "venv" / "bin" / "python").read_text(encoding="utf-8") == _GONE


@pytest.mark.parametrize("second, stops", [("", False), ("restore", True), ("unknown", True)])
def test_a_database_that_cannot_be_asked_is_started_and_asked_again(tmp_path, second, stops):
    count = tmp_path / "asked"    # one mark for each question
    _stand_in(tmp_path, "from pathlib import Path\nfrom spoolwarden.enterprise.store.restore import situation\n"
              f"def trace():\n    p = Path({str(count)!r})\n    n = len(p.read_text()) if p.exists() else 0\n"
              f"    p.write_text('x' * (n + 1))\n    return 'unknown' if n == 0 else {second!r}\n"
              "situation.database_trace = trace\nsituation.advice = lambda: 'run the word'")
    made = tmp_path / "pg" / "18" / "spoolwarden"    # the Hub's own cluster
    made.mkdir(parents=True)
    (made / (".fk" + "-installed")).write_text("", encoding="utf-8")
    done = _run('set -eu\ndie() { echo "$*" >&2; exit 1; }\nAGAIN=again; VENV="$1"; PG_ETC="$2"\n'
                'systemctl() { echo "systemctl $*"; }\n' + _block("marks asked again") + "echo went-on\n",
                tmp_path / "venv", tmp_path / "pg", etc=_etc(tmp_path))
    assert (done.returncode, "went-on" in done.stdout) == ((1, False) if stops else (0, True)), done.stderr
    assert "systemctl enable --now postgresql@18-spoolwarden.service" in done.stdout and count.read_text() == "xx"
    if second == "unknown":
        assert "could not be asked whether a restore is unfinished, also after starting it" in done.stderr
    if second == "restore":
        assert "run the word" in done.stderr


@pytest.mark.parametrize("stops_at", ["driver", "record", None])
def test_every_end_after_the_timers_were_stopped_starts_them_and_says_so(tmp_path, stops_at):
    """The whole stretch in one piece: the program files go in between the stop and the start."""
    start, end = _TEXT.index("# BEGIN timers on the way out"), _TEXT.index("if [ -n \"$LEGACY_LIB\" ]")
    stand = _stand_in(tmp_path / "kept", "import subprocess, types\n"
                      + ("sys.modules['psycopg'] = None\n" if stops_at == "driver" else
                         "from spoolwarden.enterprise.store.restore import situation\n"
                         "situation.database_trace = lambda: ''\n") +
                      f"subprocess.run = lambda *a, **k: types.SimpleNamespace(returncode={int(stops_at == 'driver')})")
    stand.write_text(stand.read_text(encoding="utf-8").replace("#!/bin/sh\n", '#!/bin/sh\n[ "$1" != -m ] || exit 0\n'),
                     encoding="utf-8")
    command = tmp_path / "kept" / "spoolwarden"    # the new program's command
    command.write_text(f"#!/bin/sh\nexit {int(stops_at == 'record')}\n", encoding="utf-8")
    command.chmod(0o755)
    (tmp_path / "opt").mkdir()
    running = f"{_USER}-backup.timer"
    code = (f'set -euo pipefail\ndie() {{ echo "$*" >&2; exit 1; }}\nAGAIN=again; SERVICE_USER={_USER}; VENV="$1/venv"\n'
            'OPT="$1/opt"; HERE="$1"; WHEEL=spoolwarden-0.9.0-py3-none-any.whl; rebuild=1; PG_ETC="$1/pg"\n'
            f'systemctl() {{ case "$1 ${{!#}}" in "is-active {running}") return 0 ;; is-active*) return 3 ;; esac; '
            'echo "$1 ${!#}"; }\n'
            'python3() { mkdir -p "$VENV/bin"; cp "' + str(stand) + '" "$VENV/bin/python"; cp "' + str(command)
            + '" "$VENV/bin/spoolwarden"; }\ninstall_program() { :; }\n' + _function("begin_program_files")
            + _function("end_program_files") + "begin_program_files\n" + _TEXT[start:end])
    etc = _etc(tmp_path)
    done = _run(code, tmp_path, etc=etc)
    assert done.returncode == int(stops_at is not None), done.stderr
    if stops_at == "driver":    # no timer may run a job without the driver: it is named instead
        assert "PostgreSQL driver could not be installed" in done.stderr
        assert f"stay stopped, the daily backup among them if listed: {running}" in done.stderr
    else:
        assert done.stdout.count(f"start {running}") == 1, done.stderr
        assert (f"were started again: {running}" in done.stderr) == (stops_at is not None), done.stderr


@pytest.mark.datastore_record
@pytest.mark.parametrize("mode, built", [("HOME", False), ("LEGACY_SPLIT", False), (None, False),
                                         ("unreadable", True), ("RECOVERY_REQUIRED", True)])
def test_the_program_to_ask_is_set_up_only_where_a_restore_could_be(tmp_path, wheel, mode, built):    # noqa: F811
    authority = tmp_path / "authority"
    authority.mkdir()
    _etc(tmp_path)
    if mode:
        (authority / dm.RECORD_NAME).write_text("x" if mode == "unreadable" else f"<mode>{mode}</mode>", encoding="utf-8")
    done = _moved_python(tmp_path, wheel, setup=False)    # a set-up that fails: going on proves that none was tried
    assert ("went-on" in done.stdout) != built, done.stderr


def test_the_folders_a_killed_run_left_are_removed(tmp_path):
    (tmp_path / ".asking.abc123" / "venv").mkdir(parents=True)
    done = _run('set -eu\ndie() { echo "$*" >&2; exit 1; }\nOPT="$1"; VENV="$1/venv"; AUTHORITY_DIR="$1/authority"\n'
                + _function("refuse_held_restore") + "refuse_held_restore\n", tmp_path)
    assert done.returncode == 0 and not list(tmp_path.glob(".asking.*")), done.stderr
