"""MR-AT-ML-X0083: the Production page's pause, resume and cancel name the job and attempt they act on, and say plainly
why nothing was sent (RTA-X0083, page half). The page names the attempt in every call (the control proof, then the
command), and an attempt's job never changes, so the proof's attempt, revision and state are the page's named-job
check. Before, a proof that no longer matched said only "Stale", and a Hub too old to serve the control proof (404 on
`production/attempts/{id}/control-proof`) or a command refused because the print moved on (409) showed the Hub's raw
answer. The real Hub page; the page's `api` is replaced for the production routes only (a job with one attempt, its
proof, and the fault each case names)."""
from __future__ import annotations

import json

import pytest

from test_hub_analytics import _drive
from test_hub_page_audit import hub, hub_app  # noqa: F401 -- real Hub shell and shared browser fixtures

pytestmark = pytest.mark.browser_audit  # scheduled with the bounded browser worker partition

JOB = "11111111-1111-4111-8111-111111111111"      # the job's id
ATTEMPT = "33333333-3333-4333-8333-333333333333"  # its attempt's id
NAME = "Bracket batch"                             # the job's name, as the queue shows it

# the page script: opens the job, presses `action` (confirming the resume dialog) with the fault `fault` in place
SCRIPT = """
await until(() => window.S && window.api, "Hub ready");
window.S.modules.push({name:"print_management", on:true});
window.S.enterprise = {user:{id:"op"}, permissions:{
  "production.jobs.view":1, "production.execution.start":2, "production.execution.pause_cancel":2}};
const job = "%JOB%", attempt = "%ATTEMPT%", plate = "22222222-2222-4222-8222-222222222222";
const state = test.action === "resume" ? "paused" : "running";
const proof = {attempt_id:attempt, revision:7, state, observation_id:"44444444-4444-4444-8444-444444444444",
  circuit_id:"55555555-5555-4555-8555-555555555555", circuit_revision:3};
if (test.fault === "moved") proof.revision = 8;
const prefix = "production/attempts/" + attempt + "/";
const calls = [];
const originalApi = window.api;
window.api = async (path, payload) => {
  if (path === "production/jobs/" + job) {
    return {id:job, name:"%NAME%", state:"executing", counts:{executing:1}, revision:1, requested_quantity:1,
      plates:[{plate_id:plate, ordinal:1, state:"executing", printer_id:"P", revision:1}],
      attempts:[{attempt_id:attempt, plate_id:plate, state, revision:7, printer_id:"P"}]};
  }
  if (path === "production/status") return {state:"ENABLED", admission_open:true};
  if (path.startsWith(prefix)) {
    calls.push(path);
    if (path.includes("control-proof?")) {
      if (test.fault === "old_hub") throw window.hubError(404, {detail:"Not Found"});
      if (test.fault === "405") throw window.hubError(405, {detail:"Method Not Allowed"});
      if (test.fault === "not_found") throw window.hubError(404, {error:"not_found"});
      if (test.fault === "403") throw window.hubError(403, {error:"the print_management module is disabled"});
      return proof;
    }
    if (test.fault === "409") throw window.hubError(409, {error:"conflict"});
    return {};
  }
  return originalApi(path, payload);
};
location.hash = "#production?view=job&id=" + job;
const button = await until(() => document.querySelector('[data-attempt-id="' + attempt + '"] [data-action="' + test.action + '"]'),
  "the attempt's control");
const label = button.getAttribute("aria-label") || "";
button.click();
let dialogText = "";
if (test.action === "resume") {
  const box = await until(() => document.querySelector('dialog[open] input[name="confirm_intervention"]'), "the resume dialog");
  dialogText = box.closest("dialog").textContent;
  box.click();
  box.closest("dialog").querySelector('button[type="submit"]').click();
}
const said = await until(() => {
  const where = test.action === "resume" ? document.querySelector("dialog[open]") : document.body;
  return where && test.expect.every((t) => where.textContent.includes(t)) ? where.textContent : null;
}, "the page's answer");
return {label, dialogText, calls, said};
"""


def _run(hub, tmp_path, action, fault, expect):
    test = {"action": action, "fault": fault, "expect": expect}
    body = "const test = " + json.dumps(test) + ";\n" + SCRIPT.replace("%JOB%", JOB).replace("%ATTEMPT%", ATTEMPT).replace("%NAME%", NAME)
    return _drive(hub, tmp_path, body, look="console")


def _texts(hub_key, **v):
    from test_hub_presets_ui import T
    return T(hub_key, **v)


@pytest.mark.parametrize("action", ["pause", "cancel", "resume"])
def test_each_control_names_its_job_and_attempt(hub, tmp_path, action):
    out = _run(hub, tmp_path, action, "moved", [_texts("prod_control_changed", job=NAME, attempt=ATTEMPT)])
    assert NAME in out["label"] and ATTEMPT in out["label"], out["label"]
    if action == "resume":
        assert NAME in out["dialogText"] and ATTEMPT in out["dialogText"], out["dialogText"]
    assert out["calls"] == [f"production/attempts/{ATTEMPT}/control-proof?action={action}"], "nothing is sent"


@pytest.mark.parametrize("fault", ["old_hub", "405"])
@pytest.mark.parametrize("action", ["pause", "cancel", "resume"])
def test_a_hub_without_the_control_proof_is_named_too_old(hub, tmp_path, action, fault):
    out = _run(hub, tmp_path, action, fault, [_texts("prod_control_old_hub")])
    assert out["calls"] == [f"production/attempts/{ATTEMPT}/control-proof?action={action}"], "nothing is sent"


@pytest.mark.parametrize("action", ["pause", "cancel", "resume"])
def test_a_current_hubs_not_found_proof_is_a_print_that_moved_on_not_an_old_hub(hub, tmp_path, action):
    out = _run(hub, tmp_path, action, "not_found", [_texts("prod_control_changed", job=NAME, attempt=ATTEMPT)])
    assert _texts("prod_control_old_hub") not in out["said"], "a current Hub's not_found was named as an old Hub"
    assert out["calls"] == [f"production/attempts/{ATTEMPT}/control-proof?action={action}"], "nothing is sent"


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_a_refused_proof_shows_the_hubs_own_answer(hub, tmp_path, action):
    out = _run(hub, tmp_path, action, "403", ["print_management module is disabled"])
    assert _texts("prod_control_old_hub") not in out["said"], "a refusal of a current Hub was named as an old Hub"
    assert _texts("prod_control_changed", job=NAME, attempt=ATTEMPT) not in out["said"], out["said"]
    assert out["calls"] == [f"production/attempts/{ATTEMPT}/control-proof?action={action}"], "nothing is sent"


def test_a_command_refused_because_the_print_moved_on_says_so(hub, tmp_path):
    out = _run(hub, tmp_path, "cancel", "409", [_texts("prod_control_changed", job=NAME, attempt=ATTEMPT)])
    assert out["calls"][-1] == f"production/attempts/{ATTEMPT}/cancel"
