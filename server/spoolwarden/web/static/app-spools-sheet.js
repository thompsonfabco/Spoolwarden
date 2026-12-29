// Spool detail sheet: summary, open/link tag, update weight, move, mark empty, load into printer, and history.
import { BASE, LOCATIONS, PRINTERS, SW, act, answer, api, autoNotPossible, clear, disabled, fill, h, needsHub, openHere, placeEntries, refreshStorage, resultLine, says, track, tt } from "./app-core.js";
import { historyBox, homeLine, offerUndo, returnLabel, returnSpool } from "./app-hub.js";

const hexOf = (v) => (/^[0-9A-Fa-f]{6}$/.test(v || "") ? "#" + v : "");
const grams = (v) => Math.round(Number(v) || 0);
const nameOf = (v) => [v.vendor, v.name].filter(Boolean).join(" ");
const lines = (list) => list.flatMap((t, i) => (i ? [h("br"), t] : [t]));
const num = (f) => f._control.value.trim().replace(",", ".");
const within = (lo, hi) => (v) => { const n = Number(v.trim().replace(",", ".")); return !v.trim() || (n >= lo && n <= hi) ? null : ""; };
const uidOf = (v) => {
  const s = String(v).replace(/\s+/g, ""), p = s.includes(":") ? s.split(":") : s.match(/../g) || [];
  return p.length && p.every((x) => /^[0-9a-f]{1,2}$/i.test(x)) ? p.map((x) => parseInt(x, 16).toString(16)).join(":") : s;
};
const tapKey = (id, at) => `${uidOf(id)}|${at}`;

function sumKids(v) {
  const state = v.state === "sealed" ? SW.t("common_sealed") : v.state === "empty" ? SW.t("common_empty") : SW.t("spool_state_opened");
  const detail = [v.location || "?", SW.t("spool_left_grams", { grams: v.remaining_g == null ? "?" : grams(v.remaining_g) }), state, v.tag ? SW.t("spools_row_tag") : null,
    v.lot ? SW.t("spools_row_lot", { lot: v.lot }) : null].filter(Boolean).join(" · ");
  return [SW.swatch(hexOf(v.color_hex), { size: "l" }), h("div", { class: "spools__sum-text" }, h("b", { textContent: nameOf(v) }), h("span", { class: "muted", textContent: detail }))];
}

function makeWeightForm(id, { applyView, refresh, actAns, setChanged }) {
  const wf = SW.field({ type: "number", decimal: true, label: SW.t("common_field_weight_with_spool"), unit: "g", hint: SW.t("spool_weight_hint"),
    check: (v) => (within(Number.MIN_VALUE, Infinity)(v) === null && v.trim() ? null : SW.t("common_error_grams")) });
  const wAns = resultLine();
  const wPreview = needsHub(SW.btn(SW.t("common_preview"), { run: (e) => weightGo(true, e.currentTarget) }), true);
  const wSave = needsHub(SW.btn(SW.t("spool_weight_save"), { cls: "btn--primary", run: (e) => weightGo(false, e.currentTarget) }));
  const weightForm = h("div", { class: "spools__form", hidden: true }, wf, h("div", { class: "spools__buttons" }, wPreview, wSave), wAns);
  let wWas = false, wKey = "spool_weight_need_preview", wRev = 0, wWorking = false, wShot = null;
  const wLock = (key) => { wKey = key; disabled(wSave, key ? SW.t(key) : null, () => (wf._control.value.trim() ? wPreview : wf._control)); };
  wLock(wKey);
  wf._control.addEventListener("input", () => { wRev++; wLock(wWas ? "spool_sheet_reason_weight_changed" : "spool_weight_need_preview"); clear(wAns); });
  function showWeight(open, weightBtn) {
    weightForm.hidden = !open;
    if (weightBtn) weightBtn.setAttribute("aria-expanded", String(open));
    if (open) wf._control.focus();
  }
  async function weightGo(dry, button) {
    if (wWorking) return;
    let value;
    if (dry) {
      const err = wf._check(); SW.fieldError(wf, err || null);
      if (err) return wf._control.focus();
      value = num(wf);
    } else {
      if (!wShot || wShot.rev !== wRev) { wLock("spool_sheet_reason_weight_changed"); return; }
      value = wShot.value;
    }
    const mine = wRev; wWorking = true;
    if (!dry) clear(actAns);     // an earlier "Weight updated" is not this save's
    try {
      await act(wAns, SW.t(dry ? "common_checking" : "common_working"), async () => {
        let r;
        try { r = await api(`spools/${id}`, { body: { gross: value, dry_run: dry } }); }
        catch (e) { if (e && e.field === "gross") SW.fieldError(wf, says(e)); throw e; }
        const left = grams(r.view.remaining_g);
        if (dry) {
          if (mine !== wRev) { wLock("spool_sheet_reason_weight_changed"); return null; }
          wWas = true; wShot = { rev: mine, value }; wLock(null);
          return SW.t("spool_sheet_weight_changes", { from: grams(r.before.remaining_g), to: left });
        }
        setChanged(); applyView(r.view); wf._control.value = ""; wWas = false; wShot = null; wRev++; wLock("spool_weight_need_preview"); showWeight(false);
        const wt = SW.t("spool_result_weight", { left });
        offerUndo(id, wt, refresh, r.event_id).then((offered) => { if (!offered) SW.toast(wt); });
        SW.result(actAns, "ok", wt);
        return null;
      }, { button });
    } finally { wWorking = false; }
    wLock(wKey);
  }
  return { weightForm, showWeight };
}

