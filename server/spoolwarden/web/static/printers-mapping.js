// Printer slot mapping, manual map by loading filament, diagnostic report, and printer settings.
import { SW, act, backSettled, clear, disabled, failed, fill, h, needsHub, openHere, resultLine, stale } from "./app-core.js";
import { changePrinter } from "./printers-add.js";
import { addressField, codeField, enc, keyField, listenerToast, needs, parsePort, pj, portField, sentence, sheetAsk, t } from "./printers-helpers.js";

const mapPath = (g, what) => `${enc(g.id)}/${what}`;
const mpath = (id, what) => `${enc(id)}/manual-map${what ? "/" + what : ""}`;

function mapNodes(ctx, g, m) {
  const running = m.state === "running";
  g.calibrated = !!m.calibrated; g.reportWanted = !!m.report_wanted;
  const mapBtn = needsHub(SW.btn(running ? [SW.spinner(), t("printers_mapping")] : t("printers_map_slots"), { action: "map", run: () => remap(ctx) }));
  const byLoad = needsHub(SW.btn(t("printers_map_loading"), { action: "map-by-loading", run: () => openManual(ctx, byLoad) }));
  const report = needsHub(SW.btn(t("printers_collect_report"), { action: "report", run: () => collectReport(ctx, report) }));
  g.mapBtns = { map: mapBtn, report };
  disabled(mapBtn, running ? t("printers_map_running_reason") : null);
  disabled(byLoad, running ? t("printers_map_running_reason") : null);
  const badge = running ? SW.status("running", { small: true }) : m.state === "done" ? SW.status("done", { small: true }) : m.state === "failed" ? SW.status("failed", { small: true }) : null;
  const hubWords = [m.state, m.step].filter(Boolean).join(" · ");
  return [
    m.outcome_text ? h("p", {}, `${m.outcome_text}${running && m.step ? " " + m.step : ""}`, badge ? [" ", badge] : null)
      : h("div", {}, sentence(m.calibrated ? "ok" : "neutral", t(m.calibrated ? "printer_slots_mapped" : "printer_slots_not_mapped")), hubWords ? h("p", { class: "muted" }, hubWords, badge ? [" ", badge] : null) : null),
    m.stale ? sentence("warn", t("printer_slots_layout_changed")) : null,
    m.next_step && !running ? h("p", {}, m.next_step) : null,
    m.problems_old && (m.problems || []).length ? h("p", { class: "muted" }, t("printers_map_earlier")) : null,
    ...(m.problems || []).map((x) => (m.problems_old ? h("p", { class: "muted" }, x) : sentence("bad", x))),
    ...(m.notes || []).map((x) => h("p", { class: "muted" }, x)),
    m.report_wanted ? h("p", { class: "muted" }, m.report_why || t("printers_map_report_wanted")) : null,
    h("div", { class: "printer__buttons" }, mapBtn, byLoad, report)];
}

export async function loadMap(ctx, poll) {
  const g = ctx.getPage();
  if (!g) return;
  clearTimeout(g.mapTimer);
  if (g.isKlipper()) {
    const byLoad = needsHub(SW.btn(t("printers_map_loading"), { action: "map-by-loading", run: () => openManual(ctx, byLoad) }));
    g.mapBtns = null; g.mapBox.replaceChildren(byLoad);
    return;
  }
  const again = () => { g.mapTimer = setTimeout(() => loadMap(ctx, true), 2000); };
  const draw = async () => {
    const m = await pj(mapPath(g, "map"));
    if (ctx.getPage() !== g) return null;
    g.mapAt = Date.now(); clear(g.mapLine);
    if (m.state === "running") again();
    return mapNodes(ctx, g, m);
  };
  if (!poll) { g.mapAt = null; await fill(g.mapBox, t("printer_map_title_bambu"), draw); paintFilled(ctx); return; }
  try { const kids = await draw(); if (kids && ctx.getPage() === g) { g.mapBox.replaceChildren(...kids); paintFilled(ctx); } }
  catch (e) { if (ctx.getPage() === g) { stale(g.mapLine, g.mapAt ?? Date.now()); again(); } }
}

