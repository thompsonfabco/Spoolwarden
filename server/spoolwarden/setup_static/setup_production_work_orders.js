// Work orders, rework flows, operator station tasks, shift handoffs, and scoped automation arm/disarm controls.
import { productionApi as api, h, hubText, S } from "./setup_core.js";
import { later } from "./setup_regions.js";

const SW = globalThis.SW; // The Hub's active theme, language and accessible status components.
const WO_STATES = ["open", "held", "fulfilled", "cancelled"]; // Work order filter states.
const TASK_KINDS = ["bed_clearance", "material_load", "qa_inspection", "rework_review"]; // Operator station task kinds.
const TOUCH_STYLE = "min-height:44px;min-width:44px"; // Minimum 44px touch target size for operator station controls.

function permLevel(action) {
  const enterprise = S?.enterprise, user = enterprise?.user;
  if (!S?.modules?.some(m => m.name === "print_management" && m.on === true) || !user?.id ||
      user.restrictions?.length || user.must_change_password || user.mfa_enroll_required) return 0;
  return Number(enterprise.permissions?.[action] || 0);
}

function permNote(cap) {
  return h("p", { class: "muted", role: "status" }, SW.t("prod_perm_missing", { cap }));
}

function stamp(value) {
  return value ? h("time", { dateTime: value }, new Date(value).toLocaleString(document.documentElement.lang))
    : SW.t("common_unknown");
}

function autoStartEnabled() {
  const st = S?.production?.status || S?.print_management?.status;
  if (st?.auto_start_enabled === true) return true;
  const caps = st?.capabilities;
  return Array.isArray(caps) ? caps.includes("auto_start") : Boolean(caps?.auto_start === true);
}

// Paints the bar now, and again when the page's own status read arrives (a cold start has none cached when the view opens)
function mountAutomationPanel(root, slot) {
  renderAutomationPanel(slot);
  root.addEventListener("prod-status-updated", () => { if (slot.isConnected) renderAutomationPanel(slot); });
}

