"""The end of a restore started on the page stays on the screen: the job box is still there when the end comes late, after the
Hub was away and also when the page was signed out in between, it closes only when the user closes it, and after a reload the
result can still be opened. Real Hub page and the real job strip; the job and state routes answer as a restoring Hub does."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport controls. window.__phase steers the two routes: running, away (the Hub restarts), out (the job's answer is
# refused, signed out), ended
ARM = """
window.__phase = "__PHASE__";
window.__exit = __EXIT__;
const apply = () => ({ name: "restore", run: "r1", running: window.__phase !== "ended", exit: window.__phase === "ended" ? window.__exit : null, lost: false });
window.__patch["GET /setup/api/state"] = (j) => ({ ...j, apply: apply() });
window.__fake["GET /setup/api/state"] = () => (window.__phase === "away" ? { reject: true } : null);
window.__signedOut = false;
window.__fake["GET /setup/api/job"] = () => {
  if (window.__phase === "away") return { reject: true };
  if (window.__signedOut) return { status: 401, json: { error: "sign in" } };
  const ended = window.__phase === "ended";
  return { json: { name: "restore", run: "r1", running: !ended, exit: ended ? window.__exit : null, next: 1, text: ended ? "" : "step\\n", version: S.version } };
};
__SEED__
"""

# what the user sees of the box
SEEN = """
const strip = await until(() => $("#job"), "the job strip");
const seen = () => ({ shown: strip.getClientRects().length > 0, state: strip.dataset.state || "", line: $(".job__step", strip).textContent,
  whole: $$(".job__foot button", strip).some((b) => b.textContent === T("job_show_whole_log") && b.getClientRects().length > 0),
  kept: sessionStorage.getItem("sw.restore") });
const openBox = async () => (await until(() => $(".chip--job:not([hidden])"), "the job chip")).click();
"""

# a restore: the box is open, the Hub goes away and is back, the end comes `GAP` ms later
DRIVE = SEEN + """
await pageUp();
await openBox();
window.__phase = "away";
await until(() => strip.dataset.state === "restarting", "the Hub restarting");
window.__signedOut = __SIGNED_OUT__;
window.__phase = "running";
await until(() => strip.dataset.state !== "restarting", "the Hub back");
await sleep(__GAP__);
const waiting = seen();
window.__phase = "ended";
await sleep(8000);
const end = seen();
$(`#job button[aria-label="${T("job_close")}"]`).click();
return { waiting, end, closed: seen() };
"""

# the page as loaded after the end
RELOADED = SEEN + """
await pageUp();
const jobChip = !!(await maybe(() => $(".chip--job:not([hidden])"), 50));
if (!jobChip) return { chip: false };
await openBox();
const end = seen();
$(`#job button[aria-label="${T("job_close")}"]`).click();
return { chip: true, end, closed: seen() };
"""


def ended_line(code):
    return T("job_done" if code == 0 else "job_failed", title=T("job_title_restore"))


@pytest.mark.parametrize("signed_out,gap,code", [
    (True, 2000, 0),        # signed out in between, the end soon after "The Hub is back"
    (True, 7000, 0),        # 2 s after the box used to close
    (True, 60000, 0),
    (True, 7000, 1),        # a failed restore
    (False, 7000, 0),       # without Multi-user sign-in
], ids=["soon", "after_5s", "after_60s", "failed", "no_sign_in"])
def test_the_box_of_a_restore_stays_until_the_user_closes_it(hub, tmp_path, signed_out, gap, code):
    arm = ARM.replace("__PHASE__", "running").replace("__EXIT__", str(code)).replace("__SEED__", "")
    script = DRIVE.replace("__SIGNED_OUT__", "true" if signed_out else "false").replace("__GAP__", str(gap))
    out = drive(hub, tmp_path, "restore_result", script, arm)
    assert out["waiting"]["shown"] and out["waiting"]["state"] == "running", out
    end = out["end"]
    assert end["shown"] and end["whole"], out
    assert (end["state"], end["line"]) == ("done" if code == 0 else "failed", ended_line(code)), out
    assert end["kept"] == "r1", out
    assert not out["closed"]["shown"] and out["closed"]["kept"] is None, out


@pytest.mark.parametrize("code", [0, 1], ids=["done", "failed"])
def test_after_a_reload_the_result_can_still_be_opened(hub, tmp_path, code):
    arm = ARM.replace("__PHASE__", "ended").replace("__EXIT__", str(code)).replace("__SEED__", 'sessionStorage.setItem("sw.restore", "r1");')
    out = drive(hub, tmp_path, "restore_reload", RELOADED, arm)
    assert out["chip"], out
    end = out["end"]
    assert end["shown"] and end["whole"] and end["line"] == ended_line(code), out
    assert not out["closed"]["shown"] and out["closed"]["kept"] is None, out


def test_a_tab_that_did_not_follow_the_restore_shows_no_box_after_a_load(hub, tmp_path):
    arm = ARM.replace("__PHASE__", "ended").replace("__EXIT__", "0").replace("__SEED__", "")
    assert drive(hub, tmp_path, "restore_not_followed", RELOADED, arm) == {"chip": False}


# signed out in between: the log route answers as the Hub does then
SIGNED_OUT_LOG = SEEN + """
await pageUp();
await unlockWithCode();
await openBox();
window.__fake["POST /setup/api/job/log"] = () => ({ status: 401, json: { error: "login_required", login_required: true } });
(await until(() => btnIn(strip, T("job_show_whole_log")), "the whole-log button")).click();
const said = await until(() => $(".job__foot .result", strip).textContent.trim(), "what the box says");
return { said };
"""


def test_the_whole_log_before_sign_in_says_to_sign_in(hub, tmp_path):
    arm = ARM.replace("__PHASE__", "ended").replace("__EXIT__", "0").replace("__SEED__", 'sessionStorage.setItem("sw.restore", "r1");')
    out = drive(hub, tmp_path, "restore_log_signed_out", SIGNED_OUT_LOG, arm)
    assert "login_required" not in out["said"] and T("ent_signin_session_expired") in out["said"], out


# an ordinary restart of the Hub after the restore, in the same tab
RESTARTED = SEEN + """
await pageUp();
const tabs = await import("/setup/setup_tabs.js");
await openBox();
if (__HIDDEN__) strip.hidden = true;
tabs.hubJobs().restart(null, false);
await until(() => strip.dataset.state === "restarting", "the restart");
await sleep(12000);
const after = { shown: strip.getClientRects().length > 0, chip: !!$(".chip--job:not([hidden])") };
if (after.chip) await openBox();
return { after, end: seen() };
"""


@pytest.mark.parametrize("hidden", [False, True], ids=["box_open", "box_put_away"])
def test_an_ordinary_restart_keeps_the_result_of_a_restore(hub, tmp_path, hidden):
    arm = ARM.replace("__PHASE__", "ended").replace("__EXIT__", "0").replace("__SEED__", 'sessionStorage.setItem("sw.restore", "r1");')
    out = drive(hub, tmp_path, "restore_restart", RESTARTED.replace("__HIDDEN__", "true" if hidden else "false"), arm)
    assert out["after"] == {"shown": not hidden, "chip": True}, out
    assert out["end"]["line"] == ended_line(0) and out["end"]["whole"], out
