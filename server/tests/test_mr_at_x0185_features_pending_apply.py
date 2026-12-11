"""MR-AT-X0185 (REFUTED, kept as a pin): while an apply is pending, a Features Turn on / Turn off button does nothing
(RTA-X0185): it is marked unavailable and a click opens no drawer and reads no preview. The row said the click handler is
unconditional; the shared capture-phase click guard (components-render.js) stops every click on an aria-disabled button, so
this passes on the base too. Real Hub page. Transport control: the state answer says an apply is running (the test Hub has
no job to run)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport control: the state answer says an apply is running
APPLYING = ('window.__patch["GET /setup/api/state"] = (j) => ({ ...j, apply: { ...(j.apply || {}), running: true } });\n'
            'window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];\n')

# the page script: presses the Turn on / Turn off button of a feature row and reads what opened
DRIVE = """
location.hash = "#features";
await pageUp();
const row = await until(() => $$('.coll--features .coll__item').find((r) => r.querySelector("button")), "a feature row with a button");
const button = row.querySelector("button");
const disabled = button.getAttribute("aria-disabled");
button.click();
await sleep(1500);
return { disabled, drawer: !!$("dialog[open]"), previews: calls("modules/preview").length };
"""


def test_a_feature_button_does_nothing_while_an_apply_is_pending(hub, tmp_path):
    out = drive(hub, tmp_path, "x0185", DRIVE, APPLYING)
    assert out["disabled"] == "true"
    assert out["previews"] == 0 and not out["drawer"], "the drawer opened while an apply was pending"
