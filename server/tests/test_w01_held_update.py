"""An earlier build held a Hub with Enterprise off because its database was not asked: this release's installer goes past
that one refusal (D936) when it can end the hold, and the held words name how to start a database that is meant to run.
A cut install is repaired by the same command."""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from spoolwarden import config, datastore_mode as dm, safe_fs
from spoolwarden.enterprise.store import cluster, conninfo
from spoolwarden.enterprise.store.restore import command, marks, situation
from test_w01_hold_ends import _database, _no_row
from test_w01_t08_3_pg import hub    # noqa: F401 - the fixture

_ROOT = Path(__file__).resolve().parents[2]    # the repository
_HELD = "A restore of the database is not finished."    # what the installed, earlier program answers
# a database.xml whose server does not answer, as a cluster that is stopped
_STOPPED = '<enterprise-database><server mode="local" port="1"/></enterprise-database>'
# The child of the installer reads this first: the tests are not root, so no account is taken for the superuser question
_AS_THIS_ACCOUNT = ("import contextlib; from spoolwarden.enterprise.store.restore import command; "
                    "command._as_superuser_account = contextlib.nullcontext\n    ")

# needs the safe file calls that install.sh relies on
pytestmark = pytest.mark.skipif(not safe_fs.supported(), reason="install.sh runs on a Linux Hub only")


@pytest.fixture(scope="module")
def wheel(tmp_path_factory) -> Path:
    """This release's program as a zip, which is how the installer reads its wheel."""
    path = tmp_path_factory.mktemp("wheel") / "spoolwarden-0-py3-none-any.whl"
    server = _ROOT / "server"
    with zipfile.ZipFile(path, "w") as z:
        for file in (server / "spoolwarden").rglob("*"):
            if file.is_file() and "__pycache__" not in file.parts:
                z.write(file, file.relative_to(server).as_posix())
    return path


def _record(folder: Path, **fields) -> None:
    fields = {"reason": dm.RESTORE_INTERRUPTED} | fields
    dm.write_record(dm.transition(None, dm.RECOVERY_REQUIRED, **fields), folder / dm.RECORD_NAME)


def _install(tmp_path: Path, wheel: Path, *, answers: bool = True, driver: bool = True, python: bool = True,
             authority: Path | None = None, etc: Path | None = None) -> subprocess.CompletedProcess:
    """install.sh's own refusal. The installed program refuses and otherwise is this Python; without `answers` it is
    missing (only the venv's Python is left), without `driver` psycopg is not there, without `python` no venv is."""
    text = (_ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    blocks = [re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.M | re.S).group(0)
              for name in ("held_for_an_unasked_database", "refuse_held_restore")]
    program = tmp_path / "venv" / "bin" / "python"
    program.parent.mkdir(parents=True, exist_ok=True)
    child = tmp_path / "child.py"    # runs the installer's `-I -c` code, changed as the case says
    child.write_text("import sys\n" + ("" if driver else "sys.modules['psycopg'] = None\n")
                     + "code, sys.argv = sys.argv[3], ['-c', *sys.argv[4:]]\n"
                     + f"exec(code.replace('record = dm.', {_AS_THIS_ACCOUNT!r} + 'record = dm.'))\n", encoding="utf-8")
    said = f'echo "{_HELD}"; exit 0' if answers else "exit 1"
    program.write_text(f'#!/bin/sh\ncase "$*" in *restore_held_text*) {said};; esac\n'
                       + (f'exec "{sys.executable}" -I "{child}" "$@"\n' if answers else "exit 1\n"), encoding="utf-8")
    program.chmod(0o755 if python else 0o644)
    code = ('set -eu\nAUTHORITY_DIR="$1"; VENV="$2"; WHEEL="$3"; OPT="$4"\n'
            'die() { printf "error: %s\\n" "$*" >&2; exit 1; }\n' + "".join(blocks)
            + "refuse_held_restore\necho went-on\n")
    return subprocess.run([shutil.which("bash"), "-c", code, "bash", str(authority or tmp_path / "authority"),
                           str(tmp_path / "venv"), str(wheel), str(tmp_path / "opt")], capture_output=True, text=True,
                          timeout=60, check=False, env=os.environ | {"SPOOLWARDEN_ETC": str(etc or tmp_path / "etc")})


