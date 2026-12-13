"""MR-AT-X0168: "Try with sample data" says in words that the demo cannot be switched on in this version when the Hub has no demo
route (it answers 404), not "HTTP 404" (RTA-X0168). Real Hub page and real Hub: the demo route is not mounted. Transport control:
the state answer says `demo_available: true` while the route still answers 404 (the button shows only with the flag;
test_mr_at_w4l_x0168_demo_available.py), so the 404 text is still checked."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

# transport control: the state answer says a demo can start (the route is still not mounted)
SAYS_AVAILABLE = ('window.__patch["GET /setup/api/state"] = (j) => ({ ...j, demo_available: true });\n'
           'window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];\n')

DRIVE = """
location.hash = "#overview";
await pageUp();
await unlockWithCode();
const show = $('[data-action="start-show"]');
if (show) show.click();
const go = await until(() => $('[data-action="start-demo"], [data-action="first-run-sample"]'), "the sample data button");
go.click();
await until(() => calls("/setup/api/demo").length, "the demo request");
await sleep(500);
const box = go.closest(".start__demo, .start") || document.body;
return { text: box.textContent, status: calls("/setup/api/demo")[0].key };
"""  # page script: presses the sample data button and reads back what the page says


def test_the_demo_button_says_the_demo_is_not_available(hub, tmp_path):
    out = drive(hub, tmp_path, "x0168", DRIVE, SAYS_AVAILABLE)
    assert "HTTP 404" not in out["text"], "the bare status shows: " + out["text"]
    assert T("demo_not_mountable") in out["text"], out["text"]
