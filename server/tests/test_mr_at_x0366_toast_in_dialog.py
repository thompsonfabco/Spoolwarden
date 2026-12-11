"""MR-AT-X0366: a toast shown while a modal dialog or sheet is open can be reached: its action (Undo) takes a click. A modal
makes the rest of the page inert, and the toast box lives in the page body (RTA-X0366). The shared toast and modal code is
the same file in the phone web app and the Hub page; this runs it in the Hub page. No transport control is armed."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

# the page script: presses the page's controls and reads back what the page shows
DRIVE = """
await pageUp();
window.__undone = 0;
SW.ask({ kind: "info", title: "A sheet", text: "Open", confirm: "Close" });
await until(() => $("dialog[open]"), "the dialog");
SW.toast("Spool emptied", "ok", { action: { label: "Undo", name: "Undo", run: () => { window.__undone++; } } });
await sleep(300);
const undo = $$(".toast button").find((b) => b.textContent.trim() === "Undo");
const r = undo.getBoundingClientRect();
const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
const out = { hit_is_undo: !!hit && (hit === undo || undo.contains(hit)) };
if (hit) hit.click();
out.undone = window.__undone;
$("dialog[open]").close();
await sleep(200);
out.toasts_back_in_page = $(".toasts").parentElement === document.body;
return out;
"""


def test_the_toast_action_is_reachable_while_a_dialog_is_open(hub, tmp_path):
    out = drive(hub, tmp_path, "x0366", DRIVE)
    assert out["hit_is_undo"] is True, "the Undo of the toast is under the inert page, not reachable"
    assert out["undone"] == 1
    assert out["toasts_back_in_page"] is True
