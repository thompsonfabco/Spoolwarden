"""RTA-X0054: the Enterprise database upkeep timer fires again when Enterprise is switched on later in a boot (it also
counts from its own start, not only from boot and from the service's last run)."""
from __future__ import annotations

import configparser
from pathlib import Path

from spoolwarden import modules

SYSTEMD = Path(__file__).resolve().parents[2] / "install" / "systemd"     # where the shipped unit files are


def test_x0054_the_db_upkeep_timer_counts_from_its_own_start_too():
    timer = next(u for u in modules.MODULES["enterprise"].units if "db-maint" in u)
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read_string((SYSTEMD / timer).read_text(encoding="utf-8"))
    t = cp["Timer"]
    assert t.get("OnActiveSec") == "5min"
    assert t["OnUnitActiveSec"] == "15min" and t["OnBootSec"] == "5min"
