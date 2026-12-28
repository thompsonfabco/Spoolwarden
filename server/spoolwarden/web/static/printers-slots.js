// Printer slot list rendering, Load sheet (dry-run plan + auto/slot load), Unload, and Clear slot.
import { SW, act, api, autoNotPossible, clear, disabled, failed, h, needsHub, openHere, resultLine } from "./app-core.js";
import { enc, grams, hexOf, lineNodes, pj, sentence, sheetAsk, slotLine, slotName, slotPath, slotSay, spoolTitle, t, undoToast } from "./printers-helpers.js";

function slotRowNode(ctx, sl, up) {
  const sp = sl.spool, key = (what) => `${what}:${sl.label}`, gr = grams(sl), hex = hexOf(sl);
  const load = needsHub(SW.btn(t("common_load"), { action: "load", name: t("spool_load_title", { slot: sl.label }), run: () => openLoad(ctx, sl, load) }));
  const unload = sp ? needsHub(SW.btn(t("common_unload"), { action: "unload", name: t("printer_unload_title", { slot: sl.label }), run: () => unloadSlot(ctx, sl, sp, unload) })) : null;
  load.dataset.key = key("load"); if (unload) unload.dataset.key = key("unload");
  const clearBtn = needsHub(SW.btn(t("printer_clear_action"), { cls: "btn--ghost", action: "clear-slot", name: t("printer_clear_title", { slot: sl.label }), run: () => clearSlot(ctx, sl, clearBtn) }));
  clearBtn.dataset.key = key("clear");
  const actions = h("div", { class: "pslot__actions" }, load, unload, clearBtn);
  if (!up) { disabled(load, t("slot_load_disabled")); if (unload) disabled(unload, t("slot_load_disabled")); }
  const waiting = sl.pending && sl.pending.text ? String(sl.pending.text) : "";
  const detail = waiting ? waiting : sl.present === false ? t("common_empty") : sl.reading ? t("common_reading")
    : [hex, gr != null ? t("spool_left_grams", { grams: gr }) : "", sl.sensor_empty ? t("slot_sensor_empty") : ""].filter(Boolean).join(" · ");
  return h("li", { class: "slot-strip__row pslot", "data-state": sl.active ? "active" : undefined },
    h("span", { class: "mono pslot__label" }, sl.label), SW.swatch(hex, { empty: sl.present === false }),
    h("div", { class: "pslot__text" }, h("span", { class: "pslot__name" }, sl.present === false ? t("common_empty") : slotName(sl)),
      detail && (waiting || sl.present !== false) ? h("span", { class: "muted" + (waiting ? " pslot__waiting" : "") }, detail) : null),
    sl.active ? h("span", { class: "slot-strip__use" }, t("slot_in_use")) : null, actions, slotLine(ctx, sl.label));
}

export function paintSlots(ctx, p, s) {
  const g = ctx.getPage(), up = p.state === "connected" || p.state === "unknown_model", units = s.ams || [];
  const sig = JSON.stringify([units, up]);
  if (sig === g.slotSig) return;
  g.slotSig = sig;
  const focus = document.activeElement && g.units.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  const unitNode = (u) => h("div", { class: "punit" },
    h("h3", { class: "punit__title" }, [u.label, u.type_name].filter(Boolean).join(" · ")),
    h("ul", { class: "slot-strip", "aria-label": units.length > 1 ? u.label : t("slot_list_label", { name: ctx.nameOf(g.id) }) },
      (u.slots || []).map((sl) => slotRowNode(ctx, sl, up))));
  g.units.replaceChildren(...(units.length ? units.map(unitNode) : [h("p", { class: "muted" }, t(up ? "spool_load_no_slots" : "slot_none_offline"))]));
  if (focus) { const b = g.units.querySelector(`[data-key="${CSS.escape(focus)}"]`); if (b) b.focus(); }
}

