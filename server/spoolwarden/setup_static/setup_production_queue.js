// Production queue, job/plate/attempt execution, command receipts, and submission reconciliation views.
import { productionApi as api, h, hubText, S } from "./setup_core.js";
import { later } from "./setup_regions.js";
import { renderAutomationPanel } from "./setup_production_work_orders.js";

const SW = globalThis.SW; // The Hub's active theme, language and accessible status components.
const QUEUE_PAGE = 25; // Bounded page size for queue listings.
const CMD_POLL_MS = 1500; // Polling interval for non-terminal durable command receipts.
const JOB_STATES = ["awaiting_approval", "held", "queued", "assigned", "executing", "quality_review", "rework_required", "uncertain", "recovery_held", "accepted", "cancelled"]; // Queue state filter options.
const TERMINAL_CMD_STATES = new Set(["confirmed", "uncertain", "rejected", "cancelled"]); // Command states that stop receipt polling.
const RECONCILE_TARGETS = ["completed", "failed", "cancelled", "paused", "running", "not_started"]; // Allowed target states for attempt reconciliation.
const CMD_OUTCOMES = ["confirmed", "rejected"]; // Allowed command outcomes for attempt reconciliation.
const SUB_RESOLUTIONS = ["retained_original", "already_fulfilled", "unresolved", "explicit_new_order"]; // Allowed submission reconciliation resolutions.

function permLevel(action) {
  const enterprise = S?.enterprise, user = enterprise?.user;
  if (!S?.modules?.some(m => m.name === "print_management" && m.on === true) || !user?.id ||
      user.restrictions?.length || user.must_change_password || user.mfa_enroll_required) return 0;
  return Number(enterprise.permissions?.[action] || 0);
}

function link(args) {
  const query = new URLSearchParams();
  for (const [k, v] of Object.entries(args)) if (v != null && v !== "") query.set(k, String(v));
  return "#production" + (query.size ? "?" + query : "");
}

function stamp(value) {
  return value ? h("time", { dateTime: value }, new Date(value).toLocaleString(document.documentElement.lang))
    : SW.t("common_unknown");
}

function stateBadge(state) {
  const s = String(state || "unknown").toLowerCase();
  const word = ["approved", "completed", "confirmed", "validated"].includes(s) ? "ok"
    : ["running", "claimed", "send_admitted", "acknowledged"].includes(s) ? "running"
    : ["held", "recovery_held", "uncertain", "paused", "pending"].includes(s) ? "needs_look"
    : ["failed", "rejected", "cancelled"].includes(s) ? "offline"
    : "note";
  return SW.status(word, { small: true, text: s });
}

function jobStatus(job) {
  if (job?.recovery_held) return "recovery_held";
  if ((job?.uncertain_count || 0) > 0) return "uncertain";
  if (job?.hold_reason) return "held";
  if (job?.counts && typeof job.counts === "object") {
    const known = JOB_STATES.find(s => job.counts[s] > 0);
    if (known) return known;
    const any = Object.keys(job.counts).find(s => job.counts[s] > 0);
    if (any) return any;
  }
  return job?.state || job?.status || "unknown";
}

function permNote(cap) {
  return h("p", { class: "muted", role: "status" }, SW.t("prod_perm_missing", { cap }));
}

function workOrdersEnabled() {
  const st = S?.production?.status || S?.print_management?.status;
  if (st?.work_orders_enabled === true) return true;
  const caps = st?.capabilities;
  return Array.isArray(caps) ? caps.includes("work_orders") : Boolean(caps?.work_orders === true);
}

function pager(args, offset, more) {
  return h("nav", { "aria-label": SW.t("prod_pages") },
    offset > 0 && h("a", { class: "btn", href: link({ ...args, offset: Math.max(0, offset - QUEUE_PAGE) }) }, SW.t("common_previous")),
    more && h("a", { class: "btn", href: link({ ...args, offset: offset + QUEUE_PAGE }) }, SW.t("common_next")));
}

function watchLifecycle(root, onStop) {
  let stopped = false;
  const stop = () => {
    if (stopped) return;
    stopped = true;
    observer.disconnect();
    window.removeEventListener("pagehide", stop);
    onStop();
  };
  const observer = new MutationObserver(() => { if (!root.isConnected) stop(); });
  queueMicrotask(() => {
    if (!root.isConnected) { stop(); return; }
    observer.observe(root.parentNode, { childList: true });
    window.addEventListener("pagehide", stop);
  });
  return () => stopped;
}

function commandLabel(cmd) {
  const st = cmd.state;
  if (st === "pending") return SW.t("prod_cmd_pending");
  if (st === "claimed") return SW.t("prod_cmd_claimed");
  if (st === "send_admitted") return SW.t("prod_cmd_send_admitted");
  if (st === "acknowledged") return SW.t("prod_cmd_acknowledged");
  if (st === "confirmed") {
    return cmd.attempt_state === "running"
      ? SW.t("prod_cmd_observed_running")
      : SW.t("prod_cmd_confirmed", { state: cmd.attempt_state || SW.t("common_unknown") });
  }
  if (st === "uncertain") return SW.t("prod_cmd_uncertain");
  if (st === "rejected" || st === "cancelled") {
    return SW.t("prod_cmd_rejected_cancelled") + (cmd.reason || cmd.error ? " — " + (cmd.reason || cmd.error) : "");
  }
  return st || SW.t("common_unknown");
}

