"""MR-AT-X0062: after Enterprise is turned on the Hub restarts, and the page that follows the apply job over the gap shows
the truth (RTA-X0062): "The Hub is restarting" while the Hub refuses the connection or answers 503 (ent_db_unavailable), then
"The Hub is back", and it is not left with a locked page or a strip that says nothing. Real Hub page and the real job strip.
Transport controls: the state answer says an apply is running; the job and state routes answer as the Hub does while it
restarts (connection refused, then 503, then the finished job), as a sequence the test steers."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport controls: an apply is running; the job route answers `JOB` in order, the state route `STATE` while the Hub is away
ARM = """
const jobName = "__JOB_NAME__";
const startApply = __START_APPLY__;
let jobRunning = !startApply;
window.__patch["GET /setup/api/state"] = (j) => ({ ...j, apply: { ...(j.apply || {}), name: startApply ? null : jobName, running: jobRunning } });
window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];
if (startApply) {
  window.__fake["GET /setup/api/modules/preview"] = () => ({ json: {
    name: "enterprise", on: true, notes: [], after: ["server", "enterprise"], needs: [], refused: null,
  } });
  window.__fake["POST /setup/api/modules"] = () => ({ json: { ok: true, changed: true, notes: [] } });
}
const refused = () => ({ reject: true });
const unavailable = () => ({ status: 503, json: { error: "ent_db_unavailable", message: "The Enterprise database is starting." } });
const unavailableWhenOpen = () => document.querySelector("#job:not([hidden]):not([data-collapsed])") ? unavailable() : null;
const running = () => ({ json: { name: jobName, running: true, exit: null, next: 1, text: "step\\n", version: S.version } });
const finished = () => {
  jobRunning = false;
  return { json: { name: jobName, running: false, exit: 0, next: 1, text: "", version: S.version } };
};
const JOB = __JOB__;          // the job route's answers, in order; the last one is kept
const STATE = __STATE__;      // the state route's answers while the Hub is away
let jobAt = 0, away = false;
window.__fake["GET /setup/api/job"] = () => {
  const make = JOB[Math.min(jobAt, JOB.length - 1)];
  const made = make();
  if (!made) return running();   // keep polling the running job until the test opens the strip
  jobAt++;
  if (made.reject || made.status) away = true; else if (jobAt > 1) away = false;
  return made;
};
let stateAt = 0;
window.__fake["GET /setup/api/state"] = () => (away && stateAt < STATE.length ? STATE[stateAt++]() : null);
"""  # transport controls: the Hub's answers over a restart

START_APPLY = """
await unlockWithCode();
location.hash = "#features";
(await until(() => $('[data-key="enterprise"] button'), "the Enterprise feature")).click();
const apply = await until(() => $('dialog[open].dialog--drawer [data-action="confirm"]:not([aria-disabled])'), "Apply enabled");
apply.click();
await until(() => window.__calls.some((c) => c.key === "POST /setup/api/modules"), "the Enterprise change to be sent");
"""  # start Enterprise through the real Features controls

OPEN_JOB = """
(await until(() => $(".chip--job:not([hidden])"), "the active job chip")).click();
await until(() => strip.getClientRects().length > 0 && !strip.hasAttribute("data-collapsed"), "the open job strip");
"""  # reveal the passively followed job the same way a user does

FOLLOW_NEXT = """
firstNextLook = looks.length;
const nextName = "__NEXT_NAME__";
let nextRunning = true;
let nextPolls = 0;
window.__patch["GET /setup/api/state"] = (j) => ({ ...j, apply: { ...j.apply, name: nextName, running: nextRunning } });
window.__fake["GET /setup/api/state"] = () => null;
window.__fake["GET /setup/api/job"] = () => {
  if (++nextPolls === 1) return { status: 503, json: { error: "ent_db_unavailable" } };
  nextRunning = false;
  return { json: { name: nextName, running: false, exit: 0, next: 1, text: "", version: S.version } };
};
await refresh();
nextEnded = !!(await maybe(() => looks.slice(firstNextLook).some((l) => l.startsWith("done|" + T("job_title_" + nextName))), 400));
"""  # a new running job is reported by state only; its first job poll is unavailable

# the page script: writes down every look of the strip (state, title, whether the lost-touch line is shown) until it is done
DRIVE = """
await pageUp();
const strip = await until(() => $("#job"), "the job strip");
const lost = $(".job__lost", strip);
const looks = [];
const note = () => {
  const lossVisible = lost.getClientRects().length > 0;
  const look = [strip.dataset.state || "", $(".job__title", strip).textContent, lossVisible, !strip.hidden].join("|");
  if (looks[looks.length - 1] !== look) looks.push(look);
};
new MutationObserver(note).observe(strip, { attributes: true, childList: true, subtree: true, characterData: true });
note();
__BEGIN__
const ended = !!(await maybe(() => looks.some((l) => l.startsWith("done|" + T("job_title___JOB_NAME__"))), 400));
let firstNextLook = null, nextEnded = null;
if (ended) { __FOLLOW_NEXT__ }
await sleep(300);
return { ended, looks, calls: window.__calls.filter((c) => /setup[/]api[/](job|state)/.test(c.key)).map((c) => c.key + ":" + c.answer).join(","), shell: document.querySelector(".shell").dataset.state || null,
  held: $$("main button[aria-disabled=true]").length, titles: looks.map((l) => l.split("|")[1]), firstNextLook, nextEnded };
