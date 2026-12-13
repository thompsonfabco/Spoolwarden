// Production assignment candidate comparison, shadow audit, and typed rule editor/simulator views.
import { api, h, hubText, S } from "./setup_core.js";
import { later } from "./setup_regions.js";

const SW = globalThis.SW; // The Hub's active theme, language and accessible status components.
// RTA-X0028: the Hub refuses a publish of a draft older than an already published revision of the same rule with 409
// stale_revision; a plain 409 conflict is told apart by its code and keeps its own handling
const staleRule = (e) => !!(e && e.status === 409 && e.data && e.data.error === "stale_revision");
const VALID_RULE_MODES = ["manual", "recommend", "shadow", "auto_assign"]; // Canonical Stage 4 rule modes.
const DEFAULT_RULE_DEF = { // the typed rule definition a new draft starts from
  schema_version: 1,
  hard_filters: [{ field: "qualified_profile", op: "bool", value: true }],
  weights: {
    material_loaded: "30",
    predicted_finish: "25",
    fewer_changes: "15",
    lower_waste: "10",
    energy_cost: "10",
    balanced_utilization: "5",
    qualification_preference: "5",
  },
}; // Default schema-v1 typed assignment rule definition.

function freshUuid() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, ch => {
    const r = Math.random() * 16 | 0;
    return (ch === "x" ? r : (r & 0x3 | 0x8)).toString(16);
  });
}

function permLevel(action) {
  const enterprise = S?.enterprise, user = enterprise?.user;
  if (!S?.modules?.some(m => m.name === "print_management" && m.on === true) || !user?.id ||
      user.restrictions?.length || user.must_change_password || user.mfa_enroll_required) return 0;
  return Number(enterprise.permissions?.[action] || 0);
}

function permNote(cap) {
  return h("p", { class: "muted", role: "status" }, SW.t("prod_perm_missing", { cap }));
}

function candidateTier(c) {
  return String(c.classification || (c.eligible ? "eligible" : c.provisional ? "provisional" : "rejected")).toLowerCase();
}

function candidateBadge(c) {
  const tier = candidateTier(c);
  const word = tier === "eligible" ? "ok" : tier === "provisional" ? "needs_look" : "offline";
  return SW.status(word, { small: true, text: SW.t("prod_assign_tier_" + (["eligible", "provisional", "rejected"].includes(tier) ? tier : "rejected")) });
}

function renderScoreBreakdown(c) {
  const factors = c.factors || c.weighted_factors || c.score_breakdown;
  if (!factors || typeof factors !== "object") return null;
  const entries = Object.entries(factors);
  if (!entries.length) return null;
  return h("dl", {}, entries.flatMap(([k, v]) => [
    h("dt", { class: "mono" }, k),
    h("dd", {}, typeof v === "object" && v !== null ? `${v.weighted ?? v.score ?? ""} (${v.raw ?? ""})` : String(v)),
  ]));
}