function renderReceiptBox(cmd, onReconcile) {
  const box = h("div", { class: "card", "data-command-receipt": cmd.id || cmd.command_id || "" });
  const title = h("h3", {}, SW.t("prod_cmd_receipt_title"));
  const badge = stateBadge(cmd.state);
  const text = h("p", { role: "status" }, commandLabel(cmd));
  const meta = h("dl", {},
    h("dt", {}, SW.t("prod_cmd_id")), h("dd", { class: "mono" }, cmd.id || cmd.command_id || SW.t("common_unknown")),
    h("dt", {}, SW.t("prod_cmd_action")), h("dd", {}, cmd.action || cmd.operation || SW.t("common_unknown")),
    h("dt", {}, SW.t("prod_reported")), h("dd", {}, stamp(cmd.updated_at || cmd.created_at)));
  box.append(title, badge, text, meta);
  if (cmd.state === "uncertain" && onReconcile) {
    if (permLevel("production.execution.reconcile") >= 2) {
      box.append(SW.btn(SW.t("prod_action_reconcile"), { cls: "btn--danger btn--solid", action: "reconcile", run: onReconcile }));
    } else {
      box.append(permNote("production.execution.reconcile"));
    }
  }
  return box;
}

function mountCommandPoller(container, commandId, onReconcile, isStopped) {
  let timer = 0;
  const clear = () => clearTimeout(timer);
  async function poll() {
    if (isStopped()) return;
    try {
      const cmd = await api("production/commands/" + encodeURIComponent(commandId));
      if (isStopped() || !container.isConnected) return;
      container.replaceChildren(renderReceiptBox(cmd, onReconcile));
      if (!TERMINAL_CMD_STATES.has(cmd.state)) {
        timer = setTimeout(poll, CMD_POLL_MS);
      }
    } catch (e) {
      if (isStopped() || !container.isConnected) return;
      container.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    }
  }
  later(Promise.resolve().then(poll));
  return clear;
}

// `commandId` is the attempt's command a person has to settle with it (an uncertain one), else nothing
async function openReconcileModal(attempt, commandId, opener, onDone) {
  const target = SW.field({
    type: "select",
    name: "target_state",
    label: SW.t("prod_reconcile_target"),
    options: RECONCILE_TARGETS.map(v => ({ value: v, label: v })),
  });
  const runId = SW.field({ name: "run_identity", label: SW.t("prod_reconcile_run_id"), optional: true, value: attempt.run_identity || "",
    hint: SW.t(attempt.run_identity ? "prod_reconcile_run_hint" : "prod_reconcile_run_none") });
  const cmdOutcome = commandId ? SW.field({
    type: "select",
    name: "command_outcome",
    label: SW.t("prod_reconcile_cmd_outcome"),
    options: [{ value: "", label: "—" }, ...CMD_OUTCOMES.map(v => ({ value: v, label: v }))],
    check: v => (v ? null : SW.t("prod_reconcile_cmd_required")),
  }) : null;
  const evidence = SW.field({
    type: "textarea",
    name: "evidence",
    label: SW.t("prod_reconcile_evidence"),
    check: v => (v.trim() ? null : SW.t("prod_reason_required")),
  });
  await SW.ask({
    kind: "entry",
    title: SW.t("prod_reconcile_title"),
    text: SW.t("prod_reconcile_text"),
    fields: [target, runId, cmdOutcome, evidence].filter(Boolean),
    confirm: SW.t("prod_action_reconcile"),
    opener,
    run: async (values) => {
      const [targetState, runIdentity] = values, ev = values[values.length - 1];
      const body = { revision: Number(attempt.revision || 1), target_state: targetState, evidence: ev.trim() };
      if (runIdentity.trim()) body.run_identity = runIdentity.trim();
      if (commandId) Object.assign(body, { command_id: commandId, command_outcome: values[2] });
      await api(`production/attempts/${encodeURIComponent(attempt.attempt_id || attempt.id)}/reconcile`, body);
      SW.toast(SW.t("prod_reconcile_done"), "ok");
      if (onDone) await onDone();
    },
  });
}

// D860: material a restore holds as uncertain is released, or kept for its print, after the attempt is settled.
async function openReservationModal(reservation, choice, opener, onDone) {
  const evidence = SW.field({
    type: "textarea",
    name: "evidence",
    label: SW.t("prod_reconcile_evidence"),
    check: v => (v.trim() ? null : SW.t("prod_reason_required")),
  });
  await SW.ask({
    kind: "entry",
    title: SW.t(choice === "keep" ? "prod_reservation_keep" : "prod_reservation_release"),
    text: SW.t(choice === "keep" ? "prod_reservation_keep_text" : "prod_reservation_release_text",
      { grams: reservation.reserved_g }),
    fields: [evidence],
    confirm: SW.t(choice === "keep" ? "prod_reservation_keep" : "prod_reservation_release"),
    opener,
    run: async ([ev]) => {
      await api(`production/reservations/${encodeURIComponent(reservation.reservation_id)}/reconcile`,
        { choice, evidence: ev.trim() });
      SW.toast(SW.t("prod_reservation_done"), "ok");
      if (onDone) await onDone();
    },
  });
}