def _went_on(done: subprocess.CompletedProcess) -> None:
    assert done.returncode == 0 and "went-on" in done.stdout, done.stderr


def _refused(done: subprocess.CompletedProcess, words: str = _HELD) -> None:
    assert done.returncode == 1 and "went-on" not in done.stdout and words in done.stderr, done.stderr


@pytest.mark.parametrize("case", ["the hold", "journal", "restore files", "mark", "another reason", "enterprise on",
                                  "moved", "no modules", "damaged settings", "no settings", "damaged record",
                                  "no database.xml", "no driver", "cut before the driver"])
def test_the_installer_goes_past_that_one_hold_only(tmp_path, wheel, case):
    authority, etc = tmp_path / "authority", tmp_path / "etc"
    authority.mkdir()
    etc.mkdir()
    _record(authority, **{"mark": {"earlier_mode": dm.LEGACY_SPLIT},
                          "another reason": {"reason": "cutover_row"}}.get(case, {}))
    settings = {"enterprise on": '{"modules": {"enterprise": true}}', "no modules": '{"web": {}}',
                "no settings": ""}.get(case, '{"modules": {"enterprise": false}}')
    if case != "no database.xml":
        (etc / "enterprise").mkdir()
        (etc / "enterprise" / "database.xml").write_text(_STOPPED, encoding="utf-8")
    if settings:
        (etc / "config.json").write_text(settings, encoding="utf-8")
    if case == "damaged settings":
        (etc / "config.xml").write_text("<config", encoding="utf-8")
    elif case == "damaged record":
        (authority / dm.RECORD_NAME).write_text("<datastore-mode", encoding="utf-8")
    elif case == "moved":
        (etc / ".settings-in-database").write_text("", encoding="utf-8")
    elif case == "journal":
        (authority / "restore-journal.xml").write_text("x", encoding="utf-8")
    elif case == "restore files":
        (authority / "restore-files").mkdir()
    if case == "cut before the driver":
        (tmp_path / "opt").mkdir()
        (tmp_path / "opt" / "installing-release").write_text("0.9.0\n", encoding="utf-8")
    done = _install(tmp_path, wheel, driver=case not in ("no driver", "cut before the driver"))
    if case in ("the hold", "cut before the driver"):
        _went_on(done)
    else:
        _refused(done)


@pytest.mark.datastore_record    # the epg fixture binds a record of its own
@pytest.mark.parametrize("driver", [True, False])
@pytest.mark.parametrize("evidence", ["clean", "scratch mark", "kept copy"])
def test_the_installer_asks_a_database_that_runs(hub, tmp_path, wheel, evidence, driver):    # noqa: F811
    _no_row(hub)
    dm.record_path().unlink()
    _record(dm.record_path().parent)
    etc = config.paths().etc
    cfg = config.load()
    cfg["modules"] = {"inventory": True, "enterprise": False}
    config.save(cfg)
    (etc / config.SPLIT_MARKER).unlink(missing_ok=True)
    there = {"clean": contextlib.nullcontext(),
             "scratch mark": _database(hub, "_restore", marks.Mark("r1", marks.SCRATCH, marks.NEW)),
             "kept copy": _database(hub, "_before_restore", marks.Mark("r1", marks.KEPT, marks.DONE))}[evidence]
    with there:
        done = _install(tmp_path, wheel, driver=driver, authority=dm.record_path().parent, etc=etc)
    if evidence == "clean" and driver:
        _went_on(done)
    else:
        _refused(done)