function renderCandidateList(data, plateId, onAssigned) {
  const wrap = h("div", { class: "stack", "data-assignment-candidates": "" });
  const excluded = Array.isArray(data.excluded_factors) ? data.excluded_factors : [];
  wrap.append(
    h("dl", {},
      h("dt", {}, SW.t("prod_assign_recommended")), h("dd", { class: "mono" }, data.recommended_printer_id || SW.t("common_unknown")),
      h("dt", {}, SW.t("prod_assign_required_mass")), h("dd", {}, data.required_mass_g != null ? `${data.required_mass_g} g` : SW.t("common_unknown")),
      h("dt", {}, SW.t("prod_assign_weight_sum")), h("dd", {}, data.active_weight_sum != null ? String(data.active_weight_sum) : SW.t("common_unknown")),
      excluded.length ? [h("dt", {}, SW.t("prod_assign_excluded_factors")), h("dd", { class: "mono" }, excluded.join(", "))] : null),
  );

  const candidates = Array.isArray(data.candidates) ? data.candidates : [];
  if (!candidates.length) {
    wrap.append(h("p", {}, SW.t("prod_assign_no_candidates")));
    return wrap;
  }

  const list = h("ul", { class: "stack" }, candidates.map(c => {
    const tier = candidateTier(c);
    const failedGates = Array.isArray(c.failed_gates) ? c.failed_gates : [];
    const reasons = failedGates.length ? failedGates : (c.reason ? [c.reason] : []);
    const startAllowed = c.start_allowed !== false && tier !== "provisional" && tier !== "rejected";
    const startHold = c.start_hold || (!startAllowed && tier === "provisional" ? "start_allowed=false" : null);
    const card = h("li", { class: "card", "data-candidate-printer": c.printer_id || "" },
      h("div", { class: "actions" },
        h("strong", { class: "mono" }, c.printer_id || SW.t("common_unknown")),
        candidateBadge(c),
        c.score != null ? h("span", { class: "muted" }, SW.t("prod_assign_score", { score: String(c.score) })) : null),
      startHold
        ? h("p", { class: "muted", role: "status" },
          tier === "provisional" ? `${SW.t("prod_assign_start_blocked")} (${startHold})` : startHold)
        : null,
      reasons.length
        ? h("p", { class: "mono" }, SW.t("prod_assign_reasons", { reasons: reasons.join(", ") }))
        : null,
      c.shortfall_g != null
        ? h("p", { class: "mono" }, SW.t("prod_assign_shortfall", { shortfall: String(c.shortfall_g) }))
        : null,
      renderScoreBreakdown(c),
    );
    if (tier !== "rejected" && permLevel("production.assignment.manage") >= 2 && plateId) {
      const isOverride = data.recommended_printer_id && c.printer_id !== data.recommended_printer_id;
      card.append(SW.btn(isOverride ? SW.t("prod_assign_override_btn") : SW.t("prod_assign_use_btn"), {
        cls: isOverride ? "btn--ghost" : "btn--primary",
        action: "assign-candidate",
        run: async e => {
          const qualDefault = c.qualification_id || data.qualification_id || "";
          const apprDefault = c.approval_id || data.approval_id || "";
          const qualField = SW.field({
            name: "qualification_id",
            label: SW.t("prod_assign_qual_id"),
            value: qualDefault,
            mono: true,
            check: v => (v.trim() && v.trim() !== plateId ? null : SW.t("prod_reason_required")),
          });
          const apprField = SW.field({
            name: "approval_id",
            label: SW.t("prod_assign_approval_id"),
            value: apprDefault,
            mono: true,
            check: v => (v.trim() && v.trim() !== plateId ? null : SW.t("prod_reason_required")),
          });
          const reasonField = SW.field({
            name: "override_reason",
            label: SW.t("prod_assign_override_reason"),
            optional: !isOverride,
            check: v => (isOverride && !v.trim() ? SW.t("prod_reason_required") : null),
          });
          await SW.ask({
            kind: "entry",
            title: SW.t("prod_assign_confirm_title"),
            text: SW.t("prod_assign_confirm_text", { printer: c.printer_id }),
            fields: [qualField, apprField, reasonField],
            confirm: SW.t("prod_assign_use_btn"),
            opener: e.currentTarget,
            run: async ([qid, aid, rsn]) => {
              const rev = Number(data.plate_revision ?? c.plate_revision ?? data.revision ?? c.revision ?? 1);
              await api(`production/plates/${encodeURIComponent(plateId)}/assign`, {
                printer_id: c.printer_id,
                attempt_id: freshUuid(),
                revision: rev,
                qualification_id: qid.trim(),
                approval_id: aid.trim(),
                ...(rsn.trim() ? { override_reason: rsn.trim() } : {}),
              });
              SW.toast(SW.t("prod_assign_done"), "ok");
              if (onAssigned) onAssigned(c.printer_id, rsn.trim());
            },
          });
        },
      }));
    }
    return card;
  }));
  wrap.append(list);
  return wrap;
}

