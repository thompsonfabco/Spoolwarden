"""The web app's hand-off buttons (static/app-inventory.js): with the Hub's page they open `hub_page + hash`; without it
(off the home network) the off-home sentence with the Hub's name is shown instead. Run under Node with a stub page."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "spoolwarden" / "web" / "static"      # the web app's scripts

HARNESS = r"""
globalThis.SW_TEXT = {};
const SW = { t: (k) => k };
const h = (tag, props, ...kids) => ({ tag, props: props || {}, text: kids.flat().filter((k) => k != null && k !== false).join("") });
const screens = { import: "#inventory/import", restore: "#backup/restore", fields: "#inventory/fields", currency: "#inventory/currency", vendors: "#inventory/vendors" };
const out = {};
%(src)s
for (const [name, page] of [["home", "https://hub.local/setup/"], ["away", ""]]) {
  HUB_PAGE = page;
  out[name] = {
    import: handoff({ console: { screens } }, "import", "Import"),
    admin: Object.fromEntries(Object.entries(adminHandoffs({ console: { screens } })).map(([k, v]) => [k, v && { tag: v.tag, href: v.props.href, text: v.text }])),
    adminNoState: Object.values(adminHandoffs(null)).filter((v) => v != null).length,
    unknown: handoff({ console: { screens } }, "klipper", "Klipper"),
    nostate: handoff(null, "import", "Import"),
  };
}
console.log(JSON.stringify(out));
"""      # the Node script: stub page, the extracted functions, and what to print


def _source() -> str:
    js = (STATIC / "app-inventory.js").read_text(encoding="utf-8")
    start, end = js.index("export function ft("), js.index("export function firstRun(")
    body = js[start:end].replace("export const inventoryState", "const inventoryState").replace("export function", "function")
    return "let HUB_PAGE = '', HUB = 'Workshop';\nconst api = () => null;\n" + body


def test_a_hand_off_opens_the_console_page_or_says_where_to_go(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node")
    (tmp_path / "h.js").write_text(HARNESS % {"src": _source()}, encoding="utf-8")
    run = subprocess.run([node, str(tmp_path / "h.js")], capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    link = out["home"]["import"]
    assert link["tag"] == "a" and link["props"]["href"] == "https://hub.local/setup/#inventory/import" and link["text"] == "Import"
    away = out["away"]["import"]
    assert away["tag"] == "p" and away["text"] == "This is done in the Hub console on your home network: Workshop"
    assert "href" not in away["props"]
    for where in ("home", "away"):
        assert out[where]["unknown"] is None and out[where]["nostate"] is None       # no screen named: no button, no text


def test_the_admin_only_actions_are_hand_offs_from_the_start(tmp_path):
    """Field definitions, currency, deleting vendors and filaments and the sample start are links to the console (the web
    app's role lacks system.settings): from the start, with no state they are nothing, off the home network the sentence."""
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node")
    (tmp_path / "h.js").write_text(HARNESS % {"src": _source()}, encoding="utf-8")
    run = subprocess.run([node, str(tmp_path / "h.js")], capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    home = out["home"]["admin"]
    assert {k: v["href"] for k, v in home.items()} == {"fields": "https://hub.local/setup/#inventory/fields", "currency": "https://hub.local/setup/#inventory/currency",
                                                        "vendors": "https://hub.local/setup/#inventory/vendors", "sample": "https://hub.local/setup/"}
    assert all(v["tag"] == "a" for v in home.values())
    assert all(v["tag"] == "p" and "Workshop" in v["text"] for v in out["away"]["admin"].values())
    assert out["home"]["adminNoState"] == 0
    js = (STATIC / "app-inventory.js").read_text(encoding="utf-8")
    for call in ('"demo/start"', 'method: "PUT"', 'method: "DELETE"', "inventory/fields/${"):      # no write the web role cannot make
        assert call not in js, call


def test_the_removed_inventory_links_are_gone_from_the_web_app():
    for name in ("app.js", "app-hub.js", "app-spools.js"):
        src = (STATIC / name).read_text(encoding="utf-8")
        assert "spoolman_url" not in src and "open-spoolman" not in src and "hub_open_spoolman" not in src, name
