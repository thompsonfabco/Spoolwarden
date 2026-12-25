"""An earlier build held a Hub with Enterprise off because its database was not asked: this release's installer goes past
that one refusal (D936), and the held words name how to start a database that is meant to run."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from spoolwarden import datastore_mode as dm, safe_fs
from spoolwarden.enterprise.store import cluster, conninfo
from spoolwarden.enterprise.store.restore import command, situation

_ROOT = Path(__file__).resolve().parents[2]    # the repository
_HELD = "A restore of the database is not finished."    # what the installed, earlier program answers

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


def _install(tmp_path: Path, wheel: Path) -> subprocess.CompletedProcess:
    """install.sh's own refusal, with an installed program that refuses and otherwise is this Python."""
    text = (_ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    blocks = [re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.M | re.S).group(0)
              for name in ("held_for_an_unasked_database", "refuse_held_restore")]
    program = tmp_path / "venv" / "bin" / "python"
    program.parent.mkdir(parents=True, exist_ok=True)
    program.write_text(f'#!/bin/sh\ncase "$*" in *restore_held_text*) echo "{_HELD}"; exit 0;; esac\n'
                       f'exec "{sys.executable}" "$@"\n', encoding="utf-8")
    program.chmod(0o755)
    code = ('set -eu\nAUTHORITY_DIR="$1"; VENV="$2"; WHEEL="$3"\n'
            'die() { printf "error: %s\\n" "$*" >&2; exit 1; }\n' + "".join(blocks)
            + "refuse_held_restore\necho went-on\n")
    return subprocess.run([shutil.which("bash"), "-c", code, "bash", str(tmp_path / "authority"),
                           str(tmp_path / "venv"), str(wheel)], capture_output=True, text=True, timeout=60, check=False,
                          env=os.environ | {"SPOOLWARDEN_ETC": str(tmp_path / "etc")})


@pytest.mark.parametrize("case", ["the hold", "journal", "restore files", "mark", "another reason", "enterprise on",
                                  "moved", "no modules", "damaged settings", "no settings", "damaged record"])
def test_the_installer_goes_past_that_one_hold_only(tmp_path, wheel, case):
    authority, etc = tmp_path / "authority", tmp_path / "etc"
    authority.mkdir()
    etc.mkdir()
    _record(authority, **{"mark": {"earlier_mode": dm.LEGACY_SPLIT},
                          "another reason": {"reason": "cutover_row"}}.get(case, {}))
    settings = {"enterprise on": '{"modules": {"enterprise": true}}', "no modules": '{"web": {}}',
                "no settings": ""}.get(case, '{"modules": {"enterprise": false}}')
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
    done = _install(tmp_path, wheel)
    if case == "the hold":
        assert done.returncode == 0 and "went-on" in done.stdout, done.stderr
    else:
        assert done.returncode == 1 and "went-on" not in done.stdout and _HELD in done.stderr, done.stderr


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