export function renderAssignmentView(root, query) {
  if (permLevel("production.assignment.manage") < 1 && permLevel("production.rules.view") < 1) {
    root.append(permNote("production.rules.view"));
    return;
  }

  const plateInput = SW.field({
    name: "plate_id",
    label: SW.t("prod_plate"),
    value: query.get("plate") || "",
    mono: true,
  });
  const candidateSlot = h("div", { class: "stack", "aria-live": "polite" });
  const shadowSlot = h("div", { class: "card", "data-shadow-audit": "" });
  const rulesSlot = h("div", { class: "stack", "aria-live": "polite" });
  const simSlot = h("div", { class: "stack", "data-rule-simulation": "" });

  let lastShadow = { recommended: null, chosen: null, reason: "" };
  let autoAssignOn = false;
  let publishedRule = null; // the published rule of the selected scope
  let ruleItems = []; // every rule the Hub listed, whatever its scope or owner
  let rulesRead = false; // the rules list was read at least once (until then, and without the view right, nothing is drawn from it)
  let othersInScope = false; // other users have a published rule of the selected scope (left alone here)

  // the scope the page works on: an empty project and pool is the unscoped rule
  const projectInput = SW.field({ name: "project_key", label: SW.t("prod_project"), optional: true, mono: true });
  const poolInput = SW.field({ name: "pool_id", label: SW.t("prod_pool"), optional: true, mono: true });
  const scopeCard = h("div", { class: "card stack" }, projectInput, poolInput);
  const scopeNow = () => ({ project_key: projectInput._control.value.trim(), pool_id: poolInput._control.value.trim() });
  // the fields of a rule request that name the scope (project_key and pool_id as the Hub reads them; empty is left out)
  const scopeBody = () => {
    const sc = scopeNow();
    return { ...(sc.project_key ? { project_key: sc.project_key } : {}), ...(sc.pool_id ? { pool_id: sc.pool_id } : {}) };
  };

  // whether rule `r` is of scope `sc` (project and pool, empty = none), the scope of the switch, new drafts and the list
  const ofScope = (r, sc) => (r.project_key || "") === sc.project_key && (r.pool_id || "") === sc.pool_id;

  // the signed-in user's own published rule of the selected scope, from the rules listed last. A published rule is unique per
  // owner, project and pool, and a manager lists every owner's rules: another user's rule is never the one switched here
  function pickRule() {
    const sc = scopeNow(), me = S?.enterprise?.user?.id || null;
    const inScope = ruleItems.filter(r => r.status === "published" && ofScope(r, sc));
    publishedRule = (me && inScope.find(r => r.owner_id === me)) || null;
    othersInScope = inScope.some(r => r !== publishedRule);
    autoAssignOn = publishedRule?.mode === "auto_assign";
  }

  // every rule the Hub lists, page by page (it gives at most 100 a page, in rule_set_id order, and pages by `after`)
  async function listAllRules() {
    const all = [];
    for (let page = 0; page < 100; page++) {
      const after = all.length ? all[all.length - 1].rule_set_id : "";
      const res = await api(`production/rules?limit=100${after ? "&after=" + encodeURIComponent(after) : ""}`);
      const items = Array.isArray(res.items) ? res.items : [];
      if (after && items.length && items[items.length - 1].rule_set_id === after) break;   // the same page again: the list does not move on
      all.push(...items);
      if (items.length < 100 || !items[items.length - 1].rule_set_id) break;
    }
    return all;
  }

  async function persistAutoAssignMode(targetMode) {
    if (permLevel("production.rules.publish") < 2) return false;
    const baseDef = publishedRule?.definition && typeof publishedRule.definition === "object"
      ? { ...publishedRule.definition, schema_version: publishedRule.definition.schema_version ?? 1, mode: targetMode }
      : { ...DEFAULT_RULE_DEF, mode: targetMode };
    const draft = await api("production/rules", {
      name: publishedRule?.name || "Auto-Assign Policy",
      mode: targetMode,
      definition: baseDef,
      ...(publishedRule?.logical_id ? { logical_id: publishedRule.logical_id } : {}),
      ...(publishedRule?.owner_id ? { owner_id: publishedRule.owner_id } : {}),
      ...scopeBody(),
    });
    const draftId = draft.rule_set_id || draft.id;
    if (draftId) {
      await api(`production/rules/${encodeURIComponent(draftId)}/publish`, {
        expected_revision: Number(draft.revision || 1),
      });
    }
    await loadRules();
    return true;
  }

  function paintShadow() {
    const canPublish = permLevel("production.rules.publish") >= 2;
    const toggle = SW.field({
      type: "checkbox",
      name: "auto_assign",
      label: SW.t("prod_assign_auto_assign_label"),
      value: autoAssignOn,
      disabled: !canPublish,
    });
    toggle._control.checked = autoAssignOn; // a checkbox field takes `value` as text, so the switch is set to the mode of the selected rule here
    if (!canPublish && toggle._control) toggle._control.disabled = true;
    toggle._control.addEventListener("change", async () => {
      if (!canPublish) {
        toggle._control.checked = autoAssignOn;
        return;
      }
      const wantOn = Boolean(toggle._control.checked);
      if (wantOn && !lastShadow.chosen) {
        toggle._control.checked = false;
        autoAssignOn = false;
        SW.toast(SW.t("prod_assign_shadow_required"), "bad");
        return;
      }
      try {
        const saved = await persistAutoAssignMode(wantOn ? "auto_assign" : "shadow");
        if (saved !== true) {
          toggle._control.checked = autoAssignOn;
          return;
        }
        // the switch now shows what the Hub listed after the save (loadRules), for the scope selected by then
        SW.toast(SW.t(wantOn ? "prod_assign_auto_on" : "prod_assign_auto_off"), "ok");
      } catch (e) {
        toggle._control.checked = autoAssignOn;
        if (!staleRule(e)) { SW.toast(hubText(e.message), "bad"); return; }
        SW.toast(SW.t("prod_rule_stale"), "bad");
        try { await loadRules(); } catch (err) { SW.toast(hubText(err.message), "bad"); }
      }
    });
    shadowSlot.replaceChildren(
      h("h3", {}, SW.t("prod_assign_shadow_title")),
      h("p", { class: "muted" }, SW.t("prod_assign_shadow_note")),
      h("dl", {},
        h("dt", {}, SW.t("prod_assign_recommended")), h("dd", { class: "mono" }, lastShadow.recommended || SW.t("common_unknown")),
        h("dt", {}, SW.t("prod_assign_human_choice")), h("dd", { class: "mono" }, lastShadow.chosen || SW.t("common_unknown")),
        lastShadow.reason ? [h("dt", {}, SW.t("prod_assign_override_reason")), h("dd", {}, lastShadow.reason)] : null),
      toggle,
      othersInScope ? h("p", { class: "muted" }, SW.t("prod_assign_scope_others")) : null,
      h("p", { class: "muted" }, SW.t("prod_assign_never_auto_start")),
    );
  }

  async function loadCandidates() {
    const plateId = plateInput._control.value.trim();
    if (!plateId) {
      candidateSlot.replaceChildren(h("p", { class: "muted" }, SW.t("prod_assign_enter_plate")));
      return;
    }
    candidateSlot.setAttribute("aria-busy", "true");
    try {
      const data = await api(`production/plates/${encodeURIComponent(plateId)}/candidates`);
      if (!root.isConnected) return;
      lastShadow = { ...lastShadow, recommended: data.recommended_printer_id || null };
      paintShadow();
      candidateSlot.replaceChildren(renderCandidateList(data, plateId, (chosen, reason) => {
        lastShadow = { ...lastShadow, chosen, reason };
        paintShadow();
      }));
    } catch (e) {
      if (!root.isConnected) return;
      candidateSlot.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    } finally {
      candidateSlot.setAttribute("aria-busy", "false");
    }
  }

  async function loadRules() {
    if (permLevel("production.rules.view") < 1) {
      rulesSlot.replaceChildren(permNote("production.rules.view"));
      return;
    }
    rulesSlot.setAttribute("aria-busy", "true");
    try {
      const items = await listAllRules();
      if (!root.isConnected) return;
      ruleItems = items;
      rulesRead = true;
      pickRule();
      paintShadow();
      renderRules();
    } catch (e) {
      if (!root.isConnected) return;
      rulesSlot.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    } finally {
      rulesSlot.setAttribute("aria-busy", "false");
    }
  }

  // the rules listed last, of the selected scope only (owner decision 2A: the project and pool of the switch and new drafts),
  // so a rule of another project or pool is neither shown nor published from here; says how many are left out. Other users'
  // rules of the scope (a manager sees them) name their owner
  function renderRules() {
    if (!rulesRead) return;
    const sc = scopeNow(), me = S?.enterprise?.user?.id || null;
    const items = ruleItems.filter(r => ofScope(r, sc));
    const leftOut = ruleItems.length - items.length;
    const canSim = permLevel("production.rules.simulate") >= 2;
    const canPub = permLevel("production.rules.publish") >= 2;
    const list = items.length
      ? h("ul", { class: "stack" }, items.map(r => {
        const rid = r.rule_set_id || r.id;
        const actions = h("div", { class: "actions" });
        if (canSim) {
          actions.append(SW.btn(SW.t("prod_rule_simulate"), {
            action: "simulate-rule",
            run: async () => {
              const plateId = plateInput._control.value.trim();
              if (!plateId) {
                SW.toast(SW.t("prod_assign_enter_plate"), "bad");
                return;
              }
              const sim = await api(`production/rules/${encodeURIComponent(rid)}/simulate`, { plate_id: plateId });
              simSlot.replaceChildren(
                h("div", { class: "card" },
                  h("h4", {}, SW.t("prod_rule_sim_title")),
                  h("p", { class: "muted" }, SW.t("prod_rule_sim_zero_mutation")),
                  renderCandidateList(sim, null, null)),
              );
            },
          }));
        }
        if (canPub && r.status !== "published") {
          actions.append(SW.btn(SW.t("prod_rule_publish"), {
            cls: "btn--primary",
            action: "publish-rule",
            run: async () => {
              if (!ofScope(r, scopeNow())) return;      // the scope changed under the row: the list is drawn again for it
              try {
                await api(`production/rules/${encodeURIComponent(rid)}/publish`, {
                  expected_revision: Number(r.revision || 1),
                });
                SW.toast(SW.t("prod_rule_published"), "ok");
              } catch (e) {
                if (e && e.locked) throw e;
                if (!staleRule(e)) { SW.toast(hubText(e.message), "bad"); return; }
                SW.toast(SW.t("prod_rule_stale"), "bad");      // nothing published: the list is read again below
              }
              await loadRules();
            },
          }));
        }
        return h("li", { class: "card", "data-rule-id": rid },
          h("div", { class: "actions" },
            h("strong", {}, r.name || rid),
            SW.status(r.status === "published" ? "ok" : "note", { small: true, text: r.status || "draft" }),
            h("span", { class: "mono muted" }, `rev ${r.revision ?? 1} · ${r.mode || "shadow"}`),
            r.owner_id && r.owner_id !== me ? h("span", { class: "muted", "data-owner": r.owner_id }, SW.t("prod_rule_owner", { owner: r.owner_id })) : null),
          actions);
      }))
      : h("p", {}, SW.t(leftOut ? "prod_rule_empty_scope" : "prod_rule_empty"));
    rulesSlot.replaceChildren(list, leftOut ? h("p", { class: "muted" }, SW.t("prod_rule_other_scopes", { count: leftOut })) : "");
  }

  const loadBtn = SW.btn(SW.t("prod_assign_load_candidates"), { cls: "btn--primary", action: "load-candidates", run: loadCandidates });
  const newDraftBtn = permLevel("production.rules.publish") >= 2
    ? SW.btn(SW.t("prod_rule_new_draft"), {
      action: "new-rule-draft",
      run: async e => {
        const nameF = SW.field({ name: "name", label: SW.t("prod_rule_name"), check: v => (v.trim() ? null : SW.t("prod_reason_required")) });
        const modeF = SW.field({
          type: "select",
          name: "mode",
          label: SW.t("prod_rule_mode"),
          value: "shadow",
          options: VALID_RULE_MODES.map(m => ({ value: m, label: m })),
        });
        const defF = SW.field({
          type: "textarea",
          name: "definition",
          label: SW.t("prod_rule_definition"),
          mono: true,
          value: JSON.stringify(DEFAULT_RULE_DEF, null, 2),
        });
        await SW.ask({
          kind: "entry",
          title: SW.t("prod_rule_new_draft"),
          text: SW.t("prod_rule_draft_help"),
          fields: [nameF, modeF, defF],
          confirm: SW.t("prod_rule_save_draft"),
          opener: e.currentTarget,
          run: async ([name, mode, defText]) => {
            const parsed = JSON.parse(defText);
            const definition = { ...parsed, schema_version: parsed.schema_version ?? 1, mode };
            await api("production/rules", { name: name.trim(), mode, definition, ...scopeBody() });
            SW.toast(SW.t("prod_rule_draft_saved"), "ok");
            await loadRules();
          },
        });
      },
    })
    : null;

  for (const input of [projectInput, poolInput]) {
    input._control.addEventListener("change", () => {
      pickRule();
      paintShadow();
      renderRules();
    });
  }
  paintShadow();
  root.append(
    h("h2", {}, SW.t("prod_nav_assignment")),
    h("div", { class: "card stack" }, plateInput, h("div", { class: "actions" }, loadBtn), candidateSlot),
    scopeCard,
    shadowSlot,
    h("div", { class: "card stack" },
      h("div", { class: "actions" }, h("h3", {}, SW.t("prod_rule_editor_title")), newDraftBtn),
      rulesSlot,
      simSlot),
  );

  if (query.get("plate")) later(loadCandidates());
  else candidateSlot.replaceChildren(h("p", { class: "muted" }, SW.t("prod_assign_enter_plate")));
  later(loadRules());
}