export function paintFilled(ctx) {
  const g = ctx.getPage();
  if (!g || !g.mapBtns) return;
  const f = g.paused ? "resume" : !g.calibrated ? "map" : g.reportWanted ? "report" : null;
  g.mapBtns.map.classList.toggle("btn--primary", f === "map");
  g.mapBtns.report.classList.toggle("btn--primary", f === "report");
}

async function remap(ctx) {
  const g = ctx.getPage();
  const go = await sheetAsk({ kind: "confirm", title: t("printers_map_title", { name: ctx.nameOf(g.id) }), text: t("printers_map_body"), opener: g.mapBtns && g.mapBtns.map,
    confirm: t("printers_map_slots"), run: () => pj(mapPath(g, "map"), {}) });
  if (go && ctx.getPage() === g) loadMap(ctx);
}

export function clearReport(ctx) {
  const g = ctx.getPage();
  if (g && g.reportUrl) URL.revokeObjectURL(g.reportUrl);
  if (g) { g.reportUrl = null; g.reportBox.replaceChildren(); }
}

async function collectReport(ctx, button) {
  const g = ctx.getPage();
  await act(g.repLine, t("common_working"), async () => {
    const r = await pj(mapPath(g, "report"), {});
    if (ctx.getPage() !== g) return null;
    clearReport(ctx);
    g.reportUrl = URL.createObjectURL(new Blob([r.xml], { type: "application/xml" }));
    g.reportBox.replaceChildren(...(r.live === false ? [h("p", { class: "muted" }, t("printers_map_report_offline"))] : []),
      h("p", {}, h("a", { class: "btn", href: g.reportUrl, download: r.name }, SW.icon("download", "icon--s"), t("printers_map_report_download"))),
      h("p", { class: "muted" }, t("printers_map_report_attach")));
    return t("printers_map_report_ready");
  }, { button });
}

export function manualStop(ctx) {
  const g = ctx.getPage();
  if (g && g.manual) { clearTimeout(g.manual.timer); g.manual = null; }
}

function buildManualAsk(v, st, keep, send) {
  if (st && st.seen && st.ask) {
    const otherOpts = v.positions.filter((q) => q.id !== st.position.id).map((q) => ({ value: q.id, label: q.label }));
    const other = otherOpts.length ? keep("other", SW.field({ type: "select", label: t("printers_load_no"), options: otherOpts, value: otherOpts[0].value })) : null;
    const noz = keep("noz", v.dual_nozzle && !st.seen.nozzle_reported ? SW.field({ type: "select", label: t("common_field_nozzle"),
      options: [{ value: "right", label: t("printers_load_nozzle_right") }, { value: "left", label: t("printers_load_nozzle_left") }] }) : null);
    const nozzle = () => (st.seen.nozzle_reported ? st.seen.nozzle : noz ? noz._control.value : null);
    const yes = SW.btn(t("common_yes"), { cls: "btn--primary", action: "yes", run: () => send("confirm", { position: st.position.id, reported: st.seen.reported, nozzle: nozzle() }) });
    const save = other ? SW.btn(t("printers_load_save"), { action: "save", run: () => send("confirm", { position: other._control.value, reported: st.seen.reported, nozzle: nozzle() }) }) : null;
    return h("div", { class: "pmanual__ask" }, h("p", {}, st.ask), noz, yes, other, save);
  }
  if (st && !v.reports_loads) {
    const pick = keep("pick", SW.field({ type: "select", label: t("printers_load_slot"), options: (v.choices || []).map((c, i) => ({ value: String(i), label: c.label })) }));
    return h("div", { class: "pmanual__ask" }, pick, SW.btn(t("printers_load_save_unchecked"), { cls: "btn--primary", action: "save-unchecked",
      run: () => send("confirm", { position: st.position.id, reported: v.choices[Number(pick._control.value)].reported, by_hand: true }) }));
  }
  if (st && st.seen && !st.seen.settled) return sentence("run", t("printers_load_settling"));
  return null;
}