function makePrinterLoad(id, loadBtn, actAns, getView, refresh, setChanged) {
  const loadBox = h("div", { class: "spools__load", hidden: true }), enc = encodeURIComponent;
  const closeLoad = () => { loadBox.hidden = true; loadBox.replaceChildren(); loadBtn.focus(); };
  const stepFoot = (back) => h("div", { class: "spools__buttons" }, SW.btn(SW.t("common_back"), { run: back }), back === closeLoad ? null : SW.btn(SW.t("common_cancel"), { run: closeLoad }));
  const pickRow = (kids, run) => h("li", {}, h("button", { class: "spools__row", type: "button", on: { click: run } }, ...kids, SW.icon("chevron", "icon--s spools__chevron")));
  const wordOf = (state) => (state === "connected" ? "connected" : state === "offline" ? "offline" : state === "not_configured" ? "not_configured" : "needs_look");

  function pickPrinter() {
    loadBox.hidden = false;
    return fill(loadBox, SW.t("nav_printers"), async () => {
      const { printers } = await api("printers"), head = h("h4", { class: "spools__step", textContent: SW.t("spool_sheet_load_which_printer") });
      if (!printers.length) return [head, h("p", { class: "muted", textContent: SW.t("spool_load_no_printers") }), stepFoot(closeLoad)];
      return [head, h("ul", { class: "spools__rows" }, printers.map((p) => pickRow([h("span", { class: "spools__row-text" }, h("b", { textContent: p.name || p.id })),
        SW.status(wordOf(p.state), { small: true })], () => pickSlot(p)))), stepFoot(closeLoad)];
    }, { items: 2 });
  }
  function pickSlot(p) {
    return fill(loadBox, SW.t("nav_printers"), async () => {
      const r = await api(`printers/${enc(p.id)}/state`), slots = ((r.status || {}).ams || []).flatMap((u) => u.slots || []);
      const head = h("h4", { class: "spools__step", textContent: SW.t("spool_load_which_slot", { printer: p.name || p.id }) });
      if (!slots.length && !p.auto_possible) return [head, h("p", { class: "muted", textContent: SW.t("spool_load_no_slots") }), stepFoot(pickPrinter)];
      const slotRows = slots.map((sl) => pickRow([SW.swatch(hexOf(sl.color_hex)), h("span", { class: "spools__row-text" }, h("b", { class: "mono", textContent: sl.label }),
        h("span", { class: "muted", textContent: sl.spool ? [sl.spool.name, sl.spool.remaining_weight != null ? SW.t("common_grams", { grams: grams(sl.spool.remaining_weight) }) : null].filter(Boolean).join(" · ")
          : (sl.type || SW.t("spool_sheet_slot_empty")) }))], () => plan(p, sl)));
      if (!p.auto_possible) return [head, h("ul", { class: "spools__rows" }, slotRows), stepFoot(pickPrinter)];
      const go = SW.btn(tt("auto_continue"), { cls: "btn--primary", action: "slot-continue", run: () => plan(p, { label: "auto" }) });
      const autoRow = pickRow([h("span", { class: "spools__row-text" }, h("b", { textContent: tt("auto_option") }), h("span", { class: "muted", textContent: tt("auto_option_hint") }))], () => plan(p, { label: "auto" }));
      autoRow.querySelector("button").setAttribute("aria-current", "true"); autoRow.classList.add("spools__row--selected");
      return [head, h("ul", { class: "spools__rows" }, autoRow, ...slotRows), h("div", { class: "spools__buttons" }, go), stepFoot(pickPrinter)];
    }, { items: 2 });
  }
  function plan(p, sl) {
    const line = resultLine(), go = needsHub(SW.btn(SW.t("common_load"), { cls: "btn--primary", run: (e) => send(false, e.currentTarget) })), auto = sl.label === "auto";
    loadBox.replaceChildren(h("h4", { class: "spools__step", textContent: auto ? tt("auto_option") : SW.t("spool_load_title", { slot: sl.label }) }), line, go, stepFoot(() => pickSlot(p)));
    disabled(go, SW.t("spool_load_working_out"));
    async function send(dry, button) {
      await act(line, SW.t(dry ? "spool_load_working_out" : "common_load_wait"), async () => {
        let r;
        try { r = await api(`printers/${enc(p.id)}/slots/${enc(sl.label)}/load`, { body: { spool_id: id, dry_run: dry } }); }
        catch (e) { if (auto && autoNotPossible(e)) e.message = tt("auto_not_possible"); if (dry) disabled(go, SW.t("spool_load_see_above")); throw e; }
        const view = getView(), name = view ? nameOf(view) : SW.t("spool_title", { id });
        if (auto) {
          if (dry) {
            disabled(go, null);
            return { kind: "ok", text: h("span", {}, ...lines([tt("auto_plan_load", { spool: name, printer: p.name || p.id }), tt("auto_plan_watching", { slots: (r.watching || []).join(", ") }),
              r.replaces ? tt("auto_replaces", { spool: r.replaces.name || (r.replaces.spool_id != null ? SW.t("spool_title", { id: r.replaces.spool_id }) : tt("auto_the_spool")) }) : ""].filter(Boolean))) };
          }
          const said = r.message || tt("auto_started", { spool: name, printer: p.name || p.id });
          closeLoad(); setChanged(); refresh(); SW.toast(said); SW.result(actAns, "ok", said); return null;
        }
        const back = (r.moved_back || []).filter((m) => m.id !== id).map((m) => SW.t("spool_load_plan_goes_back", { id: m.id ?? "?", slot: sl.label, location: m.location || SW.t("spool_load_previous_place") }));
        if (dry) {
          const nozzle = r.nozzle_assumed ? SW.t("spool_load_plan_nozzle_assumed", { mm: r.nozzle_mm ?? 0.4 }) : (r.nozzle_mm ? SW.t("spool_load_plan_nozzle", { mm: r.nozzle_mm }) : "");
          disabled(go, (r.problems || []).length ? SW.t("spool_load_see_above") : null);
          return { kind: (r.problems || []).length ? "warn" : "ok", text: h("span", {}, ...lines([SW.t("spool_load_plan", { spool: name, slot: sl.label }),
            SW.t("spool_load_plan_preset", { preset: (r.preset && r.preset.name) || SW.t("common_value_none") }), nozzle, ...back, ...(r.problems || [])].filter(Boolean))) };
        }
        closeLoad(); setChanged(); refresh();
        SW.toast(SW.t(r.confirmed ? "spool_load_loaded_toast" : "spool_load_sent_toast", { slot: sl.label }));
        SW.result(actAns, "ok", h("span", {}, ...lines([SW.t(r.confirmed ? "spool_load_loaded_toast" : "spool_load_sent_line", { slot: sl.label }), ...back, ...(r.problems || [])])));
        return null;
      }, { button });
    }
    send(true);
  }
  return { loadBox, pickPrinter };
}