"""


def run(hub, tmp_path, name, job, state, *, job_name="apply", start_apply=False, open_job=False, next_name=None):
    begin = START_APPLY if start_apply else (OPEN_JOB if open_job else "")
    script = DRIVE.replace("__BEGIN__", begin).replace("__JOB_NAME__", job_name)
    script = script.replace("__FOLLOW_NEXT__", FOLLOW_NEXT.replace("__NEXT_NAME__", next_name) if next_name else "")
    arm = ARM.replace("__JOB__", job).replace("__STATE__", state).replace("__JOB_NAME__", job_name)
    arm = arm.replace("__START_APPLY__", "true" if start_apply else "false")
    return drive(hub, tmp_path, name, script, arm)


# refused connection, then the job route answers 503 while the Hub is up but its database is not, then the finished job
@pytest.mark.parametrize("job,state,name", [
    ("[running, refused, unavailable, unavailable, finished]", "[refused, unavailable, unavailable]", "x0062_refused"),
    ("[running, unavailable, unavailable, unavailable, finished]", "[unavailable, unavailable]", "x0062_503"),
])
def test_the_page_says_the_hub_is_restarting_and_then_that_it_is_back(hub, tmp_path, job, state, name):
    out = run(hub, tmp_path, name, job, state)
    assert_restarted(out)


def test_a_503_on_the_first_poll_after_starting_enterprise_still_tracks_the_apply(hub, tmp_path):
    out = run(hub, tmp_path, "x0062_first_503", "[unavailable, finished]", "[unavailable]", start_apply=True)
    assert_restarted(out)


def test_first_poll_uses_the_running_job_name_from_state(hub, tmp_path):
    out = run(hub, tmp_path, "x0062_state_first_503", "[unavailable, finished]", "[unavailable]")
    assert_restarted(out)


def test_a_503_while_following_a_backup_does_not_say_the_hub_is_restarting(hub, tmp_path):
    out = run(hub, tmp_path, "x0062_backup_503", "[running, unavailableWhenOpen, finished]", "[]", job_name="backup", open_job=True)
    assert out["ended"], out
    assert T("restart_title") not in out["titles"], out
    assert any(look.split("|")[2] == "true" for look in out["looks"]), out
    assert out["shell"] is None and out["held"] == 0, out


@pytest.mark.parametrize("job_name,next_name,restarts", [
    ("apply", "backup", False),
    ("backup", "apply", True),
    ("apply", "apply", True),
])
def test_the_first_poll_of_a_new_passively_followed_job_uses_its_own_lifecycle(hub, tmp_path, job_name, next_name, restarts):
    out = run(hub, tmp_path, f"x0062_{job_name}_then_{next_name}", "[running, finished]", "[]", job_name=job_name, next_name=next_name)
    assert out["ended"] and out["nextEnded"], out
    assert (T("restart_title") in out["titles"][out["firstNextLook"]:]) is restarts, out
    assert out["shell"] is None and out["held"] == 0, out


def assert_restarted(out):
    assert out["ended"], "the strip never showed the end of the apply: " + repr(out)
    assert T("restart_title") in out["titles"], "the strip never said the Hub is restarting: " + repr(out["titles"])
    assert not [look for look in out["looks"] if look.split("|")[2] == "true"], "the strip said it lost touch instead of saying the restart: " + repr(out["looks"])
    assert out["shell"] is None and out["held"] == 0, "the page is left held as if the Hub were restarting: " + repr(out)


SIGNED_OUT = """[running, () => {
  window.__patch["GET /setup/api/state"] = (j) => ({ ...j, apply: { name: jobName, run: null, running: false, exit: 0, lost: false } });
  return { status: 401, json: { error: "sign in" } };
}]"""  # the restore brought back the accounts: the job's answer is refused, the state still says how the run ended


def test_a_job_that_ends_signed_out_is_told_as_done(hub, tmp_path):
    out = run(hub, tmp_path, "restore_signed_out", SIGNED_OUT, "[]", job_name="restore", open_job=True)
    assert out["ended"], out
    assert not [look for look in out["looks"] if look.split("|")[2] == "true"], out["looks"]
