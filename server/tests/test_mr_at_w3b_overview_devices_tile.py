"""MR-AT w3 group B: the Overview Devices tile counts the pairings a person made, not the Hub's own built-in ones (RTA-X0209). Real Hub
page; the one test control is a field of the real state answer (two built-in pairings and one made by a person)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

# the real state with two built-in pairings and one the person made
DEVICES_ARM = """window.__patch["GET /setup/api/state"] = (j) => ({ ...j, devices: [
  { id: "a", name: "Intake", type: "phone", built_in: true }, { id: "b", name: "CLI", type: "cli", built_in: true }, { id: "c", name: "Phone", type: "phone", built_in: false }] });"""

# the page script of the Overview: the Devices tile's first line
DEVICES_DRIVE = """
location.hash = "#overview";
await pageUp();
const tile = await until(() => $$(".tile").find((t) => t.getAttribute("href") === "#devices"), "the Devices tile");
await sleep(300);
return { text: tile.textContent };
"""


def test_the_devices_tile_counts_the_pairings_a_person_made(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_devices", DEVICES_DRIVE, DEVICES_ARM)
    assert "1 paired" in out["text"] and "3 paired" not in out["text"], out["text"]
