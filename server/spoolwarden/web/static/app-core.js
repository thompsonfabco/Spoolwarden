// Core helpers, constants, Hub API wrapper, storage list, result/loading helpers, and sheet tracking.
const SW = globalThis.SW;
export { SW };

export const BASE = document.body.dataset.base;
export const LOCATIONS = JSON.parse(document.body.dataset.locations);
globalThis.LOCATIONS = LOCATIONS;
export const SEALED = document.body.dataset.sealed;
export const PICKS = JSON.parse(document.body.dataset.picks);
export const AI = document.body.dataset.ai === "1";
export const PRINTERS = document.body.dataset.printers === "1";
export const HISTORY = document.body.dataset.history === "1";
export const PRESETS = document.body.dataset.presets === "1";
export const PUSH = document.body.dataset.push === "1";
export const HUB = document.body.dataset.hub || "";
export const HUB_PAGE = document.body.dataset.hubPage || "";
export const PRODUCT = SW.t("app_name");
globalThis.BASE = BASE;
globalThis.HUB = HUB;
globalThis.HUB_PAGE = HUB_PAGE;
globalThis.PRODUCT = PRODUCT;
export const MAX_EDGE = 1568;
export const QUALITY = 0.85;
export const app = document.getElementById("app");
export const tt = (key, vars) => SW.t(key, vars);

export const DENSITY = { PLA: 1.24, PETG: 1.27, ABS: 1.04, ASA: 1.07, TPU: 1.21, PA: 1.14, PC: 1.2, PCTG: 1.23, PVA: 1.23, HIPS: 1.04 };
export function densityFor(material) {
  const m = String(material ?? "").trim().toUpperCase();
  if (!m) return undefined;
  if (m in DENSITY) return DENSITY[m];
  const key = Object.keys(DENSITY).filter((k) => m.startsWith(k)).sort((x, y) => y.length - x.length)[0];
  return key ? DENSITY[key] : undefined;
}

const darkQuery = matchMedia("(prefers-color-scheme: dark)");
export function followAppearance() {
  const root = document.documentElement, chosen = root.getAttribute("data-theme");
  const active = chosen === "light" || chosen === "dark" ? chosen : (darkQuery.matches ? "dark" : "light");
  const surface = getComputedStyle(root).getPropertyValue("--surface").trim();
  if (surface) for (const m of document.querySelectorAll('meta[name="theme-color"]')) m.content = surface;
  const link = document.querySelector('link[rel="manifest"]');
  if (link) link.href = `${BASE}/manifest-${active}.webmanifest`;
}
followAppearance();
darkQuery.addEventListener("change", followAppearance);
new MutationObserver(followAppearance).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "data-look"] });

export function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined) continue;
    if (k === "on") for (const [ev, fn] of Object.entries(v)) el.addEventListener(ev, fn);
    else if (k === "class") el.className = v;
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (k in el && k !== "list" && k !== "style") el[k] = v;
    else el.setAttribute(k, v);
  }
  if (tag === "button" && !el.className) el.className = "btn--primary";
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}

let markHubDown = null, markDbDown = null, markDbUp = null;
export function setHubMarks(marks) { ({ markHubDown, markDbDown, markDbUp } = marks); }
const isEntDbUnavailable = (e) => e instanceof SW.HubError && e.status === 503
  && (e.error === "ent_db_unavailable" || e.data?.error === "ent_db_unavailable");
const DB_BUSY_REASONS = ["pool_exhausted", "conflict"]; // reasons of a database that answers but is busy
export const entDbBannerText = (fallback = "", reason = "") => {
  if (reason && fallback && !DB_BUSY_REASONS.includes(reason)) return fallback; // the server's sentence names the repair command
  const key = DB_BUSY_REASONS.includes(reason) ? "ent_db_busy" : "ent_db_unavailable_banner";
  return window.SW_TEXT && window.SW_TEXT[key] ? SW.t(key) : fallback;
};
const waitFor = (path) => (/^read$|\/revise$/.test(path) ? 90000 : path === "generate" ? 180000 : 30000);

