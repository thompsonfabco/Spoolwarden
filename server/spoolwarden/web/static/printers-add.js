// Guided add-printer sheet and printer-change helper.
import { SW, clear, failed, h, openHere, resultLine } from "./app-core.js";
import { addressField, codeField, enc, keyField, parsePort, pj, portField, sheetAsk, t } from "./printers-helpers.js";

export async function changePrinter(o, send, after) {
  let r = null, done = "";
  const ok = await sheetAsk({ kind: "entry", busy: t("common_saving"), ...o, run: async (v) => {
    const [path, body, text] = send(v.map((x) => x.trim()));
    r = await pj(path, body); done = text;
  } });
  if (ok) await after(r, done);
}

function makeGuidedFields() {
  return {
    bAddr: addressField(t("common_address"), t("printer_address_bambu_help"), ""),
    bCode: codeField(t("printer_guided_access_hint")),
    bName: SW.field({ label: t("common_field_name_optional"), optional: true }),
    kAddr: addressField(t("common_address"), t("printer_address_klipper_help"), ""),
    kPort: portField("7125"),
    kName: SW.field({ label: t("common_field_name_optional"), optional: true }),
    kKey: keyField({ optional: true, hint: t("printer_address_key_help") }),
  };
}

function invalidFields(fields) {
  const bad = fields.filter((x) => { const e = x._check && x._check(); SW.fieldError(x, e || null); return !!e; });
  if (bad.length) bad[0]._control.focus();
  return bad.length > 0;
}

async function klipperTest(f, v) {
  try {
    const r = await pj("test", { family: "klipper", host: v(f.kAddr), port: parsePort(v(f.kPort)), ...(v(f.kKey) ? { api_key: v(f.kKey) } : {}) });
    return !(r && r.reachable === false);
  } catch (e) {
    return true;
  }
}

function renderWhichStep(ctx, st, body, foot, cancel, useBambu, useKlipper, typeBambu, typeKlipper) {
  const bambu = ctx.foundBambu(), k = st.klipperFound;
  const row = (name, address, pick) => h("li", { class: "pfound__row" }, h("span", { class: "pfound__name" }, name), h("span", { class: "mono muted" }, address),
    SW.btn(t("printer_guided_use"), { action: "use", name: t("printer_guided_use") + " " + name, run: pick }));
  const rows = [...bambu.map((p) => row(p.model_name || p.model || t("common_bambu_lab"), p.ip, () => useBambu(p))),
    ...k.filter((p) => !p.configured).map((p) => row(p.name || p.host, `${p.host}:${p.port}`, () => useKlipper(p)))];
  body.replaceChildren(h("h3", { class: "pguided__heading" }, t("printer_guided_found")),
    rows.length ? h("ul", { class: "pfound" }, rows) : h("p", { class: "muted" }, st.scan === "running" ? t("printer_guided_looking") : t("printer_guided_none")),
    h("div", { class: "pguided__choice" }, SW.btn(t("printer_guided_type_bambu"), { action: "type-bambu", run: typeBambu }),
      SW.btn(t("printer_guided_type_klipper"), { action: "type-klipper", run: typeKlipper })));
  foot.replaceChildren(cancel);
}

function renderDetailsStep(st, f, line, body, foot, back, go_, anyway) {
  const bambu = st.family === "bambu";
  body.replaceChildren(...(bambu ? [...(st.foundAt ? [h("p", { class: "muted", textContent: t("printer_guided_found_at", { address: st.foundAt }) })] : []), f.bAddr, f.bCode, f.bName]
    : [f.kAddr, f.kPort, f.kName, f.kKey]), line);
  foot.replaceChildren(back, go_, anyway);
  const first = bambu ? f.bAddr : f.kAddr;
  if (!first._control.value) first._control.focus(); else if (bambu) f.bCode._control.focus();
}

