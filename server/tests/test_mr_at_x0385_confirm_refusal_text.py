"""MR-AT-X0385: a confirm dialog whose request the Hub refuses shows the Hub's words, not "The Hub did not answer"
(RTA-X0385). Real Hub page, the real shared dialog (SW.ask) and the page's own request helper. Transport control: a route
of the test's own that refuses with a 409 and a reason."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport control: the Hub's refusal
ARM = 'window.__fake["POST /setup/api/refuse"] = () => ({ status: 409, json: { error: "this change is not allowed now" } });\n'

# the page script: opens a confirm dialog whose action asks the Hub, presses its confirm button, reads what the dialog says
DRIVE = """
await pageUp();
const core = await import("/setup/setup_core.js");
SW.ask({ kind: "confirm", title: "Try", confirm: "Go ahead", run: () => core.api("refuse", {}) });
const dlg = await until(() => $("dialog[open]"), "the dialog");
btnIn(dlg, "Go ahead").click();
await until(() => dlg.querySelector('[role="status"]')?.textContent.trim(), "the result line");
return { text: dlg.textContent };
"""


def test_a_confirm_dialog_shows_the_hubs_refusal(hub, tmp_path):
    out = drive(hub, tmp_path, "x0385", DRIVE, ARM)
    assert "this change is not allowed now" in out["text"], "the dialog dropped the Hub's refusal"
    assert T("common_hub_no_answer") not in out["text"]