function renderHeldMaterial(attempt, reload) {
  const held = attempt.uncertain_reservations || [];
  // Keep needs a print that started; release needs one that no longer holds the printer.
  const choices = [
    ...(["completed", "failed", "cancelled", "not_started"].includes(attempt.state) ? ["release"] : []),
    ...(attempt.state === "not_started" ? [] : ["keep"]),
  ];
  return held.map(reservation => {
    const box = h("div", { class: "banner banner--warn", role: "status" },
      SW.icon("warning", "icon--s"),
      h("p", { class: "banner__text" }, SW.t("prod_reservation_held",
        { grams: reservation.reserved_g, channel: reservation.channel })));
    if (attempt.state === "uncertain") return [box, h("p", { class: "muted" }, SW.t("prod_reservation_after_attempt"))];
    if (permLevel("production.execution.reconcile") < 2) return [box, permNote("production.execution.reconcile")];
    return [box, h("div", { class: "actions" }, choices.map(choice => SW.btn(
      SW.t(choice === "keep" ? "prod_reservation_keep" : "prod_reservation_release"), {
        action: "reservation-" + choice,
        run: e => openReservationModal(reservation, choice, e.currentTarget, reload),
      })))];
  }).flat();
}

async function openReadinessModal(printerId, plate, opener, onDone) {
  const checks = [
    ["bed_cleared", SW.t("prod_check_bed_cleared")],
    ["plate_checked", SW.t("prod_check_plate_checked")],
    ["tool_checked", SW.t("prod_check_tool_checked")],
    ["filament_checked", SW.t("prod_check_filament_checked")],
    ["area_safe", SW.t("prod_check_area_safe")],
  ].map(([name, label]) => SW.check({ name, label }));
  const body = h("div", {}, ...checks);
  const url = `production/fleet/${encodeURIComponent(printerId)}/readiness`;
  let given;    // the server's own values for this plate: what it does not give is not sent
  try {
    given = await api(url, { review_plate_id: plate.plate_id || plate.id });
  } catch (e) {
    if (e.status !== 404) return SW.toast(hubText(e.message), "bad");
    given = {};
  }
  const lacks = v => v === undefined || v === null || v === "";
  const missing = ["plate_revision", "qualification_id", "idle_generation", "circuit_id", "circuit_revision"]
    .filter(name => lacks(given[name])).map(name => SW.t("prod_value_" + name));
  const unset = ["configuration", "tool", "slot", "mapping", "physical_revision"].filter(name => lacks(given.snapshot?.[name]));
  if (unset.length) missing.push(SW.t("prod_value_snapshot"));
  const asked = SW.ask({
    kind: "entry",
    title: SW.t("prod_readiness_title"),
    text: SW.t("prod_readiness_text", { printer: printerId }),
    body,
    confirm: SW.t("prod_action_confirm_readiness"),
    opener,
    run: async (_vals, { result }) => {
      if (missing.length) return false;
      if (checks.some(c => !c._control.checked)) {
        SW.result(result, "bad", SW.t("prod_readiness_all_required"));
        return false;
      }
      const checklist = Object.fromEntries(checks.map(c => [c._control.name, true]));
      const { plate_id, plate_revision, qualification_id, idle_generation, snapshot, circuit_id, circuit_revision } = given;
      await api(url, { plate_id, plate_revision, qualification_id, idle_generation, snapshot, circuit_id, circuit_revision, checklist });
      SW.toast(SW.t("prod_readiness_done"), "ok");
      if (onDone) await onDone();
    },
  });
  if (missing.length) {
    SW.disable(body.closest("dialog").querySelector('[data-action="confirm"]'),
      SW.t("prod_readiness_missing", { values: missing.join(", ") }));
  }
  await asked;
}

async function openStartModal(job, plate, attempt, opener, onCommand) {
  const actor = S?.enterprise?.user?.username || S?.enterprise?.user?.id || SW.t("common_unknown");
  const digest = String(job.artifact_digest_suffix || job.artifact_digest || plate.artifact_digest || attempt.artifact_digest || "");
  const preview = h("dl", {},
    h("dt", {}, SW.t("prod_start_digest")), h("dd", { class: "mono" }, digest ? digest.slice(-12) : SW.t("common_unknown")),
    h("dt", {}, SW.t("prod_printer")), h("dd", {}, plate.printer_id || attempt.printer_id || SW.t("common_unknown")),
    h("dt", {}, SW.t("prod_plate")), h("dd", { class: "mono" }, plate.plate_id || plate.id || attempt.plate_id || SW.t("common_unknown")),
    h("dt", {}, SW.t("prod_readiness_expiry")), h("dd", {}, stamp(attempt.readiness_expires_at || plate.readiness_expires_at)),
    h("dt", {}, SW.t("prod_state_age")), h("dd", {}, stamp(attempt.updated_at || attempt.created_at)),
    h("dt", {}, SW.t("prod_actor")), h("dd", {}, actor));
  await SW.ask({
    kind: "entry",
    title: SW.t("prod_start_title"),
    text: SW.t("prod_start_text"),
    body: preview,
    confirm: SW.t("prod_action_start"),
    opener,
    run: async () => {
      const payload = { revision: Number(attempt.revision || 1) };
      if (attempt.readiness_id || plate.readiness_id) payload.readiness_id = attempt.readiness_id || plate.readiness_id;
      const res = await api(`production/attempts/${encodeURIComponent(attempt.attempt_id || attempt.id)}/start`, payload);
      if (res && (res.command_id || res.id)) await onCommand(res.command_id || res.id, res);
    },
  });
}