function drawManual(g, body, foot, send, confirmStop, redraw) {
  const m = g.manual, v = m.v, st = v.step, pos = st ? st.position.id : null;
  const prev = pos === m.shown ? Object.fromEntries(Object.entries(m.picks).map(([k, f]) => [k, f._control.value])) : {};
  m.shown = pos; m.picks = {};
  const keep = (k, f) => {
    if (!f) return f;
    m.picks[k] = f;
    if (prev[k] !== undefined && [...f._control.options].some((o) => o.value === prev[k])) f._control.value = prev[k];
    return f;
  };
  const word = (q) => q.status === "confirmed" ? (q.nozzle ? t("printers_load_confirmed", { label: q.reported_label, nozzle: q.nozzle }) : t("printers_map_confirmed", { slot: q.reported_label }))
    : q.status === "by_hand" ? t("printers_load_by_hand", { label: q.reported_label }) : q.status === "pending" ? t("printers_load_waiting") : q.status;
  const kind = (q) => (q.status === "confirmed" ? "ok" : q.status === "by_hand" ? "info" : "neutral");
  const ask = buildManualAsk(v, st, keep, send);
  body.replaceChildren(h("p", {}, st ? st.say : v.summary), ask,
    h("h3", { class: "pmanual__heading" }, t("printers_manual_positions")),
    h("ul", { class: "pmanual__rows" }, v.positions.map((q) => h("li", {}, sentence(kind(q), t("printers_map_position_row", { position: q.label, status: word(q) }))))),
    !v.open && v.offer_report ? h("div", { class: "pmanual__offer" }, h("p", {}, t("printers_load_offer")),
      h("div", { class: "printer__buttons" }, SW.btn(t("printer_mbl_share_yes"), { action: "share", run: () => send("offer", { share: true }) }),
        SW.btn(t("printers_load_offer_no"), { action: "no-share", run: () => send("offer", { share: false }) }))) : null);
  foot.replaceChildren(...(st ? [SW.btn(t("printers_load_skip", { position: st.position.label }), { action: "skip", run: () => send("skip", { position: st.position.id }) }),
    SW.btn(t("common_stop"), { action: "stop", run: async (e) => { if (await confirmStop(e.currentTarget)) redraw(); } })] : []));
  if (!v.open) clearTimeout(m.timer);
}

