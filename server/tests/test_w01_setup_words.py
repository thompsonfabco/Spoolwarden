"""Small installer and wording mends that need no database."""
from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm, modules, pairing, report
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import cluster, conversion_preflight, conversion_recovery
from spoolwarden.enterprise.store.restore import situation

ROOT = Path(__file__).resolve().parents[2]  # the repository


def test_the_report_lists_versions_in_number_order(monkeypatch):
    devices = [{"version": "0.10.0"}, {"version": "0.9.0"}]  # two clients of one kind
    monkeypatch.setattr(pairing, "devices", lambda: devices)
    monkeypatch.setattr(pairing, "device_type", lambda d: "pc")
    assert report._devices_section() == ["pc: 2 (versions: 0.9.0, 0.10.0)"]


@pytest.mark.skipif(sys.platform == "win32", reason="runs a piece of install.sh")
def test_the_recorded_release_is_the_highest_of_the_folders(tmp_path):
    text = (ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    piece = text.split("# the installed release, kept outside the venv")[1].split("\nbegin_program_files")[0]
    piece = piece.split("\n", 1)[1]  # the rest of the comment's first line
    for version in ("0.9.0", "0.10.0"):
        (tmp_path / "venv/lib/python3.12/site-packages" / f"spoolwarden-{version}.dist-info").mkdir(parents=True)
    env = {"VENV": str(tmp_path / "venv"), "OPT": str(tmp_path), "PATH": "/usr/bin:/bin"}  # what the piece reads
    subprocess.run(["bash", "-euo", "pipefail", "-c", piece], env=env, check=True)
    assert (tmp_path / "installed-release").read_text() == "0.10.0\n"


def test_a_stopped_preset_build_is_not_a_failed_unit():
    unit = (ROOT / "install/systemd/filament-kit-build.service").read_text(encoding="utf-8")
    assert "\nSuccessExitStatus=SIGTERM\n" in unit


def test_leftover_rows_are_told_briefly_with_one_way_out(monkeypatch):
    tables = tuple(f"sw.t{n:02d}" for n in range(25))  # as many as the run that was seen
    db = SimpleNamespace(cutover_row=False, major=18, owner="o", expected_owner="o", encoding="UTF8",
                         collation="C.UTF-8", provider="c", missing_roles=(), schema=1, missing_tables=(),
                         leftovers=tables)
    refusals = list(conversion_preflight._database_refusals(SimpleNamespace(database=db, remote=False), 1, (18,)))
    found = next(r for r in refusals if r.code == "leftovers")
    assert found.message == "Rows from an earlier conversion are still in: sw.t00, sw.t01, sw.t02 and 22 more tables."
    assert found.action.startswith("Take them out with `sudo spoolwarden datastore migrate --abandon`")

    monkeypatch.setattr(dm, "read_mode", lambda: SimpleNamespace(mode=dm.LEGACY_SPLIT))
    monkeypatch.setattr(conversion_preflight, "check", lambda live: SimpleNamespace(refusals=(found,)))
    with pytest.raises(Exception) as told:
        conversion_recovery.start(object(), accept=lambda report: True)
    assert told.value.says_next  # so --resume is not offered beside it
