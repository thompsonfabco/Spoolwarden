"""PM-208 browser UI tests for Production queue, job/plate/attempt detail, 202 receipts, modals, step-up, and drain."""
import json

import pytest

from test_hub_analytics import _drive
from test_hub_page_audit import hub, hub_app  # noqa: F401 -- real Hub shell and shared browser fixtures.


pytestmark = pytest.mark.browser_audit  # Schedule with the bounded browser worker partition.
_LOOKS = ["console", "workbench", "panes", "palette"]  # All four Hub visual themes verified per UI change.


@pytest.mark.parametrize("look", _LOOKS)
def test_queue_filtering_detail_qa_202_receipts_and_accessibility(hub, tmp_path, look):
    """Verify queue filtering, holds, job/plate/attempt detail, minimal QA, 202 receipt states, themes, and 390px layout."""
    script = """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    window.S.enterprise = {
      user:{id:"op-1"},
      permissions:{
        "production.fleet.view":1,
        "production.jobs.view":1,
        "production.jobs.approve":2,
        "production.jobs.manage":2,
        "production.execution.stage":2,
        "production.execution.start":2,
        "production.execution.pause_cancel":2,
        "production.execution.reconcile":2,
        "production.quality.record":2,
        "production.submissions.reconcile":2
      }
    };
    const jobId = "11111111-1111-4111-8111-111111111111";
    const plateId = "22222222-2222-4222-8222-222222222222";
    const attemptId = "33333333-3333-4333-8333-333333333333";
    const cmdId = "44444444-4444-4444-8444-444444444444";
    let cmdState = "pending";
    let attemptState = "staged";
    let qaSaved = false;
    let qaPayload = null;
    const rawApi = window.api;
    window.api = async (path, opts = {}) => {
      if (!path.startsWith("production/")) return rawApi(path, opts);
      if (path.startsWith("production/status")) {
        return {state:"ENABLED", draining:false, admission_open:true, recovery_hold:false, work_orders_enabled:false};
      }
      if (path.startsWith("production/fleet")) {
        return {printers:[{id:"Workshop",owner_id:"op-1",family:"klipper",connectivity:"online",execution:"idle"}],more:false};
      }
      if (path.startsWith("production/jobs?")) {
        return {
          jobs:[
            {
              id:jobId, job_id:jobId, artifact_id:"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
              artifact_digest_suffix:"1234567890ab", created_at:"2026-01-01T00:00:00Z",
              destination:"hub", revision:1, recovery_held:true, recovery_disposition:null,
              counts:{held:1}, hold_reason:"recovery_hold", requested_quantity:1, accepted_quantity:0,
              unresolved_attempts_count:1, uncertain_count:0,
              latest_command:{
                command_id:cmdId, attempt_id:attemptId, plate_id:plateId,
                printer_id:"Workshop", action:"start", state:cmdState,
                revision:1, created_at:"2026-01-01T00:00:00Z"
              }
            }
          ],
          more:false
        };
      }
      if (path === "production/jobs/" + jobId) {
        return {
          id:jobId, job_id:jobId, revision:1, recovery_held:true, recovery_disposition:null,
          destination:"hub", artifact_digest_suffix:"1234567890ab", hold_reason:"recovery_hold",
          blob_hold_reason:null, work_orders_enabled:false, approval_required:false,
          counts:{assigned:1}, requested_quantity:1, accepted_quantity:0,
          plates:[{plate_id:plateId, ordinal:1, state:"assigned", printer_id:"Workshop", revision:3, expected_quantity:1}],
          attempts:[{attempt_id:attemptId, plate_id:plateId, state:attemptState, revision:1, printer_id:"Workshop"}],
          commands:[{command_id:cmdId, attempt_id:attemptId, action:"start", state:cmdState}],
          inspections: qaSaved ? [{accepted:1, rejected:0, reason:"First article verified"}] : []
        };
      }
      if (path === "production/attempts/" + attemptId + "/start") {
        cmdState = "pending";
        return {outcome:"enqueued", command_id:cmdId, state:"pending"};
      }
      if (path === "production/attempts/" + attemptId + "/quality") {
        qaPayload = opts;
        qaSaved = true;
        return {outcome:"ok", accepted:1, rejected:0};
      }
      if (path === "production/commands/" + cmdId) {
        return {command_id:cmdId, attempt_id:attemptId, action:"start", state:cmdState, attempt_state:attemptState};
      }
      if (path.startsWith("production/submission-reconciliation")) {
        return {items:[], more:false};
      }
      return {ok:true};
    };

    location.hash = "#production?view=queue&status=held";
    const jobLink = await until(() => document.querySelector('[data-production] a[href*="view=job"]'), "queue job link");
    jobLink.focus();
    const keyboard = document.activeElement === jobLink && jobLink.tabIndex === 0;
    const queueText = document.querySelector('[data-production]').textContent;
    jobLink.click();

    const detailHeading = await until(
      () => [...document.querySelectorAll('[data-production] h2, [data-production] h3')]
        .find(el => el.textContent.includes(jobId) || el.textContent.includes("Workshop")),
      "job detail view"
    );
    const root = detailHeading.closest("[data-production]");
    await until(() => root.textContent.includes("Accepted (queued)"), "job.commands correlated receipt");

    // Trigger manual start -> HTTP 202 (pending); confirm UI never claims Printing/Observed running prematurely.
    const startBtn = await until(
      () => [...root.querySelectorAll("button")].find(b => /start/i.test(b.textContent)),
      "start button"
    );
    startBtn.click();
    const confirmModal = await until(() => document.querySelector('dialog[open], [role="dialog"]'), "start modal");
    const startModalHasDigest = confirmModal.textContent.includes("1234567890ab");
    const confirmBtn = [...confirmModal.querySelectorAll("button")].find(b => /start|confirm/i.test(b.textContent));
    confirmBtn.click();

    const receiptChecks = [];
    for (const [state, expected, forbidden] of [
      ["pending", "Accepted (queued)", ["Printing", "Observed running"]],
      ["send_admitted", "Sent", ["Printing", "Observed running"]],
      ["acknowledged", "Acknowledged", ["Printing", "Observed running"]],
      ["confirmed", "Observed running", []],
      ["uncertain", "Uncertain", ["Start again", "Retry"]],
      ["rejected", "Rejected", []]
    ]) {
      cmdState = state;
      if (state === "confirmed") attemptState = "running";
      if (state === "uncertain") attemptState = "uncertain";
      if (state === "rejected") attemptState = "failed";
      location.hash = "#production?view=command&id=" + cmdId + "&step=" + state;
      await until(() => {
        const txt = document.querySelector('[data-production]')?.textContent || "";
        return txt.toLowerCase().includes(expected.toLowerCase());
      }, "receipt state " + state);
      const txt = document.querySelector('[data-production]').textContent;
      const buttons = [...document.querySelectorAll('[data-production] button')].map(b => b.textContent.trim());
      receiptChecks.push({
        state,
        hasExpected: txt.toLowerCase().includes(expected.toLowerCase()),
        noForbidden: forbidden.every(word => !txt.includes(word) && !buttons.includes(word)),
        hasReconcile: state !== "uncertain" || buttons.some(b => /reconcile/i.test(b))
      });
    }

    // Minimal QA inspection available when work_orders is disabled.
    location.hash = "#production?view=job&id=" + jobId;
    const qaBtn = await until(
      () => [...document.querySelectorAll('[data-production] button, [data-production] summary')]
        .find(el => /qa|inspect/i.test(el.textContent)),
      "minimal QA control"
    );
    const hasQa = Boolean(qaBtn);
    qaBtn.click();
    const qaModal = await until(() => document.querySelector('dialog[open] textarea[name="reason"]')?.closest("dialog"), "QA modal");
    qaModal.querySelector('input[name="accepted"]').value = "1";
    qaModal.querySelector('textarea[name="reason"]').value = "First article verified";
    [...qaModal.querySelectorAll("button")].find(b => b.type === "submit" || /record|save|confirm/i.test(b.textContent)).click();
    await until(() => qaSaved && qaPayload && qaPayload.revision === 3, "QA submitted with plate.revision");

    const themes = [];
    for (const scheme of ["light", "dark"]) {
      window.__drive(JSON.stringify({scheme, reducedMotion:"reduce"}));
      await until(
        () => matchMedia("(prefers-color-scheme: " + scheme + ")").matches &&
              matchMedia("(prefers-reduced-motion: reduce)").matches,
        "theme preferences"
      );
      const prod = document.querySelector("[data-production]");
      themes.push({
        scheme,
        noMotion: [...prod.querySelectorAll("*")].every(x => getComputedStyle(x).animationName === "none"),
        connected: prod.isConnected
      });
    }
    const layoutOverflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
    return {keyboard, queueText, startModalHasDigest, receiptChecks, hasQa, qaRevision: qaPayload?.revision, themes, overflow: layoutOverflow};
    """
    result = _drive(hub, tmp_path, script, width=390, look=look)
    assert result["keyboard"] is True
    assert result["startModalHasDigest"] is True
    assert "recovery_hold" in result["queueText"] or "Held" in result["queueText"]
    assert all(c["hasExpected"] and c["noForbidden"] and c["hasReconcile"] for c in result["receiptChecks"])
    assert result["hasQa"] is True
    assert result["qaRevision"] == 3
    assert result["themes"] == [{"scheme": s, "noMotion": True, "connected": True} for s in ("light", "dark")]
    assert result["overflow"] <= 1