function showAutoPlan(ctx, g, s, r, dry, dlg, plan, go) {
  if (dry) {
    const rep = r.replaces ? t("auto_replaces", { spool: r.replaces.name || (r.replaces.spool_id != null ? t("spool_title", { id: r.replaces.spool_id }) : t("auto_the_spool")) }) : "";
    SW.result(plan, "ok", lineNodes([t("auto_plan_load", { spool: spoolTitle(s), printer: ctx.nameOf(g.id) }), t("auto_plan_watching", { slots: (r.watching || []).join(", ") }), rep].filter(Boolean)));
    disabled(go, null);
    return;
  }
  dlg.close();
  const said = r.message || t("auto_started", { spool: spoolTitle(s), printer: ctx.nameOf(g.id) });
  SW.toast(said); SW.result(g.msg, "ok", said);
  ctx.pollStates();
}

function showSlotPlan(ctx, s, label, r, dry, dlg, plan, go) {
  const moved = (r.moved_back || []).filter((m) => m.id !== s.id)
    .map((m) => (m.location ? t("spool_load_plan_goes_back", { id: m.id ?? "?", slot: label, location: m.location }) : t("spool_load_plan_goes_back_noplace", { id: m.id ?? "?", slot: label })));
  const problems = (r.problems || []).map((x) => sentence("bad", x));
  if (dry) {
    const nozzle = r.nozzle_assumed ? t("spool_load_plan_nozzle_assumed", { mm: r.nozzle_mm ?? 0.4 }) : (r.nozzle_mm ? t("spool_load_plan_nozzle", { mm: r.nozzle_mm }) : "");
    SW.result(plan, problems.length ? "warn" : "ok", [lineNodes([t("spool_load_plan", { spool: spoolTitle(s), slot: label }),
      t("spool_load_plan_preset", { preset: (r.preset && r.preset.name) || t("common_value_none") }), nozzle, ...moved].filter(Boolean)), ...problems]);
    disabled(go, null);
    return;
  }
  dlg.close();
  undoToast(ctx, s.id, t(r.confirmed ? "spool_load_loaded_toast" : "spool_load_sent_toast", { slot: label }), r.event_id);
  slotSay(ctx, label, [t(r.confirmed ? "spool_load_loaded_toast" : "spool_load_sent_line", { slot: label }), ...moved, ...(r.problems || [])], "ok");
}

function buildLoadSheetNodes(sl, onSearch, onLastTap, onGo) {
  const where = h("div", { class: "pload__where", hidden: true });
  const line = resultLine(), autoRefusal = resultLine(), plan = resultLine(), results = h("div", { class: "list" });
  const hint = h("p", { class: "muted" }, t("spool_load_pick_hint"));
  const find = SW.field({ type: "search", label: t("common_search"), placeholder: t("common_search_placeholder"), onSearch });
  const box = find.querySelector && find.querySelector(".field__box");
  if (box) box.append(needsHub(SW.iconBtn("search", t("common_search"), { run: () => onSearch(find._control.value.trim()) })));
  const picked = h("div", { class: "pload__picked", hidden: true });
  const search_ = h("div", { class: "pload__search" }, find, line, results, hint);
  let dlg = null;
  const cancel = SW.btn(t("common_cancel"), { action: "cancel", run: () => dlg.close() });
  const go = needsHub(SW.btn(t("common_load"), { cls: "btn--primary", action: "load", run: onGo }));
  const tap = needsHub(SW.btn(t("spool_load_last_tag"), { action: "last-tag", run: onLastTap }));
  disabled(go, t("spool_load_pick_first"), () => find._control);
  dlg = SW.sheet({ title: sl ? t("spool_load_title", { slot: sl.label }) : t("auto_load_any"), foot: [cancel, go],
    body: h("div", { class: "pload" }, tap, h("p", { class: "muted pload__or" }, t("spool_load_or")), search_, picked, where, autoRefusal, plan) });
  return { dlg, where, line, autoRefusal, plan, results, find, picked, search_, go, tap };
}

