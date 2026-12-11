"""MR-AT-X0221: the setup-code prompt names the change by the button's own label, not by the busy word, so it never reads
"To working..., enter the 8-digit setup code" (RTA-X0221). Real Hub page and the page's own `asked()`; the button is put
in its busy state by the page's own SW.busy, as every button that then asks for the code is."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# the page script: a button of the page in its busy state and focused, then what the prompt would call the change
DRIVE = """
await pageUp();
const core = await import("/setup/setup_core.js");
const b = $$("main button").find((x) => x.textContent.trim().length > 3 && !x.disabled && !x.hidden);
const label = b.textContent.trim();
b.focus();
SW.busy(b, T("common_working"));
const asked = core.asked();
SW.idle(b);
return { label, asked };
"""


def test_the_prompt_names_the_change_not_the_busy_word(hub, tmp_path):
    out = drive(hub, tmp_path, "x0221", DRIVE)
    assert out["asked"] == out["label"][0].lower() + out["label"][1:], "the prompt took the busy button's text"
    assert out["asked"].lower() != T("common_working").lower()