def test_modals_step_up_permissions_reconciliation_and_drain_banner(hub, tmp_path):
    """Verify separate Approve/Start modals, step-up dialog, disabled explanations, reconciliation, and drain banner."""
    script = """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    window.S.enterprise = {
      user:{id:"op-2"},
      permissions:{
        "production.fleet.view":1,
        "production.jobs.view":1,
        "production.jobs.approve":2,
        "production.execution.stage":2,
        "production.execution.start":0,
        "production.submissions.reconcile":2
      }
    };
    const jobId = "55555555-5555-4555-8555-555555555555";
    const plateId = "66666666-6666-4666-8666-666666666666";
    const attemptId = "77777777-7777-4777-8777-777777777777";
    const cmdId = "88888888-8888-4888-8888-888888888888";
    const recId = "99999999-9999-4999-8999-999999999999";

    let stepUpVerified = false;
    let approveRetried = false;
    const rawFetch = window.fetch.bind(window);
    const jsonResp = (data, status = 200) => new Response(JSON.stringify(data), {
      status,
      headers: {"Content-Type": "application/json"}
    });
    window.fetch = async (input, init = {}) => {
      const url = typeof input === "string" ? input : (input?.url || "");
      if (!url.startsWith("/setup/api/production/") && url !== "/setup/api/auth/step-up/verify") {
        return rawFetch(input, init);
      }
      const path = url.slice("/setup/api/".length);
      if (path === "auth/step-up/verify") {
        stepUpVerified = true;
        return jsonResp({ok:true});
      }
      if (path.startsWith("production/status")) {
        return jsonResp({
          state:"DRAINING", draining:true, admission_open:false, recovery_hold:false, work_orders_enabled:false,
          pending_commands:2, admitted_commands:1, uncertain_commands:3
        });
      }
      if (path === "production/jobs/" + jobId) {
        return jsonResp({
          id:jobId, job_id:jobId, revision:1, recovery_held:false, recovery_disposition:null,
          destination:"hub", artifact_digest_suffix:"1234567890ab", hold_reason:null,
          blob_hold_reason:null, work_orders_enabled:false, approval_required:true,
          counts:{awaiting_approval:1}, requested_quantity:1, accepted_quantity:0,
          plates:[{plate_id:plateId, ordinal:1, state:"awaiting_approval", printer_id:"Workshop", revision:1, expected_quantity:1}],
          attempts:[{attempt_id:attemptId, plate_id:plateId, state:"staged", revision:1, printer_id:"Workshop"}],
          commands:[{command_id:cmdId, attempt_id:attemptId, action:"stage", state:"pending"}]
        });
      }
      if (path === "production/jobs/" + jobId + "/approve") {
        if (!stepUpVerified) {
          return jsonResp({error:"step_up_required", code:"step_up_required", required_aal:2, pending_ref:"su_ui", options:[{id:"totp"}]}, 403);
        }
        approveRetried = true;
        return jsonResp({outcome:"ok"});
      }
      if (path === "production/commands/" + cmdId) {
        return jsonResp({command_id:cmdId, attempt_id:attemptId, action:"stage", state:"pending"});
      }
      if (path.startsWith("production/submission-reconciliation")) {
        return jsonResp({items:[{reconciliation_id:recId, idempotency_key:"idem-ui", recovery_state:"needs_review", created_at:"2026-01-01T00:00:00Z"}], more:false});
      }
      return jsonResp({
        jobs:[{
          id:jobId, job_id:jobId, artifact_id:"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
          artifact_digest_suffix:"1234567890ab", created_at:"2026-01-01T00:00:00Z",
          destination:"hub", revision:1, recovery_held:false, recovery_disposition:null,
          counts:{awaiting_approval:1}, hold_reason:null, requested_quantity:1, accepted_quantity:0,
          unresolved_attempts_count:1, uncertain_count:0,
          latest_command:{
            command_id:cmdId, attempt_id:attemptId, plate_id:plateId,
            printer_id:"Workshop", action:"stage", state:"pending",
            revision:1, created_at:"2026-01-01T00:00:00Z"
          }
        }],
        more:false
      });
    };

    location.hash = "#production?view=job&id=" + jobId;
    const root = await until(() => document.querySelector("[data-production]"), "production root");
    const banner = await until(
      () => [...root.querySelectorAll('[role="status"], .banner, .notice, p')]
        .map(x => x.textContent).find(t => /drain/i.test(t)),
      "drain banner"
    );
    const drainNoFalseStop = !/stopped/i.test(banner) && banner.includes("Pending: 2") && banner.includes("Admitted: 1") && banner.includes("Uncertain: 3");
    const jobCmdCorrelated = Boolean(await until(() => root.textContent.includes("Accepted (queued)"), "job detail correlated command"));

    // Permission-aware disabled Start control with explanation.
    const startBtn = [...root.querySelectorAll("button")].find(b => /start/i.test(b.textContent));
    const startDisabledExplained = Boolean(startBtn && startBtn.disabled && (startBtn.title || startBtn.getAttribute("aria-describedby") || root.textContent.match(/permission|approve|authorized/i)));

    // Separate Approve modal triggering 403 step_up_required -> entStepUpDialog.
    const approveBtn = await until(
      () => [...root.querySelectorAll("button")].find(b => /approve/i.test(b.textContent)),
      "approve button"
    );
    approveBtn.click();
    const approveModal = await until(() => document.querySelector('dialog[open], [role="dialog"]'), "approve modal");
    const confirmApprove = [...approveModal.querySelectorAll("button")].find(b => /approve|confirm/i.test(b.textContent));
    confirmApprove.click();
    const stepUpInput = await until(
      () => document.querySelector('dialog[open] input[name="step_up_code"]'),
      "real entStepUpDialog rendered"
    );
    const stepUpDialogShown = Boolean(stepUpInput);
    stepUpInput.value = "123456";
    const stepUpDialog = stepUpInput.closest("dialog");
    const stepUpConfirm = [...stepUpDialog.querySelectorAll("button")].find(b => b.type === "submit" || /confirm|verify/i.test(b.textContent));
    stepUpConfirm.click();
    await until(() => stepUpVerified && approveRetried, "step-up verified and approve retried");

    // Reload recovery on #production?view=command&id=...
    location.hash = "#production?view=command&id=" + cmdId;
    const cmdText = await until(() => {
      const t = document.querySelector("[data-production]")?.textContent || "";
      return t.includes("Accepted (queued)") ? t : null;
    }, "recovered durable command receipt");

    // Submission reconciliation view separated from explicit new order.
    location.hash = "#production?view=reconciliation";
    const recText = await until(() => {
      const t = document.querySelector("[data-production]")?.textContent || "";
      return t.includes(recId) && t.includes("idem-ui") && t.includes("needs_review") ? t : null;
    }, "submission reconciliation view");

    return {drainNoFalseStop, jobCmdCorrelated, startDisabledExplained, stepUpDialogShown, stepUpVerified, approveRetried, cmdRecovered:Boolean(cmdText), recSeparated:Boolean(recText)};
    """
    result = _drive(hub, tmp_path, script, width=1280, look="console")
    assert all(result.values()), result


