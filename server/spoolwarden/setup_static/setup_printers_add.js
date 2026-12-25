// Add a printer drawer, Klipper network scan, and Klipper command card.
import { api, S, needCode, theCode, whenOpen, say, working, slot, card, boxFor, hubText } from "./setup_core.js";
import {
  X, E, klipperOf, lockedNow, scrub, hostPort, keyOf, openDrawer, closeDrawerAsync, requestClose,
  usePrinter, manualMap, startMap,
} from "./setup_printers_actions.js";

const SW = globalThis.SW;
let addonOut = null;
export const clearAddonOut = () => { if (addonOut) addonOut.replaceChildren(); };

const hooks = {
  refresh: async () => {},
  listEl: () => null,
  expanded: new Set(),
  expandedTitle: () => SW.t("nav_printers"),
  setTitle: () => {},
  followAddress: async () => {},
};
export function registerPrintersAddHooks(next) { Object.assign(hooks, next); }

const needed = (key) => (v) => (v.trim() ? null : SW.t(key));
const portCheck = (v) => (/^\d+$/.test(v.trim()) && Number(v) >= 1 && Number(v) <= 65535 ? null : SW.t("common_error_port"));
const secretAttrs = { autocapitalize: "off", spellcheck: "false" };
const addressAttrs = { inputmode: "url", autocapitalize: "off", autocorrect: "off", spellcheck: "false" };

function addError(field, message) {
  let x;
  if ((x = /^the printer at (.+) names itself (.+), not (.+): check the address$/.exec(message))) return SW.t("printers_add_error_itself", { address: x[1], reported: x[2], expected: x[3] });
  if (field === "serial" && /type the serial number/.test(message)) return SW.t("printers_add_error_serial");
  if ((x = /^(.+) \(on the printer: Settings > Network\)$/.exec(message))) return `${hubText(x[1])} ${SW.t("printers_add_error_network")}`;
  return hubText(message);
}

export function openAdd() {
  const opener = document.activeElement;
  if (location.hash !== "#printers/add") history.pushState(null, "", "#printers/add");
  return closeDrawerAsync().then(() => openAddDrawer(opener));
}

function buildAddFields() {
  return {
    address: SW.field({ label: SW.t("printers_field_address"), name: "address", mono: true, placeholder: SW.t("printers_add_address_placeholder"), attrs: addressAttrs, check: needed("common_error_address") }),
    access_code: SW.field({ type: "secret", label: SW.t("common_field_access_code"), name: "access_code", mono: true, hint: SW.t("printer_guided_access_hint"), attrs: secretAttrs, check: needed("common_error_access_code") }),
    serial: SW.field({ label: SW.t("printers_fact_serial"), optional: true, name: "serial", mono: true, hint: SW.t("printers_add_serial_hint"), attrs: { autocapitalize: "characters", spellcheck: "false" } }),
    host: SW.field({ label: SW.t("common_address"), name: "host", mono: true, placeholder: SW.t("printers_add_klipper_placeholder"), attrs: addressAttrs, check: needed("common_error_address") }),
    port: SW.field({ type: "number", label: SW.t("printer_field_port"), name: "port", mono: true, short: true, value: "7125", attrs: { pattern: "[0-9]*" }, check: portCheck }),
    api_key: SW.field({ type: "secret", label: SW.t("common_moonraker_key"), optional: true, name: "api_key", mono: true, hint: SW.t("printers_key_hint"), attrs: secretAttrs }),
    name: SW.field({ label: SW.t("common_field_name"), optional: true, name: "name" }),
  };
}

function applyFoundPrinter(p, ctx) {
  const { f, type, getStep, setFamily, show } = ctx;
  return SW.guard(SW.t("printer_guided_use").toLowerCase(), async () => {
    if (S.printers_redacted && !lockedNow() && globalThis._swFreshPrinters?.()) await globalThis._swFreshPrinters();
    const cur = (p.serial_hash && S.printers.list.find((x) => x.serial_hash === p.serial_hash)) || p;
    if (!ctx.form.isConnected || getStep() !== 0) return;
    if (klipperOf(p)) {
      const previousHost = f.host._control.value.trim().replace(/^\[(.*)\]$/, "$1");
      if (previousHost.toLowerCase() !== cur.host.toLowerCase() || Number(f.port._control.value.trim()) !== cur.port) f.api_key._control.value = "";
      setFamily("klipper");
      if (type) type.querySelector('input[value="klipper"]').checked = true;
      f.host._control.value = cur.host; f.port._control.value = cur.port;
      if (!f.name._control.value && cur.name !== cur.host) f.name._control.value = cur.name;
    } else {
      setFamily("bambu");
      if (type) type.querySelector('input[value="bambu"]').checked = true;
      f.address._control.value = cur.ip || ""; f.serial._control.value = cur.serial || "";
      if (!f.name._control.value && cur.name && cur.name !== cur.ip && cur.name !== cur.serial) f.name._control.value = cur.name;
    }
    show(1);
  });
}

