"""MR-AT-X0374: a Hub page whose read failed says so, with the reason, instead of showing a stale or default state
(RTA-X0374): the paired devices list, the Devices tile of the Overview, the storage use dialog, and (rework 1) the
Spools nav summary, the language block and the spool Move control. Real Hub page and routes; the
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


# Rework 1: the five read sites the review named. Each test puts a 500 in place of one read and checks the page says so
# Kept as deliberate, no test here: setup_features.js's bare catch (nothing is shown from it) and the Overview running-low
# card, which a failed read leaves out by design (test_hub_alerts_overview pins it; its dialog says why).

# the page script: the Spools nav summary after a failed spools/low read
NAV = """
location.hash = "#overview";
await pageUp();
await sleep(3000);
const el = $('a[href="#spools"] .nav__summary');
return { text: el ? el.textContent : null };
"""

# the page script: the language block of the General settings after a failed languages read
LANG = """
location.hash = "#settings/general";
await pageUp();
await sleep(3000);
return { text: $("main").textContent };
"""

# the page script: the Move control of a spool's detail after a failed storage places read
PLACES = """
location.hash = "#spools";
await pageUp();
const title = await until(() => $('.coll--spools > .coll__item[data-id="1"] .coll__title'), "spool 1 in the list");
title.click();
const d = await until(() => $("#spool-detail-1") && $("#spool-detail-1").getClientRects().length ? $("#spool-detail-1") : null, "the detail");
await sleep(2500);
return { text: d.textContent };
"""


def test_the_spools_nav_summary_says_not_read(hub, tmp_path):
    out = drive(hub, tmp_path, "x0374_nav", NAV, _fault("spools/low", "low read boom"))
    assert out["text"] == T("nav_summary_unread"), out


def test_the_language_block_says_the_list_was_not_read(hub, tmp_path):
    out = drive(hub, tmp_path, "x0374_lang", LANG, _fault("languages", "languages read boom"))
    assert "anguages read boom" in out["text"], "the failed languages read left an English-only picker without a word"


def test_the_spool_move_control_says_the_places_were_not_read(hub, tmp_path):
    out = drive(hub, tmp_path, "x0374_places", PLACES, _fault("settings/storage", "places read boom"))
    assert "laces read boom" in out["text"], "the move list silently offered only Automatic"