export function guidedAdd(ctx, opener, seed) {
  const st = { step: "which", family: null, scan: "idle", klipperFound: [] };
  const f = makeGuidedFields();
  const body = h("div", { class: "pguided" }), line = resultLine(), foot = h("div", { class: "pguided__foot" });
  let dlg = null, added_ = null, scanned = 0;
  const close = () => dlg && dlg.close();
  const cancel = SW.btn(t("common_cancel"), { action: "cancel", run: close });
  const back = SW.btn(t("printer_guided_back"), { action: "back", run: () => { clear(line); anyway.hidden = true; go("which"); } });
  const go_ = SW.btn(t("common_add_printer"), { cls: "btn--primary", action: "add", run: () => submit(false) });
  const anyway = SW.btn(t("printer_guided_add_anyway"), { action: "add-anyway", run: () => submit(true) });
  const later = SW.btn(t("printer_guided_map_later"), { action: "later", run: () => finish(false) });
  const mapNow = SW.btn(t("printers_map_slots"), { cls: "btn--primary", action: "map", run: () => finish(true) });
  anyway.hidden = true;

  function go(step) {
    st.step = step;
    if (step === "which") renderWhichStep(ctx, st, body, foot, cancel, useBambu, useKlipper, typeBambu, typeKlipper);
    else if (step === "details") renderDetailsStep(st, f, line, body, foot, back, go_, anyway);
    else {
      body.replaceChildren(h("h3", { class: "pguided__heading" }, t("printer_guided_map_title")), h("p", {}, t("printer_guided_map_body")));
      foot.replaceChildren(later, mapNow);
    }
  }
  function typeBambu() {
    if (st.foundAt && f.bAddr._control.value.trim() === st.foundAt) f.bAddr._control.value = "";
    st.serial = ""; st.foundAt = ""; st.family = "bambu"; go("details");
  }
  function useBambu(p) {
    st.family = "bambu"; f.bAddr._control.value = p.ip || ""; st.serial = p.id || ""; st.foundAt = p.ip || ""; go("details");
  }
  function typeKlipper() {
    const k = st.kFound;
    if (k && f.kAddr._control.value.trim() === k.host) f.kAddr._control.value = "";
    if (k && f.kPort._control.value.trim() === k.port) f.kPort._control.value = "7125";
    if (k && k.name && f.kName._control.value.trim() === k.name) f.kName._control.value = "";
    st.kFound = null; st.family = "klipper"; go("details");
  }
  function useKlipper(p) {
    st.family = "klipper"; f.kAddr._control.value = p.host || ""; f.kPort._control.value = (p.port ? String(p.port) : "7125");
    const named = !!p.name && !f.kName._control.value;
    if (named) f.kName._control.value = p.name;
    st.kFound = { host: f.kAddr._control.value, port: f.kPort._control.value, name: named ? p.name : "" };
    go("details");
  }
  async function submit(force) {
    const bambu = st.family === "bambu", v = (x) => x._control.value.trim();
    if (invalidFields(bambu ? [f.bAddr, f.bCode] : [f.kAddr, f.kPort])) return;
    if (!SW.busy(go_, t("printer_add_connecting"))) return;
    anyway.hidden = true;
    try {
      if (!bambu && !force) {
        SW.result(line, "run", t("printer_guided_testing"));
        if (!await klipperTest(f, v)) {
          SW.result(line, "bad", t("printer_guided_test_failed", { address: `${v(f.kAddr)}:${v(f.kPort)}` }), { action: { label: t("printer_guided_try_again"), run: () => submit(false) } });
          anyway.hidden = false;
          return;
        }
      }
      clear(line);
      const sent = bambu ? { address: v(f.bAddr), access_code: v(f.bCode), ...(v(f.bName) ? { name: v(f.bName) } : {}),
        ...(st.serial && v(f.bAddr) === st.foundAt ? { serial: st.serial } : {}) }
        : { family: "klipper", host: v(f.kAddr), port: parsePort(v(f.kPort)), ...(v(f.kName) ? { name: v(f.kName) } : {}), ...(v(f.kKey) ? { api_key: v(f.kKey) } : {}) };
      added_ = await pj("add", sent);
      if (added_.listener) SW.toast(t("printers_listener_note", { note: added_.listener }), "ok");     // what the Klipper listener did, or the offer
      go("map");
    } catch (e) { failed(line, e, () => submit(force)); }
    finally { SW.idle(go_); }
  }
  async function finish(map) {
    const r = added_; added_ = null;
    const fam = st.family;
    close();
    if (!r) return;
    await ctx.added(r);
    const id = r.printer && r.printer.id;
    if (map && id) {
      if (fam === "klipper") {
        if (!ctx.getPage() || ctx.getPage().id !== id) await ctx.openPrinter(id);
        if (ctx.getPage() && ctx.getPage().id === id) ctx.openManual();
      } else {
        try { await pj(`${enc(id)}/map`, {}); if (ctx.getPage() && ctx.getPage().id === id) ctx.loadMap(); } catch (e) { /* printer page has its own Map slots */ }
      }
    }
  }
  async function scan() {
    const mine = ++scanned;
    st.scan = "running";
    if (st.step === "which" && dlg && dlg.open) go("which");
    try { const r = await pj("scan", {}); if (mine === scanned) st.klipperFound = (r && r.found) || []; } catch (e) { if (mine === scanned) st.klipperFound = []; }
    if (mine !== scanned) return;
    st.scan = "done";
    if (st.step === "which" && dlg && dlg.open) go("which");
  }
  dlg = SW.sheet({ title: t("printer_guided_title"), body, foot, cls: "sheet--guided", onClose: () => { scanned++; if (added_) { const r = added_; added_ = null; ctx.added(r); } } });
  openHere(dlg, opener);
  if (seed) { if (seed.family === "klipper") useKlipper(seed); else useBambu(seed); } else { go("which"); scan(); }
  return dlg;
}