@pytest.mark.parametrize(("action", "failure"), [
    ("pause", None), ("cancel", None), ("resume", None), ("pause", "attempt_id"),
    ("cancel", "revision"), ("pause", "state"), ("resume", "circuit_id"),
])
def test_x0027_attempt_controls_require_current_proof(hub, tmp_path, action, failure):
    script = "const test = " + json.dumps({"action": action, "failure": failure}) + ";\n" + """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    window.S.enterprise = {user:{id:"op"}, permissions:{
      "production.jobs.view":1, "production.execution.start":2, "production.execution.pause_cancel":2
    }};
    const job = "11111111-1111-4111-8111-111111111111";
    const plate = "22222222-2222-4222-8222-222222222222";
    const attempt = "33333333-3333-4333-8333-333333333333";
    const observation = "44444444-4444-4444-8444-444444444444";
    const circuit = "55555555-5555-4555-8555-555555555555";
    const state = test.action === "resume" ? "paused" : "running";
    const proof = {attempt_id:attempt, revision:7, state, observation_id:observation,
      circuit_id:circuit, circuit_revision:3};
    if (test.failure) proof[test.failure] = ({attempt_id:plate, revision:8, state:"paused", circuit_id:null})[test.failure];
    const prefix = "production/attempts/" + attempt + "/";
    const calls = [];
    const originalApi = window.api;
    window.api = async (path, payload) => {
      if (path === "production/jobs/" + job) {
        return {id:job, state:"executing", counts:{executing:1}, revision:1, requested_quantity:1,
          plates:[{plate_id:plate, ordinal:1, state:"executing", printer_id:"P", revision:1}],
          attempts:[{attempt_id:attempt, plate_id:plate, state, revision:7, printer_id:"P"}]};
      }
      if (path === "production/status") return {state:"ENABLED", admission_open:true};
      if (path.startsWith(prefix)) {
        calls.push({path, payload:payload ?? null});
        return path.includes("control-proof?") ? proof : {};
      }
      return originalApi(path, payload);
    };
    location.hash = "#production?view=job&id=" + job;
    const button = await until(
      () => document.querySelector('[data-attempt-id="' + attempt + '"] [data-action="' + test.action + '"]'),
      "attempt control"
    );
    button.click();
    if (test.action === "resume") {
      const box = await until(() => document.querySelector('dialog[open] input[name="confirm_intervention"]'),
        "intervention checkbox");
      box.click();
      box.closest("dialog").querySelector('button[type="submit"]').click();
    } else button.click();
    if (test.failure) {
      const message = window.SW.t("prod_control_changed", {job, attempt});
      await until(() => (test.action === "resume" ? document.querySelector("dialog[open]") : document.body)
        ?.textContent.includes(message), "stale proof refusal");
    } else {
      await until(() => calls.some(call => call.path === prefix + test.action), "physical command request");
    }
    return calls;
    """
    calls = _drive(hub, tmp_path, script, look="console")
    attempt = "33333333-3333-4333-8333-333333333333"
    prefix = f"production/attempts/{attempt}/"
    expected = [{"path": f"{prefix}control-proof?action={action}", "payload": None}]
    if failure is None:
        payload = {"revision": 7, "observation_id": "44444444-4444-4444-8444-444444444444"}
        if action == "resume":
            payload.update(confirm_intervention=True, circuit_id="55555555-5555-4555-8555-555555555555",
                           circuit_revision=3)
        expected.append({"path": f"{prefix}{action}", "payload": payload})
    assert calls == expected


