"""RTA-X0298: the web unit hides the Hub's processes on systemd older than 257 too (PrivatePIDs is 257+, Ubuntu 24.04
has 255): ProtectProc=invisible (systemd 247+) keeps /proc/<server pid> out of its sight."""
from __future__ import annotations

import configparser
from pathlib import Path

from spoolwarden import hostlayout

SYSTEMD = Path(__file__).resolve().parents[2] / "install" / "systemd"     # where the shipped unit files are


def test_x0298_the_web_unit_hides_other_processes_without_privatepids():
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read_string((SYSTEMD / hostlayout.WEB_UNIT).read_text(encoding="utf-8"))
    s = cp["Service"]
    assert s.get("ProtectProc") == "invisible"
    assert s["PrivatePIDs"] == "yes"       # still asked for where systemd has it