export function openManual(ctx, opener) {
  const g = ctx.getPage(), id = g.id;
  const body = h("div", { class: "pmanual" }), foot = h("div", { class: "pmanual__foot" }), line = resultLine();
  async function confirmStop(btn) {
    const m = g.manual;
    if (!m || !m.v || !m.v.open) return true;
    const ok = await sheetAsk({
      kind: "confirm", title: t("printers_load_stop_title", { name: ctx.nameOf(id) }), text: t("printers_load_stop_body"),
      confirm: t("printers_load_stop"), cancel: t("common_keep"), opener: btn,
      run: async () => { const r = await pj(mpath(m.id, "stop"), { session: m.v.session }); if (m === g.manual) { m.v = r; clearTimeout(m.timer); } },
    });
    return !!ok;
  }
  const dlg = SW.sheet({ title: t("printers_map_loading"), cls: "sheet--detail", body: [body, line], foot,
    onClose: () => { if (g.manual) manualStop(ctx); if (ctx.getPage() === g) loadMap(ctx); } });
  dlg.addEventListener("cancel", (e) => {
    if (g.manual && g.manual.v && g.manual.v.open) { e.preventDefault(); confirmStop().then((ok) => { if (ok) { manualStop(ctx); dlg.close(); } }); }
  });
  const closeBtn = dlg.querySelector("[data-action=close]");
  if (closeBtn) closeBtn.addEventListener("click", (e) => {
    if (g.manual && g.manual.v && g.manual.v.open) { e.preventDefault(); e.stopImmediatePropagation(); confirmStop(closeBtn).then((ok) => { if (ok) { manualStop(ctx); dlg.close(); } }); }
  }, true);
  openHere(dlg, opener);
  const redraw = () => drawManual(g, body, foot, send, confirmStop, redraw);
  async function send(what, extra) {
    const m = g.manual;
    if (!m) return;
    try {
      const r = await pj(mpath(m.id, what), { session: m.v.session, ...extra });
      if (m !== g.manual) return;
      clear(line);
      if (what === "offer") { m.v.offer_report = false; redraw(); SW.result(line, "ok", r.message); return; }
      m.v = r; redraw();
    } catch (e) { if (m === g.manual) failed(line, e); }
  }
  async function tick() {
    const m = g.manual;
    if (!m) return;
    if (!m.v.open) { redraw(); return; }
    const was = JSON.stringify(m.v);
    try { m.v = await pj(mpath(m.id)); m.okAt = Date.now(); } catch (e) {
      if (m !== g.manual) return;
      if (++m.fails >= 8) { body.replaceChildren(); foot.replaceChildren(); failed(line, e, () => dlg.close()); g.manual = null; return; }
      stale(line, m.okAt); m.timer = setTimeout(tick, Math.min(2000 * 2 ** m.fails, 20000)); return;
    }
    if (m !== g.manual) return;
    if (m.fails) clear(line);
    if (JSON.stringify(m.v) !== was || m.fails) { m.fails = 0; redraw(); }
    m.timer = setTimeout(tick, 2000);
  }
  const start = needsHub(SW.btn(t("printers_manual_start"), { cls: "btn--primary", action: "start", run: async () => {
    await act(line, t("common_working"), async () => {
      const v = await pj(mpath(id, "start"), {});
      manualStop(ctx);
      g.manual = { id, v, timer: 0, shown: null, picks: {}, fails: 0, okAt: Date.now() };
      redraw();
      g.manual.timer = setTimeout(tick, 2000);
      return null;
    }, { button: start });
  } }));
  body.replaceChildren(h("p", {}, t("printers_map_loading_intro")), start);
}

const settingsRow = (label, value, ...buttons) => h("div", { class: "kv__row" }, h("span", { class: "kv__key" }, label), h("div", { class: "kv__value" }, value, ...buttons));
const sbtn = (key, setting, run) => needsHub(SW.btn(t(key), { action: "change", name: t("printer_set_button_name", { action: t(key), setting }), run }));

async function changedSettings(ctx, done) {
  const g = ctx.getPage();
  try { await ctx.loadAll(); ctx.drawList(); } catch (e) { /* next read shows it */ }
  if (ctx.getPage() !== g) return;
  ctx.paintHead(); ctx.retitle(); drawSettings(ctx);
  SW.result(g.setLine, "ok", done);
}

function addressRow(ctx, name, bambu, where, edit, changes, onDone) {
  return settingsRow(t("common_address"), where ? h("span", { class: "mono" }, where) : h("span", { class: "muted" }, t("printers_no_address")),
    changes ? sbtn(where ? "common_change" : "status_set", t("common_address"), (e) => {
      const addr = bambu ? addressField(t("printer_address_bambu_label"), t("printer_address_bambu_help"), where || "") : addressField(t("common_address"), t("printer_address_klipper_help"), where || "");
      const port = bambu ? null : portField("", true), code = bambu ? codeField(t("printer_address_code_help")) : null;
      const key = bambu ? null : keyField({ optional: true, hint: t("printer_address_key_help") });
      changePrinter({ title: t("printers_change_address_title", { name }), confirm: t("printers_change_address"), opener: e.currentTarget, fields: [addr, port, code, key].filter(Boolean) },
        (v) => { const a = v[0], rest = bambu ? v.slice(1) : v.slice(2), pn = bambu ? null : parsePort(v[1]);
          return edit({ address: a, ...(pn ? { port: pn } : {}), ...(bambu ? { access_code: rest[0] } : { api_key: rest[0] }) }, t("printer_set_address_changed", { address: a })); },
        onDone);
    }) : null);
}

