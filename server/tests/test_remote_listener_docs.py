"""The documented remote Moonraker listener (EXTENSIBILITY_FRAMEWORKS): the commands, run against the installed
inventory unit and the drop-ins an ENTERPRISE_PG Hub writes for it, make a unit that holds the database access."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from spoolwarden import hostlayout
from spoolwarden.apply import systemd_units

REPO_ROOT = Path(__file__).resolve().parents[2]     # the checkout the doc and the unit are read from


@pytest.mark.skipif(os.name != "posix", reason="the documented commands are a shell script")
def test_the_documented_commands_give_the_remote_listener_the_units_database_access(tmp_path):
    doc = (REPO_ROOT / "docs" / "architecture" / "EXTENSIBILITY_FRAMEWORKS.md").read_text(encoding="utf-8")
    script = doc.split("```sh\n# remote-listener-unit\n", 1)[1].split("\n```", 1)[0]
    units, stubs = tmp_path / "units", tmp_path / "bin"
    base = units / hostlayout.INVENTORY_UNIT
    (units / f"{base.name}.d").mkdir(parents=True)
    stubs.mkdir()
    base.write_text((REPO_ROOT / "install" / "systemd" / base.name).read_text(encoding="utf-8"), encoding="utf-8")
    dropin = systemd_units.inventory_db_dropin_text(local=True, source_exists=lambda src: True)
    (units / f"{base.name}.d" / "40-enterprise-db.conf").write_text(dropin, encoding="utf-8")
    (stubs / "systemctl").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (stubs / "systemctl").chmod(0o755)
    assert "units=/etc/systemd/system\n" in script
    subprocess.run(["sh", "-eu", "-c", script.replace("units=/etc/systemd/system\n", f"units={units}\n")], check=True,
                   env={**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"})
    remote = units / "spoolwarden-inventory-remote.service"
    text = doc.split("list every printer host", 1)[1].split("\n", 1)[0]
    assert "`localhost`" in text and "database host" in text
    assert "User=spoolwarden-inventory" in remote.read_text(encoding="utf-8")
    assert "Before=" not in remote.read_text(encoding="utf-8")
    assert (units / f"{remote.name}.d" / "40-enterprise-db.conf").read_text(encoding="utf-8") == dropin
    assert "SupplementaryGroups=spoolwarden-db" in dropin and "LoadCredential" in dropin
    assert "--moonraker-bind" in (units / f"{remote.name}.d" / "90-remote.conf").read_text(encoding="utf-8")