export function openAddDrawer(opener) {
  const P = S.printers, id = SW.uid("add"), f = buildAddFields();
  const extensions = (P.extension_families || []).filter((v) => v.operations.includes("discover") && v.operations.includes("onboard"));
  let family = P.bambu ? "bambu" : "klipper", step = 0, sending = false, adding = false, unreachable = false, saved = null, leaving = false;
  const bambuOnly = [f.address, f.access_code, f.serial], klipperOnly = [f.host, f.port, f.api_key];
  const visible = () => (family === "klipper" ? [f.host, f.port, f.name, f.api_key] : [f.address, f.access_code, f.name, f.serial]);
  const type = P.bambu && P.klipper ? SW.segmented({ legend: SW.t("printers_add_type"), name: "add-type", value: family,
    options: [{ value: "bambu", label: SW.t("common_bambu_lab") }, { value: "klipper", label: SW.t("common_klipper") }] }) : null;
  if (type) type.addEventListener("change", (e) => { family = e.target.value; });
  const all = [...bambuOnly, ...klipperOnly, f.name], was = new Map(all.map((x) => [x, x._control.value]));
  const dirty = () => (saved ? 0 : all.filter((x) => x._control.value !== was.get(x)).length);
  const title = X("h3", { class: "printers-add__title", tabindex: "-1" }), result = slot(), found = E("ul", "printers-add__found"), scanResult = slot();
  const noFound = E("p", "muted", SW.t("printer_guided_none"));
  const scan = P.klipper ? SW.btn(SW.t("printers_scan"), { run: () => SW.guard(SW.t("printers_scan").toLowerCase(), async () => {
    if (!SW.busy(scan, SW.t("printer_guided_looking"))) return;
    working(scanResult, SW.t("printer_guided_looking"));
    try {
      await api("printers/scan", { code: theCode() });
      const listEl = hooks.listEl();
      await hooks.refresh(listEl && listEl.isConnected ? listEl : undefined);
      if (form.isConnected) drawFound(!lockedNow());
      SW.result(scanResult, null);
    } catch (e) { if (e.locked) { SW.result(scanResult, null); throw e; } scanRefused(scanResult, null, e); } finally { SW.idle(scan); }
  }) }) : null;
  const drawFound = (open) => {
    const printers = S.printers.list.filter((p) => !p.configured && (klipperOf(p) ? P.klipper : P.bambu));
    found.replaceChildren(...printers.map((p) => {
      const kl = klipperOf(p), name = open ? p.name : scrub(p, p.name), addr = kl ? hostPort(p) : p.ip || "";
      const sub = open && addr && p.name !== (kl ? p.host : p.ip) ? E("span", "coll__sub mono", addr) : null;
      return E("li", null, E("div", null, name, sub), SW.btn(SW.t("printer_guided_use"), { name: SW.t("printers_use_name", { name }),
        run: () => applyFoundPrinter(p, { f, type, form, getStep: () => step, setFamily: (v1) => { family = v1; }, show }) }));
    }));
    found.hidden = !printers.length; noFound.hidden = !!printers.length;
  };
  document.addEventListener("sw:state-printers", () => { if (form.isConnected) drawFound(!lockedNow()); });
  const extensionBox = E("div", "printers-add__step");
  let extensionBusy = false;
  for (const provider of extensions) {
    const foundExt = E("ul", "printers-add__found"), feedback = slot();
    const scanExt = SW.btn(SW.t("printers_scan") + " — " + provider.family, { run: () => SW.guard(SW.t("printers_scan").toLowerCase(), async () => {
      if (extensionBusy) return;
      extensionBusy = true; SW.busy(scanExt, SW.t("common_working"));
      try {
        const r = await api("printers/scan", { family: provider.family, code: theCode() });
        if (!extensionBox.isConnected || lockedNow()) return;
        foundExt.replaceChildren(...r.found.map((p) => E("li", null,
          E("div", null, p.name || p.id, E("span", "coll__sub", [p.model, p.id].filter((v) => v && v !== p.name).join(" · "))),
          SW.btn(SW.t("printer_guided_use"), { name: SW.t("printers_use_name", { name: p.name && p.name !== p.id ? p.name + " · " + p.id : p.id }), run: () => SW.guard(SW.t("common_add_printer").toLowerCase(), async () => {
            if (extensionBusy || !extensionBox.isConnected) return;
            extensionBusy = true;
            try {
              const saved = await api("printers", { family: provider.family, candidate: p.id, code: theCode() });
              hooks.expanded.add(saved.serial);
              await hooks.refresh(hooks.listEl());
              await afterAdd(saved);
            } catch (e) { if (e.locked) throw e; SW.result(feedback, "bad", hubText(e.message)); }
            finally { extensionBusy = false; }
          }) }))));
        SW.result(feedback, r.found.length ? null : "info", r.found.length ? undefined : SW.t("printer_guided_none"));
      } catch (e) { if (e.locked) throw e; SW.result(feedback, "bad", hubText(e.message)); }
      finally { extensionBusy = false; SW.idle(scanExt); }
    }) });
    extensionBox.append(scanExt, foundExt, feedback);
    document.addEventListener("sw:lock", () => { if (lockedNow()) foundExt.replaceChildren(); });
  }
  const choose = E("div", "printers-add__step", P.klipper || P.bambu ? [E("h4", "printers-add__title", SW.t("printer_guided_found")), found, noFound, P.klipper ? E("div", "actions", scan) : null, P.klipper ? scanResult : null] : null,
    P.bambu ? E("p", "muted", SW.t("printer_guided_bambu_by_address")) : null, type, extensions.length ? extensionBox : null);
  const more = X("details", { class: "printers-add__more" }, E("summary", null, SW.t("common_more")), f.serial);
  const details = E("div", "printers-add__step", f.address, f.access_code, f.host, f.port, f.name, more, f.api_key);
  const address = E("p", "mono"), mapHint = E("p", null, SW.t("printer_guided_map_body")), steps = [choose, details, address, mapHint];
  const headings = ["printer_guided_which", "printer_guided_details", "printer_guided_test", "printer_guided_map_title"];
  const form = X("form", { class: "printers-add", id, novalidate: true, on: { submit: (e) => { e.preventDefault(); advance(); } } }, title, steps);
  const next = SW.btn(SW.t("common_next"), { cls: "btn--primary", type: "submit" }), add = SW.btn(SW.t("common_add_printer"), { cls: "btn--primary", type: "submit" });
  for (const b of [next, add]) b.setAttribute("form", id);
  const back = SW.btn(SW.t("common_back"), { run: () => { if (!sending) show(step - 1); } }), cancel = SW.btn(SW.t("common_cancel"), { run: () => requestClose() });
  const retry = SW.btn(SW.t("common_try_again"), { cls: "btn--primary", run: () => submit(retry) }), anyway = SW.btn(SW.t("printer_guided_add_anyway"), { run: () => { if (unreachable) submit(anyway, true); } });
  const leave = async (mapNow) => { if (!leaving) { leaving = true; await afterAdd(saved, mapNow); } };
  const laterBtn = SW.btn(SW.t("printer_guided_map_later"), { run: () => leave(false) }), map = SW.btn(SW.t("printers_map_slots"), { cls: "btn--primary", run: () => leave(true) });
  const v = (x) => x._control.value.trim();
  const enteredAddress = () => (family === "klipper" ? hostPort({ host: v(f.host).replace(/^\[(.*)\]$/, "$1"), port: v(f.port) }) : v(f.address));
  const buttons = () => { back.hidden = step === 0 || step === 3; cancel.hidden = step === 3; next.hidden = step >= 2 || (!P.bambu && !P.klipper); add.hidden = step !== 2 || unreachable; retry.hidden = anyway.hidden = step !== 2 || !unreachable; laterBtn.hidden = map.hidden = step !== 3; };
  function show(at, focus = title) {
    step = at; unreachable = false; SW.result(result, null);
    for (const [i, node] of steps.entries()) node.hidden = i !== step;
    for (const x of bambuOnly) x.hidden = family !== "bambu";
    for (const x of klipperOnly) x.hidden = family !== "klipper";
    more.hidden = family !== "bambu"; title.textContent = SW.t(headings[step]);
    if (step === 2) address.textContent = enteredAddress();
    buttons(); focus.focus();
  }
  function advance() {
    if (step === 0) { show(1); return; }
    if (step === 2) { if (!unreachable) submit(add); return; }
    if (step !== 1) return;
    const bad = visible().filter((x) => { const err = x._check && x._check(); SW.fieldError(x, err || null); return !!err; });
    if (bad.length) { bad[0]._control.focus(); return; }
    show(2);
  }
  async function submit(button, skipProbe = false) {
    if (sending || saved) return;
    const [path, body] = family === "klipper" ? ["printers/klipper", { host: v(f.host), port: v(f.port), name: v(f.name), api_key: v(f.api_key) }]
      : ["printers", { address: v(f.address), access_code: f.access_code._control.value, name: v(f.name), serial: v(f.serial).toUpperCase(), require_certificate: true }];
    sending = true;
    try { await SW.guard(SW.t("common_add_printer").toLowerCase(), async () => {
      adding = true; const probe = family === "klipper" && !skipProbe; SW.result(result, null); SW.busy(button, SW.t(probe ? "printer_guided_testing" : "common_working"));
      try {
        if (probe) {
          const check = await api("printers/klipper/probe", { host: body.host, port: body.port, api_key: body.api_key, code: theCode() });
          if (!check.reachable) { unreachable = true; buttons(); SW.result(result, "bad", SW.t("printer_guided_test_failed", { address: enteredAddress() })); retry.focus(); return; }
          SW.result(result, "ok", SW.t("printer_guided_test_ok", { address: enteredAddress() }));
        }
        saved = await api(path, { ...body, code: theCode() });
        f.access_code._control.value = f.api_key._control.value = "";
        if (SW.phone()) hooks.expanded.clear();
        hooks.expanded.add(saved.serial);
        const message = SW.t("printers_added_connecting") + (saved.note ? " " + hubText(saved.note) : "")
          + (saved.listener ? " " + SW.t("printers_listener_note", { note: saved.listener }) : "");
        say(boxFor("printer:" + saved.serial), message, true);
        if (SW.profile().detail === "sheet") say(boxFor("printer-sheet:" + saved.serial), message, true);
        const listEl = hooks.listEl();
        await hooks.refresh(listEl && listEl.isConnected ? listEl : undefined);
      } catch (e) {
        if (e.locked) throw e;
        const field = e.data && e.data.field, at = visible().find((x) => x._control.name === field);
        if (at) { if (field === "serial") more.open = true; SW.fieldError(at, addError(field, e.message)); show(1, at._control); }
        else SW.result(result, "bad", addError(field, e.message));
      } finally { adding = false; SW.idle(button); }
    }); } finally { sending = false; }
    if (!saved) return;
    show(3);
    const p = S.printers.list.find((x) => x.serial === saved.serial);
    SW.toast(SW.t("printers_added", { name: p ? p.name : saved.serial }), "ok");
  }
  const d = openDrawer("add", { serial: "add" }, SW.t("printers_add"), form, [result, cancel, back, next, add, retry, anyway, laterBtn, map],
    { opener, address: "#printers/add", back: "#printers", busy: () => adding || extensionBusy, dirty, result, end: () => { f.access_code._control.value = f.api_key._control.value = ""; } });
  if (P.klipper || P.bambu) whenOpen(found, drawFound);
  show(0);
  return d;
}