export function openLoad(ctx, sl, opener) {
  const g = ctx.getPage();
  let spool = null, dryAgain = false, target = sl ? sl.label : null, asked = 0;
  if (sl) clear(slotLine(ctx, sl.label));
  const slotsOf = () => (((g.lastSnap || {}).status || {}).ams || []).flatMap((u) => u.slots || []);
  const autoOk = () => !!((g.lastSnap || {}).printer || ctx.known(g.id) || {}).auto_possible;
  const ui = buildLoadSheetNodes(sl, (text) => search(text), () => lastTap(), () => doLoad(false));
  const { dlg, where, line, autoRefusal, plan, results, find, picked, search_, go, tap } = ui;

  function pickTarget() {
    const entries = [...(autoOk() ? [{ value: "auto", label: t("auto_option") }] : []), ...slotsOf().map((x) => ({
      value: x.label, label: [x.label, x.spool ? spoolTitle(x.spool) : x.type || t(x.present === false ? "common_empty" : x.present === true || x.color_hex ? "printer_slot_unknown" : "slot_unknown"), x.sensor_empty ? t("slot_sensor_empty") : ""].filter(Boolean).join(" · "),
    }))];
    if (!entries.length) { where.hidden = true; return; }
    if (!entries.some((e) => e.value === target)) target = entries[0].value;
    where.hidden = false;
    const seg = SW.segmented({ legend: t("spool_load_which_slot", { printer: ctx.nameOf(g.id) }), name: "pload-target", cls: "slot-targets", wide: true, value: target, options: entries });
    seg.addEventListener("change", (ev) => { target = ev.target.value; clear(autoRefusal); clear(plan); doLoad(true); });
    where.replaceChildren(seg, ...(entries[0].value === "auto" ? [h("p", { class: "muted" }, t("auto_option_hint"))] : []));
  }
  const row = (s) => h("button", { class: "pick", type: "button", on: { click: () => pick(s) } },
    h("strong", {}, t("printer_load_row_id", { id: s.id }) + " "), spoolTitle(s),
    h("div", { class: "muted" }, t("printer_load_row_where", { location: s.location || "?", grams: s.remaining_g ?? "?" })));

  async function search(text) {
    const mine = ++asked;
    if (find._busy) find._busy(true);
    try {
      const res = await api(`find?q=${enc(text)}&sealed=0`);
      if (mine !== asked) return;
      const rows = res.filaments.flatMap((f) => f.spools.map((s) => ({ id: s.spool_id, vendor: f.vendor, name: f.name, location: s.location, remaining_g: s.remaining_g })));
      clear(line);
      const shown = rows.slice(0, 60);
      results.replaceChildren(...(shown.length ? [...shown.map(row), ...(rows.length > 60 ? [h("p", { class: "muted" }, t("spools_cut"))] : [])]
        : [h("p", { class: "muted" }, t("spools_empty_filtered"))]));
    } catch (e) { if (mine === asked) failed(line, e, () => search(text)); } finally { if (mine === asked && find._busy) find._busy(false); }
  }
  async function lastTap() {
    await act(line, t("common_working"), async () => {
      const r = await pj("tagged");
      if (!r.spool) { results.replaceChildren(h("p", { class: "muted" }, r.nfc_id ? t("spool_load_tag_unlinked", { tag: r.nfc_id }) : t("spool_load_no_tag"))); return null; }
      pick(r.spool); return null;
    }, { button: tap });
  }
  function pick(s) {
    spool = s; clear(autoRefusal); clear(plan); disabled(go, t("spool_load_working_out"));
    search_.hidden = true; picked.hidden = false;
    if (!sl) pickTarget();
    picked.replaceChildren(h("p", {}, t("spool_load_picked", { id: s.id, name: spoolTitle(s), location: s.location || "?", grams: s.remaining_g != null ? Math.round(s.remaining_g) : "?" })),
      SW.btn(t("common_change"), { cls: "btn--ghost", action: "change", run: () => { spool = null; picked.hidden = true; where.hidden = true; clear(autoRefusal); search_.hidden = false; clear(plan); disabled(go, t("spool_load_pick_first"), () => find._control); find._control.focus(); } }));
    doLoad(true);
  }
  async function doLoad(dry) {
    if (!spool || !target) return;
    if (g.slotBusy) { if (dry) dryAgain = true; return; }
    const s = spool, label = target, auto = label === "auto";
    g.slotBusy = true; disabled(go, t(dry ? "spool_load_working_out" : "common_load_wait"));
    SW.result(plan, "run", t(dry ? "spool_load_working_out" : "common_load_wait"));
    try {
      const r = await pj(auto ? `${enc(g.id)}/slots/auto/load` : `${slotPath(g, label)}/load`, { spool_id: s.id, dry_run: dry });
      if (spool !== s || target !== label) return;
      if (auto) showAutoPlan(ctx, g, s, r, dry, dlg, plan, go);
      else showSlotPlan(ctx, s, label, r, dry, dlg, plan, go);
    } catch (e) {
      if (spool !== s || target !== label) return;
      if (auto && autoNotPossible(e)) {
        clear(plan); SW.result(autoRefusal, "bad", t("auto_not_possible")); disabled(go, t("spool_load_see_above"));
        const first = slotsOf()[0];
        if (first) { target = first.label; pickTarget(); dryAgain = true; }
        return;
      }
      failed(plan, e, () => doLoad(dry)); disabled(go, dry ? t("spool_load_see_above") : null);
    } finally {
      g.slotBusy = false;
      if (dryAgain && dlg.isConnected) { dryAgain = false; doLoad(true); }
    }
  }
  openHere(dlg, opener);
}

