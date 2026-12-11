"""MR-AT-X0149: the sign-in page opened with ?mfa_token=... shows a code field and a confirm button, not an empty challenge
(RTA-X0149). Real Hub page. Transport control: the state answer says a sign-in is needed (the test Hub has no Enterprise
users)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport control: the state answer says the visitor must sign in
SIGN_IN = ('window.__patch["GET /setup/api/state"] = (j) => ({ ...j, enterprise: { ...(j.enterprise || {}), login_required: true } });\n'
           'window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];\n')

# the page script: reads back the challenge form of the sign-in card
DRIVE = """
await until(() => $(".ent__signin"), "the sign-in card");
await sleep(500);
const card = $(".ent__signin");
return { fields: $$("input", card).map((i) => i.name), buttons: $$("button", card).map((b) => b.textContent.trim()) };
"""


def test_a_challenge_opened_by_address_has_a_code_field_and_a_confirm_button(hub, tmp_path):
    out = drive(hub + "?mfa_token=abc123", tmp_path, "x0149", DRIVE, SIGN_IN)
    assert "mfa_code" in out["fields"], "the challenge form has no code field"
    assert T("ent_mfa_confirm_btn") in out["buttons"], "the challenge form has no confirm button"