async function afterAdd(r, mapNow = false) {
  if (lockedNow()) history.replaceState(null, "", "#printers"); else history.replaceState(null, "", `#printers/${encodeURIComponent(r.serial)}`);
  await closeDrawerAsync();
  const p = S.printers.list.find((x) => x.serial === r.serial);
  if (!p) return;
  if (mapNow) { const box = boxFor("printer:" + r.serial); return klipperOf(p) ? manualMap(p, box) : startMap(p, box); }
  const look = SW.profile().detail;
  if (look === "sheet" && !lockedNow()) await hooks.followAddress();
  hooks.setTitle(hooks.expandedTitle());
  const listEl = hooks.listEl(), it = listEl && listEl.querySelector(`.coll__item[data-id="${CSS.escape(keyOf(r.serial))}"]`);
  if (!it) return;
  it.scrollIntoView({ block: "nearest" });
  const detailTest = document.getElementById("detail-" + keyOf(r.serial))?.querySelector('[data-action="test-connection"]');
  const test = (look === "sheet" || look === "pane") && detailTest?.getClientRects().length ? detailTest : it.querySelector('.coll__cell[data-col="actions"] .btn');
  if (test) test.focus({ preventScroll: true });
}

function scanRefused(box, subnet, e) {
  const m = e.message, d = e.data || {};
  let x;
  if (e.status === 429 && /^a scan is running/.test(m)) say(box, SW.t("printers_result_scan_running"), "warn");
  else if (e.status === 429 && (x = /^wait (\d+) s between scans/.exec(m))) say(box, SW.t("printers_result_scan_soon", { count: Number(x[1]) }), "warn");
  else if (subnet && d.field === "subnet") { SW.fieldError(subnet, /^can't tell/.test(m) ? hubText(m) : SW.t("printers_result_scan_refused")); subnet._control.focus(); }
  else say(box, hubText(m), false);
}

async function runScan(box, subnet, button) {
  const typed = subnet._control.value.trim();
  let out = null;
  SW.fieldError(subnet, null);
  await needCode(async () => {
    if (!SW.busy(button, SW.t("common_working"))) return;
    working(box, typed ? SW.t("printers_scanning", { subnet: typed }) : SW.t("printers_scanning_own"));
    try { out = await api("printers/scan", { subnet: typed, code: theCode() }); } catch (e) {
      if (e.locked) { SW.result(box, null); throw e; }
      SW.result(box, null); scanRefused(box, subnet, e);
    } finally { SW.idle(button); }
  });
  if (!out) return;
  const listEl = hooks.listEl();
  if (listEl && listEl.isConnected) await hooks.refresh(listEl);
  const fresh = out.found.filter((r) => !r.configured).map((r) => S.printers.list.find((p) => p.serial === r.serial)).filter(Boolean);
  if (!out.found.length) { say(box, SW.t("printers_result_scan_none", { subnet: out.subnet }), "info"); return; }
  say(box, [SW.t("printers_result_scan_found", { subnet: out.subnet, found: out.found.map(hostPort).join(", ") }),
    fresh.length ? E("div", "actions", fresh.map((p) => SW.btn(SW.t("printers_use"), { name: SW.t("printers_use_name", { name: p.name }), run: () => usePrinter(p, boxFor("printer:" + p.serial)) }))) : null], true);
}

function scanBlock() {
  const box = boxFor("printer-scan");
  const subnet = SW.field({ label: SW.t("printers_subnet_label"), name: "subnet", mono: true, placeholder: SW.t("printers_subnet_placeholder"), hint: SW.t("printers_subnet_hint"),
    attrs: { autocapitalize: "off", spellcheck: "false", "aria-required": "false" } });
  const go = SW.btn(SW.t("printers_scan"), { run: () => runScan(box, subnet, go) });
  subnet._control.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); go.click(); } });
  return card(SW.t("printers_find"), E("p", "muted", SW.t("printers_find_text")), subnet, E("div", "actions", go), box);
}