export async function api(path, opts = {}) {
  const stop = new AbortController(), timer = setTimeout(() => stop.abort(), waitFor(path));
  const began = performance.now();     // an answer asked for before the database was told down does not end that
  try {
    const res = await SW.api(path, { ...opts, signal: stop.signal });
    if (markDbUp) markDbUp(began);
    return res;
  } catch (e) {
    if (e && e.name === "AbortError") throw new SW.HubError({ unreachable: true, timeout: true, message: SW.t("common_timeout") });
    if (isEntDbUnavailable(e)) {
      if (markDbDown) markDbDown(e.data?.message || "", e.data?.reason || "");
      throw e;
    }
    if (e instanceof SW.HubError && (e.status === 502 || e.status === 503 || e.status === 504)
        && !(e.data && (e.data.error || e.data.message))) {
      if (markHubDown) markHubDown();
      throw new SW.HubError({ unreachable: true, status: e.status });
    }
    throw e;
  } finally { clearTimeout(timer); }
}
globalThis.api = api;

let STORAGE = null;
export const storageWatchers = [];
export function getStorage() { return STORAGE; }
export async function refreshStorage() {
  try { const r = await api("storage"); STORAGE = r && Array.isArray(r.locations) && r.locations.length ? r.locations : null; }
  catch { STORAGE = null; }
  for (const f of storageWatchers.slice()) f();
}
globalThis.refreshStorage = refreshStorage;

export function placeLabel(l) {
  const sets = l.type === "containers", used = Number(l.used) || 0, name = l.name;
  const limit = sets ? null : l.limit;
  if (l.used == null) return name + " · " + SW.t("common_unknown");
  if (sets ? l.free === 0 : limit != null && used >= limit) return SW.t("storage_option_full", { name });
  if (sets) return SW.t("storage_option_containers_free", { name, free: l.free ?? 0 });
  return limit != null ? SW.t("storage_option_limit", { name, used, limit }) : SW.t("storage_option_plain", { name, count: used });
}

export function whereAndWhy(r, it) {
  const ps = r.placements && r.placements.length ? r.placements : [{ location: r.location }];
  const place = ps.map((p) => (ps.length > 1 ? SW.t("add_preview_placement", { spools: p.spools, location: p.location }) : p.location)).join(", ");
  const key = { material: "storage_reason_material", any: "storage_reason_any", overflow: "storage_reason_overflow", overflow_none: "storage_reason_overflow_none", sealed: "storage_reason_sealed" }[ps[0].placed_by];
  return key ? SW.t("storage_automatic_line", { place, why: SW.t(key, { material: String(it.material || "").trim() }) }) : place;
}

export function placeEntries() {
  if (!STORAGE) return LOCATIONS.map((l) => ({ value: l, label: l, here: (at) => at === l }));
  return STORAGE.map((l) => ({ value: l.name, label: placeLabel(l), detail: placeLabel(l).replace(l.name + " \u00b7 ", ""),
    here: (at) => at === l.name || (Array.isArray(l.containers) && l.containers.some((c) => c.name === at)) }));
}
globalThis.placeEntries = placeEntries;

export const ago = (s) => s < 60 ? `${s} s ago` : s < 3600 ? `${Math.floor(s / 60)} min ago` : `${Math.floor(s / 3600)} h ago`;
export const resultLine = () => h("p", { class: "result result--block", role: "status" });
export const codeBlock = (text) => h("figure", { class: "code" },
  h("pre", { class: "code__text code__text--log", tabindex: "0", "aria-label": SW.t("common_result_hub_text"), textContent: text }));
export function answer() {
  const line = resultLine(), code = h("div");
  return { el: h("div", {}, line, code), line, code };
}

export function reauthAtIdp(e) {
  return e instanceof SW.HubError && e.status === 403 && e.data?.error === "step_up_required"
    && Array.isArray(e.data?.options) && e.data.options.includes("reauthenticate_at_idp");
}

// the Hub's answer for a change that may have been stored: it is checked first, never just sent again
export const unconfirmed = (e) => SW.isUnconfirmed(e);