// RTA-X0083: pause, resume and cancel name the job and attempt; the page names the attempt in every call and an attempt's
// job never changes, so the proof's attempt, revision and state are the named-job check. Why nothing was sent, in words.
const jobName = (job) => job.name || job.id || job.job_id;
const controlLabel = (actionKey, job, attemptId) => SW.t("prod_control_label", { action: SW.t(actionKey), job: jobName(job), attempt: attemptId });
const controlChanged = (job, attemptId) => SW.t("prod_control_changed", { job: jobName(job), attempt: attemptId });
// a refused control: a Hub with no control-proof route (404 without the Hub's not_found) is too old; a 409, or an attempt
// the Hub no longer has, is a print that moved on; anything else is the Hub's own answer
function controlRefusal(e, job, attemptId) {
  if (e && e.oldHub) return SW.t("prod_control_old_hub");
  if (e && (e.status === 409 || (e.status === 404 && e.data && e.data.error === "not_found"))) return controlChanged(job, attemptId);
  return hubText(e.message);
}

async function controlPayload(attempt, action) {
  const id = attempt.attempt_id || attempt.id;
  const revision = Number(attempt.revision);
  const proof = await api(`production/attempts/${encodeURIComponent(id)}/control-proof?action=${action}`).catch((e) => {
    if (e && (e.status === 404 || e.status === 405) && !(e.data && e.data.error === "not_found")) e.oldHub = true;
    throw e;
  });
  if (!Number.isSafeInteger(revision) || revision < 1 || proof?.attempt_id !== id ||
      proof.revision !== revision || proof.state !== attempt.state || !proof.observation_id) {
    return null;
  }
  const payload = { revision, observation_id: proof.observation_id };
  if (action === "resume") {
    if (!proof.circuit_id || !Number.isSafeInteger(proof.circuit_revision) || proof.circuit_revision < 1) {
      return null;
    }
    Object.assign(payload, {
      confirm_intervention: true, circuit_id: proof.circuit_id, circuit_revision: proof.circuit_revision,
    });
  }
  return payload;
}

async function openResumeModal(job, attempt, opener, onCommand) {
  const attemptId = attempt.attempt_id || attempt.id;
  const confirmCheck = SW.check({ name: "confirm_intervention", label: SW.t("prod_resume_confirm_check") });
  await SW.ask({
    kind: "entry",
    title: SW.t("prod_resume_title"),
    text: SW.t("prod_resume_text"),
    body: h("div", {}, h("p", {}, SW.t("prod_control_names", { job: jobName(job), attempt: attemptId })), confirmCheck),
    confirm: SW.t("prod_action_resume"),
    opener,
    run: async (_vals, { result }) => {
      if (!confirmCheck._control.checked) {
        SW.result(result, "bad", SW.t("prod_resume_confirm_required"));
        return false;
      }
      let res;
      try {
        const payload = await controlPayload(attempt, "resume");
        if (!payload) {
          SW.result(result, "bad", controlChanged(job, attemptId));
          return false;
        }
        res = await api(`production/attempts/${encodeURIComponent(attemptId)}/resume`, payload);
      } catch (e) {
        if (e && e.locked) throw e;
        SW.result(result, "bad", controlRefusal(e, job, attemptId));
        return false;
      }
      if (res && (res.command_id || res.id)) await onCommand(res.command_id || res.id, res);
    },
  });
}

async function openQaModal(plate, attempt, opener, onDone) {
  const accepted = SW.field({
    type: "number",
    name: "accepted",
    label: SW.t("prod_qa_accepted"),
    value: "0",
    check: v => (/^\d+$/.test(v.trim()) ? null : SW.t("prod_qa_count_invalid")),
  });
  const rejected = SW.field({
    type: "number",
    name: "rejected",
    label: SW.t("prod_qa_rejected"),
    value: "0",
    check: v => (/^\d+$/.test(v.trim()) ? null : SW.t("prod_qa_count_invalid")),
  });
  const uninspected = SW.field({
    type: "number",
    name: "uninspected",
    label: SW.t("prod_qa_uninspected"),
    optional: true,
    value: "",
    check: v => (!v.trim() || /^\d+$/.test(v.trim()) ? null : SW.t("prod_qa_count_invalid")),
  });
  const materialLot = SW.field({
    name: "material_lot",
    label: SW.t("prod_qa_material_lot"),
    optional: true,
    value: "",
  });
  const qualificationId = SW.field({
    name: "qualification_id",
    label: SW.t("prod_qa_qualification_id"),
    optional: true,
    value: "",
    mono: true,
  });
  const defectCodes = SW.field({
    name: "defect_codes",
    label: SW.t("prod_qa_defect_codes"),
    optional: true,
    value: "",
    mono: true,
  });
  const reason = SW.field({
    type: "textarea",
    name: "reason",
    label: SW.t("prod_qa_reason"),
    check: v => (v.trim() ? null : SW.t("prod_reason_required")),
  });
  await SW.ask({
    kind: "entry",
    title: SW.t("prod_qa_title"),
    text: SW.t("prod_qa_text"),
    fields: [accepted, rejected, uninspected, materialLot, qualificationId, defectCodes, reason],
    confirm: SW.t("prod_action_record_qa"),
    opener,
    run: async ([acc, rej, uninsp, lot, qual, defects, rsn]) => {
      const payload = {
        revision: Number(plate?.revision || attempt.revision || 1),
        accepted: Number.parseInt(acc, 10),
        rejected: Number.parseInt(rej, 10),
        reason: rsn.trim(),
      };
      if (uninsp.trim()) payload.uninspected = Number.parseInt(uninsp.trim(), 10);
      if (lot.trim()) payload.material_lot = lot.trim();
      if (qual.trim()) payload.qualification_id = qual.trim();
      if (defects.trim()) payload.defect_codes = defects.split(",").map(s => s.trim()).filter(Boolean);
      await api(`production/attempts/${encodeURIComponent(attempt.attempt_id || attempt.id)}/quality`, payload);
      SW.toast(SW.t("prod_qa_done"), "ok");
      if (onDone) await onDone();
    },
  });
}

