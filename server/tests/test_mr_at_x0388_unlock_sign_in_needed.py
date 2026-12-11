"""MR-AT-X0388: the unlock dialog says in words that a sign-in is needed, not the raw code login_required (RTA-X0388).
Real Hub page and the real unlock dialog. Transport control: the setup-code check answers as a Hub with signed-in users does
for a visitor who has not signed in (setup_page/app.py: 401, error login_required)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport control: the refusal of the code check
ARM = 'window.__fake["POST /setup/api/code/check"] = () => ({ status: 401, json: { error: "login_required", login_required: true } });\n'

# the page script: opens the unlock dialog from the lock chip, enters a code and reads the dialog's text
DRIVE = """
await pageUp();
chip().click();
const dlg = await until(() => { const d = $("dialog[open]"); return d && d.querySelector("input[name=code]") ? d : null; }, "the unlock dialog");
typeInto(dlg.querySelector("input[name=code]"), "__CODE__");
btnIn(dlg, T("unlock_button")).click();
await sleep(1500);
return { text: dlg.textContent };
"""


def test_the_unlock_dialog_says_a_sign_in_is_needed(hub, tmp_path):
    out = drive(hub, tmp_path, "x0388", DRIVE, ARM)
    assert "login_required" not in out["text"], "the dialog shows the raw error code"
    assert T("ent_signin_session_expired") in out["text"]
