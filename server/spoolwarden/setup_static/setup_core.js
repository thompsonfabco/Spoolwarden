// Core DOM helper, API transport, lock guards, status slots, and shared Hub state.
const SW = globalThis.SW;
const SW_LOCK = globalThis.SW_LOCK;

export let S = null;
export const getState = () => S;
// An unlocked follow-up can complete the same refresh with a second state object.
const supplementalStates = new WeakSet();
let applyUntil = 0;         // an Apply was sent: no "cannot reach" banner until its restart is told or this time passes
const APPLY_QUIET_MS = 30000;   // how long that lasts: the Apply's first answers do not end it
const applying = () => Date.now() < applyUntil;
document.addEventListener("sw:applied", () => { applyUntil = Date.now() + APPLY_QUIET_MS; });
document.addEventListener("sw:restart", () => { applyUntil = 0; });
export let stateRevision = 0; // counts page refreshes: a refresh with its follow-up is one
// A hidden address and a local station both have a blank Network field.
export function stationAddress() {
  const enterprise = S?.enterprise;
  if (!S?.station || enterprise?.restricted || enterprise?.login_required ||
      (enterprise?.permissions && !(enterprise.permissions["system.settings"] >= 1))) return null;
  return S.station.url || "";
}
export const setState = (next) => {
  const previous = stationAddress();
  if (!supplementalStates.has(next)) stateRevision++;
  S = next;
  if (typeof next?.code_asked === "boolean") SW.setCodeOff(!next.code_asked);   // the switch may have changed elsewhere
  if (stationAddress() !== previous) document.dispatchEvent(new Event("sw:station-changed"));
  return S;
};
Object.defineProperty(globalThis, "S", { get: () => S, set: (v) => { setState(v); }, configurable: true });

const hooks = {
  refresh: async () => {},
  pageTitle: () => null,
  hubJobs: () => ({ down() {}, up() {} }),
  trustGone: () => {},
  entStepUpDialog: null,
};

export function registerShellHooks(next) {
  Object.assign(hooks, next);
}

export function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined) continue;
    if (k === "on") for (const [ev, fn] of Object.entries(v)) el.addEventListener(ev, fn);
    else if (k === "class") el.className = v;
    else if (k in el && k !== "list" && k !== "style") el[k] = v;
    else el.setAttribute(k, v);
  }
  if (tag === "button" && !el.className) el.className = "btn--primary";
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}

// `sent` is the grant the request was sent under: a trust loss or a call for the code closes only that one. Without it they count
// for the current one.
function _hubErrorImpl(status, data, sent) {
  const trustLost = !!data.trust_gone && SW.isHeldGrant(sent);
  if (trustLost) hooks.trustGone(); else if (data.trust_gone) SW.doubtTrust();
  const msg = data.error === "bad origin" ? SW.t("hub_bad_origin")
    : data.error === "admin_ip_denied" && !data.code ? SW.t("hub_admin_ip_denied")
    : data.code === "own_account_self_service" ? SW.t("ent_own_account_self_service")
    : data.code === "settings_busy" ? SW.t("hub_settings_busy")
    : SW.isUnconfirmed(data) ? SW.unconfirmedText(data)
    : data.code === "ent_db_unavailable" && data.message ? data.message
    : data.error || `HTTP ${status}`;
  const e = new Error(msg);
  Object.assign(e, {
    data,
    status,
    locked: trustLost || (SW.isHeldGrant(sent) && (status === 401 || status === 403 || status === 429) && data.field === "code"),
  });
  return e;
}

