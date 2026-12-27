"""MR-AT-X0097: the Overview assurance panel reads its figures with the setup code, as the other protected reads do, so
it is readable when the page is unlocked by the setup code alone (RTA-X0097). Real Hub page and routes; no transport
control but the page's own request log (w2c01_init.js)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# the page script: unlocks with the code, opens the panel and reads back the headers of its requests
DRIVE = """
await pageUp();
await unlockWithCode();
const panel = $$("details.overview__guide").find((d) => d.querySelector("summary")?.textContent.trim() === T("ops_title"));
panel.open = true;
await until(() => calls("operations/assurance").length, "the assurance read");
await sleep(500);
return { reads: calls("operations/assurance").filter((c) => c.key.startsWith("GET")).map((c) => c.headers["X-Setup-Code"] || null) };
"""


def test_the_assurance_read_carries_the_setup_code(hub, tmp_path):
    out = drive(hub, tmp_path, "x0097", DRIVE)
    assert out["reads"] and all(out["reads"]), "the assurance panel read went without the setup code"


def test_the_device_list_read_carries_the_setup_code(hub, tmp_path):
    script = DRIVE.replace('calls("operations/assurance")', 'calls("operations/devices")')
    out = drive(hub, tmp_path, "x0097_devices", script)
    assert out["reads"] and all(out["reads"]), "the device list read went without the setup code"


# the page script: opens the panel while locked, presses its button and reads the code dialog
LOCKED = """
await pageUp();
const panel = $$("details.overview__guide").find((d) => d.querySelector("summary")?.textContent.trim() === T("ops_title"));
panel.open = true;
const button = await until(() => [...panel.querySelectorAll("button")].find((b) => b.textContent.trim() === T("ops_title")), "the button");
button.focus();
button.click();
const dialog = await until(() => document.querySelector("dialog[open]"), "the code dialog");
return { text: dialog.textContent };
"""


def test_the_locked_panel_asks_for_the_code_in_a_sentence(hub, tmp_path):
    out = drive(hub, tmp_path, "x0097_locked", LOCKED)
    assert T("unlock_text_view") in out["text"] and T("unlock_text_chip") not in out["text"]