export function renderAutomationPanel(slot) {
  if (!autoStartEnabled()) {
    slot.replaceChildren();
    return;
  }
  const canDisarm = permLevel("production.automation.disarm") >= 2;
  const canArm = permLevel("production.automation.arm") >= 2;
  if (!canDisarm && !canArm) {
    slot.replaceChildren();
    return;
  }
  const box = h("div", { class: "card stack", "data-automation-bar": "" });
  const statusSlot = h("div", { class: "stack" });

  async function loadLatch() {
    try {
      const data = await api("production/automation/status");
      if (!box.isConnected) return;
      const latches = Array.isArray(data.latches) ? data.latches : [];
      const primaryLatch = latches[0] || {};
      const armed = latches.length ? latches.some(l => Boolean(l.armed)) : Boolean(data.armed);
      const scopeKindVal = primaryLatch.scope_kind || data.scope_kind || "site";
      const scopeIdVal = primaryLatch.scope_id || data.scope_id || "default";
      const admitted = Array.isArray(data.admitted_commands) ? data.admitted_commands : [];
      const admittedNode = admitted.length
        ? h("div", { class: "stack" },
          h("strong", {}, SW.t("prod_auto_admitted_list")),
          h("ul", {}, admitted.map(c => h("li", { class: "mono" },
            `${c.command_id || c.id || SW.t("common_unknown")} (${c.state || "admitted"})`))))
        : h("p", { class: "muted" }, SW.t("prod_auto_no_admitted"));

      const actions = h("div", { class: "actions" });
      if (canDisarm) {
        actions.append(SW.btn(SW.t("prod_auto_disarm_btn"), {
          cls: "btn--danger btn--solid",
          action: "automation-disarm",
          run: async e => {
            const scopeKind = SW.field({
              type: "select",
              name: "scope_kind",
              label: SW.t("prod_auto_scope_kind"),
              value: scopeKindVal,
              options: ["site", "pool", "printer"].map(v => ({ value: v, label: v })),
            });
            const owner = SW.field({
              name: "owner_id",
              label: SW.t("prod_owner"),
              value: primaryLatch.owner_id || "",
            });
            const scopeId = SW.field({
              name: "scope_id",
              label: SW.t("prod_auto_scope_id"),
              value: scopeIdVal,
              check: v => (v.trim() ? null : SW.t("prod_reason_required")),
            });
            const reason = SW.field({
              type: "textarea",
              name: "reason",
              label: SW.t("prod_auto_disarm_reason"),
              check: v => (v.trim() ? null : SW.t("prod_reason_required")),
            });
            await SW.ask({
              kind: "danger",
              title: SW.t("prod_auto_disarm_title"),
              text: SW.t("prod_auto_disarm_text"),
              fields: [scopeKind, scopeId, owner, reason],
              confirm: SW.t("prod_auto_disarm_btn"),
              opener: e.currentTarget,
              run: async ([sk, sid, ownerId, rsn]) => {
                await api("production/automation/disarm", {
                  scope_kind: sk,
                  scope_id: sid.trim(),
                  ...(sk === "pool" && ownerId.trim() ? { owner_id: ownerId.trim() } : {}),
                  reason: rsn.trim(),
                });
                SW.toast(SW.t("prod_auto_disarmed_toast"), "ok");
                await loadLatch();
              },
            });
          },
        }));
      }
      if (canArm) {
        actions.append(SW.btn(SW.t("prod_auto_arm_btn"), {
          cls: "btn--primary",
          action: "automation-arm",
          run: async e => {
            const now = new Date();
            const laterTs = new Date(now.getTime() + 3600 * 1000);
            const scopeKind = SW.field({
              type: "select",
              name: "scope_kind",
              label: SW.t("prod_auto_scope_kind"),
              value: "pool",
              options: ["site", "pool", "printer"].map(v => ({ value: v, label: v })),
            });
            const owner = SW.field({
              name: "owner_id",
              label: SW.t("prod_owner"),
              value: primaryLatch.owner_id || "",
            });
            const scopeId = SW.field({
              name: "scope_id",
              label: SW.t("prod_auto_scope_id"),
              value: scopeIdVal,
              check: v => (v.trim() ? null : SW.t("prod_reason_required")),
            });
            const quals = Array.isArray(data.qualifications) ? data.qualifications : [];
            const excls = Array.isArray(data.exclusions) ? data.exclusions : [];
            const qualDefault = primaryLatch.grant?.qualification_id || quals[0]?.qualification_id || "";
            const exclDefault = primaryLatch.grant?.exclusion_qualification_id || excls[0]?.exclusion_id || "";
            const qualField = quals.length
              ? SW.field({
                type: "select",
                name: "qualification_id",
                label: SW.t("prod_auto_qual_id"),
                value: qualDefault,
                options: quals.map(q => ({ value: q.qualification_id || q.id, label: q.label || q.qualification_id || q.id })),
              })
              : SW.field({
                name: "qualification_id",
                label: SW.t("prod_auto_qual_id"),
                value: qualDefault,
                mono: true,
                check: v => (v.trim() ? null : SW.t("prod_auto_qual_missing")),
              });
            const exclField = excls.length
              ? SW.field({
                type: "select",
                name: "exclusion_id",
                label: SW.t("prod_auto_excl_id"),
                value: exclDefault,
                options: excls.map(x => ({ value: x.exclusion_id || x.id, label: x.label || x.exclusion_id || x.id })),
              })
              : SW.field({
                name: "exclusion_id",
                label: SW.t("prod_auto_excl_id"),
                value: exclDefault,
                mono: true,
                check: v => (v.trim() ? null : SW.t("prod_auto_qual_missing")),
              });
            const winStart = SW.field({ name: "window_start", label: SW.t("prod_auto_window_start"), value: now.toISOString(), mono: true });
            const winEnd = SW.field({ name: "window_end", label: SW.t("prod_auto_window_end"), value: laterTs.toISOString(), mono: true });
            const revField = SW.field({ type: "number", name: "policy_revision", label: SW.t("prod_auto_policy_rev"), value: "1" });
            const missingQualNote = !qualDefault || !exclDefault ? " " + SW.t("prod_auto_qual_missing") : "";
            await SW.ask({
              kind: "entry",
              title: SW.t("prod_auto_arm_title"),
              text: SW.t("prod_auto_arm_text") + missingQualNote,
              fields: [scopeKind, scopeId, owner, qualField, exclField, winStart, winEnd, revField],
              confirm: SW.t("prod_auto_arm_btn"),
              opener: e.currentTarget,
              run: async ([sk, sid, ownerId, qid, xid, ws, we, rev]) => {
                await api("production/automation/arm", {
                  scope_kind: sk,
                  scope_id: sid.trim(),
                  ...(sk === "pool" && ownerId.trim() ? { owner_id: ownerId.trim() } : {}),
                  actions: ["stage", "start"],
                  qualification_id: qid.trim(),
                  exclusion_id: xid.trim(),
                  window_start: ws.trim(),
                  window_end: we.trim(),
                  policy_revision: Number.parseInt(rev, 10) || 1,
                });
                SW.toast(SW.t("prod_auto_armed_toast"), "ok");
                await loadLatch();
              },
            });
          },
        }));
      }

      statusSlot.replaceChildren(
        h("div", { class: "actions" },
          h("h3", {}, SW.t("prod_auto_title")),
          SW.status(armed ? "running" : "note", { small: true, text: SW.t(armed ? "prod_auto_armed" : "prod_auto_disarmed") })),
        latches.length
          ? h("ul", {}, latches.map(l => h("li", { class: "mono" },
            `${l.scope_kind}:${l.scope_id} · ${l.armed ? SW.t("prod_auto_armed") : SW.t("prod_auto_disarmed")}`)))
          : null,
        admittedNode,
        actions,
      );
    } catch (e) {
      if (!box.isConnected) return;
      statusSlot.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    }
  }

  box.append(statusSlot);
  slot.replaceChildren(box);
  later(loadLatch());
}