async function _apiImpl(path, body, steppedUp = false) {
  const sent = SW.heldGrant();
  const init = { method: body === undefined ? "GET" : "POST", credentials: "same-origin", headers: {} };
  if (body !== undefined) { init.body = JSON.stringify(body); init.headers["Content-Type"] = "application/json"; }
  const protectedRead = body === undefined && (path === "webhooks" || path === "operations/assurance" || path === "operations/enterprise-capacity" || path === "operations/devices" || path === "presets" || path.startsWith("workbench/search?"));
  const printerObservation = path === "spools/advice/printers" || (path === "spools/advice/coverage" && body?.printer);
  if ((path.startsWith("enterprise/") || protectedRead || printerObservation) && SW.lock && SW.lock.state !== "locked" && theCode()) {
    init.headers["X-Setup-Code"] = theCode();
  }
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort("timeout"), 30000);
  init.signal = ctrl.signal;
  let r;
  try { r = await fetch("/setup/api/" + path, init); } catch (e) {
    clearTimeout(timer);
    if (!applying()) hooks.hubJobs().down();
    if (e && (e.name === "AbortError" || e.name === "TimeoutError") || ctrl.signal.aborted) {
      throw Object.assign(new Error(SW.t("common_timeout")), { timeout: true });
    }
    throw Object.assign(new Error(SW.t("common_hub_no_answer")), { unreachable: true });
  }
  let data, hubAnswered = false;
  try { data = await r.json(); hubAnswered = !!(data && typeof data === "object"); } catch {
    // the timer runs until the body is read: a body that stops half-way ends here as a timeout, not as a request that never ends
    if (ctrl.signal.aborted) {
      clearTimeout(timer);
      hooks.hubJobs().down();
      throw Object.assign(new Error(SW.t("common_timeout")), { timeout: true });
    }
    data = { error: `HTTP ${r.status}` };
  }
  clearTimeout(timer);
  if ((r.status === 502 || r.status === 503 || r.status === 504) && !hubAnswered) { if (!applying()) hooks.hubJobs().down(); }
  else hooks.hubJobs().up();
  if (r.status === 403 && data && data.code === "step_up_required" && !steppedUp && path !== "auth/step-up/verify"
      && typeof hooks.entStepUpDialog === "function" && await hooks.entStepUpDialog(data)) {
    return api(path, body, true);
  }
  if (!r.ok || data.error) throw Object.assign(hubError(r.status, data, sent), { path, unreadable: !hubAnswered });
  if (path === "state" && body !== undefined && hubAnswered) supplementalStates.add(data);
  return data;
}

globalThis.api = _apiImpl;
globalThis.hubError = _hubErrorImpl;
export function api(...args) { return globalThis.api(...args); }
export function hubError(...args) { return globalThis.hubError(...args); }

// The queue's and the work orders' windows: the bare word "conflict" says neither what is in the way nor what to do.
export async function productionApi(...args) {
  try {
    return await api(...args);
  } catch (e) {
    if (e.message === "conflict") {
      e.conflict = true;
      e.message = SW.t("prod_conflict");
    }
    throw e;
  }
}

export const theCode = () => SW.lock.code || "";
globalThis.theCode = theCode;

export function asked() {
  const b = document.activeElement;
  // a busy button reads "Working…": the change asked for is the label it has again when it is idle (SW.busy keeps its children)
  // a menu's button (the ⋯ of a list) names its menu, not the change picked from it: the window then asks in general words
  const w = b && b.matches("main button:not([aria-haspopup]), .dialog__foot button") ? (b._kept ? b._kept.kids.map((k) => k.textContent).join("") : b.textContent).trim() : "";
  return w ? w[0].toLowerCase() + w.slice(1) : null;
}

export const needCode = (run, onCancel) => SW.guard(asked(), run, onCancel);

export const coded = (box, run, onCancel) => needCode(async () => {
  try { await run(); } catch (e) { if (e.locked) throw e; say(box, e.message, false); }
}, onCancel);

const places = new Set();
export function whenOpen(el, paint) {
  for (const p of places) if (!p.el.isConnected) places.delete(p);
  const p = { el, open: null, paint() {
    const open = SW.lock.state !== "locked";
    if (open === p.open) return;
    p.open = open;
    Promise.resolve(paint(open)).catch((e) => (e.locked ? SW.setLock("locked") : say(el, e.message, false)));
  } };
  places.add(p);
  p.paint();
}

/*
 * Edge-trigger on lockOpen so unlocking only fetches /api/state once per locked->unlocked
 * transition when S.printers_redacted is set. Exposes globalThis._swFreshPrinters() as a
 * singleton promise for views to await, dispatches "sw:state-printers" to repaint unredacted
 * data on success, and re-locks via SW.setLock("locked") if the request fails with 401.
 */
let lockOpen = false;
let stateRefresh = null;
globalThis._swFreshPrinters = () => stateRefresh;