export function renderQueueView(root, query) {
  if (permLevel("production.jobs.view") < 1) {
    root.append(permNote("production.jobs.view"));
    return;
  }
  const filter = query.get("status") || "";
  const offset = Math.min(1000000, Math.max(0, Number.parseInt(query.get("offset"), 10) || 0));
  const select = SW.field({
    type: "select",
    name: "status",
    label: SW.t("prod_queue_filter"),
    value: filter,
    options: [{ value: "", label: SW.t("prod_queue_all") }, ...JOB_STATES.map(s => ({ value: s, label: s }))],
  });
  select._control.addEventListener("change", () => {
    location.hash = link({ view: "queue", status: select._control.value });
  });
  const autoSlot = h("div", { class: "stack" });
  renderAutomationPanel(autoSlot);
  const onStatus = () => { if (autoSlot.isConnected) renderAutomationPanel(autoSlot); };
  root.addEventListener("prod-status-updated", onStatus);
  const list = h("div", { "aria-live": "polite", "aria-busy": "true" });
  root.append(autoSlot, h("h2", {}, SW.t("prod_queue")), select, list);

  let stopPoll = false;
  watchLifecycle(root, () => {
    stopPoll = true;
    root.removeEventListener("prod-status-updated", onStatus);
  });

  async function load() {
    const params = new URLSearchParams({ offset: String(offset), limit: String(QUEUE_PAGE) });
    if (JOB_STATES.includes(filter)) params.set("status", filter);
    try {
      const data = await api("production/jobs?" + params);
      if (stopPoll || !root.isConnected) return;
      const jobs = data.jobs || data.items || [];
      const rows = jobs.map(j => {
        const jobId = j.id || j.job_id;
        const qty = `${j.accepted_quantity ?? 0}/${j.requested_quantity ?? j.quantity ?? 1}`;
        const holdReason = j.hold_reason || (Array.isArray(j.hold_reasons) ? j.hold_reasons.filter(Boolean).join(", ") : j.hold_reasons) || "";
        const cmdId = j.latest_command?.command_id || j.latest_command_id;
        const cmdState = j.latest_command?.state || j.latest_command_state;
        const cmd = cmdId
          ? h("a", { href: link({ view: "command", id: cmdId }) }, stateBadge(cmdState || "pending"))
          : (cmdState ? stateBadge(cmdState) : null);
        return h("li", {},
          h("a", { href: link({ view: "job", id: jobId }) }, j.name || jobId), " ",
          stateBadge(jobStatus(j)), " · ",
          SW.t("prod_qty_summary", { qty }),
          j.destination ? " · " + j.destination : "",
          holdReason ? " · " + SW.t("prod_hold_reason_inline", { reason: holdReason }) : "",
          cmd ? [" · ", cmd] : null);
      });
      list.replaceChildren(
        rows.length ? h("ul", {}, rows) : h("p", {}, SW.t("prod_queue_empty")),
        pager({ view: "queue", status: filter }, offset, Boolean(data.more)),
      );
    } catch (e) {
      if (stopPoll || !root.isConnected) return;
      list.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    } finally {
      list.setAttribute("aria-busy", "false");
    }
  }
  later(load());
}