export function renderWorkOrdersView(root, query) {
  if (permLevel("production.jobs.view") < 1) {
    root.append(permNote("production.jobs.view"));
    return;
  }

  const autoSlot = h("div", { class: "stack" });
  mountAutomationPanel(root, autoSlot);

  const stateFilter = query.get("state") || "";
  const select = SW.field({
    type: "select",
    name: "wo_state",
    label: SW.t("prod_wo_filter"),
    value: stateFilter,
    options: [{ value: "", label: SW.t("prod_queue_all") }, ...WO_STATES.map(s => ({ value: s, label: s }))],
  });
  const list = h("div", { class: "stack", "aria-live": "polite", "aria-busy": "true" });

  async function load() {
    list.setAttribute("aria-busy", "true");
    try {
      const qs = new URLSearchParams();
      if (select._control.value) qs.set("state", select._control.value);
      const data = await api("production/work-orders" + (qs.size ? "?" + qs : ""));
      if (!root.isConnected) return;
      const items = Array.isArray(data.work_orders) ? data.work_orders : [];
      if (!items.length) {
        list.replaceChildren(h("p", {}, SW.t("prod_wo_empty")));
        return;
      }
      list.replaceChildren(h("ul", { class: "stack" }, items.map(wo => {
        const woid = wo.work_order_id || wo.id;
        const state = wo.state || "open";
        const aged = wo.effective_priority ?? wo.aged_priority;
        const prioText = aged != null && aged !== wo.priority
          ? SW.t("prod_wo_priority_aged", { base: String(wo.priority ?? 50), aged: String(aged) })
          : SW.t("prod_wo_priority", { base: String(wo.priority ?? 50) });
        const card = h("li", { class: "card", "data-work-order": woid },
          h("div", { class: "actions" },
            h("strong", {}, wo.title || woid),
            SW.status(state === "fulfilled" ? "ok" : state === "held" || state === "cancelled" ? "offline" : "note", { small: true, text: state })),
          h("dl", {},
            h("dt", {}, SW.t("prod_wo_priority_label")), h("dd", {}, prioText),
            h("dt", {}, SW.t("prod_wo_due_at")), h("dd", {}, stamp(wo.due_at)),
            h("dt", {}, SW.t("prod_wo_counts_label")), h("dd", {}, SW.t("prod_wo_counts", {
              req: wo.requested ?? wo.requested_quantity ?? 0,
              acc: wo.accepted ?? wo.accepted_quantity ?? 0,
              rej: wo.rejected ?? wo.rejected_quantity ?? 0,
              uninsp: wo.uninspected ?? wo.uninspected_quantity ?? 0,
            })),
            wo.hold_reason ? [h("dt", {}, SW.t("prod_hold_reason")), h("dd", {}, wo.hold_reason)] : null),
        );
        const plates = Array.isArray(wo.plates) ? wo.plates : [];
        if (plates.length) {
          const canManage = permLevel("production.jobs.manage") >= 2;
          card.append(h("ul", { class: "stack" }, plates.map(p => {
            const pRow = h("li", { class: "actions" },
              h("span", { class: "mono" }, p.plate_id),
              SW.status(p.state === "accepted" ? "ok" : p.state === "rework_required" ? "offline" : "note", { small: true, text: p.state || "open" }),
              h("span", { class: "muted" }, `${p.accepted ?? 0}/${p.rejected ?? 0}/${p.uninspected ?? 0}`),
            );
            if (p.state === "rework_required" && p.plate_id && canManage) {
              pRow.append(SW.btn(SW.t("prod_wo_rework_btn"), {
                cls: "btn--primary",
                action: "rework-plate",
                run: async e => {
                  const reason = SW.field({
                    type: "textarea",
                    name: "reason",
                    label: SW.t("prod_wo_rework_reason"),
                    check: v => (v.trim() ? null : SW.t("prod_reason_required")),
                  });
                  await SW.ask({
                    kind: "entry",
                    title: SW.t("prod_wo_rework_title"),
                    text: SW.t("prod_wo_rework_text"),
                    fields: [reason],
                    confirm: SW.t("prod_wo_rework_btn"),
                    opener: e.currentTarget,
                    run: async ([rsn]) => {
                      await api(`production/plates/${encodeURIComponent(p.plate_id)}/rework`, {
                        revision: Number(p.revision || wo.revision || 1),
                        reason: rsn.trim(),
                      });
                      SW.toast(SW.t("prod_wo_rework_done"), "ok");
                      await load();
                    },
                  });
                },
              }));
            }
            return pRow;
          })));
        }
        return card;
      })));
    } catch (e) {
      if (!root.isConnected) return;
      list.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    } finally {
      list.setAttribute("aria-busy", "false");
    }
  }

  select._control.addEventListener("change", () => { later(load()); });
  root.append(autoSlot, h("h2", {}, SW.t("prod_nav_work_orders")), select, list);
  later(load());
}

