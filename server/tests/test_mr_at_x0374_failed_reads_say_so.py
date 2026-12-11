"""MR-AT-X0374: a Hub page whose read failed says so, with the reason, instead of showing a stale or default state
(RTA-X0374): the paired devices list, the Devices tile of the Overview, the storage use dialog. Real Hub page and routes; the
transport control is a fault: the Hub answer of one route is replaced by an HTTP 500 (this Hub does not fail on its own)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive


def _fault(route: str, reason: str) -> str:
    """Arm script: the page's GET of `route` gets an HTTP 500 that says `reason`."""
    return f'window.__fake["GET /setup/api/{route}"] = () => ({{ status: 500, json: {{ error: "{reason}" }} }});'


# the page script: the Devices section after a failed devices read
DEVICES = """
location.hash = "#devices";
await pageUp();
await until(() => $('[data-section="devices"]'), "the Devices section");
await sleep(2500);
const card = $$("main .card").find((c) => c.querySelector("h2")?.textContent.trim() === T("devices_paired_title"));
return { text: card ? card.textContent : null };
"""

# the page script: the Devices tile of the Overview after a failed devices read
TILE = """
location.hash = "#overview";
await pageUp();
await sleep(3000);
return { text: $$('main a[href="#devices"]').map((a) => a.textContent).join(" | ") };
"""

# the page script: the storage use dialog after a failed general settings read
STORAGE = """
await pageUp();
const dlg = await until(() => $('dialog[open] [data-place="storage-use"]'), "the storage use dialog");
await sleep(2500);
return { text: dlg.textContent };
"""


def test_the_paired_devices_list_says_the_read_failed(hub, tmp_path):
    out = drive(hub, tmp_path, "x0374_devices", DEVICES, _fault("devices", "devices read boom"))
    assert out["text"] and "evices read boom" in out["text"], "the failed read of the paired devices was dropped without a message"


def test_the_devices_tile_says_the_versions_were_not_read(hub, tmp_path):
    out = drive(hub, tmp_path, "x0374_tile", TILE, _fault("devices", "devices read boom"))
    assert T("overview_tile_devices_unread") in out["text"]


def test_the_storage_use_dialog_says_the_photo_count_was_not_read(hub, tmp_path):
    out = drive(hub + "#overview/storage-use", tmp_path, "x0374_storage", STORAGE, _fault("settings/general", "general read boom"))
    assert T("storage_use_photos_unread") in out["text"]