def test_a_submission_that_cannot_be_resolved_yet_says_what_to_do(hub, tmp_path):
    script = """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    window.S.enterprise = {user:{id:"op-2"},
      permissions:{"production.jobs.view":1, "production.submissions.reconcile":2}};
    const rawFetch = window.fetch.bind(window);
    const jsonResp = (data, status = 200) => new Response(JSON.stringify(data),
      {status, headers: {"Content-Type": "application/json"}});
    window.fetch = async (input, init = {}) => {
      const url = typeof input === "string" ? input : (input?.url || "");
      if (!url.startsWith("/setup/api/production/")) return rawFetch(input, init);
      if (url.endsWith("/resolve")) return jsonResp({error:"conflict"}, 409);
      if (url.includes("submission-reconciliation")) {
        return jsonResp({items:[{reconciliation_id:"99999999-9999-4999-8999-999999999999", idempotency_key:"k"}]});
      }
      return jsonResp({state:"OPEN", jobs:[], more:false});
    };
    location.hash = "#production?view=reconciliation";
    const open = await until(() => document.querySelector('[data-production] [data-action="resolve-submission"]'), "row");
    open.click();
    const dialog = await until(() => document.querySelector("dialog[open]"), "resolve window");
    dialog.querySelector("textarea").value = "checked the printer";
    dialog.querySelector("textarea").dispatchEvent(new Event("input", {bubbles: true}));
    [...dialog.querySelectorAll("button")].find(b => /reconcile/i.test(b.textContent)).click();
    return {text: await until(() => /conflict|cannot be recorded/i.test(dialog.textContent) && dialog.textContent, "answer")};
    """
    text = _drive(hub, tmp_path, script, width=1280, look="console")["text"]
    assert "cannot be recorded yet" in text and "Open the job" in text, text