export async function unloadSlot(ctx, sl, sp, button) {
  const g = ctx.getPage(), label = sl.label, line = slotLine(ctx, label);
  if (g.slotBusy) return;
  g.slotBusy = true;
  try {
    let plan = null;
    await act(line, t("common_checking"), async () => { plan = await pj(`${slotPath(g, label)}/unload`, { dry_run: true }); return null; }, { button, again: () => unloadSlot(ctx, sl, sp, button) });
    if (!plan) return;
    const where = plan.location || ((plan.moved_back || [])[0] || {}).location || "";
    const name = sp.name || t("spool_title", { id: sp.id });
    const r = await sheetAsk({ kind: "confirm", title: t("printer_unload_title", { slot: label }), opener: button,
      text: where ? t("printer_unload_body", { name, slot: label, location: where }) : t("printer_unload_body_noplace", { name, slot: label }), confirm: t("common_unload"),
      run: () => pj(`${slotPath(g, label)}/unload`, { dry_run: false }) });
    if (!r) return;
    undoToast(ctx, sp.id, t("printer_unload_line", { name, slot: label }), r.event_id);
    slotSay(ctx, label, [t("printer_unload_line", { name, slot: label }),
      ...(r.moved_back || []).map((m) => (m.location ? t("printer_unload_moved_back", { id: m.id ?? "?", location: m.location }) : t("printer_unload_moved_back_noplace", { id: m.id ?? "?" })))], "ok");
  } finally { g.slotBusy = false; }
}

export async function clearSlot(ctx, sl, button) {
  const g = ctx.getPage(), label = sl.label, line = slotLine(ctx, label);
  if (g.slotBusy) return;
  g.slotBusy = true;
  try {
    let plan = null;
    await act(line, t("common_checking"), async () => { plan = await pj(`${slotPath(g, label)}/clear`, { dry_run: true }); return null; }, { button, again: () => clearSlot(ctx, sl, button) });
    if (!plan) return;
    const sp = plan.spool, name = sp ? ((sp.vendor || sp.name) ? `${sp.vendor || ""} ${sp.name || ""}`.trim() : t("spool_title", { id: sp.id })) : "";
    const mv = [plan.moved_back].flat()[0], back = mv && typeof mv === "object" ? mv.location : mv;
    const still = (r) => (r && r.text) || (r && r.printer_cleared === false && (ctx.known(g.id) || {}).family !== "klipper" ? t("printer_clear_still_shows") : "");
    const text = [t("printer_clear_body"), sp ? (back ? t("printer_clear_goes_back", { name, location: back }) : t("printer_clear_goes_back_noplace", { name })) : "", still(plan)].filter(Boolean).join(" ");
    const r = await sheetAsk({ kind: "confirm", title: t("printer_clear_title", { slot: label }), text, opener: button, confirm: t("printer_clear_action"),
      run: () => pj(`${slotPath(g, label)}/clear`, { dry_run: false }) });
    if (!r) return;
    undoToast(ctx, sp ? sp.id : null, t("printer_clear_line", { slot: label }), r.event_id);
    slotSay(ctx, label, [t("printer_clear_line", { slot: label }), ...(r.waiting_ended ? [t("printer_clear_waiting_ended", { slot: label })] : []),
      ...(still(r) ? [still(r)] : [])], "ok");
  } finally { g.slotBusy = false; }
}
