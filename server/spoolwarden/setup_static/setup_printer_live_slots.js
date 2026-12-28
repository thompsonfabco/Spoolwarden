// Live printer slots, auto-load workflow, spool picker, and usage log.
import { needCode, theCode, hubText } from "./setup_core.js";
import { hubHasHistory } from "./setup_history.js";

const SW = globalThis.SW;
const hx = (...args) => SW.h(...args);
const plE = (tag, cls, ...kids) => hx(tag, { class: cls }, ...kids);
const enc = encodeURIComponent;
const t = (key, vars) => SW.t(key, vars);
const plhexOf = (s) => (/^[0-9A-Fa-f]{6}$/.test(s.color_hex || "") ? "#" + s.color_hex : "");
const plstamp = (at) => String(at || "").replace("T", " ").slice(0, 16);
const spoolName = (s) => `${s.vendor || ""} ${s.name || ""}`.trim() || t("spool_title", { id: s.id });
const normTag = (x) => String(x || "").replace(/[:\s-]/g, "").toLowerCase();

export function createSlotActions(c) {
  const { S, ctx, call, path, post, unlocked, up, printerName, autoState, canAuto, units, autoNotice, msg, usageBox, usageMsg, refresh } = c;
  const whereOf = (r) => r.location || ((r.moved_back || [])[0] || {}).location || (typeof r.moved_back === "string" ? r.moved_back : "");
  const slotPost = (sl, what, body) => post(`slots/${enc(sl.label)}/${what}`, body);
  const autoSpoolName = (a) => {
    const sp = a && a.spool;
    if (sp && (sp.vendor || sp.name)) return `${sp.vendor || ""} ${sp.name || ""}`.trim();
    const id = sp && sp.id != null ? sp.id : (a && a.spool_id);
    return id != null ? t("spool_title", { id }) : t("live_the_spool");
  };
  const eventId = (r) => { const e = r && r.event; return e && e.id != null ? (e.undo && e.undo.possible === false ? null : e.id) : (r && r.event_id != null ? r.event_id : null); };
  const undoEvent = (id) => needCode(async () => {
    try {
      const r = await call(`events/${enc(id)}/undo`, { code: theCode() });
      SW.toast([t("live_put_back"), r.note].filter(Boolean).join(" "), "ok"); refresh();
    } catch (e) {
      if (e.locked) throw e;
      const raw = e.data && e.data.error && e.data.error !== "bad origin" ? e.data.error : "";
      if (SW.isUnconfirmed(e)) SW.toast(SW.unconfirmedText(e), "warn");    // it may be undone: never "could not"
      else if (e.status === 409) SW.toast(raw && !/^[a-z0-9_]+$/.test(raw) ? hubText(raw) : t("live_undo_refused"), "warn");
      else SW.toast(t("live_undo_failed", { reason: hubText(e.message) }), "bad");
    }
  });
  const slotToast = (text, r) => {
    const id = hubHasHistory("event_undo") ? eventId(r) : null;
    SW.toast(text, "ok", id == null ? {} : { action: { label: t("common_undo"), name: t("live_undo_name", { what: text }), run: () => undoEvent(id) } });
  };
  const slotSay = (label, kind, lines) => {
    const body = plE("span", "plive__lines", [].concat(lines).filter(Boolean).map((x) => plE("span", "plive__linetext", x)));
    S.results.set(label, [kind, body]);
    const el = units.querySelector(`.plive__slotline[data-slot="${CSS.escape(label)}"]`);
    if (el) SW.result(el, kind, body.cloneNode(true));
  };
  const lineOf = (label) => {
    const el = hx("div", { class: "result plive__slotline", role: "status", data: { slot: label } }), r = S.results.get(label);
    if (r) SW.result(el, r[0], r[1].cloneNode ? r[1].cloneNode(true) : r[1]);
    return el;
  };
  async function runSlot(sl, work) {
    await unlocked(async () => {
      if (S.busy) return;
      S.busy = true;
      const line = units.querySelector(`.plive__slotline[data-slot="${CSS.escape(sl.label)}"]`);
      try { await work(line); } catch (e) {
        if (e.locked) throw e;
        S.results.set(sl.label, ["bad", e.message]);
        if (line) SW.result(line, "bad", e.message);
      } finally { S.busy = false; }
    });
    refresh();
  }
  const slotUnload = (sl, button) => runSlot(sl, async (line) => {
    if (line) SW.result(line, "run", t("common_checking"));
    const plan = await slotPost(sl, "unload", { dry_run: true });
    if (line) SW.result(line, null);
    const name = (sl.spool && sl.spool.name) || t("spool_title", { id: (plan.spool || {}).id ?? "?" }), where = whereOf(plan);
    const done = await SW.ask({ kind: "confirm", title: t("printer_unload_title", { slot: sl.label }), opener: button, confirm: t("common_unload"),
      text: where ? t("printer_unload_body", { name, slot: sl.label, location: where }) : t("printer_unload_body_noplace", { name, slot: sl.label }),
      run: () => slotPost(sl, "unload", { dry_run: false }) });
    if (!done) { S.results.delete(sl.label); return; }
    slotToast(t("printer_unload_line", { name, slot: sl.label }), done);
    slotSay(sl.label, "ok", [t("printer_unload_line", { name, slot: sl.label }), ...(done.moved_back || []).map((m) => (m.location ? t("printer_unload_moved_back", { id: m.id ?? "?", location: m.location }) : t("printer_unload_moved_back_noplace", { id: m.id ?? "?" }))), done.waiting_ended ? t("live_unload_waiting") : ""]);
  });
  const slotClear = (sl, button) => runSlot(sl, async (line) => {
    if (line) SW.result(line, "run", t("common_checking"));
    const plan = await slotPost(sl, "clear", { dry_run: true });
    if (line) SW.result(line, null);
    const sp = plan.spool, where = plan.moved_back || "";
    const text = !sp ? t("live_clear_body", { slot: sl.label }) : where ? t("live_clear_body_spool", { slot: sl.label, name: spoolName(sp), location: where }) : t("live_clear_body_spool_noplace", { slot: sl.label, name: spoolName(sp) });
    const done = await SW.ask({ kind: "confirm", title: t("live_clear_title", { slot: sl.label }), opener: button, confirm: t("live_clear"), text,
      body: plan.waiting_ended ? plE("p", "", t("live_clear_waiting")) : null, run: () => slotPost(sl, "clear", { dry_run: false }) });
    if (!done) { S.results.delete(sl.label); return; }
    slotToast(t("live_clear_done", { slot: sl.label }), done);
    slotSay(sl.label, "ok", [t("live_clear_done", { slot: sl.label }), done.waiting_ended ? t("live_clear_waiting") : "", done.printer_cleared ? t("live_clear_printer") : "", done.text || ""]);
  });
  async function lookupLastTag(btn, noteEl, onFound) {
    SW.busy(btn, t("common_working")); SW.result(noteEl, null);
    try {
      const r = await call("spools/last-tag");
      if (r && r.spool && r.spool.id != null) { onFound(r.spool); return; }
      const uid = r && r.tag && (typeof r.tag === "string" ? r.tag : r.tag.uid);
      if (!uid) { SW.result(noteEl, "info", t("spool_load_no_tag")); return; }
      const sr = await call(`spools?q=${enc(uid)}&limit=10`), hit = (sr.spools || []).find((s) => s.tag && normTag(s.tag) === normTag(uid));
      if (!hit) { SW.result(noteEl, "warn", t("spool_load_tag_unlinked", { tag: uid })); return; }
      onFound(hit);
    } catch (e) { if (e.locked) throw e; SW.result(noteEl, "bad", hubText(e.message)); } finally { SW.idle(btn); }
  }
  async function pickSpool(sl, button) {
    if (ctx.pickSpool) return ctx.pickSpool(sl);
    let chosen = null, asked = 0;
    const results = hx("div", { class: "plive__picks" }), note = hx("p", { class: "result", role: "status" });
    const row = (s) => hx("button", { class: "btn plive__pick", type: "button", "aria-pressed": String(!!(chosen && chosen.id === s.id)), data: { spool: s.id },
      on: { click: (ev) => { chosen = s; for (const b of results.children) b.setAttribute("aria-pressed", String(b === ev.currentTarget)); } } },
    t("printer_load_row_id", { id: s.id }) + " " + spoolName(s), " ", plE("span", "muted", t("printer_load_row_where", { location: s.location || "?", grams: s.remaining_g != null ? Math.round(s.remaining_g) : "?" })));
    const tagBtn = SW.btn(t("spool_load_last_tag"), { action: "last-tag", run: () => lookupLastTag(tagBtn, note, (s) => {
      chosen = s; let hit = [...results.children].find((b) => Number(b.dataset.spool) === s.id);
      if (!hit) { hit = row(s); results.prepend(hit); }
      for (const b of results.children) b.setAttribute("aria-pressed", String(b === hit));
    }) });
    const search = async (q) => {
      const mine = ++asked;
      try { const r = await call(`spools?q=${enc(q)}&limit=12`); if (mine === asked) { SW.result(note, null); results.replaceChildren(...((r.spools || []).length ? r.spools.map(row) : [plE("p", "muted", t("spools_empty_filtered"))])); } }
      catch { if (mine === asked) SW.result(note, "bad", t("live_pick_failed")); }
    };
    const find = SW.field({ type: "search", label: t("common_search"), placeholder: t("common_search_placeholder"), onSearch: (q) => search(q) });
    search("");
    const picked = await SW.ask({ kind: "confirm", title: t("live_pick_title", { slot: sl.label }), opener: button, confirm: t("common_load"),
      body: [plE("div", "actions", tagBtn, plE("span", "muted", t("spool_load_or"))), find, results, note],
      run: () => { if (!chosen) { SW.result(note, "warn", t("live_pick_none")); return false; } return chosen; } });
    return picked || null;
  }
  // what a load would set: the preset (or that there is none) and the nozzle size it is chosen for
  const presetLines = (plan) => [plan.preset && plan.preset.name ? t("printer_load_preset", { name: plan.preset.name }) : t("printer_load_no_preset"),
    plan.nozzle_assumed ? t("printer_load_nozzle_assumed", { mm: plan.nozzle_mm ?? 0.4 }) : plan.nozzle_mm ? t("printer_load_nozzle", { mm: plan.nozzle_mm }) : null];
  const slotLoad = (sl, button) => runSlot(sl, async (line) => {
    const sp = await pickSpool(sl, button);
    if (!sp) return;
    if (line) SW.result(line, "run", t("common_checking"));
    const plan = await slotPost(sl, "load", { spool_id: sp.id, dry_run: true });
    if (line) SW.result(line, null);
    const moved = (plan.moved_back || []).filter((m) => m.id !== sp.id).map((m) => (m.location ? t("spool_load_plan_goes_back", { id: m.id ?? "?", slot: sl.label, location: m.location }) : t("spool_load_plan_goes_back_noplace", { id: m.id ?? "?", slot: sl.label })));
    const done = await SW.ask({ kind: "confirm", title: t("spool_load_title", { slot: sl.label }), opener: button, confirm: t("common_load"),
      text: t("live_plan", { name: spoolName(sp), slot: sl.label }), body: [...presetLines(plan).filter(Boolean).map((ln) => plE("p", "", ln)), ...moved.map((m) => plE("p", "", m)), ...(plan.problems || []).map((x) => plE("p", "", x))],
      run: () => slotPost(sl, "load", { spool_id: sp.id, dry_run: false }) });
    if (!done) return;
    slotToast(done.pending ? t("live_load_waiting", { slot: sl.label }) : t(done.confirmed ? "live_load_done" : "live_load_sent", { name: spoolName(sp), slot: sl.label }), done);
    slotSay(sl.label, "ok", [done.pending ? t("live_load_waiting", { slot: sl.label }) : t(done.confirmed ? "live_load_done" : "live_load_sent", { name: spoolName(sp), slot: sl.label }), ...moved, ...(done.problems || [])]);
  });
  async function doAutoCancel(a) {
    await unlocked(async () => {
      if (S.busy) return; S.busy = true;
      try {
        await post("auto/cancel", {}); SW.result(msg, "info", t("live_auto_stopped", { name: autoSpoolName(a) }));
        if (S.live && S.live.status && S.live.status.auto) delete S.live.status.auto;
        if (S.live && S.live.auto) delete S.live.auto;
        S.sig.auto = ""; paintAuto();
      } catch (e) { if (e.locked) throw e; SW.result(msg, e.status === 409 ? "info" : "bad", hubText(e.message)); } finally { S.busy = false; }
    });
    refresh();
  }
  async function doAutoChoose(label, a) {
    await unlocked(async () => {
      if (S.busy) return; S.busy = true;
      try {
        const done = await post("auto/choose", { slot: label }), name = autoSpoolName(a);
        const text = done.pending ? t("live_load_waiting", { slot: label }) : t(done.confirmed ? "live_load_done" : "live_load_sent", { name, slot: label });
        const moved = (done.moved_back || []).map((m) => (m.location ? t("spool_load_plan_goes_back", { id: m.id ?? "?", slot: label, location: m.location }) : t("spool_load_plan_goes_back_noplace", { id: m.id ?? "?", slot: label })));
        slotToast(text, done); slotSay(label, "ok", [text, ...moved, ...(done.problems || [])]);
        if (S.live && S.live.status && S.live.status.auto) delete S.live.status.auto;
        if (S.live && S.live.auto) delete S.live.auto;
        S.sig.auto = ""; paintAuto();
      } catch (e) { if (e.locked) throw e; SW.result(msg, e.status === 409 && e.data && e.data.code === "nothing_to_choose" ? "info" : "bad", hubText(e.message)); } finally { S.busy = false; }
    });
    refresh();
  }
  function paintAuto() {
    const a = autoState(), key = JSON.stringify([a && a.state, a && a.spool_id, a && a.spool, a && a.slots, up(), printerName()]);
    if (key === S.sig.auto) return;
    S.sig.auto = key;
    if (!a) { autoNotice.replaceChildren(); autoNotice.removeAttribute("data-state"); return; }
    const stopBtn = SW.btn(t("live_auto_stop"), { action: "auto-cancel", run: () => doAutoCancel(a) });
    if (a.state === "choose") {
      autoNotice.dataset.state = "warn";
      const choices = (a.slots || []).map((label) => {
        const b = SW.btn(label, { action: "auto-choose", run: () => doAutoChoose(label, a) }); b.dataset.slot = label;
        if (!up()) SW.disable(b, t("slot_load_disabled"));
        return b;
      });
      autoNotice.replaceChildren(SW.shape("s-triangle"), plE("span", "result__text", t("live_auto_choose", { name: autoSpoolName(a) })), plE("div", "actions plive__autochoices", ...choices), stopBtn);
      return;
    }
    autoNotice.dataset.state = "info";
    autoNotice.replaceChildren(SW.shape("s-hollow"), plE("span", "result__text", t("live_auto_waiting", { name: autoSpoolName(a), printer: printerName() })), stopBtn);
  }
  function paintSlots() {
    const L = S.live, st = (L && L.status) || {}, list = st.ams || [], key = JSON.stringify([list, up()]);
    if (key === S.sig.slots) return;
    S.sig.slots = key;
    const focus = document.activeElement && units.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    const unitNode = (u) => hx("div", { class: "plive__unit" },
      hx("h4", { class: "plive__unittitle" }, [u.label, u.type_name].filter(Boolean).join(" · ")),
      hx("ul", { class: "slot-strip plive__slots", "aria-label": t("slot_list_label", { name: printerName() }) }, (u.slots || []).map((sl) => {
        const sp = sl.spool, waiting = sl.pending, hex = plhexOf(sl), grams = sp && sp.remaining_weight != null ? Math.round(sp.remaining_weight) : null;
        const mk = (what, key_, run, cls) => { const b = SW.btn(t(key_), { action: what, cls, name: t(`live_${what}_slot`, { slot: sl.label }), run: () => run(b) }); b.dataset.key = `${what}:${sl.label}`; return b; };
        const load = mk("load", "common_load", (b) => slotLoad(sl, b)), unload = sp ? mk("unload", "common_unload", (b) => slotUnload(sl, b)) : null, clear = mk("clear", "live_clear", (b) => slotClear(sl, b));
        if (!up()) for (const b of [load, unload, clear]) if (b) SW.disable(b, t("slot_load_disabled"));
        const what = waiting && !sp && !sl.type ? null : sl.present === false ? plE("span", "muted", t("common_empty")) : [sp ? spoolName(sp) : sl.type || t(sl.present == null && !hex ? "slot_unknown" : "printer_slot_unknown"), " ", plE("span", "mono muted", hex)];
        return hx("li", { class: "slot-strip__row plive__slot", data: { state: waiting ? "waiting" : sl.active ? "active" : null, slot: sl.label } },
          plE("span", "slot-strip__label mono", sl.label), SW.swatch(hex, { empty: sl.present === false && !waiting }),
          plE("span", "slot-strip__name plive__what", what, sl.sensor_empty ? plE("span", "muted", " · " + t("slot_sensor_empty")) : null, waiting ? plE("span", "plive__waiting", t("slot_waiting"), waiting.spool_id != null ? [" ", plE("span", "mono", "#" + waiting.spool_id)] : "") : null),
          plE("span", "slot-strip__level", grams != null ? plE("span", "mono", t("printer_slot_left", { left: grams })) : null),
          plE("span", "slot-strip__use", sl.active ? t("slot_in_use") : ""), plE("span", "actions plive__actions", load, unload, clear), lineOf(sl.label));
      })));
    units.replaceChildren(...(list.length ? list.map(unitNode) : [plE("p", "muted", t(!L ? "printer_waiting" : up() ? "spool_load_no_slots" : "slot_none_offline"))]));
    if (focus) { const b = units.querySelector(`[data-key="${CSS.escape(focus)}"]`); if (b) b.focus(); }
  }
  const allSlots = () => ((S.live && S.live.status && S.live.status.ams) || []).flatMap((u) => u.slots || []);
  const runLoadAny = (button) => unlocked(async () => {
    let chosen = null, selectedSlot = null, plan = null, planBusy = false, planSeq = 0, asked = 0, dlgRef = null, confirmBtn = null;
    const syncBtn = () => { if (confirmBtn) SW.disable(confirmBtn, !chosen || !selectedSlot || !plan ? t("spool_load_pick_first") : planBusy ? t("spool_load_working_out") : null); };
    const step1Note = hx("p", { class: "result", role: "status" }), picks = hx("div", { class: "plive__picks" });
    const tagBtn = SW.btn(t("spool_load_last_tag"), { action: "last-tag", run: () => lookupLastTag(tagBtn, step1Note, chooseSpool) });
    const spoolRow = (s) => hx("button", { class: "btn plive__pick", type: "button", data: { spool: s.id }, on: { click: () => chooseSpool(s) } },
      t("printer_load_row_id", { id: s.id }) + " " + spoolName(s), " ", plE("span", "muted", t("printer_load_row_where", { location: s.location || "?", grams: s.remaining_g != null ? Math.round(s.remaining_g) : "?" })));
    const search = async (q) => {
      const mine = ++asked;
      try { const r = await call(`spools?q=${enc(q)}&limit=12`); if (mine === asked) picks.replaceChildren(...((r.spools || []).length ? r.spools.map(spoolRow) : [plE("p", "muted", t("spools_empty_filtered"))])); }
      catch { if (mine === asked) SW.result(step1Note, "bad", t("live_pick_failed")); }
    };
    const find = SW.field({ type: "search", label: t("common_search"), placeholder: t("common_search_placeholder"), onSearch: (q) => search(q) });
    const step1 = plE("div", "plive__group", plE("div", "actions", tagBtn, plE("span", "muted", t("spool_load_or"))), find, picks, plE("p", "muted", t("spool_load_pick_hint")), step1Note);
    const pickedBar = plE("div", "plive__camrow"), slotList = hx("div", { class: "plive__picks" }), errLine = hx("p", { class: "result", role: "status" }), planBox = plE("div", "plive__lines"), planNote = hx("p", { class: "result", role: "status" });
    const step2 = plE("div", "plive__group", pickedBar, plE("p", "", t("live_which_slot")), slotList, errLine, planNote, planBox);
    step2.hidden = true;
    const renderPlan = (target, p_) => {
      if (target === "auto") {
        const rep = p_.replaces, repName = rep ? (rep.name || (rep.spool_id != null ? t("spool_title", { id: rep.spool_id }) : t("live_the_spool"))) : "";
        planBox.replaceChildren(...[t("live_auto_plan", { name: spoolName(chosen), printer: printerName() }), (p_.watching || []).length ? t("live_auto_watching", { slots: p_.watching.join(", ") }) : null, rep ? t("live_auto_replaces", { name: repName }) : null, ...(p_.problems || [])].filter(Boolean).map((ln) => plE("p", "", ln)));
        return;
      }
      const moved = (p_.moved_back || []).filter((m) => m.id !== chosen.id).map((m) => (m.location ? t("spool_load_plan_goes_back", { id: m.id ?? "?", slot: target, location: m.location }) : t("spool_load_plan_goes_back_noplace", { id: m.id ?? "?", slot: target })));
      planBox.replaceChildren(...[t("live_plan", { name: spoolName(chosen), slot: target }), ...presetLines(p_), ...moved, ...(p_.problems || [])].filter(Boolean).map((ln) => plE("p", "", ln)));
    };
    const selectTarget = async (target, clearError = true) => {
      selectedSlot = target; plan = null;
      for (const b of slotList.children) b.setAttribute("aria-pressed", String(b.dataset.slot === target));
      if (clearError) SW.result(errLine, null);
      planBox.replaceChildren();
      if (!target) { SW.result(planNote, null); syncBtn(); return; }
      const mine = ++planSeq; planBusy = true; syncBtn(); SW.result(planNote, "run", t("spool_load_working_out"));
      try {
        const r = target === "auto" ? await post("slots/auto/load", { spool_id: chosen.id, dry_run: true }) : await post(`slots/${enc(target)}/load`, { spool_id: chosen.id, dry_run: true });
        if (mine !== planSeq || !dlgRef || !dlgRef.open) return;
        plan = r; planBusy = false; SW.result(planNote, null); renderPlan(target, r); syncBtn();
      } catch (e) {
        if (mine !== planSeq || !dlgRef || !dlgRef.open) return;
        planBusy = false; SW.result(planNote, null);
        if (target === "auto" && e.data && e.data.code === "auto_not_possible") { SW.result(errLine, "bad", e.message || t("live_auto_refused")); const first = allSlots()[0]; if (first) { selectTarget(first.label, false); return; } }
        else SW.result(errLine, "bad", hubText(e.message));
        syncBtn();
      }
    };
    const buildChoices = () => {
      const slots = allSlots(), rows_ = [];
      if (canAuto()) rows_.push(hx("button", { class: "btn plive__pick", type: "button", "aria-pressed": "false", data: { slot: "auto" }, on: { click: () => selectTarget("auto", true) } }, plE("span", "", t("live_auto_option")), " ", plE("span", "muted", t("live_auto_hint"))));
      for (const sl of slots) {
        const sp = sl.spool, what = sp ? spoolName(sp) : sl.pending ? t("slot_waiting") : sl.present === false ? t("common_empty") : (sl.type || t(sl.present == null && !plhexOf(sl) ? "slot_unknown" : "printer_slot_unknown"));
        rows_.push(hx("button", { class: "btn plive__pick", type: "button", "aria-pressed": "false", data: { slot: sl.label }, on: { click: () => selectTarget(sl.label, true) } }, plE("span", "mono", sl.label), " ", what, sl.sensor_empty ? " · " + t("slot_sensor_empty") : null, sl.active ? " · " + t("slot_in_use") : null));
      }
      slotList.replaceChildren(...rows_);
      if (!canAuto() && !slots.length) { SW.result(errLine, "bad", t("spool_load_no_slots")); return null; }
      return canAuto() ? "auto" : slots[0].label;
    };
    const chooseSpool = (s) => {
      chosen = s; step1.hidden = true; step2.hidden = false; SW.result(step1Note, null);
      pickedBar.replaceChildren(plE("span", "", t("spool_load_picked", { id: s.id, name: spoolName(s), location: s.location || t("common_unknown"), grams: s.remaining_g != null ? Math.round(s.remaining_g) : "?" })),
        SW.btn(t("common_change"), { cls: "btn--ghost", action: "change-spool", run: () => { ++planSeq; chosen = null; selectedSlot = null; plan = null; planBusy = false; step1.hidden = false; step2.hidden = true; SW.result(errLine, null); SW.result(planNote, null); planBox.replaceChildren(); syncBtn(); if (find._control) find._control.focus(); } }));
      selectTarget(buildChoices(), true);
      const sel = slotList.querySelector('[aria-pressed="true"]'); if (sel) sel.focus();
    };
    search("");
    const res = await SW.ask({
      kind: "confirm", title: t("live_load_any"), opener: button, confirm: t("common_load"), body: [step1, step2],
      open: (dlg, opener) => { SW.openModal(dlg, opener); dlgRef = dlg; confirmBtn = dlg.querySelector('[data-action="confirm"]'); syncBtn(); },
      run: async () => {
        if (!chosen || !selectedSlot || planBusy || !plan) return false;
        try {
          if (selectedSlot === "auto") return { mode: "auto", chosen, done: await post("slots/auto/load", { spool_id: chosen.id, dry_run: false }) };
          const sl = allSlots().find((x) => x.label === selectedSlot) || { label: selectedSlot };
          return { mode: "slot", sl, chosen, moved: (plan.moved_back || []).filter((m) => m.id !== chosen.id), done: await slotPost(sl, "load", { spool_id: chosen.id, dry_run: false }) };
        } catch (e) { if (e.locked) throw e; SW.result(errLine, "bad", hubText(e.message)); return false; }
      },
    });
    if (!res) return;
    if (res.mode === "auto") { SW.result(msg, "info", t("live_auto_waiting", { name: spoolName(res.chosen), printer: printerName() })); refresh(); return; }
    const label = res.sl.label, text = res.done.pending ? t("live_load_waiting", { slot: label }) : t(res.done.confirmed ? "live_load_done" : "live_load_sent", { name: spoolName(res.chosen), slot: label });
    const moved = res.moved.map((m) => (m.location ? t("spool_load_plan_goes_back", { id: m.id ?? "?", slot: label, location: m.location }) : t("spool_load_plan_goes_back_noplace", { id: m.id ?? "?", slot: label })));
    slotToast(text, res.done); slotSay(label, "ok", [text, ...moved, ...(res.done.problems || [])]); refresh();
  });
  // "in no total" after the note: the Hub says that the printer reported this print more than once, or may have.
  function usageNote(e) {
    const said = usageSaid(e);
    return e.why === "print_repeated" && e.error && e.error !== "deduction_uncertain" ? [said, t("printer_usage_note_not_counted")].filter(Boolean).join(" · ") : said;
  }
  // A Klipper job the Hub has no amount for: Moonraker takes usage off by itself, and may not have (its own restart).
  function amountUnknown(e) {
    return String(e.id).startsWith("k-") && e.grams == null && e.spool_id != null && !e.error && !e.observe && !e.undone;
  }
  function usageSaid(e) {
    if (e.undone) return t("printer_usage_note_undone");
    if (e.error === "settlement_interrupted") return t("printer_usage_note_interrupted");
    if (e.error === "settlement_failed") return t("printer_usage_note_failed");
    if (e.error === "settlement_unsaved") return t("printer_usage_note_unsaved");
    if (e.error === "deduction_uncertain" && e.why === "other_spool") return t("printer_usage_note_other_spool");
    if (e.error === "deduction_uncertain" && e.why === "print_repeated") return t("printer_usage_note_print_repeated");
    if (e.error === "deduction_uncertain") return t(e.attempt == null ? "printer_usage_note_waiting" : "printer_usage_note_uncertain");
    if (e.observe) return t("printer_usage_note_logged");
    if (amountUnknown(e)) return t("printer_usage_note_amount_unknown", { id: e.spool_id });
    if (e.spool_id == null && !e.error) return t("printer_usage_note_no_spool");
    if (e.error) { const k = "printer_usage_reason_" + e.error; return t("printer_usage_note_not_taken", { reason: SW.t(k) !== k ? t(k) : String(e.error).replace(/_/g, " ") }); }
    return "";
  }
  function usageRow(e) {
    const line = hx("div", { class: "result", role: "status" }), said = S.undone.get(e.id);
    if (said) SW.result(line, "ok", said);
    const counted = !e.undone && !e.observe && e.spool_id != null && !e.error && !String(e.id).startsWith("k-");
    const b = counted ? SW.btn(t("common_undo"), { action: "undo", name: t("printer_used_undo_name", { grams: e.grams ?? "?", job: e.job || t("printer_used_job_default") }), run: () => undo(e, b) }) : null;
    const gone = /_changed$/.test(e.error || ""), from = gone || amountUnknown(e) ? "" : e.spool ? t("printer_used_from_spool", { id: e.spool.id, name: spoolName(e.spool) }) : e.spool === null && e.spool_id != null ? t("printer_used_spool_gone") : "";
    return hx("li", { class: "plive__used", data: { state: e.undone ? "undone" : null, entry: e.id } },
      plE("span", "plive__grams mono", amountUnknown(e) ? "–" : t("common_grams", { grams: e.grams ?? "?" })), plE("span", "plive__what", [e.job || t("printer_used_job_default"), e.slot].filter(Boolean).join(" · ")),
      plE("span", "plive__when mono muted", plstamp(e.at)), plE("span", "plive__from muted", [from, usageNote(e)].filter(Boolean).join(" · ")), b,
      e.attempt == null || e.undone ? null : hx("div", { class: "plive__settle" }, settleButton(e, true), settleButton(e, false)), line);
  }
  // "Taken off" / "Not taken off": the owner's word on a deduction the Hub cannot judge.
  function settleButton(e, taken) {
    const word = t(taken ? "printer_usage_settle_taken" : "printer_usage_settle_not_taken");
    const b = SW.btn(word, { action: taken ? "settle-taken" : "settle-not-taken", run: () => settle(e, taken, b),
      name: t("printer_usage_settle_name", { answer: word, grams: e.grams ?? "?", job: e.job || t("printer_used_job_default") }) });
    return b;
  }
  async function settle(e, taken, button) {
    await unlocked(async () => {
      const words = { grams: e.grams ?? "?", id: e.spool_id ?? "?", job: e.job || "?", slot: e.slot || "?", time: plstamp(e.at) };
      const r = await SW.ask({ kind: "confirm", title: t("printer_usage_settle_title"), opener: button, cancel: t("common_cancel"),
        confirm: t(taken ? "printer_usage_settle_taken_confirm" : "printer_usage_settle_not_taken_confirm"),
        text: t(taken ? "printer_usage_settle_taken_body" : "printer_usage_settle_not_taken_body", words),
        run: () => call(`usage/${enc(e.id)}/settle`, { code: theCode(), taken_off: taken, attempt: e.attempt }) });
      if (r && r.entry && !r.entry.error) S.undone.set(e.id, t(taken ? "printer_usage_settled_taken" : "printer_usage_settled_now", words));
      loadUsage();                      // also after a refusal: another page may have answered
    });
  }
  async function undo(e, button) {
    await unlocked(async () => {
      const back = await SW.ask({ kind: "confirm", title: t("printer_usage_undo_title"), opener: button, cancel: t("common_keep"), confirm: t("printer_usage_undo_confirm"),
        text: t("printer_usage_undo_body", { grams: e.grams ?? "?", job: e.job || "?", slot: e.slot || "?", time: plstamp(e.at) }), run: () => call(`usage/${enc(e.id)}/undo`, { code: theCode() }) });
      if (!back) return;
      S.undone.set(e.id, t("printer_usage_undone", { grams: e.grams ?? "?", id: e.spool_id ?? "?" }));
      loadUsage();
    });
  }
  async function loadUsage() {
    try {
      const r = await call(path("usage?days=7"));
      S.usage = [...(r.entries || [])].sort((a, b) => (b.attempt != null) - (a.attempt != null) || String(b.at || "").localeCompare(String(a.at || ""))).slice(0, 20);
    } catch (e) { SW.result(usageMsg, "bad", e.message); return; }
    SW.result(usageMsg, null);
    usageBox.replaceChildren(S.usage.length ? hx("ul", { class: "plive__usage" }, S.usage.map(usageRow)) : plE("p", "muted", t("printer_usage_empty")));
  }
  return { paintAuto, paintSlots, runLoadAny, loadUsage };
}
