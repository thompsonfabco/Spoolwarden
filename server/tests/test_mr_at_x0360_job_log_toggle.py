"""MR-AT-X0360: the job strip's log toggle shows the log when it is hidden and hides it when it is shown (RTA-X0360). Real Hub
page and the real job strip. Transport controls: the state answer says an apply is running, and the job route answers once
with a finished job and a line of log (this Hub has no job to run), then with the same finished job and no more text."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport controls: an apply is running; its job answers with one line and then ends
ARM = """
window.__patch["GET /setup/api/state"] = (j) => ({ ...j, apply: { ...(j.apply || {}), running: true } });
window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];
let asked = 0;
window.__patch["GET /setup/api/job"] = (j) => ({ ...j, name: "check", running: false, exit: 0, next: 3, text: asked++ ? "" : "line one\\n" });
"""

# the page script: opens the strip from the top-bar chip, presses the log toggle twice, reads the log's visibility each time
DRIVE = """
await pageUp();
const jobChip = await until(() => $$(".chip--job").find((c) => !c.hidden), "the job chip");
jobChip.click();
const strip = await until(() => $("#job:not([hidden])"), "the job strip");
const toggle = $(".job__toggle", strip), log = $("#job-log");
const seen = [!log.hidden];
await until(() => !toggle.hidden, "the log toggle");
toggle.click(); seen.push(!log.hidden);
toggle.click(); seen.push(!log.hidden);
return { seen };
"""


def test_the_log_toggle_shows_and_hides_the_log(hub, tmp_path):
    out = drive(hub, tmp_path, "x0360", DRIVE, ARM)
    assert out["seen"] == [True, False, True], "the toggle did not flip the log"
