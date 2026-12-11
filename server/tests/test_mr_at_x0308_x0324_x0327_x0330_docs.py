"""MR-AT-X0308, X0324, X0327, X0330: the guide lines that the code contradicted. Source checks: each reads the code's own list and compares the
document with it. No browser."""
from __future__ import annotations

import re
from pathlib import Path

from spoolwarden import alerts
from spoolwarden.native_inventory_service import COMPAT_INFO

ROOT = Path(__file__).resolve().parents[2]  # the repository root
DOCS = ROOT / "docs"  # the guides
PAGE = ROOT / "server" / "spoolwarden" / "setup_static"  # the Hub page's scripts

def test_the_user_guide_lists_every_alert_the_hub_has():
    text = (DOCS / "user-guide.md").read_text("utf-8")
    table = text[text.index("### The alerts"):text.index("### Alert settings and thresholds")]
    keys = re.findall(r"^\| \*\*[^|]*\*\* \(`(\w+)`\)", table, re.M)
    assert sorted(keys) == sorted(alerts.KEYS), (keys, alerts.KEYS)
    assert "eight" not in text[text.index("### Alert settings and thresholds"):][:1500]


def test_the_hub_manual_counts_and_lists_the_settings_groups():
    page = (PAGE / "setup_settings.js").read_text("utf-8")
    block = page[page.index("const SET_GROUPS = ["):page.index("const SET_KEY")]
    groups = len(re.findall(r"\bsettings_group_\w+|ALERTS_GROUP", block))
    text = (DOCS / "hub-manual.md").read_text("utf-8")
    part = text[text.index("### 9. Settings"):text.index("### 10. Flash a Device")]
    said = int(re.search(r"\*\*(\d+) groups\*\*", part).group(1))
    items = re.findall(r"^(\d+)\. \*\*", part, re.M)
    assert said == groups == len(items), (said, groups, items)
    assert "**Inventory**" in part


def test_the_android_guide_does_not_say_the_hub_form_takes_json():
    text = (DOCS / "android-app.md").read_text("utf-8")
    at = text.index("**Add your own entry**")
    assert "JSON" not in text[at:at + 400]


def test_the_inventory_api_guide_names_what_info_answers():
    text = (DOCS / "compatible-inventory-api.md").read_text("utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith("- `GET /info`"))
    assert COMPAT_INFO["name"] in line and "own name" not in line, line

