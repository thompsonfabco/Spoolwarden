"""Check separately collected, real disposable-guest results. No simulated fallback."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

import pytest

# One result from each independent Linux guest. The script checks each operation before reporting.
_EXPECTED = {
    "toggle": "LEGACY_SPLIT", "bound-off": "ENTERPRISE_PG",
    "fresh": "HOME", "update-home": "HOME", "update-legacy": "LEGACY_SPLIT", "update-off": "LEGACY_SPLIT",
    "boot-missing": "HOME", "boot-unreadable": "RECOVERY_REQUIRED", "boot-failed": "RECOVERY_REQUIRED",
}
pytestmark = pytest.mark.skipif(os.name != "posix", reason="systemd lifecycle evidence")  # Linux only.


@pytest.fixture(scope="module")
def evidence():
    folder = Path(os.environ["AT02_GUEST_RESULTS"]).resolve(strict=True)
    revision = os.environ["AT02_REVISION"]
    assert re.fullmatch("[0-9a-f]{40}", revision)
    rows = {}
    for name, mode in _EXPECTED.items():
        path = folder / (name + ".json")
        assert not path.is_symlink() and path.stat().st_size < 65536
        row = json.loads(path.read_text(encoding="utf-8"))
        assert row["revision"] == revision and row["case"] == name and row["mode"] == mode
        assert re.fullmatch(r"swt-[a-z0-9-]+", row["guest"])
        assert re.fullmatch(r"[a-f0-9-]{36}", row["boot"])
        if name != "bound-off":
            writers = set(row["expected_writers"])
            assert {"filament-kit.service", "filament-kit-inventory.service"} <= writers
            assert writers <= row["before_start"].keys()
            for samples in row["before_start"].values():
                assert isinstance(samples, list) and set(samples) == {mode}
        rows[name] = row
    for key in ("guest", "boot"):
        assert len({r[key] for r in rows.values()}) == len(rows), f"reused {key} across cases"
    return rows


def test_at02_7b_and_16(evidence):
    assert evidence["toggle"]["network_login"] is False
    assert evidence["bound-off"]["disable_refused"] is True


@pytest.mark.parametrize("case", ["boot-missing", "boot-unreadable", "boot-failed"])
def test_at02_15(evidence, case):
    row = evidence[case]
    assert row["oneshot_started"] > 0
    assert row["oneshot_result"] == ("exit-code" if case == "boot-failed" else "success")
    assert row["socket_active"] and row["units"] > 0 and row["before"] != row["boot"]


@pytest.mark.parametrize("case", ["fresh", "update-home", "update-legacy", "update-off"])
def test_at02_17(evidence, case):
    assert evidence[case]["published"] is True
    if case == "update-off":
        assert evidence[case]["setup_saved"] is True