export function says(e, o = {}) {
  let text;
  if (!(e instanceof SW.HubError)) text = (e && e.message) || String(e);
  else if (e.timeout) text = SW.t("common_timeout");
  else if (e.unreachable) text = SW.t("common_hub_unreachable");
  else if (e.status === 503 && (e.error === "ent_db_unavailable" || e.data?.error === "ent_db_unavailable")) {
    text = entDbBannerText(e.text(""), e.data?.reason) || SW.t("shell_error_status", { status: e.status });
  } else if (e.status === 403 && e.error === "bad origin") text = SW.t("shell_error_bad_origin");
  else if (e.status === 403 && e.data?.error === "step_up_required" && reauthAtIdp(e)) text = SW.t("ent_auth_step_up_reauth_text");
  else if (e.status === 403 && e.data?.error === "step_up_required") text = SW.t("ent_auth_step_up_text");
  else if (e.status === 403 && e.data?.error === "step_up_unavailable") text = SW.t("ent_auth_step_up_unavailable");
  else if (e.status === 403 && (e.error === "home network only" || e.data?.error === "home network only")) text = SW.t("common_offline_text");
  else if (unconfirmed(e)) text = SW.unconfirmedText(e);
  else if (e.status === 500) text = SW.t("shell_error_internal");
  // a refusal that brings a sentence is said by the sentence, without the request in front of it
  else text = e.text("").replace(/^spoolman [A-Z]+ \S+ -> \d+: (?=\S)/, "") || SW.t("shell_error_status", { status: e.status });
  return o.kept && e instanceof SW.HubError && e.status === 502 ? `${text} ${SW.t("add_read_kept")}` : text;
}

export function ssoErrorNotice() {
  const params = new URLSearchParams(location.search || "");
  if (params.get("sso_error") !== "step_up_unavailable") return;
  params.delete("sso_error");
  const qs = params.toString();
  history.replaceState(history.state, "", location.pathname + (qs ? "?" + qs : "") + location.hash);
  SW.toast(SW.t("ent_auth_step_up_sso_unavailable"), "bad");
}

export function offer(e, again) {
  if (!(e instanceof SW.HubError) || unconfirmed(e)) return undefined;
  if (reauthAtIdp(e)) {
    const provider = e.data.provider === "saml" ? "saml" : "oidc";
    const aal = Number(e.data.required_aal) || 1;
    const next = location.pathname + location.search + location.hash;
    return { label: SW.t("ent_auth_step_up_reauth_btn"),
      run: () => location.assign(`/auth/${provider}/login?next=${encodeURIComponent(next)}&reauth=${aal}`) };
  }
  if (e.status === 403 && e.error === "bad origin") return { label: SW.t("common_reload"), run: () => location.reload() };
  if (again && (e.unreachable || e.status >= 500 || !e.text(""))) return { label: SW.t("common_try_again"), run: again };
  return undefined;
}

export function failed(line, e, again, o = {}) {
  line.setAttribute("role", o.alert ? "alert" : "status");
  SW.result(line, "bad", says(e, o), { action: offer(e, again) });
}

export function put(line, kind, text) {
  if (line.dataset.state === kind && line._said === text) return;
  line._said = text;
  SW.result(line, kind, text);
}

export const clear = (line) => { if (line.dataset.state) { line._said = null; SW.result(line, null); } };

export function stale(line, at) {
  const text = SW.t("common_last_update", { age: ago(Math.round((Date.now() - at) / 1000)) }), said = line.querySelector(".result__text");
  if (line.dataset.state === "warn" && said) { said.textContent = text; line._said = text; } else put(line, "warn", text);
}

export async function act(box, label, fn, o = {}) {
  const line = box.line || box, b = o.button;
  if (b && !SW.busy(b, o.busy || label)) return;
  if (box.code) box.code.replaceChildren();
  line.setAttribute("role", "status");
  SW.result(line, "run", label);
  try {
    const r = await fn();
    if (!r) SW.result(line, null);
    else {
      const d = typeof r === "string" || r instanceof Node ? { text: r } : r;
      if (o.alert && d.kind === "bad") line.setAttribute("role", "alert");
      SW.result(line, d.kind || "ok", d.text, d.action ? { action: d.action } : {});
      if (d.code && box.code) box.code.replaceChildren(codeBlock(d.code));
    }
  } catch (e) { failed(line, e, o.again || (() => act(box, label, fn, o)), o); }
  finally { if (b) SW.idle(b); }
}

