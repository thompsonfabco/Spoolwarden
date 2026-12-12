"""MR-AT-W4-X0301: a restore upload that starts with the encrypted-backup mark is shown as encrypted in the summary and in the
typed-word confirm, though the Hub's summary carries no `encrypted` key (RTA-X0301; backup_tab.py summary allow-lists). Real
Hub page. Transport control: the backup upload (XMLHttpRequest), answered with the summary the Hub sends for a backup it opened
with its stored password (no `encrypted` key)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

# transport control: the upload answers with a summary that has no `encrypted` key, whatever the file is
ARM = """
window.XMLHttpRequest = class {
  constructor() { this.upload = {}; this.status = 0; this.responseText = ""; }
  open() {}
  setRequestHeader() {}
  send() {
    setTimeout(() => {
      this.status = 200;
      this.responseText = JSON.stringify({ host: "hub", created: "2026-01-01", kit: "0.8.1", files: 3, modules: [], sha256: "ab".repeat(32) });
      this.onload();
    }, 50);
  }
};
"""

# the page script: chooses a file with the given first bytes (named like a plain zip), checks it, and reads the summary and the confirm
DRIVE = """
location.hash = "#settings/backups";
await pageUp();
await unlockWithCode();
const file = await until(() => $('.steps input[type="file"]'), "the restore file field");
const dt = new DataTransfer();
dt.items.add(new File([new Uint8Array(%LEAD%)], "backup.zip", { type: "application/zip" }));
file.files = dt.files;
file.dispatchEvent(new Event("change", { bubbles: true }));
await sleep(300);
$('[data-action="upload-check"]').click();
await until(() => $(".settings__summary p"), "the summary");
const summary = $(".settings__summary").textContent;
$('[data-action="restore"]').click();
const dlg = await until(() => $("dialog[open]"), "the restore confirm");
return { summary, confirm: dlg.textContent };
"""

MARK = "[70, 75, 69, 78, 67, 49, 0, 0, 1, 2, 3]"     # "FKENC1" and two zero bytes, then body bytes
PLAIN = "[80, 75, 3, 4, 1, 2, 3, 4, 5, 6, 7, 8]"     # the start of a zip


def test_an_encrypted_upload_is_said_in_the_summary_and_the_confirm(hub, tmp_path):
    out = drive(hub, tmp_path, "w4x0301", DRIVE.replace("%LEAD%", MARK), ARM)
    assert T("settings_restore_summary_encrypted_line") in out["summary"], "the summary does not say the backup is encrypted"
    assert T("settings_restore_encrypted_password") in out["confirm"], "the confirm does not say the backup is encrypted"


def test_a_plain_upload_is_not_said_to_be_encrypted(hub, tmp_path):
    out = drive(hub, tmp_path, "w4x0301plain", DRIVE.replace("%LEAD%", PLAIN), ARM)
    assert T("settings_restore_summary_encrypted_line") not in out["summary"]
    assert T("settings_restore_encrypted_password") not in out["confirm"]