def test_a_refused_hold_says_more_than_the_bare_word(hub, tmp_path):
    script = """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    window.S.enterprise = {user:{id:"op-2"},
      permissions:{"production.jobs.view":1, "production.jobs.manage":2}};
    const jobId = "55555555-5555-4555-8555-555555555555";
    const rawFetch = window.fetch.bind(window);
    const jsonResp = (data, status = 200) => new Response(JSON.stringify(data),
      {status, headers: {"Content-Type": "application/json"}});
    window.fetch = async (input, init = {}) => {
      const url = typeof input === "string" ? input : (input?.url || "");
      if (!url.startsWith("/setup/api/production/")) return rawFetch(input, init);
      if (url.endsWith("/hold")) return jsonResp({error:"conflict"}, 409);
      if (url.includes("jobs/" + jobId)) {
        return jsonResp({id:jobId, job_id:jobId, revision:1, destination:"hub", counts:{queued:1},
          plates:[], attempts:[], commands:[]});
      }
      return jsonResp({state:"OPEN", jobs:[], more:false});
    };
    location.hash = "#production?view=job&id=" + jobId;
    const hold = await until(() => document.querySelector('[data-production] [data-action="hold"]'), "hold button");
    hold.click();
    const dialog = await until(() => document.querySelector("dialog[open]"), "hold window");
    dialog.querySelector("textarea").value = "wait";
    dialog.querySelector("textarea").dispatchEvent(new Event("input", {bubbles: true}));
    [...dialog.querySelectorAll("button")].find(b => /hold/i.test(b.textContent)).click();
    return {text: await until(() => /conflict|Nothing was changed/.test(dialog.textContent) && dialog.textContent, "answer")};
    """
    text = _drive(hub, tmp_path, script, width=1280, look="console")["text"]
    assert "Nothing was changed: this does not fit" in text, text
