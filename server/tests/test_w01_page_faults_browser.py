"""runtime-2 finding 2 on the real Hub page at 320 and 1280 px: the top bar during a restart the page asked for.
Transport controls: the Hub's answers are put in by the test (the test Hub must not restart or turn Enterprise on)."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

WIDTHS = (320, 1280)  # phone and desktop, px

RESTART_ARM = """
window.__away = false;
window.__patch["GET /setup/api/state"] = (j) => ({ ...j, apply: { ...(j.apply || {}), name: "apply", running: true } });
window.__fake["GET /setup/api/state"] = () => (window.__away ? { reject: true } : null);
window.__fake["GET /setup/api/job"] = () => (window.__away ? { reject: true }
  : { json: { name: "apply", running: true, exit: null, next: 1, text: "step\\n", version: S.version } });
"""  # an apply is running; while __away the Hub refuses the connection

RESTART_DRIVE = """
await pageUp();
const bar = () => $(".topbar__hub"), seen = () => ({ text: bar().textContent, state: bar().dataset.state || null });
window.__away = true;
await until(() => $(".shell[data-state=restarting]"), "the restart");
await refresh();
const waiting = seen();
const real = Date.now.bind(Date);
Date.now = () => real() + 600000;      // the restart has outlasted its limit
await until(() => $("#job").dataset.state === "late", "the late strip");
const late = seen();
Date.now = real;
window.__away = false;
await until(() => !$(".shell[data-state=restarting]") && !bar().dataset.state, "the Hub back");
return { waiting, late, back: seen() };
"""  # the top bar during the restart, after the restart's limit, and after the Hub is back

@pytest.mark.parametrize("width", WIDTHS)
def test_a_restart_the_page_asked_for_is_not_a_hub_that_is_away(hub, tmp_path, width):
    out = drive(hub, tmp_path, f"w01_restart_{width}", RESTART_DRIVE, RESTART_ARM, width)
    assert out["waiting"]["state"] == "restarting" and T("restart_title") in out["waiting"]["text"], out
    assert T("topbar_hub_unreachable") not in out["waiting"]["text"], out
    assert out["late"]["state"] == "error" and T("topbar_hub_unreachable") in out["late"]["text"], out
    assert out["back"]["state"] is None and T("topbar_hub_unreachable") not in out["back"]["text"], out