export function drawSettings(ctx) {
  const g = ctx.getPage(), p = ctx.meta(g.id), name = p.name || ctx.nameOf(g.id), bambu = p.family !== "klipper", id = enc(g.id), changes = ctx.canChange();
  const where = bambu ? p.ip : p.host, edit = (body, done) => [`${id}/edit`, body, done], onDone = (r, done) => { listenerToast(r); return changedSettings(ctx, done); };
  const rows = [settingsRow(t("common_field_name"), h("span", {}, name), changes ? sbtn("common_rename", t("common_field_name"), (e) =>
    changePrinter({ title: t("printers_rename_title"), confirm: t("common_rename"), opener: e.currentTarget,
      fields: [SW.field({ label: t("common_field_name"), value: name, check: needs("common_error_name") })] },
    ([n]) => edit({ name: n }, t("printer_set_renamed", { name: n })), onDone)) : null),
  addressRow(ctx, name, bambu, where, edit, changes, onDone)];
  if (bambu) {
    rows.push(settingsRow(t("common_field_access_code"), p.configured ? SW.status("set") : SW.status("not_set"), changes ? sbtn("common_replace", t("common_field_access_code"), (e) =>
      changePrinter({ title: t("printers_access_code_title", { name }), confirm: t("printers_replace_access_code"), opener: e.currentTarget, fields: [codeField(t("common_hint_access_code"))] },
        ([c]) => edit({ access_code: c }, t("printer_set_code_replaced")), onDone)) : null));
    rows.push(settingsRow(t("printers_fact_certificate"), h("span", {}, t(p.pinned ? "printers_cert_pinned_short" : "printer_set_not_pinned")), changes && p.pinned ? sbtn("common_forget", t("printers_fact_certificate"), (e) =>
      changePrinter({ kind: "destructive", title: t("printers_forget_cert_title", { name }), text: t("printer_set_cert_text", { name }), confirm: t("printers_forget_cert"), opener: e.currentTarget,
        fields: [codeField(t("common_hint_access_code"))] }, ([c]) => edit({ unpin: true, access_code: c }, t("printer_set_cert_forgotten")), onDone)) : null));
  } else {
    rows.push(settingsRow(t("common_moonraker_key"), p.state === "unauthorized" ? SW.status("not_set") : h("span", { class: "muted" }, "–"), changes ? sbtn(p.state === "unauthorized" ? "status_set" : "common_replace", t("common_moonraker_key"), (e) =>
      changePrinter({ title: t("printers_key_title", { name }), confirm: t("common_save_key"), opener: e.currentTarget, fields: [keyField({ optional: true })] },
        ([k]) => edit({ api_key: k }, t("printer_set_key_saved")), onDone)) : null));
  }
  let gone = null;
  const forget = changes ? needsHub(SW.btn(t("printers_forget"), { icon: "trash", cls: "btn--danger", action: "forget", run: async () => {
    const ok = await sheetAsk({ kind: "destructive", title: t("printers_forget_title", { name }), opener: forget, busy: t("common_working"),
      text: t(bambu ? "printers_forget_body_bambu" : "printers_forget_body_klipper", { product: t("app_name") }), confirm: t("printers_forget"),
      run: async () => { gone = await pj(`${id}/forget`, {}); } });
    if (!ok) return;
    SW.toast(t("printers_forgotten", { name }));
    listenerToast(gone);     // what the Klipper listener did, or the hand-off to the console
    ctx.closePrinter(); await backSettled();
    if (location.hash !== "#printers") location.hash = "#printers";
    try { await ctx.loadAll(); ctx.drawList(); } catch (e) { /* list reads again */ }
  } })) : null;
  g.setBox.replaceChildren(
    changes ? h("p", { class: "muted" }, t("printer_set_home_note")) : SW.banner({ kind: "info", text: t("printer_set_readonly"), inline: true }),
    h("div", { class: "kv pset" }, rows), forget ? h("div", { class: "detail__remove" }, forget) : null);
}