async function showCommands(box, button) {
  if (!addonOut) addonOut = E("div", "printers-addon");
  if (!SW.busy(button, SW.t("common_checking"))) return;
  SW.result(box, null);
  addonOut.replaceChildren(E("div", "code", E("p", "code__wait", { role: "status" }, SW.spinner(), SW.t("code_checking_release"))));
  try {
    const r = await api("printers/pack", {}), cap = SW.uid("addon"), text = r.lines.join("\n");
    const copy = SW.btn(SW.t("common_copy"), { cls: "btn--ghost", icon: "copy", action: "copy", name: SW.t("printers_addon_copy_name") });
    copy.dataset.copy = text;
    addonOut.replaceChildren(E("div", "printers-addon__bar", E("span", "code__caption mono", { id: cap }, SW.t("printers_addon_caption", { version: r.version })),
      E("span", "result", { role: "status" }), copy),
    ...(r.instead_of ? [E("p", "muted", SW.t("cli_klipper_add_on_release", { hub: r.instead_of, release: r.version }))] : []),
    E("div", "code", X("pre", { class: "code__text", tabindex: "0", "aria-labelledby": cap, text })));
  } catch (e) {
    addonOut.replaceChildren();
    const m = e.status === 409 && e.data && typeof e.data.reason === "string" && [null, e.data.reason];
    if (m) say(box, SW.t("printers_result_addon_unavailable", { reason: hubText(m[1]) }), false);
    else say(box, hubText(e.message), false);
  } finally { SW.idle(button); }
}

function addonBlock() {
  const box = boxFor("printer-addon"), show = SW.btn(SW.t("printers_addon_show"), { run: () => showCommands(box, show) });
  return card(SW.t("printers_addon_title"), E("p", "muted", SW.t("printers_addon_text")), E("div", "actions", show), box, addonOut || (addonOut = E("div", "printers-addon")));
}

export const toolCards = () => (S.printers.klipper ? E("div", "printers-tools", scanBlock(), addonBlock()) : null);