export async function fill(region, thing, fn, o = {}) {
  if (region._load && !region._load.quiet) region._load.done();
  const had = region._kept && !region._load ? [...region.childNodes].filter((n) => !(n.classList && n.classList.contains("hub-age"))) : [];
  const load = region._load = o.quiet ? { quiet: true, done: (...kids) => region.replaceChildren(...kids) } : SW.loading(region, { thing, items: o.items || 3 });
  const mine = () => region._load === load;
  try { const kids = [await fn()].flat().filter(Boolean); if (mine()) { region._load = null; region._kept = true; load.done(...kids); } }
  catch (e) {
    if (!mine()) return;
    region._load = null;
    if (had.length && e instanceof SW.HubError && e.unreachable) { load.done(...had); return; }
    region._kept = false;
    const line = resultLine();
    load.done(line); failed(line, e, () => fill(region, thing, fn, o));
  }
}

export function disabled(b, reason, blocker) {
  b._blocker = blocker || null;
  SW.disable(b, reason);
}
window.addEventListener("click", (e) => {
  const b = e.target.closest && e.target.closest('[aria-disabled="true"]');
  const to = b && b._reason && b.getAttribute("aria-busy") !== "true" && b._blocker && b._blocker();
  if (to) to.focus();
}, true);

export const note = (kind, text) => h("p", { class: "result", role: "status", "data-state": kind }, SW.shape({ ok: "s-filled", bad: "s-octagon", warn: "s-triangle", info: "s-diamond", neutral: "s-hollow" }[kind]),
  h("span", { class: "result__text" }, text));

export const hubBack = [];
let hubGone = false;
export function isHubGone() { return hubGone; }
export function setHubGone(v) { hubGone = v; }
export const needsHub = (b, reach) => { b.dataset.needsHub = reach ? "reach" : "1"; return b; };
globalThis.needsHub = needsHub;
export const hubGroup = (g, at) => { g.dataset.hubGroup = ""; g._hubAt = at || null; return g; };
export const autoNotPossible = (e) => e instanceof SW.HubError && e.status === 409 && [e.data?.error, e.data?.code].includes("auto_not_possible");

const scopeOf = (r) => new URL(r.scope).pathname;
export const ownReg = async () => (await navigator.serviceWorker.getRegistrations()).find((r) => scopeOf(r) === (BASE || "/"));
globalThis.ownReg = ownReg;
globalThis.says = says;

export const sheets = [];
let settling = 0, settingsRec = null;
const settleWaiters = [];
let onSheetClose = null, getPlace = () => "add";
export function configureSheets(opts) {
  if (opts.onClose) onSheetClose = opts.onClose;
  if (opts.getPlace) getPlace = opts.getPlace;
}
export function getSettingsRec() { return settingsRec; }
export function setSettingsRec(rec) { settingsRec = rec; }

export function track(dlg, mode, direct) {
  const rec = { dlg, mode, direct, popped: false };
  sheets.push(rec);
  dlg.addEventListener("close", () => {
    sheets.splice(sheets.indexOf(rec), 1);
    if (rec === settingsRec) settingsRec = null;
    if (onSheetClose) onSheetClose();
    if (rec.popped) return;
    if (direct) history.replaceState(history.state, "", "#" + getPlace());
    else { settling++; history.back(); }
  });
  return rec;
}

export function openHere(dlg, opener, reuse) {
  if (!reuse) history.pushState({ sheet: true }, "", location.href);
  const rec = track(dlg, "same");
  SW.openModal(dlg, opener);
  return rec;
}

export function backSettled() {
  return new Promise((resolve) => {
    setTimeout(() => {
      if (settling <= 0) { resolve(); return; }
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        const i = settleWaiters.indexOf(finish);
        if (i >= 0) settleWaiters.splice(i, 1);
        resolve();
      };
      const timer = setTimeout(finish, 2000);
      settleWaiters.push(finish);
    }, 0);
  });
}

window.addEventListener("popstate", () => {
  if (settling) {
    settling--;
    if (settling === 0 && settleWaiters.length) {
      for (const fn of settleWaiters.splice(0)) fn();
    }
    return;
  }
  const top = sheets[sheets.length - 1];
  if (top) { top.popped = true; top.dlg.close(); }
});