@pytest.mark.parametrize("python", [True, False])
@pytest.mark.parametrize("mode", [dm.RECOVERY_REQUIRED, dm.ENTERPRISE_PG])
@pytest.mark.parametrize("cut", ["installing", "not installing", "journal", "restore files"])
def test_a_cut_install_is_repaired_and_no_other_missing_program(tmp_path, wheel, cut, mode, python):
    authority = tmp_path / "authority"
    authority.mkdir()
    (tmp_path / "opt").mkdir()
    if mode == dm.RECOVERY_REQUIRED:
        _record(authority)
    else:
        (authority / dm.RECORD_NAME).write_text(f"<datastore-mode><mode>{mode}</mode></datastore-mode>", encoding="utf-8")
    if cut != "not installing":
        (tmp_path / "opt" / "installing-release").write_text("0.9.0\n", encoding="utf-8")
    if cut == "journal":
        (authority / "restore-journal.xml").write_text("x", encoding="utf-8")
    elif cut == "restore files":
        (authority / "restore-files").mkdir()
    done = _install(tmp_path, wheel, answers=False, python=python)
    # without a venv nothing shows that a sound PostgreSQL Hub is held: it goes on, as before
    if cut == "installing" or not python and mode == dm.ENTERPRISE_PG and cut == "not installing":
        _went_on(done)
    else:
        _refused(done, "It cannot be told")


@pytest.mark.parametrize("unasked", [True, False])
def test_a_held_hub_gets_its_driver_before_check_start_and_no_cluster(tmp_path, unasked):
    text = (_ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    block = text[text.index("# BEGIN database driver"):text.index("# END database driver")]
    program = tmp_path / "venv" / "bin" / "python"    # answers the mode and the hold, then stands in for pip
    program.parent.mkdir(parents=True)
    program.write_text(f'#!/bin/sh\ncase "$3" in *unasked_hold*) exit {int(not unasked)};; '
                       f'*driver_missing*) exit 1;; *read_mode*) echo {dm.RECOVERY_REQUIRED};; *) echo driver >> "{tmp_path}/did";; esac\n',
                       encoding="utf-8")
    program.chmod(0o755)
    cluster_folder = tmp_path / "pgetc" / "16" / "spoolwarden"
    cluster_folder.mkdir(parents=True)
    (cluster_folder / cluster.MARKER_NAME).touch()
    code = ('set -eu\ndie() { echo "$*" >&2; exit 1; }\nAGAIN=again; VENV="$1"; PG_ETC="$2"\n'
            f'systemctl() {{ echo cluster >> "{tmp_path}/did"; }}\n' + block)
    done = subprocess.run([shutil.which("bash"), "-c", code, "bash", str(tmp_path / "venv"), str(tmp_path / "pgetc")],
                          capture_output=True, text=True, timeout=60, check=False)
    did = tmp_path / "did"
    assert done.returncode == 0, done.stderr
    assert (did.read_text().split() if did.exists() else []) == (["driver"] if unasked else [])


def test_the_installer_ends_the_hold_with_the_new_program():
    text = (_ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    ends = '[ "$DB_MODE" != RECOVERY_REQUIRED ] || "$VENV/bin/spoolwarden" datastore check-start\n'
    assert text.index("# END database driver") < text.index(ends) < text.index("datastore establish ||")


@pytest.mark.datastore_record    # record_path is this test's own
@pytest.mark.parametrize("mode, unasked", [("local", True), ("local", False), ("remote", True)])
def test_the_held_words_name_how_to_start_the_database(tmp_path, monkeypatch, mode, unasked):
    def away(*_a, **_k):
        raise OSError("no answer")

    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / dm.RECORD_NAME)
    _record(tmp_path, **({} if unasked else {"earlier_mode": dm.LEGACY_SPLIT}))
    monkeypatch.setattr(conninfo, "load_config",
                        lambda *_a: conninfo.DatabaseConfig(mode=mode, dbname="x", port=5433, roles={}, major=16))
    monkeypatch.setattr(situation.helper_client, "root_process", lambda: True)
    monkeypatch.setattr(command, "connect", away)
    dm.forget_cache()
    said = situation.advice()
    start = f"`sudo systemctl start {cluster.cluster_unit(16)}`). Then run `sudo spoolwarden datastore revalidate`"
    assert "PostgreSQL does not answer" in said
    assert said.endswith(start) if mode == "local" and unasked else "systemctl" not in said, said