function renderAttempt(job, plate, attempt, query, reload, pollers, isStopped) {
  const attemptId = attempt.attempt_id || attempt.id;
  const item = h("li", { "data-attempt-id": attemptId });
  const receiptSlot = h("div", {});
  const isUncertain = attempt.state === "uncertain";
  const jobId = job.id || job.job_id;
  const attemptCmd = (job.commands || []).find(c => c.attempt_id === attemptId);
  const latestCmdId = attemptCmd?.command_id || attemptCmd?.id || attempt.latest_command_id;
  const uncertainCmd = (job.commands || []).find(c => c.attempt_id === attemptId && c.state === "uncertain");
  let dispatching = false;
  item.append(
    h("div", {}, h("span", { class: "mono" }, attemptId), " ", stateBadge(attempt.state), " · ", stamp(attempt.updated_at || attempt.created_at)),
  );

  async function dispatchAction(action) {
    if (dispatching) return;
    dispatching = true;
    try {
      const payload = action === "stage"
        ? { revision: Number(attempt.revision || 1) }
        : await controlPayload(attempt, action);
      if (!payload) {
        SW.toast(action === "stage" ? SW.t("prod_stale") : controlChanged(job, attemptId), "bad");
        return;
      }
      const res = await api(`production/attempts/${encodeURIComponent(attemptId)}/${action}`, payload);
      const cmdId = res?.command_id || res?.id;
      if (cmdId) location.hash = link({ view: "job", id: jobId, command: cmdId, attempt: attemptId });
      else await reload();
    } catch (e) {
      SW.toast(action === "stage" ? hubText(e.message) : controlRefusal(e, job, attemptId), "bad");
    } finally {
      dispatching = false;
    }
  }

  if (isUncertain) {
    item.append(h("div", { class: "banner banner--warn", role: "status" },
      SW.icon("warning", "icon--s"),
      h("p", { class: "banner__text" }, SW.t("prod_attempt_uncertain_banner"))));
    if (permLevel("production.execution.reconcile") >= 2) {
      item.append(SW.btn(SW.t("prod_action_reconcile"), {
        cls: "btn--danger btn--solid",
        action: "reconcile",
        run: e => openReconcileModal(attempt, uncertainCmd?.command_id || uncertainCmd?.id, e.currentTarget, reload),
      }));
    } else {
      item.append(permNote("production.execution.reconcile"));
    }
  } else {
    const actions = h("div", { class: "actions" });
    if (permLevel("production.execution.stage") >= 2) {
      actions.append(SW.btn(SW.t("prod_action_stage"), { action: "stage", run: () => dispatchAction("stage") }));
    } else {
      actions.append(permNote("production.execution.stage"));
    }
    if (permLevel("production.fleet.ready") >= 2 && (plate.printer_id || attempt.printer_id)) {
      actions.append(SW.btn(SW.t("prod_action_confirm_readiness"), {
        action: "readiness",
        run: e => openReadinessModal(plate.printer_id || attempt.printer_id, plate, e.currentTarget, reload),
      }));
    }
    if (permLevel("production.execution.start") >= 2) {
      actions.append(SW.btn(SW.t("prod_action_start"), {
        cls: "btn--primary",
        action: "start",
        run: e => openStartModal(job, plate, attempt, e.currentTarget, cmdId => {
          location.hash = link({ view: "job", id: jobId, command: cmdId, attempt: attemptId });
        }),
      }));
      if (attempt.state === "paused") {
        const resume = SW.btn(SW.t("prod_action_resume"), {
          action: "resume",
          run: e => openResumeModal(job, attempt, e.currentTarget, cmdId => {
            location.hash = link({ view: "job", id: jobId, command: cmdId, attempt: attemptId });
          }),
        });
        resume.setAttribute("aria-label", controlLabel("prod_action_resume", job, attemptId));
        actions.append(resume);
      }
    } else {
      const disabledStart = SW.btn(SW.t("prod_action_start"), { cls: "btn--primary", action: "start" });
      disabledStart.disabled = true;
      disabledStart.title = SW.t("prod_perm_missing", { cap: "production.execution.start" });
      actions.append(disabledStart, permNote("production.execution.start"));
    }
    if (permLevel("production.execution.pause_cancel") >= 2) {
      const pause = SW.btn(SW.t("prod_action_pause"), { action: "pause", run: () => dispatchAction("pause") });
      const cancel = SW.btn(SW.t("prod_action_cancel"), { cls: "btn--danger", action: "cancel", run: () => dispatchAction("cancel") });
      pause.setAttribute("aria-label", controlLabel("prod_action_pause", job, attemptId));
      cancel.setAttribute("aria-label", controlLabel("prod_action_cancel", job, attemptId));
      actions.append(pause, cancel);
    }
    item.append(actions);
  }

  item.append(...renderHeldMaterial(attempt, reload));

  if (permLevel("production.quality.record") >= 2) {
    item.append(SW.btn(SW.t("prod_action_record_qa"), {
      cls: "btn--ghost",
      action: "qa",
      run: e => openQaModal(plate, attempt, e.currentTarget, reload),
    }));
  } else {
    item.append(permNote("production.quality.record"));
  }

  const focused = query.get("command");
  const command = focused && (job.commands || []).find(c => (c.command_id || c.id) === focused);
  const target = command?.attempt_id || query.get("attempt");
  const activeCmdId = focused && target === attemptId ? focused : latestCmdId;
  if (activeCmdId) {
    item.append(receiptSlot);
    pollers.push(mountCommandPoller(
      receiptSlot,
      activeCmdId,
      () => openReconcileModal(attempt, activeCmdId, receiptSlot, reload),
      isStopped,
    ));
  }
  return item;
}

function renderJobActions(job, reload) {
  const jobId = job.id || job.job_id;
  const jobActions = h("div", { class: "actions" });
  if (permLevel("production.jobs.manage") >= 2) {
    jobActions.append(
      SW.btn(SW.t("prod_action_validate"), {
        action: "validate",
        run: async () => {
          try { await api(`production/jobs/${encodeURIComponent(jobId)}/validate`, { revision: Number(job.revision || 1) }); await reload(); }
          catch (e) { SW.toast(hubText(e.message), "bad"); }     // a refused validation is said, not left as an unhandled rejection
        },
      }),
      SW.btn(SW.t("prod_action_hold"), {
        action: "hold",
        run: async e => {
          const reason = SW.field({ type: "textarea", name: "reason", label: SW.t("prod_hold_reason"), check: v => (v.trim() ? null : SW.t("prod_reason_required")) });
          await SW.ask({
            kind: "entry",
            title: SW.t("prod_hold_title"),
            fields: [reason],
            confirm: SW.t("prod_action_hold"),
            opener: e.currentTarget,
            run: async ([r]) => {
              await api(`production/jobs/${encodeURIComponent(jobId)}/hold`, { revision: Number(job.revision || 1), reason: r.trim() });
              await reload();
            },
          });
        },
      }),
      SW.btn(SW.t("prod_action_release"), {
        action: "release",
        run: async e => {
          const reason = SW.field({ type: "textarea", name: "reason", label: SW.t("prod_release_reason"), check: v => (v.trim() ? null : SW.t("prod_reason_required")) });
          await SW.ask({
            kind: "entry",
            title: SW.t("prod_release_title"),
            fields: [reason],
            confirm: SW.t("prod_action_release"),
            opener: e.currentTarget,
            run: async ([r]) => {
              await api(`production/jobs/${encodeURIComponent(jobId)}/release`, { revision: Number(job.revision || 1), reason: r.trim() });
              await reload();
            },
          });
        },
      }),
    );
  } else {
    jobActions.append(permNote("production.jobs.manage"));
  }

  if (permLevel("production.jobs.approve") >= 2) {
    jobActions.append(SW.btn(SW.t("prod_action_approve"), {
      cls: "btn--primary",
      action: "approve",
      run: async e => {
        await SW.ask({
          kind: "confirm",
          title: SW.t("prod_approve_title"),
          text: SW.t("prod_approve_separation_notice"),
          confirm: SW.t("prod_action_approve"),
          opener: e.currentTarget,
          run: async () => {
            await api(`production/jobs/${encodeURIComponent(jobId)}/approve`, { revision: Number(job.revision || 1) });
            await reload();
          },
        });
      },
    }));
  } else {
    jobActions.append(permNote("production.jobs.approve"));
  }
  return jobActions;
}

