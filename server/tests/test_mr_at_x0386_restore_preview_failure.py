"""MR-AT-X0386: when the preview of an old-Spoolman backup cannot be read, the restore summary says so (RTA-X0386). Real Hub
page. Transport controls: the backup upload (XMLHttpRequest, answered with the summary of an old-Spoolman backup, since a
real one is a large zip) and an HTTP 500 for the preview route."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport controls set before the page's own scripts (what the test Hub cannot do by itself)
ARM = """
window.XMLHttpRequest = class {
  constructor() { this.upload = {}; this.status = 0; this.responseText = ""; }
  open() {}
  setRequestHeader() {}
  send() {
    setTimeout(() => {
      this.status = 200;
      this.responseText = JSON.stringify({ spoolman: true, host: "old", created: "2026-01-01", kit: "0.5.0", files: 3, modules: [], sha256: "ab".repeat(32) });
      this.onload();
    }, 50);
  }
};
window.__fake["GET /setup/api/inventory/restore-preview"] = () => ({ status: 500, json: { error: "preview boom" } });
"""

# the page script: presses the page's controls and reads back what the page shows
DRIVE = """
location.hash = "#settings/backups";
await pageUp();
await unlockWithCode();
const file = await until(() => $('.steps input[type="file"]'), "the restore file field");
const dt = new DataTransfer();
dt.items.add(new File(["x"], "old.zip", { type: "application/zip" }));
file.files = dt.files;
file.dispatchEvent(new Event("change", { bubbles: true }));
await sleep(300);
$('[data-action="upload-check"]').click();
await until(() => $(".settings__summary p"), "the summary");
await sleep(1500);
return { summary: $(".settings__summary").textContent, previews: calls("restore-preview").length };
"""


def test_a_failed_restore_preview_is_said(hub, tmp_path):
    out = drive(hub, tmp_path, "x0386", DRIVE, ARM)
    assert out["previews"] == 1
    assert "review boom" in out["summary"], "the failed preview read was dropped without a message"