export function renderTasksView(root, query) {
  if (permLevel("production.jobs.view") < 1 && permLevel("production.fleet.ready") < 1) {
    root.append(permNote("production.jobs.view"));
    return;
  }

  const autoSlot = h("div", { class: "stack" });
  mountAutomationPanel(root, autoSlot);
  const canAct = permLevel("production.fleet.ready") >= 2;     // the Hub takes task and handoff changes from this level only

  const kindFilter = SW.field({
    type: "select",
    name: "task_kind",
    label: SW.t("prod_task_kind_filter"),
    value: query.get("task_kind") || "",
    options: [{ value: "", label: SW.t("prod_queue_all") }, ...TASK_KINDS.map(k => ({ value: k, label: k }))],
  });
  const tasksSlot = h("div", { class: "stack", "aria-live": "polite", "aria-busy": "true" });
  const handoffSlot = h("div", { class: "card stack", "aria-live": "polite" });

  async function loadTasks() {
    tasksSlot.setAttribute("aria-busy", "true");
    try {
      const qs = new URLSearchParams();
      if (kindFilter._control.value) qs.set("task_kind", kindFilter._control.value);
      const data = await api("production/tasks" + (qs.size ? "?" + qs : ""));
      if (!root.isConnected) return;
      const items = Array.isArray(data.tasks) ? data.tasks : [];
      if (!items.length) {
        tasksSlot.replaceChildren(h("p", {}, SW.t("prod_task_empty")));
        return;
      }
      tasksSlot.replaceChildren(h("ul", { class: "stack" }, items.map(t => {
        const tid = t.task_id || t.id;
        const escalated = Boolean(t.escalated || t.state === "escalated");
        const completeBtn = SW.btn(SW.t("prod_task_complete_btn"), {
          cls: "btn--primary",
          action: "complete-task",
          run: async () => {
            await api(`production/tasks/${encodeURIComponent(tid)}/complete`, {
              revision: Number(t.revision || 1),
              evidence: { operator_confirmed: true, printer_generation: t.printer_generation ?? t.generation ?? null },
            });
            SW.toast(SW.t("prod_task_completed"), "ok");
            await loadTasks();
          },
        });
        completeBtn.style.cssText = TOUCH_STYLE;

        const escalateBtn = SW.btn(SW.t("prod_task_escalate_btn"), {
          cls: "btn--danger",
          action: "escalate-task",
          run: async e => {
            const reason = SW.field({
              type: "textarea",
              name: "reason",
              label: SW.t("prod_task_escalate_reason"),
              check: v => (v.trim() ? null : SW.t("prod_reason_required")),
            });
            await SW.ask({
              kind: "danger",
              title: SW.t("prod_task_escalate_title"),
              text: SW.t("prod_task_escalate_text"),
              fields: [reason],
              confirm: SW.t("prod_task_escalate_btn"),
              opener: e.currentTarget,
              run: async ([rsn]) => {
                await api(`production/tasks/${encodeURIComponent(tid)}/escalate`, {
                  revision: Number(t.revision || 1),
                  reason: rsn.trim(),
                });
                SW.toast(SW.t("prod_task_escalated_toast"), "ok");
                await loadTasks();
              },
            });
          },
        });
        escalateBtn.style.cssText = TOUCH_STYLE;

        return h("li", { class: "card", "data-task-id": tid },
          h("div", { class: "actions" },
            h("strong", { class: "mono" }, t.task_kind || "task"),
            SW.status(t.state === "completed" ? "ok" : escalated ? "offline" : "note", { small: true, text: t.state || "open" }),
            escalated ? SW.status("offline", { small: true, text: SW.t("prod_task_escalated_badge") }) : null),
          h("dl", {},
            h("dt", {}, SW.t("prod_printer")), h("dd", { class: "mono" }, t.printer_id || SW.t("common_unknown")),
            h("dt", {}, SW.t("prod_task_generation")), h("dd", { class: "mono" }, String(t.printer_generation ?? t.generation ?? SW.t("common_unknown"))),
            t.escalate_after ? [h("dt", {}, SW.t("prod_task_escalate_after")), h("dd", {}, stamp(t.escalate_after))] : null),
          t.state !== "completed" && canAct ? h("div", { class: "actions" }, completeBtn, escalateBtn) : null);
      })));
    } catch (e) {
      if (!root.isConnected) return;
      tasksSlot.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    } finally {
      tasksSlot.setAttribute("aria-busy", "false");
    }
  }

  async function loadHandoffs() {
    try {
      const data = await api("production/shift-handoffs");
      if (!root.isConnected) return;
      const handoffs = Array.isArray(data.handoffs) ? data.handoffs : [];
      const addBtn = SW.btn(SW.t("prod_handoff_create"), {
        action: "create-handoff",
        run: async e => {
          const poolF = SW.field({ name: "pool_id", label: SW.t("prod_handoff_pool"), optional: true });
          const projF = SW.field({ name: "project_id", label: SW.t("prod_handoff_project"), optional: true });
          const notesF = SW.field({
            type: "textarea",
            name: "notes",
            label: SW.t("prod_handoff_notes"),
            check: v => (v.trim() ? null : SW.t("prod_reason_required")),
          });
          await SW.ask({
            kind: "entry",
            title: SW.t("prod_handoff_create"),
            text: SW.t("prod_handoff_help"),
            fields: [poolF, projF, notesF],
            confirm: SW.t("prod_handoff_create"),
            opener: e.currentTarget,
            run: async ([pool, proj, notes]) => {
              await api("production/shift-handoffs", {
                ...(pool.trim() ? { pool_id: pool.trim() } : {}),
                ...(proj.trim() ? { project_id: proj.trim() } : {}),
                notes: notes.trim(),
              });
              SW.toast(SW.t("prod_handoff_saved"), "ok");
              await loadHandoffs();
            },
          });
        },
      });
      addBtn.style.cssText = TOUCH_STYLE;
      handoffSlot.replaceChildren(
        h("div", { class: "actions" }, h("h3", {}, SW.t("prod_handoff_title")), canAct ? addBtn : null),
        handoffs.length
          ? h("ul", { class: "stack" }, handoffs.map(ho => {
            const hoId = ho.handoff_id || ho.id;
            const snapText = ho.snapshot && typeof ho.snapshot === "object" ? JSON.stringify(ho.snapshot) : "";
            const row = h("li", { class: "card", "data-handoff-id": hoId || "" },
              h("p", {}, ho.notes || SW.t("common_unknown"), " · ", stamp(ho.created_at)),
              snapText ? h("p", { class: "mono muted" }, snapText) : null,
            );
            if (hoId && !ho.acknowledged_at && canAct) {
              const ackBtn = SW.btn(SW.t("prod_handoff_ack_btn"), {
                action: "ack-handoff",
                run: async () => {
                  await api(`production/shift-handoffs/${encodeURIComponent(hoId)}/ack`, {});
                  SW.toast(SW.t("prod_handoff_acked_toast"), "ok");
                  await loadHandoffs();
                },
              });
              ackBtn.style.cssText = TOUCH_STYLE;
              row.append(ackBtn);
            }
            return row;
          }))
          : h("p", { class: "muted" }, SW.t("prod_handoff_empty")),
      );
    } catch (e) {
      if (!root.isConnected) return;
      handoffSlot.replaceChildren(h("h3", {}, SW.t("prod_handoff_title")), h("p", { role: "status" }, hubText(e.message)));
    }
  }

  kindFilter._control.addEventListener("change", () => { later(loadTasks()); });
  root.append(autoSlot, h("h2", {}, SW.t("prod_nav_tasks")), canAct ? null : permNote("production.fleet.ready"), kindFilter, tasksSlot, handoffSlot);
  later(loadTasks());
  later(loadHandoffs());
}
