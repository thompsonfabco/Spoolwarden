"""`uninstall.sh`: the setup helper's socket file and its run folder go with the units; nothing of anyone else's does."""
from __future__ import annotations

import socket
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import hostlayout

UNINSTALL = Path(__file__).resolve().parents[2] / "install/uninstall.sh"    # the script under test
SOCKET = Path(hostlayout.SETUP_SOCKET_PATH).name                            # the name systemd gives the helper's socket


def block() -> str:
    """The part of the script that removes the run folder, as it is."""
    text = UNINSTALL.read_text(encoding="utf-8")
    return text[text.index("# BEGIN run-folder removal"):text.index("# END run-folder removal")]


@pytest.fixture
def run_folder(tmp_path, monkeypatch):
    """The helper's run folder with the socket file that systemd leaves behind when its unit stops."""
    if sys.platform == "win32":
        pytest.skip("Windows: bash scripts and socket files are tested on Linux")
    folder = tmp_path / "run"
    folder.mkdir()
    monkeypatch.chdir(folder)                   # the path of a socket may hold 107 characters only
    with socket.socket(socket.AF_UNIX) as helper:
        helper.bind(SOCKET)
    return folder


def remove(folder: Path) -> None:
    subprocess.run(["bash", "-euo", "pipefail", "-c", block()], env={"PATH": "/usr/bin:/bin", "SETUP_RUN_DIR": str(folder)},
                   cwd="/", check=True, capture_output=True)


def test_the_block_names_the_installed_folder_and_runs_after_the_units_stopped():
    text = UNINSTALL.read_text(encoding="utf-8")
    assert f"SETUP_RUN_DIR=${{SETUP_RUN_DIR:-{hostlayout.SETUP_RUN_DIR}}}" in text and f'"$SETUP_RUN_DIR/{SOCKET}"' in block()
    assert hostlayout.SETUP_TMPFILES == f"/etc/tmpfiles.d/{Path(hostlayout.SETUP_RUN_DIR).name}.conf"    # its rule has its name
    assert 'rm -f "$TMPFILES_DIR/${SETUP_RUN_DIR##*/}.conf"' in text
    assert text.index('systemctl disable --now "$u"') < text.index(block()) < text.index('if [ "$PURGE" -eq 1 ]; then\n    rm -rf')


@pytest.mark.parametrize("log", [False, True], ids=["socket", "socket and job log"])
def test_the_socket_file_and_the_folder_go(run_folder, log):
    if log:
        (run_folder / "job.log").write_text("done\n")
    for _ in range(2):                          # the second time there is nothing left to do
        remove(run_folder)
        assert not run_folder.exists()


@pytest.mark.parametrize("name", ["notes", SOCKET, "job.log"])
def test_what_is_not_the_helpers_stays(run_folder, name):
    """Another file, and a link that has the name of one of the helper's files."""
    if name != "notes":
        (run_folder / name).unlink(missing_ok=True)
        (run_folder / name).symlink_to(run_folder.parent / "outside")
    (run_folder.parent / "outside").write_text("x\n")
    if name == "notes":
        (run_folder / name).write_text("x\n")
    remove(run_folder)
    assert [p.name for p in run_folder.iterdir()] == [name]
    assert (run_folder.parent / "outside").read_text() == "x\n"


def test_a_linked_run_folder_is_not_followed(run_folder):
    link = run_folder.parent / "link"
    link.symlink_to(run_folder)
    remove(link)
    assert link.is_symlink() and (run_folder / SOCKET).is_socket()


def test_purge_takes_a_conversions_copies_and_a_plain_uninstall_names_them():
    text = UNINSTALL.read_text(encoding="utf-8")
    assert "    rm -rf /var/lib/spoolwarden-conversion\n" in text
    assert "may hold secrets: /var/lib/spoolwarden-conversion" in text