export function renderJobView(root, query) {
  if (permLevel("production.jobs.view") < 1) {
    root.append(permNote("production.jobs.view"));
    return;
  }
  const jobId = query.get("id");
  if (!jobId) {
    root.append(h("p", { role: "status" }, SW.t("prod_job_not_found")));
    return;
  }
  const body = h("div", { "aria-live": "polite", "aria-busy": "true" });
  root.append(h("a", { href: link({ view: "queue" }) }, SW.t("common_back")), body);

  let stopWatch = false;
  const pollers = [];
  const clearPollers = () => { for (const clear of pollers.splice(0)) clear(); };
  watchLifecycle(root, () => { stopWatch = true; clearPollers(); });

  async function load() {
    try {
      const job = await api("production/jobs/" + encodeURIComponent(jobId));
      if (stopWatch || !root.isConnected) return;
      const facts = h("dl", {},
        h("dt", {}, SW.t("prod_state")), h("dd", {}, stateBadge(jobStatus(job))),
        h("dt", {}, SW.t("prod_owner")), h("dd", {}, job.owner_id || SW.t("common_unknown")),
        h("dt", {}, SW.t("prod_destination")), h("dd", {}, job.destination || job.pool_id || job.printer_id || SW.t("common_unknown")),
        h("dt", {}, SW.t("prod_qty_label")), h("dd", {}, `${job.accepted_quantity ?? 0}/${job.requested_quantity ?? job.quantity ?? 1}`),
        job.hold_reason ? [h("dt", {}, SW.t("prod_hold_reason")), h("dd", {}, job.hold_reason)] : null,
        job.file_cleaned_at ? [h("dt", {}, SW.t("prod_files_cleaned_label")), h("dd", {}, SW.t("prod_files_cleaned",
          { when: new Date(job.file_cleaned_at).toLocaleString(document.documentElement.lang) }))] : null);

      const resolvedJobId = job.id || job.job_id || jobId;
      const rawPlates = job.plates && job.plates.length
        ? job.plates
        : [{ plate_id: resolvedJobId, id: resolvedJobId, attempts: job.attempts || [] }];
      clearPollers();
      const plates = rawPlates.map(plate => {
        const plateId = plate.plate_id || plate.id || plate.attempts?.[0]?.plate_id || resolvedJobId;
        const attempts = Array.isArray(plate.attempts)
          ? plate.attempts
          : (job.attempts || []).filter(a => !a.plate_id || a.plate_id === plateId);
        return h("section", { class: "card" },
          h("h3", {}, SW.t("prod_plate_heading", { id: plateId })),
          attempts.length
            ? h("ul", {}, attempts.map(a => renderAttempt(job, plate, a, query, load, pollers, () => stopWatch)))
            : h("p", {}, SW.t("prod_no_attempts")));
      });

      body.replaceChildren(h("h2", {}, job.name || resolvedJobId), facts, renderJobActions(job, load), ...plates);
    } catch (e) {
      if (stopWatch || !root.isConnected) return;
      clearPollers();
      body.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    } finally {
      body.setAttribute("aria-busy", "false");
    }
  }
  later(load());
}

export function renderCommandView(root, query) {
  if (permLevel("production.jobs.view") < 1) {
    root.append(permNote("production.jobs.view"));
    return;
  }
  const cmdId = query.get("id");
  if (!cmdId) {
    root.append(h("p", { role: "status" }, SW.t("prod_cmd_not_found")));
    return;
  }
  const slot = h("div", { "aria-live": "polite" });
  root.append(h("a", { href: link({ view: "queue" }) }, SW.t("common_back")), h("h2", {}, SW.t("prod_cmd_receipt_title")), slot);
  let stopped = false;
  const clearPoll = mountCommandPoller(slot, cmdId, () => {
    location.hash = link({ view: "queue" });
  }, () => stopped);
  watchLifecycle(root, () => { stopped = true; clearPoll(); });
}

