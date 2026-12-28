"""MR-AT w3 group B, Settings > Inventory: a failed inventory read is shown (RTA-X0098) and a long filament name wraps in the
Vendors and filaments screen (RTA-X0066). Real Hub page; test controls are transport only: an answer this Hub cannot fail by
itself, and an answer with a filament this Hub does not have."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

# the inventory state route answers with an error (this Hub's own answer needs the inventory store to fail)
INVENTORY_ARM = 'window.__fake["GET /setup/api/inventory/state"] = () => ({ status: 500, json: { error: "inventory boom" } });'

# the page script of the inventory group
INVENTORY_DRIVE = """
location.hash = "#settings/inventory";
await pageUp();
const box = await maybe(() => { const r = $("#set-inventory .result"); return r && r.textContent ? r : null; }, 60);
return { said: box ? box.textContent : null };
"""

# the real vendors answer replaced by one filament with a name of 150 letters and no space (the test Hub has none)
LONG_ARM = 'window.__fake["GET /setup/api/inventory/vendors"] = () => ({ json: { vendors: [], filaments: [{ id: 1, vendor: "Maker", name: "N".repeat(150) }] } });'

# the page script of the long name case: the filament row inside its card
LONG_DRIVE = """
await pageUp();
location.hash = "#settings/inventory";
const row = await until(() => $("[data-filament]"), "the filament row");
await sleep(300);
const span = $("span", row), block = row.closest(".settings__block"), doc = document.scrollingElement;
return { page: [doc.scrollWidth, doc.clientWidth], name: [span.getBoundingClientRect().right, block.getBoundingClientRect().right] };
"""


def test_a_failed_inventory_read_is_shown(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_inventory", INVENTORY_DRIVE, INVENTORY_ARM)
    assert out["said"] and "boom" in out["said"], "the failed read rendered nothing"


def test_a_long_filament_name_wraps_in_the_inventory_screen(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_long", LONG_DRIVE, LONG_ARM, width=650)
    assert out["page"][0] <= out["page"][1], "the page scrolls sideways"
    assert out["name"][0] <= out["name"][1], "the name runs out of its card"


# the questions before the Klipper compatibility is turned on, without and with "Set it on the printer for me"
KLIPPER_DRIVE = """
await pageUp();
await unlockWithCode();
location.hash = "#inventory/klipper";
const button = await until(() => $('[data-action="klipper-enable"]'), "the Klipper screen");
const question = async () => {
  button.click();
  const dlg = await until(() => $("dialog[open]"), "the question");
  const text = dlg.textContent;
  dlg.close();
  await until(() => !dlg.isConnected, "the question to close");
  return text;
};
const plain = await question();
$$("label").find((l) => l.textContent.includes(T("inv_klipper_write"))).querySelector("input").click();
return { plain, writes: await question(), home: T("inv_klipper_home") };
"""


def test_the_page_says_before_it_sets_a_printer_that_the_printer_homes_again(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_klipper", KLIPPER_DRIVE)
    assert "home again" in out["home"]
    assert out["home"] in out["writes"] and out["home"] not in out["plain"]
