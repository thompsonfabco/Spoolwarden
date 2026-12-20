"""MR-AT w3 group B, Settings > Storage locations: the editor offers no overflow switch for Individual containers (RTA-X0363), a failed
preview says so (RTA-X0384), and the save stops waiting for a rename job that never ends (RTA-X0184). Real Hub page; test controls
are transport only: the answers this Hub cannot fail by itself, and the job poll's 600 ms wait shortened."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

# the page script of the storage editor: the overflow switch for each type
EDITOR_DRIVE = """
location.hash = "#settings/storage";
await pageUp();
await until(() => $("#set-storage"), "the storage group");
const add = btnIn($("#set-storage"), T("storage_add_location"));
add.click();
const form = await until(() => $(".storage__form"), "the editor");
const over = $(".storage__overflow", form);
const out = { bulk: over.hidden };
const radio = (v) => $(`input[name=type][value=${v}]`, form);
radio("containers").click();
await sleep(200);
out.containers = over.hidden;
radio("bulk").click();
await sleep(200);
out.back = over.hidden;
return out;
"""

# the page script of the storage preview: a row is moved, so the page asks the Hub for the numbers again
PREVIEW_DRIVE = """
location.hash = "#settings/storage";
await pageUp();
await until(() => $("#set-storage .storage__move--down"), "the storage rows");
const down = $$("#set-storage .storage__move--down").find((b) => b.getAttribute("aria-disabled") !== "true");
down.click();
const note = await maybe(() => $('#set-storage [data-notice="preview_failed"]'), 60);
return { said: note ? note.textContent : null, previews: calls("settings/storage/preview").length };
"""

# the preview route answers with an error (this Hub's own answer needs a failing disk)
PREVIEW_ARM = 'window.__fake["POST /setup/api/settings/storage/preview"] = () => ({ status: 500, json: { error: "preview boom" } });'

# the page's timers: the job poll's 600 ms wait is 0, so the page's whole patience is spent in a moment
FAST_TIMERS = """
const realTimeout = window.setTimeout.bind(window);
window.setTimeout = (fn, ms, ...rest) => realTimeout(fn, ms === 600 ? 0 : ms, ...rest);
"""

# a save the Hub answers with "still working" and a job that never ends (a real rename job needs a large library)
JOB_ARM = FAST_TIMERS + """
let jobId;
window.__fake["POST /setup/api/settings/storage"] = (call) => { jobId = JSON.parse(call.body).job_id; return { json: { saved: false, job: { id: jobId } } }; };
window.__fake["GET /setup/api/settings/storage/job"] = () => ({ json: { id: jobId, state: "running" } });
"""

# the page script of the storage save: move a row, press Save, read what the page says
SAVE_DRIVE = """
location.hash = "#settings/storage";
await pageUp();
await unlockWithCode();
await until(() => $("#set-storage .storage__move--down"), "the storage rows");
$$("#set-storage .storage__move--down").find((b) => b.getAttribute("aria-disabled") !== "true").click();
await sleep(400);
$("#set-storage button[type=submit]").click();
const said = await maybe(() => ($("#set-storage").textContent.includes(T("storage_job_waited")) ? true : null), 100);
await sleep(500);
return { said: !!said, polls: calls("settings/storage/job").length };
"""


def test_the_overflow_switch_is_for_bulk_storage_only(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_editor", EDITOR_DRIVE)
    assert out["bulk"] is False and out["back"] is False
    assert out["containers"] is True, "Use as overflow is offered for Individual containers, which the Hub refuses"


def test_a_failed_storage_preview_is_said(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_preview", PREVIEW_DRIVE, PREVIEW_ARM)
    assert out["previews"] >= 1
    assert out["said"] and "boom" in out["said"], "the failed preview left the old numbers with no message"


def test_the_storage_save_gives_up_waiting_for_the_job(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_job", SAVE_DRIVE, JOB_ARM)
    assert out["said"] is True, "the save kept asking about the job and never said it stopped waiting"
    assert 1 < out["polls"] <= 401
