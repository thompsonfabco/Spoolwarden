"""Program faults the guide walk found: get.sh after `uninstall`, words for a user without sudo, the purge refusal,
a move's closing lines, and three small wordings."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import address_cli, cli, config, datastore_mode as dm, getting_started, pairing
from spoolwarden.cli import context
from spoolwarden.enterprise.store import purge_proof
from spoolwarden.setup_console import inventory_state
from spoolwarden.web.slots import CLI_DEVICE, DEVICE_NAME, INTAKE_DEVICE

ROOT = Path(__file__).resolve().parents[2]  # the repository
POSIX = pytest.mark.skipif(sys.platform == "win32", reason="runs the shell scripts with a stand-in program")  # posix only


@pytest.fixture(autouse=True)
def hub(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    return tmp_path


# ---------------------------------------------------------------- an install after `uninstall`

def _function(script: str, pattern: str) -> str:
    return re.search(pattern, (ROOT / script).read_text(encoding="utf-8"), re.S | re.M).group(0)


def _kept_by_uninstall(top: Path, *, mode="ENTERPRISE_PG", answer="1.2.0", purge=0, whole=True,
                       before="", said: list | None = None) -> Path:
    """Run uninstall.sh's own block over a stand-in program; the record kept beside the mode record."""
    authority, program = top / "authority", top / "program"
    (program / "venv" / "bin").mkdir(parents=True, exist_ok=True)
    authority.mkdir(exist_ok=True)
    (authority / "datastore-mode.xml").write_text(f"<datastore-mode><mode>{mode}</mode></datastore-mode>\n")
    python = program / "venv" / "bin" / "python"
    python.write_text(f"#!/bin/sh\necho {answer}\n" if answer else "#!/bin/sh\nexit 1\n")
    python.chmod(0o755)
    (program / ".fk-installed").unlink(missing_ok=True)
    if whole:
        (program / ".fk-installed").write_text("")
    block = _function("install/uninstall.sh", r"^# BEGIN oldest release\n.*?^# END oldest release\n")
    script = (f'set -euo pipefail\nPURGE={purge}\nFK_OPT="{program}"\nFK_VENV="{program}/venv"\n'
              f'MODE_RECORD="{authority}/datastore-mode.xml"\n{before}{block}')
    done = subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True)
    if said is not None:
        said.append(done.stderr)
    return authority / "oldest-release"


def _get_sh(top: Path, version: str) -> subprocess.CompletedProcess:
    """get.sh's own check, after the program folder is gone."""
    shutil.rmtree(top / "program", ignore_errors=True)
    function = _function("get.sh", r"^sw_refuse_older\(\) \{\n.*?^\}\n")
    script = (f'SW_AUTHORITY_DIR="{top}/authority"\nSW_PROGRAM_VENV="{top}/program/venv"\n{function}'
              f"sw_refuse_older {version}\n")
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


@POSIX
def test_after_uninstall_get_sh_installs_a_release_the_database_allows_and_refuses_an_older_one(tmp_path):
    assert _kept_by_uninstall(tmp_path).read_text().strip() == "1.2.0"

    done = _get_sh(tmp_path, "1.2.0")
    assert (done.returncode, done.stderr) == (0, "")
    refused = _get_sh(tmp_path, "1.1.0")
    assert refused.returncode == 1 and "older than 1.2.0" in refused.stderr


@POSIX
def test_a_database_that_did_not_answer_leaves_no_record_and_get_sh_does_not_guess(tmp_path):
    kept = _kept_by_uninstall(tmp_path)
    assert _kept_by_uninstall(tmp_path, answer="") == kept and not kept.exists()      # no older answer is left standing

    refused = _get_sh(tmp_path, "9.9.9")
    assert refused.returncode == 1 and "cannot read the oldest release" in refused.stderr


@POSIX
def test_a_half_installed_program_keeps_what_the_install_wrote_down(tmp_path):
    (tmp_path / "program").mkdir()
    (tmp_path / "program" / "oldest-release").write_text("1.3.0\n")
    assert _kept_by_uninstall(tmp_path, answer="", whole=False).read_text().strip() == "1.3.0"


@POSIX
@pytest.mark.parametrize("options", [{"mode": "HOME"}, {"purge": 1}])
def test_a_files_hub_and_a_purge_keep_no_record(tmp_path, options):
    assert not _kept_by_uninstall(tmp_path, **options).exists()


@POSIX
def test_uninstalls_last_words_name_the_one_line_install_first(tmp_path):
    record = tmp_path / "datastore-mode.xml"
    record.write_text("x\n")
    block = _function("install/uninstall.sh", r'^    if \[ -e "\$\{MODE_RECORD:-\}" \]; then\n.*?^    fi\n')
    said = subprocess.run(["bash", "-c", f'MODE_RECORD="{record}"\nNEEDS_PROOF=1\n{block}'], check=True,
                          capture_output=True, text=True).stdout
    assert config.GET_COMMAND in said and "if you have the release file, sudo ./install.sh" in said
    assert said.index(config.GET_COMMAND) < said.index("./install.sh") and str(record) in said