export function openSpoolSheet(ctx, id, opener, how = "push") {
  let view = null, previewed = false, problem = false, weightTyped = false, spentKey = null, undoStamp = 0, readFailed = false, loadHistory = null;
  let linkKey = "spool_sheet_reason_preview_first", rev = 0, working = false, shot = null, lastKind = "fields", stale = false, moving = false, undoFrom = null, undoUntil = 0;
  const STALE = { weight: "spool_sheet_reason_weight_changed", tag: "spool_sheet_reason_tag_changed", again: "spool_sheet_reason_tag_again", fields: "spool_sheet_reason_preview_first" };
  const part = (title, ...kids) => h("section", { class: "spools__part" }, h("h3", { class: "spools__part-title", textContent: title }), ...kids);
  const sum = h("div", { class: "spools__sum" }), gone = () => !!view && view.state === "empty";
  const holdWhy = () => (!view ? (readFailed ? SW.t("spool_sheet_reason_not_read") : SW.t("common_loading_thing", { thing: SW.t("spool_title", { id }) })) : gone() ? SW.t("spool_sheet_reason_empty") : null);

  const homeText = h("span", { class: "spools__home-text" }), homeAns = resultLine();
  const homeBtn = needsHub(SW.btn(tt("checked_out_change_home"), { cls: "btn--ghost", action: "change-home" }));
  const homeBox = h("div", { class: "spools__home", hidden: true }, h("p", {}, homeText), homeBtn, homeAns);
  const actAns = resultLine();
  const retBtn = needsHub(SW.btn(tt("checked_out_return"), { action: "return-spool", run: (e) => act(actAns, SW.t("common_working"), async () => {
    const { r, text } = await returnSpool(id, () => { refresh(); ctx.co.load(); });
    const v = r.spool && (r.spool.view || (r.spool.state ? r.spool : null));
    ctx.setChanged(); if (v) applyView(v); else refresh(); ctx.co.load(); return text;
  }, { button: e.currentTarget }) })); retBtn.hidden = true;
  SW.menu(homeBtn, () => placeEntries().map((e) => ({ label: e.value, reason: e.detail || null, run: () => act(homeAns, SW.t("common_saving"), async () => {
    const r = await api(`spools/${id}`, { body: { home: e.value, dry_run: false } });
    ctx.setChanged(); if (r && r.view) applyView(r.view);
    return r && r.view && r.view.home ? tt("checked_out_home_now", { location: r.view.home }) : null;
  }, { button: homeBtn }) })), { label: tt("checked_out_home_title") });

  const tagText = h("p", { class: "spools__sheet-tag" }), tagNote = h("p", { class: "spools__sheet-tag spools__sheet-note" });
  const paintTag = (t) => { tagText.textContent = t && t.nfc_id ? SW.t("spool_sheet_tag_line", { tag: t.nfc_id, age: t.age_seconds != null ? ctx.ageText(t.age_seconds) : "", reader: ctx.readerOf(t, true) }) : SW.t("spool_sheet_no_tag"); };
  const weight = SW.field({ type: "number", decimal: true, label: SW.t("common_field_weight_with_spool"), optional: true, unit: "g", hint: "", check: (v) => (within(Number.MIN_VALUE, Infinity)(v) === null ? null : SW.t("field_error_grams")) });
  const loc = SW.field({ label: SW.t("common_field_location"), optional: true, hint: SW.t("common_hint_leave_empty_auto"), attrs: { list: "spools-locs" } });
  const hum = SW.field({ label: SW.t("spool_sheet_humidity"), optional: true, unit: SW.t("common_unit_percent"), hint: "", attrs: { inputmode: "decimal" },
    placeholder: SW.t("spool_sheet_humidity_placeholder"), check: (v) => (within(0, 100)(v) === null ? null : SW.t("spool_sheet_humidity_error")) });
  const ans = answer(), previewBtn = needsHub(SW.btn(SW.t("common_preview"), { run: (e) => submit(true, e.currentTarget) }), true);
  const linkBtn = needsHub(SW.btn(SW.t("spool_sheet_link"), { cls: "btn--primary", run: (e) => submit(false, e.currentTarget) }));
  const link = (key) => { linkKey = key; disabled(linkBtn, holdWhy() || (key ? SW.t(key) : null), () => previewBtn); };
  const outOfDate = (kind) => { rev++; lastKind = kind; const was = previewed || problem || working || stale; if (was) stale = true; previewed = false; link(was ? STALE[kind] : "spool_sheet_reason_preview_first"); };
  weight._control.addEventListener("input", () => { weightTyped = true; weight._hint.textContent = ""; outOfDate("weight"); problem = false; });
  for (const f of [loc, hum]) f._control.addEventListener("input", () => { outOfDate("fields"); problem = false; });

  const lastTag0 = ctx.getLastTag();
  let seenId = lastTag0 && lastTag0.nfc_id ? uidOf(lastTag0.nfc_id) : null, seenKey = lastTag0 && lastTag0.nfc_id ? tapKey(lastTag0.nfc_id, lastTag0.read_at) : null;
  async function submit(dry, button) {
    if (working || holdWhy()) return;
    let body;
    if (dry) {
      const bad = [weight, hum].filter((f) => { const err = f._check(); SW.fieldError(f, err || null); return !!err; });
      if (bad.length) return bad[0]._control.focus();
      const lt = ctx.getLastTag(), tap = lt && lt.nfc_id ? { nfc_id: lt.nfc_id, read_at: lt.read_at } : {};
      body = { spool: id, gross: num(weight), location: loc._control.value, humidity: num(hum), ...tap, dry_run: true };
    } else {
      if (!shot || shot.rev !== rev) { link(STALE[lastKind]); return; }
      body = { ...shot.body, dry_run: false };
    }
    const mine = rev; working = true;
    try {
      await act(ans, SW.t(dry ? "common_checking" : "common_working"), async () => {
        let res;
        try { res = await api("open", { body }); }
        catch (e) {
          const code = e instanceof SW.HubError && e.data ? e.data.code : null;
          if (code === "tap_changed" || code === "tap_again") {
            previewed = false; problem = false; shot = null; rev++; stale = true; lastKind = code === "tap_again" ? "again" : "tag"; link(STALE[lastKind]); tagNote.textContent = says(e); ctx.poll();
          } else if (dry && mine === rev) { previewed = false; problem = true; link("spool_sheet_reason_problem"); }
          throw e;
        }
        if (dry && mine !== rev) { link(STALE[lastKind]); return null; }
        previewed = dry && !res.exit_code; problem = !!res.exit_code;
        if (previewed) { stale = false; if (dry && res.nfc_id) { seenId = uidOf(res.nfc_id); seenKey = tapKey(res.nfc_id, res.read_at); } }
        shot = previewed ? { rev: mine, body: dry ? { ...body, nfc_id: res.nfc_id ?? null, read_at: res.read_at ?? null } : body } : null;
        link(previewed ? null : problem ? "spool_sheet_reason_problem" : "spool_sheet_reason_preview_first");
        if (res.exit_code) return { kind: "bad", text: SW.t(dry ? "add_summary_error_preview" : "add_summary_error_change"), code: res.output };
        if (dry) return { text: SW.t("add_summary_preview_ok"), code: res.output };
        rev++; shot = null; stale = false; for (const f of [weight, loc, hum]) f._control.value = "";
        weightTyped = false; spentKey = ctx.consumeLastKey(); ctx.setChanged(); SW.toast(SW.t("spool_sheet_opened_toast", { id })); refresh();
        return { text: SW.t("spool_sheet_opened", { id }), code: res.output };
      }, { button });
    } finally { working = false; }
    link(linkKey);
  }

  const openPart = part(SW.t("spool_sheet_open_title"), tagText, tagNote, weight, loc, hum, h("div", { class: "spools__buttons" }, previewBtn, linkBtn), ans.el);
  disabled(previewBtn, holdWhy()); link(linkKey);
  const { weightForm, showWeight } = makeWeightForm(id, { applyView, refresh, actAns, setChanged: ctx.setChanged });
  const weightBtn = SW.btn(SW.t("spool_update_weight"), { run: () => showWeight(weightForm.hidden, weightBtn) });
  const moveBtn = needsHub(SW.btn(SW.t("spool_move"), {}));
  const loadBtn = needsHub(SW.btn(SW.t("spool_load"), { run: () => pickPrinter() }));
  const { loadBox, pickPrinter } = makePrinterLoad(id, loadBtn, actAns, () => view, refresh, ctx.setChanged);
  const emptyBtn = needsHub(SW.btn(SW.t("spool_mark_empty"), { cls: "btn--danger", run: async (e) => {
    let emptied = null;
    const done = await SW.ask({ open: openHere, kind: "destructive", title: SW.t("spool_empty_title", { id }), text: SW.t("spool_sheet_empty_body", { name: view ? nameOf(view) : SW.t("spool_title", { id }) }),
      confirm: SW.t("spool_mark_empty"), opener: e.currentTarget, run: async () => {
        try { const r = await api(`spools/${id}`, { body: { empty: true, dry_run: false } }); emptied = r.event_id; ctx.setChanged(); applyView(r.view); return true; }
        catch (err) { const text = says(err); throw Object.assign(err, { text: () => text }); }
      } });
    if (done) { const et = SW.t("spool_result_empty"); offerUndo(id, et, refresh, emptied).then((offered) => { if (!offered) SW.toast(et); }); SW.result(actAns, "ok", et); }
  } }));
  let sourceRecord;
  const duplicateBtn = SW.btn(tt("draft_duplicate"), { action: "duplicate-spool", run: () => {
    if (!sourceRecord || !globalThis.tabs.add.duplicate(sourceRecord)) return;
    rec.popped = true;
    dlg.close();
    location.hash = "#add";
  } });
  duplicateBtn.hidden = true;
  const printBtn = SW.btn(tt("labels_button_one"), { action: "print-label", run: () => window.open(`${BASE}/labels?ids=${id}&size=62x29`, "_blank", "noopener") });
  SW.menu(moveBtn, () => placeEntries().map((e) => {
    const here = !!view && e.here(view.location);
    return { label: e.value, disabled: here || moving, reason: moving ? SW.t("spool_move_moving") : here ? SW.t("spool_move_here") : e.detail || null, run: () => moveTo(e.value, false) };
  }), { label: SW.t("spool_move_title") });
  async function moveTo(l, back) {
    if (moving || (!back && view && placeEntries().some((e) => e.value === l && e.here(view.location)))) return;
    moving = true; const stamp = ++undoStamp;
    try {
      await act(actAns, SW.t("spool_move_moving"), async () => {
        const r = await api(`spools/${id}`, { body: { location: l, dry_run: false } });
        if (!back) { if (undoFrom == null || Date.now() > undoUntil) undoFrom = r.before.location || null; undoUntil = Date.now() + 5000; }
        ctx.setChanged(); applyView(r.view); refreshStorage();
        const text = SW.t("spool_result_moved", { location: (r.view && r.view.location) || l });
        if (!back && await offerUndo(id, text, () => { refresh(); refreshStorage(); }, r.event_id)) { undoFrom = null; return text; }
        if (back || !undoFrom) { undoFrom = null; return text; }
        setTimeout(() => { if (stamp === undoStamp && actAns.querySelector(".btn")) SW.result(actAns, "ok", text); }, 5000);
        return { text: SW.t("spool_result_moved_undo", { location: (r.view && r.view.location) || l, was: undoFrom }), action: { label: SW.t("common_undo"), run: () => moveTo(undoFrom, true) } };
      });
    } finally { moving = false; }
  }

  const other = part(SW.t("spool_sheet_other_actions"),
    h("div", { class: "spools__buttons" }, ctx.EDIT ? weightBtn : null, ctx.EDIT ? moveBtn : null, retBtn, printBtn, duplicateBtn, PRINTERS ? loadBtn : null), weightForm, loadBox,
    ctx.EDIT ? h("div", { class: "spools__danger" }, emptyBtn) : null, actAns);
  if (other) other.hidden = true;
  function paintCo() {
    const out = ctx.co.st.known && !!view && !!view.checked_out;
    homeBox.hidden = !out; retBtn.hidden = !out;
    if (out) { homeText.textContent = homeLine(view); retBtn.textContent = returnLabel(view); }
  }
  function paintActions() {
    const empty = gone(), why = SW.t("spool_sheet_reason_empty");
    disabled(previewBtn, holdWhy()); link(linkKey); paintCo();
    if (!other) return;
    other.hidden = false;
    disabled(weightBtn, empty ? why : null); disabled(emptyBtn, empty ? why : null); disabled(loadBtn, empty ? why : null);
    disabled(moveBtn, LOCATIONS.length ? null : SW.t("spool_move_none"));
    if (empty) showWeight(false, weightBtn);
  }
  function applyView(v) { view = v; sum.replaceChildren(...sumKids(v)); paintActions(); if (loadHistory) loadHistory(); }
  function refresh() {
    return fill(sum, SW.t("spool_title", { id }), async () => {
      if (readFailed) { readFailed = false; disabled(previewBtn, holdWhy()); link(linkKey); }
      try { const r = await api(`spools/${id}`); view = r.view; sourceRecord = r; duplicateBtn.hidden = !r.inventory_authority || !r.spool?.filament?.id; const kids = sumKids(view); paintActions(); return kids; }
      catch (e) {
        if (e instanceof SW.HubError && e.status === 404) { openPart.hidden = true; if (other) other.hidden = true; }
        else if (!view) { readFailed = true; disabled(previewBtn, holdWhy()); link(linkKey); }
        throw e;
      }
    }, { quiet: !!view, items: 1 });
  }

  const hist = historyBox(id), historyPart = part(tt("history_recent_title"), hist.box);
  historyPart.hidden = true; loadHistory = async () => { historyPart.hidden = !(await hist.load()); };
  const dlg = SW.sheet({ title: SW.t("spool_title", { id }), body: h("div", { class: "spools__sheet" }, sum, homeBox, openPart, other, historyPart), onClose: () => ctx.onSheetClose(dlg) });
  if (how === "push") history.pushState({ sheet: true }, "", `#spools/${id}`);
  const rec = track(dlg, "address", how === "direct");
  const sheetObj = { id, dlg, rec, co: paintCo, tag(t, fresh, key) {
    paintTag(t);
    const tapped = t.nfc_id ? tapKey(t.nfc_id, t.read_at) : null;
    if (!fresh || !tapped || tapped === seenKey) return;
    seenKey = tapped; tagNote.textContent = "";
    if (key !== spentKey && ctx.onScale(t) && !weightTyped) { weight._control.value = t.scale.grams; weight._hint.textContent = SW.t("spools_scale_filled", { seconds: t.scale.age_seconds }); }
    const again = uidOf(t.nfc_id) === seenId; seenId = uidOf(t.nfc_id);
    outOfDate(again ? "again" : "tag");
  } };
  paintTag(lastTag0);
  if (lastTag0 && ctx.onScale(lastTag0)) { weight._control.value = lastTag0.scale.grams; weight._hint.textContent = SW.t("spools_scale_filled", { seconds: lastTag0.scale.age_seconds }); }
  SW.openModal(dlg, opener); ctx.onPaintShell(); refresh(); loadHistory();
  return sheetObj;
}