document.addEventListener("sw:lock", () => {
  for (const p of places) if (p.el.isConnected) p.paint(); else places.delete(p);
  const open = !!(SW.lock && SW.lock.state !== "locked");
  if (open !== lockOpen) {
    lockOpen = open;
    if (open && S && S.printers_redacted) {
      stateRefresh = (theCode() ? api("state", { code: theCode() }) : api("state")).then((fresh) => {
        if (fresh && fresh.printers) {
          S.printers = fresh.printers;
          S.printers_redacted = fresh.printers_redacted;
          document.dispatchEvent(new CustomEvent("sw:state-printers"));
        }
      }).catch((e) => { if (e && e.locked) SW.setLock("locked"); }).finally(() => { stateRefresh = null; });
    }
  }
});

export const unlockToShow = () => SW.btn(SW.t("common_unlock_to_show"), {
  run: (e) => SW_LOCK.unlock(null, null, null, e.currentTarget),
});

export const lockNote = (key) => h("div", { class: "banner banner--info banner--inline" }, SW.icon("lock", "icon--s"),
  h("p", { class: "banner__text" }, SW.t(key)), h("div", { class: "actions" }, unlockToShow()));

export function codeRead(key, body, load) {
  const note = h("div", { role: "status" });
  whenOpen(body, (open) => {
    if (open) { note.replaceChildren(); return load(); }
    body.replaceChildren();
    note.replaceChildren(lockNote(key));
  });
  return h("div", {}, note, body);
}

export function say(box, text, ok) {
  const kind = ok === true ? "ok" : ok === false ? "bad" : ok;
  box._said = kind === "run" ? null : [kind, text];
  return SW.result(box, kind, text);
}

export const working = (box, text) => say(box, text, "run");

export function gone(box) {
  if (box.isConnected || !box._said) return;
  SW.toast(box._said[1], box._said[0]);
  const a = document.activeElement;
  const titleEl = hooks.pageTitle();
  if ((!a || a === document.body) && titleEl) titleEl.focus({ preventScroll: true });
}

export const secret = (placeholder) => h("input", { type: "password", autocomplete: "new-password", placeholder });
// The request may have reached the Hub, but its answer did not reach the page: nobody knows here what it did.
// `unreadable`: the answer was cut off, or something else than the Hub answered.
export const lostAnswer = (e) => !e.locked && !!(e.unreachable || e.timeout || e.unreadable);
export const sentWith = (ctl) => (ctl && ctl.closest ? ctl.closest("[data-group], .row") : null);

export const slot = () => h("div", { class: "result result--block", role: "status" });
export const boxes = {};
export const boxFor = (key) => boxes[key] || (boxes[key] = slot());
export const clearBoxResults = () => { for (const b of Object.values(boxes)) if (b.dataset.state) SW.result(b, null); };

export const hubText = (m) => {
  const s = String(m || "").trim();
  return s ? s[0].toUpperCase() + s.slice(1) + (/[.!?…]$/.test(s) ? "" : ".") : s;
};

const DB_AWAY_EN = "Enterprise database is unavailable. Sign-in and changes are paused until it returns.";  // the server's
const DB_HINT_EN = "Emergency access requires a root terminal on the Hub.";  // how the server's recovery sentences begin

// The server answers an outage in English: say its two known sentences in the page's language. Other text is kept.
export function dbAwayText(message) {
  let text = typeof message === "string" ? message.trim() : "";
  if (!text.startsWith(DB_AWAY_EN)) return text;
  text = text.slice(DB_AWAY_EN.length).trim();
  if (text.startsWith(DB_HINT_EN)) text = SW.t("ent_db_recovery_hint");
  return [SW.t("ent_db_unavailable_banner"), text].filter(Boolean).join(" ");
}

export const switchedOff = (section) => SW.empty({
  shape: "s-hollow",
  title: SW.t(section + "_off_title"),
  text: SW.t(section + "_off_text"),
  actions: [h("a", { class: "btn btn--primary", href: "#features", textContent: SW.t("common_go_to_features") })],
});

export const pill = (on, yes, no) => h("span", { class: "pill " + (on ? "ok" : "no"), textContent: on ? yes : no });
export const card = (title, ...kids) => h("section", { class: "card" }, h("h2", {}, title), ...kids);