# ---------------------------------------------------------------- without sudo

def _unreadable_hub(monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD")
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    (config.paths().etc / "config.json").write_text("{}", encoding="utf-8")
    real = os.access
    monkeypatch.setattr(os, "access", lambda path, mode, **kw: False if Path(path).name.startswith("config.")
                        else real(path, mode, **kw))


@pytest.mark.parametrize("argv", [["status"], ["spools"], ["devices"], ["locations"], ["backup", "list"],
                                  ["printer", "list"], ["features"], ["add"]])
def test_a_command_that_reads_the_hubs_data_says_to_put_sudo_before_it(monkeypatch, capsys, argv):
    _unreadable_hub(monkeypatch)
    assert cli.main(argv) == 3
    said = "".join(capsys.readouterr())
    assert "Put `sudo` before it" in said and f"sudo spoolwarden {' '.join(argv)}" in said
    assert "not running" not in said and "restore" not in said


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT, dm.ENTERPRISE_PG, dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_the_alert_list_works_without_sudo_only_while_the_data_is_in_files(monkeypatch, capsys, mode):
    _unreadable_hub(monkeypatch)
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(mode, record=None))
    if mode in (dm.HOME, dm.LEGACY_SPLIT):
        assert cli.main(["alerts"]) == 0
    else:
        assert cli.main(["alerts"]) == 3
        said = "".join(capsys.readouterr())
        assert "sudo spoolwarden alerts" in said and "restore" not in said


@POSIX
def test_a_full_disk_at_the_kept_answer_does_not_end_the_uninstall(tmp_path):
    said: list = []
    full = 'printf() { echo "No space left on device" >&2; return 1; }\n'
    assert not _kept_by_uninstall(tmp_path, before=full, said=said).exists()      # the block ran to its end: rc 0
    assert "could not be noted" in said[0]


def test_a_user_who_reads_the_settings_is_not_stopped(monkeypatch):
    assert context._hub_unreadable() is False                       # no settings at all: a station, a test
    (config.paths().etc / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.delenv("FK_NO_SYSTEMD")
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    assert context._hub_unreadable() is False


def test_the_first_run_command_names_sudo(monkeypatch):
    monkeypatch.setattr(getting_started, "_spools", lambda cfg: False)
    commands = [o["command"] for o in getting_started.first_run({})["options"]]
    assert commands and all(c.startswith("sudo {command} ") for c in commands), (commands, address_cli.COMMAND)


# ---------------------------------------------------------------- the purge refusal, a move's end, small wordings

def test_the_purge_refusal_names_the_command_a_get_sh_user_has():
    assert "uninstall.sh" not in purge_proof.WAY_ON and "\\" not in purge_proof.WAY_ON
    last = purge_proof.WAY_ON.splitlines()[-1]        # the wrapper repeats it: "The removal stopped: <last>."
    assert not last.strip().startswith("sudo ") and last == "A purge needs one of these two proofs."
    assert "sudo spoolwarden uninstall --purge --backup /root/FILE --backup-password-file " in purge_proof.WAY_ON
    assert "./uninstall.sh --purge " not in Path(purge_proof.__file__).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["failed_usage", "open_usage"])
def test_an_inventory_that_does_not_answer_yet_is_no_warning(monkeypatch, caplog, name):
    def read(error):
        def fail():
            raise RuntimeError(error)
        monkeypatch.setattr(inventory_state.inventory_migration, name, fail)
        return getattr(inventory_state, name)()

    with caplog.at_level(logging.WARNING):
        assert read("spoolman_unreachable") == []
        assert not caplog.records
        assert read("something else") == []
    assert "usage not read: something else" in caplog.text


def test_status_counts_the_owners_devices_only(monkeypatch, capsys):
    rows = [{"id": str(i), "name": name} for i, name in enumerate((CLI_DEVICE, DEVICE_NAME, INTAKE_DEVICE, "my phone"))]
    monkeypatch.setattr(pairing, "devices", lambda **kw: rows)
    cli.main(["status"])
    assert re.search(r"paired devices: 1\b", capsys.readouterr().out)


def test_the_code_window_does_not_name_a_menu_button_as_the_change():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    source = (ROOT / "server/spoolwarden/setup_static/setup_core.js").read_text(encoding="utf-8")
    asked = re.search(r"^export function asked\(\) \{\n.*?^\}\n", source, re.S | re.M).group(0).removeprefix("export ")
    program = asked + """
const button = (attrs) => ({ textContent: "More actions for spools", _kept: null,
  matches: (selector) => !(selector.includes(":not([aria-haspopup])") && attrs.popup) });
const say = (popup) => { globalThis.document = { activeElement: button({ popup }) }; return asked(); };
console.log(JSON.stringify([say(true), say(false)]));
"""
    done = subprocess.run([node, "-e", program], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == '[null,"more actions for spools"]'
