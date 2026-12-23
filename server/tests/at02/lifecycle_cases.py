"""Check separately collected, real disposable-guest results. No simulated fallback.

The lab's own values come from the environment, without defaults: AT02_GUEST_PREFIX and AT02_LAN_PROBE must be the
guest_prefix and lan_probe that the controller gave to tools/at02/lifecycle_guest.py. AT02_GUEST_RESULTS is the folder of
results and AT02_REVISION the full tested Git id."""
from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re

import pytest

from spoolwarden import hostlayout

# One result from each independent Linux guest. The script checks each operation before reporting.
_EXPECTED = {
    "toggle": "LEGACY_SPLIT", "bound-off": "ENTERPRISE_PG",
    "fresh": "HOME", "update-home": "HOME", "update-legacy": "LEGACY_SPLIT", "update-off": "LEGACY_SPLIT",
    "boot-missing": "HOME", "boot-unreadable": "RECOVERY_REQUIRED", "boot-failed": "RECOVERY_REQUIRED",
}
pytestmark = pytest.mark.skipif(os.name != "posix", reason="systemd lifecycle evidence")  # Linux only.


def lab_values():
    """The guest name prefix and the probed LAN address of this lab. A missing or too wide value fails, it never matches."""
    prefix, probe = (os.environ.get(key, "") for key in ("AT02_GUEST_PREFIX", "AT02_LAN_PROBE"))
    if not re.fullmatch("[a-z][a-z0-9-]*-", prefix):
        pytest.fail("set AT02_GUEST_PREFIX to the start of this lab's guest names, with a hyphen at its end")
    try:
        address = ipaddress.IPv4Address(probe)
    except ValueError:
        address = None
    if address is None or not address.is_private or address.is_loopback or address.is_unspecified:
        pytest.fail("set AT02_LAN_PROBE to the private LAN address that the guests must not reach")
    return prefix, probe


@pytest.fixture(scope="module")
def evidence():
    prefix, lan_probe = lab_values()
    folder = Path(os.environ["AT02_GUEST_RESULTS"]).resolve(strict=True)
    revision = os.environ["AT02_REVISION"]
    assert re.fullmatch("[0-9a-f]{40}", revision)
    rows = {}
    for name, mode in _EXPECTED.items():
        path = folder / (name + ".json")
        assert not path.is_symlink() and path.stat().st_size < 65536
        row = json.loads(path.read_text(encoding="utf-8"))
        assert row["revision"] == revision and row["case"] == name and row["mode"] == mode
        assert re.fullmatch(re.escape(prefix) + "[a-z0-9-]+", row["guest"])
        assert re.fullmatch(r"[a-f0-9-]{36}", row["boot"])
        firewall = row["firewall"]
        assert firewall["guest"] == row["guest"] and firewall["method"] in ("bootcmd", "w01")
        assert firewall["active"] is True and firewall["lan_denied"] is True
        assert firewall["verified_before_install"] is True
        assert re.fullmatch("[0-9a-f]{64}", firewall["rules_sha256"])
        assert re.fullmatch("[a-f0-9-]{36}", firewall["boot"])
        assert firewall["boot"] == (row["before"] if name.startswith("boot-") else row["boot"])
        probe = firewall["guest_probe"]
        assert probe["target"] == lan_probe and probe["port"] == 443
        assert type(probe["errno"]) is int and 1 <= probe["errno"] <= 65535
        assert type(probe["handle"]) is int and probe["handle"] > 0
        assert type(probe["before"]) is int and type(probe["after"]) is int
        assert 0 <= probe["before"] < probe["after"]
        for key in ("ruleset_before", "ruleset_after"):
            assert isinstance(probe[key], str) and probe[key].strip()
        if name != "bound-off":
            writers = set(row["expected_writers"])
            assert {hostlayout.HUB_UNIT, hostlayout.INVENTORY_UNIT} <= writers
            assert writers <= row["before_start"].keys()
            for samples in row["before_start"].values():
                assert isinstance(samples, list) and set(samples) == {mode}
        rows[name] = row
    for key in ("guest", "boot"):
        assert len({r[key] for r in rows.values()}) == len(rows), f"reused {key} across cases"
    assert len({r["firewall"]["boot"] for r in rows.values()}) == len(rows), "reused first boot"
    return rows


def check_bound_off(row):
    assert row["disable_refused"] is True and row["settings_unchanged"] is True
    # the product schema holds the identity table, so a full apply on a bound Hub ends normally and keeps the binding
    assert row["apply_rc"] == 0 and row["full_apply"] == "PASSED" and row["binding_unchanged"] is True
    assert row["ready"] == 200


def test_at02_7b_and_16(evidence):
    assert evidence["toggle"]["network_login"] is False
    check_bound_off(evidence["bound-off"])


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