export function renderReconciliationView(root) {
  if (permLevel("production.jobs.view") < 1 && permLevel("production.submissions.reconcile") < 2) {
    root.append(permNote("production.jobs.view"));
    return;
  }
  const unresolvedList = h("div", { "aria-live": "polite", "aria-busy": "true" });
  const newOrderSlot = h("div", { class: "card" });
  root.append(
    h("h2", {}, SW.t("prod_reconciliation_title")),
    h("section", { class: "card" }, h("h3", {}, SW.t("prod_sub_unresolved_title")), unresolvedList),
    newOrderSlot,
  );

  let stopped = false;
  watchLifecycle(root, () => { stopped = true; });

  async function loadUnresolved() {
    try {
      const data = await api("production/submission-reconciliation");
      if (stopped || !root.isConnected) return;
      const items = data.items || data.reconciliations || [];
      if (!items.length) {
        unresolvedList.replaceChildren(h("p", {}, SW.t("prod_sub_none")));
        return;
      }
      const canReconcile = permLevel("production.submissions.reconcile") >= 2;
      unresolvedList.replaceChildren(h("ul", {}, items.map(item => {
        const recId = item.reconciliation_id || item.question_id || item.id;
        return h("li", {},
          h("span", { class: "mono" }, recId), " · ", item.idempotency_key || item.submission_key || "", " · ", stateBadge(item.latest_resolution || item.recovery_state || item.status || "unresolved"), " ",
          item.job_id ? h("a", { href: link({ view: "job", id: item.job_id }) }, SW.t("prod_recon_job")) : null, " ",
          canReconcile ? SW.btn(SW.t("prod_action_reconcile"), {
            action: "resolve-submission",
            run: async e => {
              const resolution = SW.field({
                type: "select",
                name: "resolution",
                label: SW.t("prod_sub_resolution"),
                options: SUB_RESOLUTIONS.map(v => ({ value: v, label: v })),
              });
              const evidence = SW.field({
                type: "textarea",
                name: "evidence",
                label: SW.t("prod_reconcile_evidence"),
                check: v => (v.trim() ? null : SW.t("prod_reason_required")),
              });
              await SW.ask({
                kind: "entry",
                title: SW.t("prod_sub_resolve_title"),
                fields: [resolution, evidence],
                confirm: SW.t("prod_action_reconcile"),
                opener: e.currentTarget,
                run: async ([res, ev]) => {
                  try {
                    await api(`production/submission-reconciliation/${encodeURIComponent(recId)}/resolve`, {
                      resolution: res,
                      evidence: ev.trim(),
                    });
                  } catch (x) {    // the bare word says neither what stands in the way nor what to do
                    if (x.message === "conflict") x.message = SW.t("prod_sub_conflict");
                    throw x;
                  }
                  await loadUnresolved();
                },
              });
            },
          }) : permNote("production.submissions.reconcile"));
      })));
    } catch (e) {
      if (stopped || !root.isConnected) return;
      unresolvedList.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    } finally {
      unresolvedList.setAttribute("aria-busy", "false");
    }
  }

  function renderExplicitNewOrder() {
    newOrderSlot.replaceChildren(h("h3", {}, SW.t("prod_new_order_title")));
    if (permLevel("production.jobs.submit") < 2) {
      newOrderSlot.append(permNote("production.jobs.submit"));
      return;
    }
    const artifactField = SW.field({ name: "artifact_id", label: SW.t("prod_new_order_artifact"), check: v => (v.trim() ? null : SW.t("prod_reason_required")) });
    const projectField = SW.field({ name: "project_id", label: SW.t("prod_project"), optional: true });
    const destField = SW.field({ name: "pool_id", label: SW.t("prod_destination"), value: "hub" });
    const resultSlot = h("div", { class: "result result--block", role: "status" });
    let activeContext = null;
    const contextInfo = h("p", { class: "muted" }, SW.t("prod_new_order_context_hint"));

    function buildOrderPayload() {
      const payload = {
        schema_version: 2,
        artifact_id: artifactField._control.value.trim(),
        pool_id: destField._control.value.trim() || "hub",
        plates: [{ plate_index: 1, copies: 1, expected_quantity: 1 }],
      };
      const projectId = projectField._control.value.trim();
      if (projectId) payload.project_id = projectId;
      return payload;
    }

    const getCtxBtn = SW.btn(SW.t("prod_new_order_get_context"), {
      action: "new-context",
      run: async () => {
        const err = artifactField._check && artifactField._check();
        if (err) { SW.fieldError(artifactField, err); artifactField._control.focus(); return; }
        try {
          activeContext = await api("production/admission-contexts", buildOrderPayload());
          contextInfo.textContent = SW.t("prod_new_order_context_ready", {
            id: activeContext.admission_context_id || activeContext.id || "",
            epoch: activeContext.admission_epoch || "",
          });
          SW.result(resultSlot, "ok", SW.t("prod_new_order_context_obtained"));
        } catch (e) {
          SW.result(resultSlot, "bad", hubText(e.message));
        }
      },
    });

    const submitBtn = SW.btn(SW.t("prod_new_order_submit"), {
      cls: "btn--primary",
      action: "submit-order",
      run: async () => {
        if (!activeContext) {
          SW.result(resultSlot, "bad", SW.t("prod_new_order_need_context"));
          return;
        }
        try {
          const payload = {
            ...buildOrderPayload(),
            admission_context_id: activeContext.admission_context_id || activeContext.id,
            admission_epoch: activeContext.admission_epoch,
            idempotency_key: activeContext.idempotency_key,
          };
          const created = await api("production/jobs", payload);
          activeContext = null;
          SW.result(resultSlot, "ok", SW.t("prod_new_order_submitted"));
          if (created?.id || created?.job_id) {
            location.hash = link({ view: "job", id: created.id || created.job_id });
          }
        } catch (e) {
          SW.result(resultSlot, "bad", hubText(e.message));
          if (e.data?.reconciliation_id) await loadUnresolved();
        }
      },
    });

    newOrderSlot.append(artifactField, projectField, destField, contextInfo, h("div", { class: "actions" }, getCtxBtn, submitBtn), resultSlot);
  }

  later(loadUnresolved());
  renderExplicitNewOrder();
}
