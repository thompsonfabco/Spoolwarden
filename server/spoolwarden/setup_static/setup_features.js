// The Features section: setup choice cards, features collection, and applying again.
import { h, api, S, setState, needCode, theCode, say, working, card, boxFor, hubText } from "./setup_core.js";
import { later } from "./setup_regions.js";
import { change, asking } from "./setup_form_kit.js";
import { hubJobs, followApply } from "./setup_tabs.js";
import { corrWarn } from "./setup_corrections.js";
import { offerBackupPassword } from "./setup_backup.js";

const SW = globalThis.SW;
let refreshHook = async () => {};
let tabNowHook = () => "";
let renderHook = () => {};
let sectionsElHook = () => null;

export function registerFeaturesHooks({ refresh, tabNow, render, sectionsEl }) {
  if (refresh) refreshHook = refresh;
  if (tabNow) tabNowHook = tabNow;
  if (render) renderHook = render;
  if (sectionsEl) sectionsElHook = sectionsEl;
}

// the setup names in the catalogue, in the order the design, Hub page gives them
const SETUPS = [["server", "server"], ["all-in-one", "all_in_one"], ["station", "station"]];
const setupKey = (mode) => (SETUPS.find(([m]) => m === mode) || [mode, mode])[1];
const setupName = (mode) => (mode === "custom" ? SW.t("features_setup_custom") : SW.t("features_setup_" + setupKey(mode)));
// a feature's plain name and line; one the catalogue does not know shows the Hub's own title and description
const cataloguedText = (key, then) => { const text = SW.t(key); return text === key ? then : text; };
const featureName = (n) => {
  const m = S.modules.find((x) => x.name === n);
  return cataloguedText("features_name_" + n, m ? m.title : n);
};
const featureLine = (m) => cataloguedText("features_line_" + m.name, m.description);
const needsOf = (m) => m.needs.map((n) => (S.modules.some((x) => x.name === n) ? featureName(n) : n)).join(", ");

// the Hub's sentences about what a switch takes along name the internal keys (web, local_intake): say them in the plain names
// what each feature a switch-off turns off keeps (X0226): the Hub names a text key per feature, said here in the page's words
// with the feature's title; a key the page does not know is said in the Hub's English, and an older Hub sends no `kept`
const KEPT_KEYS = new Set(["module_kept_enterprise", "module_kept_remote", "module_kept_settings"]); // the keys this page has words for
function keptLines(p) {
  if (!Array.isArray(p.kept)) return [];
  return p.kept.filter((k) => k && (KEPT_KEYS.has(k.key) || k.text)).map((k) =>
    h("p", { class: "muted", "data-kept": k.module || "", textContent: KEPT_KEYS.has(k.key) ? SW.t(k.key, { title: featureName(k.module) }) : String(k.text) }));
}

// Print management must be drained before it goes off: the steps left, by the code of the Hub's refusal
const DRAIN_REFUSALS = { print_drain_needed: "features_drain_needed", print_drain_pending: "features_drain_pending" };

function featureNotes(p) {
  if (!p.name || !p.notes.length || !Array.isArray(p.after)) return p.notes;
  const was = S.modules.filter((m) => m.on).map((m) => m.name), now = new Set(p.after);
  const named = (list) => list.map(featureName).join(", ");
  const taken = p.on ? p.after.filter((n) => !was.includes(n) && n !== p.name) : was.filter((n) => !now.has(n) && n !== p.name);
  if (!taken.length) return p.notes;
  // the Hub's first note is its taken-along sentence (modules.change_note); any after it (the missing-key note) stay
  return [SW.t(p.on ? "features_note_on" : "features_note_off", { feature: featureName(p.name), list: named(taken) }), ...p.notes.slice(1)];
}

let featuresFilter = "all";          // the collection's filter survives a redraw
let drawerOpen = false;              // one preview drawer at a time (the address opens it, so a redraw must not open a second)
const isDrawerOpen = () => drawerOpen && !!document.querySelector("dialog[open].dialog--drawer");
const featuresPlace = () => { try { return decodeURIComponent(location.hash.slice(1).split("/")[1] || ""); } catch { return ""; } };
const featuresAddress = (place) => history.replaceState(null, "", "#features" + (place ? "/" + place : ""));
const applyRunning = () => S.apply.running;

// text with `code` parts: the code goes in a code element
const codeParts = (text) => text.split("`").map((part, i) => (i % 2 ? h("code", { class: "mono", textContent: part }) : part));

// AF4: Label Reader lead-in and Remote access port-443 conflict helpers
const READER_FEATURE = "local_intake";
const READER_INSTALLED_KEY = "local_intake_installed";
const READER_URL_KEY = "local_intake.url";
function isLoopbackReader(url) {
  if (!url) return true;
  try {
    const host = new URL(url).hostname;
    return host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]";
  } catch { return true; }
}
// a refusal is known by its code field, never by matching the English of its sentence
function isRemote443(_text, data) {
  return !!(data && data.code === "remote_443");
}
const readerPendingNodes = () => [
  SW.status("needs_look", { small: true, text: SW.t("features_reader_not_installed") }),
  " ",
  h("a", { class: "features__finish", href: "#settings/label-reader", textContent: SW.t("features_reader_finish") }),
];
async function checkReaderPending() {
  try {
    const st = await api("state");
    setState(st);
    const modOn = Array.isArray(st.modules) && st.modules.some((x) => x.name === READER_FEATURE && x.on);
    if (!modOn || st.reader_install_pending === false) return false;
    if (st.reader_install_pending === true) return true;
    if (READER_INSTALLED_KEY in st) return !st[READER_INSTALLED_KEY];
  } catch {
    if (S && S.reader_install_pending === false) return false;
  }
  try {
    const g = await api("settings/general");
    if (typeof g.reader_install_pending === "boolean") return g.reader_install_pending;
    return !g[READER_INSTALLED_KEY] && isLoopbackReader(g.values && g.values[READER_URL_KEY]);
  } catch {
    // Deliberate: this yes/no only decides whether to take the person to the reader settings after an apply; nothing is
    // shown from it. Unreadable counts as still pending, so the person lands on the reader page, whose own read says why.
    return !S || S.reader_install_pending !== false;
  }
}

let readerWatch = null;
let readerStripObs = null;
function clearReaderWatch() {
  if (readerStripObs) { readerStripObs.disconnect(); readerStripObs = null; }
  if (readerWatch) window.removeEventListener("hashchange", readerWatch.track);
  readerWatch = null;
}
function watchReaderApply() {
  clearReaderWatch();
  const watch = readerWatch = { settling: false, left: tabNowHook() !== "features", track() {
    if (tabNowHook() !== "features") watch.left = true;
  } };
  window.addEventListener("hashchange", watch.track);
  const strip = hubJobs().strip;
  const settle = async (state) => {
    if (readerWatch !== watch || watch.settling) return;
    if (state === "failed") {
      clearReaderWatch();
      window.__swReaderArrived = false;
      window.__swReaderLeftEarly = false;
      return;
    }
    if (state !== "done") return;
    const ttl = strip.querySelector(".job__title");
    if (ttl && ttl.textContent !== SW.t("job_title_apply")) return;
    watch.settling = true;
    const pending = await checkReaderPending();
    if (readerWatch !== watch) return;
    clearReaderWatch();
    if (!pending) {
      window.__swReaderArrived = false;
      window.__swReaderLeftEarly = false;
      return;
    }
    if (!watch.left && tabNowHook() === "features") {
      window.__swReaderLeftEarly = false;
      window.__swReaderArrived = true;
      SW.toast(SW.t("features_reader_switched_on"));
      location.hash = "#settings/label-reader";
    } else {
      window.__swReaderLeftEarly = true;
      if (tabNowHook() === "overview") renderHook();
    }
  };
  readerStripObs = new MutationObserver(() => { settle(strip.dataset.state); });
  readerStripObs.observe(strip, { attributes: true, attributeFilter: ["data-state"] });
}

// ----- the preview drawer (9.4): what the change does, the settings it needs, then Apply -----
const previewSkeleton = () => h("div", { class: "skeleton", "aria-busy": "true" }, h("span", { class: "sr", textContent: SW.t("features_drawer_loading") }),
  ...[0, 1].map(() => h("div", { class: "skeleton__item", "aria-hidden": "true" },
    h("span", { class: "skeleton__line skeleton__line--title" }), h("span", { class: "skeleton__line" }))));

// o: {title, place (the address), read() (the preview), path and body (what Apply sends), opener, refusal(p), more() (a line for the
// preview: a node, or null)}
// Resolves with the reply when the change was saved, else null.
async function previewDrawer(o) {
  if (isDrawerOpen()) return null;
  drawerOpen = true;
  featuresAddress(o.place);
  const body = h("div", { class: "features__preview", "aria-live": "polite" }, previewSkeleton());
  const fields = [];
  let dlg = null;
  const networkLink = () => h("a", { class: "btn", href: "#settings/network", textContent: SW.t("common_open_settings"),
    on: { click: () => { dlg._noReturn = true; dlg.close(); } } });
  const answer = SW.ask({ title: o.title, body, confirm: SW.t("features_drawer_apply"), opener: o.opener,
    open: (d, opener) => {
      dlg = d;
      d.classList.add("dialog--drawer");
      d.addEventListener("close", () => { drawerOpen = false; }, { once: true });
      SW.openModal(d, opener);
    },
    run: async (_values, { result }) => {
      if (!fields.ready) return false;
      const settings = {};
      let first = null;
      for (const f of fields) {
        const err = f._check();
        SW.fieldError(f, err);
        if (err && !first) first = f;
        settings[f._key] = f._control.value.trim();
      }
      if (first) { first._control.focus(); return false; }
      let r = null;
      await needCode(async () => {
        try { r = await api(o.path, { ...o.body, settings, code: theCode() }); } catch (e) {
          if (e.locked) throw e;
          const msg = SW.unconfirmedText(e) || (e.data && e.data.error) || e.message;
          if (isRemote443(msg, e.data)) SW.result(result, "bad", [SW.t("port_remote_refusal"), " ", networkLink()]);
          else SW.result(result, "bad", hubText(msg));
        }
      });
      if (r && !r.changed) { SW.result(result, "info", SW.t("features_drawer_unchanged")); return false; }   // the drawer stays
      return r || false;
    } });
  const apply = dlg.querySelector('[data-action="confirm"]');
  apply.setAttribute("aria-disabled", "true");
  const refuse = (nodes, actions) => {
    body.replaceChildren(SW.banner({ kind: "bad", inline: true, text: nodes, actions }));
    apply.remove();
    const target = body.querySelector("a") || dlg.querySelector('[data-action="cancel"]');
    if (target) target.focus();
  };
  const moreAsked = o.more ? o.more().catch(() => null) : null;
  let p = null;
  try { p = await o.read(); } catch (e) {
    const msg = SW.unconfirmedText(e) || (e.data && e.data.error) || e.message;
    if (isRemote443(msg, e.data)) refuse(SW.t("port_remote_refusal"), [networkLink()]);
    else refuse(hubText(msg));
  }
  if (p && p.refused) {
    if (isRemote443(p.refused, p)) refuse(SW.t("port_remote_refusal"), [networkLink()]);
    else refuse(codeParts(o.refusal(p)));
    p = null;
  }
  if (p) {
    for (const n of p.needs) {
      const web = n.key === "web.public_url";
      const prompt = web ? SW.t("features_drawer_public_prompt") : n.prompt[0].toUpperCase() + n.prompt.slice(1);
      const f = SW.field({ label: prompt, mono: true, placeholder: web ? SW.t("features_drawer_public_placeholder") : undefined,
        check: (v) => (v.trim() ? null : SW.t("features_drawer_required")) });
      f._key = n.key;
      fields.push(f);
    }
    const leadIn = (p.name === READER_FEATURE || o.place === READER_FEATURE) && p.on
      ? h("p", { class: "features__lead muted", textContent: SW.t("features_reader_lead_in") })
      : null;
    fields.ready = true;
    const more = moreAsked ? await moreAsked : null;
    body.replaceChildren(...[
      ...featureNotes(p).map((n) => h("p", { class: "muted", textContent: n })),
      ...keptLines(p),
      ...(p.drain === "unknown" ? [h("p", { textContent: SW.t("features_drain_unknown", { feature: featureName("print_management") }) })] : []),
      more,
      h("p", {}, h("span", { class: "features__after", textContent: SW.t("features_drawer_afterwards") }), " ",
        p.after.length ? p.after.map(featureName).join(", ") : SW.t("features_drawer_nothing")),
      leadIn,
      p.name === "enterprise" && p.on && h("p", { class: "features__lead", textContent: SW.t("features_enterprise_first_on") }),
      ...fields,
    ].filter(Boolean));
    apply.removeAttribute("aria-disabled");
    (fields[0] ? fields[0]._control : apply).focus();
  }
  const r = await answer;
  drawerOpen = false;
  if (tabNowHook() === "features") featuresAddress("");
  return r;
}

// tells the shell that an Apply was sent: the Hub may restart before anything has noticed
const applySent = () => document.dispatchEvent(new CustomEvent("sw:applied"));

// after a saved change: the region is read again, the change is said as a toast, the job strip follows the apply
async function featureSaved(opener, reply, turningOnReader = false) {
  if (turningOnReader) watchReaderApply();
  else { clearReaderWatch(); window.__swReaderLeftEarly = false; }
  const row = opener.closest ? opener.closest("[data-key]") : null;
  applySent();
  await refreshHook(opener.isConnected ? opener : undefined);
  SW.toast(SW.t("common_saved_applying"));
  followApply(true, reply, "apply");
  // the button changed its words with the new state, so the focus it had is found again by the row
  const a = document.activeElement;
  if (row && (!a || a === document.body || a === document.getElementById("pageTitle"))) {
    const sectionsEl = sectionsElHook() || document.querySelector(".sections");
    const again = sectionsEl ? sectionsEl.querySelector(`[data-key="${CSS.escape(row.dataset.key)}"] button`) : null;
    if (again) again.focus({ preventScroll: true });
  }
}

function featureDrawer(m, opener) {
  const title = SW.t(m.on ? "features_drawer_off" : "features_drawer_on", { feature: featureName(m.name) });
  const turningOnReader = m.name === READER_FEATURE && !m.on, turningOnEnterprise = m.name === "enterprise" && !m.on;
  return previewDrawer({ title, place: m.name, opener, path: "modules", body: { name: m.name, on: !m.on },
    read: () => api(`modules/preview?name=${encodeURIComponent(m.name)}`),
    more: m.name === READER_FEATURE && m.on ? corrWarn : null,       // setup_corrections.js: corrections waiting go with the reader
    // the one refusal of switching the server module off is known by the module (or its code), not by its English words
    refusal: (p) => (DRAIN_REFUSALS[p.code] ? SW.t(DRAIN_REFUSALS[p.code], { feature: featureName("print_management") }) : p.code === "server_module" || (m.name === "server" && m.on) ? SW.t("features_drawer_refused_server") : hubText(p.refused)) })
    .then(async (r) => {
      if (!r) return null;
      await featureSaved(opener, r, turningOnReader);
      // Enterprise on without a backup password stops the backups: ask for one now (the reply's notes say it too)
      if (turningOnEnterprise) await offerBackupPassword(opener.isConnected ? opener : document.activeElement, r.notes || []);
      return null;
    });
}

// the setup's drawer; resolves true once the change was saved (the choice card then stays on the new setup)
async function setupDrawer(mode, opener) {
  const title = SW.t("features_drawer_setup", { setup: setupName(mode) });
  const command = SW.t("features_setup_station_command", { hub_address: location.hostname });
  const r = await previewDrawer({ title, place: "setup-" + mode, opener, path: "modules/mode", body: { mode },
    read: () => api(`modules/preview?mode=${encodeURIComponent(mode)}`),
    refusal: () => `${SW.t("features_setup_station_note")} \`${command}\`` });
  if (r) await featureSaved(opener, r);
  return !!r;
}

// ----- the setup (9.2, 9.3): one choice card per setup; choosing one opens its drawer -----
function commandBlock(caption, text) {
  const id = SW.uid("cmd");
  return h("div", { class: "code" },
    h("div", { class: "code__bar" }, h("span", { class: "code__caption mono", id: id + "-name", textContent: caption }),
      h("span", { class: "result", role: "status" }), SW.btn(SW.t("common_copy"), { cls: "btn--ghost", icon: "copy", action: "copy" })),
    h("pre", { class: "code__text code__text--log", tabindex: "0", "aria-labelledby": id + "-name", textContent: text }));
}

export function modesCard() {
  const waiting = applyRunning();
  const on = S.modules.filter((m) => m.on).length;
  const here = (name) => (S.modes.find((m) => m.name === name) || { here: true }).here;
  const options = SETUPS.filter(([m]) => S.modes.some((x) => x.name === m)).map(([m, key]) => ({ value: m, label: SW.t("features_setup_" + key),
    disabled: waiting || !here(m) }));
  if (S.mode === "custom") options.push({ value: "custom", label: SW.t("features_setup_custom"), disabled: true });
  const choice = SW.segmented({ legend: SW.t("features_setup_title"), legendSr: true, cls: "segmented--cards", name: "features-setup",
    value: S.mode, options,
    apply: async (mode) => { if (!(await setupDrawer(mode, document.activeElement))) throw new Error("not changed"); } });
  for (const input of choice.querySelectorAll(".segmented__input")) {
    const label = input.nextElementSibling, mode = input.value;
    const line = mode === "custom" ? SW.t("features_setup_custom_line") : SW.t("features_setup_" + setupKey(mode) + "_line");
    const why = input.disabled && mode !== "custom" ? (waiting ? SW.t("features_job_tooltip") : SW.t("features_setup_disabled")) : null;
    label.replaceChildren(h("span", { class: "segmented__name", textContent: label.textContent }), h("span", { class: "segmented__line", textContent: line }),
      ...(why ? [h("span", { class: "segmented__hint muted", textContent: why })] : []));
  }
  const command = SW.t("features_setup_station_command", { hub_address: location.hostname });
  // the address `#features/setup-<setup>` opens that setup's drawer, once the page is drawn
  const want = featuresPlace().startsWith("setup-") ? featuresPlace().slice(6) : "";
  if (want && SETUPS.some(([m]) => m === want) && !isDrawerOpen() && !waiting) {
    setTimeout(() => { if (!isDrawerOpen() && choice.isConnected) setupDrawer(want, choice.querySelector(".segmented__input:checked") || choice); }, 0);
  }
  return card(SW.t("features_setup_title"),
    waiting ? SW.banner({ kind: "info", inline: true, text: SW.t("features_job_banner") }) : null,
    h("p", { class: "features__meta muted", textContent: SW.t("features_meta", { setup: setupName(S.mode), on, total: S.modules.length }) }),
    choice,
    S.modes.some((m) => !m.here) ? [h("p", { class: "muted", textContent: SW.t("features_setup_station_note") }),
      commandBlock(SW.t("features_setup_station"), command)] : null);
}

// ----- the features (9.2, 9.3): name with "Uses AI", state, what it does, needs, Turn on / Turn off -----
const featureCell = (col, prio, ...kids) => h("div", { class: "coll__cell", role: "cell", "data-col": col, "data-prio": prio }, ...kids);
const featureHead = (col, prio, text) => h("div", { class: "coll__cell", role: "columnheader", "data-col": col, "data-prio": prio }, text);

function featureRow(m, waiting) {
  const name = featureName(m.name), needs = m.needs.length ? SW.t("features_needs", { list: needsOf(m) }) : "";
  let act;
  if (m.name === "server") act = h("span", { class: "muted", textContent: SW.t("features_always_on") });
  else {
    act = SW.btn(SW.t(m.on ? "common_turn_off" : "features_turn_on"), { name: SW.t(m.on ? "features_turn_off_named" : "features_turn_on_named", { feature: name }) });
    act.addEventListener("click", () => featureDrawer(m, act));
    if (waiting) { act.setAttribute("aria-disabled", "true"); SW.tooltip(act, SW.t("features_job_tooltip")); }
  }
  let pendingBox = null;
  if (m.name === READER_FEATURE && m.on) {
    const known = typeof S.reader_install_pending === "boolean" ? S.reader_install_pending
      : READER_INSTALLED_KEY in S ? !S[READER_INSTALLED_KEY] : null;
    pendingBox = h("div", { class: "features__pending", hidden: known !== true }, ...(known === true ? readerPendingNodes() : []));
    if (known === null) {
      later(api("settings/general").then((g) => {
        if (!pendingBox.isConnected) return;
        const pending = typeof g.reader_install_pending === "boolean" ? g.reader_install_pending
          : !g[READER_INSTALLED_KEY] && isLoopbackReader(g.values && g.values[READER_URL_KEY]);
        if (pending) {
          pendingBox.replaceChildren(...readerPendingNodes());
          pendingBox.hidden = false;
        }
      }).catch(() => {}));
    }
  }
  return h("div", { class: "coll__item", role: "rowgroup", "data-key": m.name, "data-state": m.on ? "on" : "off",
    hidden: featuresFilter === (m.on ? "off" : "on") },
    h("div", { class: "coll__row", role: "row" },
      featureCell("title", 1, h("span", { class: "coll__name", textContent: name }),
        m.optional_ai ? [" ", h("span", { class: "features__tag", textContent: SW.t("features_uses_ai") })] : null,
        h("span", { class: "coll__sub", textContent: [featureLine(m), needs].filter(Boolean).join(" ") }),
        pendingBox),
      featureCell("status", 1, SW.status(m.on ? "on" : "off", { prefix: true })),
      featureCell("what", 2, featureLine(m)),
      featureCell("needs", 3, h("span", { class: "muted", textContent: needs })),
      featureCell("actions", 1, act)));
}

export function modulesCard() {
  const waiting = applyRunning();
  const on = S.modules.filter((m) => m.on).length;
  const list = h("div", { class: "coll coll--features", role: "table", "aria-label": SW.t("nav_features") },
    h("div", { class: "coll__head", role: "rowgroup" }, h("div", { class: "coll__row", role: "row" },
      featureHead("title", 1, SW.t("features_col_feature")), featureHead("status", 1, SW.t("common_field_state")),
      featureHead("what", 2, SW.t("features_col_what")), featureHead("needs", 3, SW.t("features_col_needs")),
      featureHead("actions", 1, h("span", { class: "sr", textContent: SW.t("common_actions") })))),
    ...S.modules.map((m) => featureRow(m, waiting)));
  SW.collection(list, { name: "features" });
  const filter = SW.segmented({ legend: SW.t("features_filter_legend"), legendSr: true, cls: "features__filter", name: "features-filter",
    value: featuresFilter, options: [
      { value: "on", label: SW.t("features_filter_on", { count: on }) },
      { value: "off", label: SW.t("features_filter_off", { count: S.modules.length - on }) },
      { value: "all", label: SW.t("features_filter_all") }] });
  const clearLabel = SW.t("common_clear_filter") !== "common_clear_filter" ? SW.t("common_clear_filter") : "Clear filter";
  const emptyFiltered = SW.empty({ title: SW.t("spools_empty_filtered"),
    actions: [SW.btn(clearLabel, { action: "clear-filter", run: () => {
      featuresFilter = "all";
      const allRadio = filter.querySelector('input[value="all"]');
      if (allRadio) allRadio.checked = true;
      applyFilter();
    } })] });
  const applyFilter = () => {
    let shown = 0;
    for (const it of list.querySelectorAll(".coll__item")) {
      const hide = featuresFilter === (it.dataset.state === "on" ? "off" : "on");
      it.hidden = hide;
      if (!hide) shown++;
    }
    list.hidden = shown === 0;
    emptyFiltered.hidden = shown > 0;
  };
  filter.addEventListener("change", (e) => {
    featuresFilter = e.target.value;
    applyFilter();
  });
  applyFilter();
  // the address `#features/<feature>` opens that feature's drawer, once the page is drawn
  const want = S.modules.find((m) => m.name === featuresPlace() && m.name !== "server");
  if (want && !isDrawerOpen() && !waiting) setTimeout(() => { if (!isDrawerOpen() && list.isConnected) featureDrawer(want, list.querySelector(`[data-key="${CSS.escape(want.name)}"] button`) || list); }, 0);
  return card(SW.t("nav_features"), h("div", { class: "coll__toolbar" }, filter), list, emptyFiltered);
}

// ----- breaks in the event trail: the list the last apply stopped with, and the word to go on past exactly it -----
// the lines `trail_word.listing` writes into the apply log; the log wraps them, so it is read with single spaces
const TRAIL_BREAK = /not explained: (?:events (\d+) to (\d+)|no number, before event (\d+)); (\S+) to ([^\s;]+); ([a-z_]+):/g;    // one listed entry: ids, dates, kind
const TRAIL_CODE = /--trail-word ([0-9A-F]{5}-[0-9A-F]{5})/;    // the line that gives the word

async function applyLog() {
  let at = 0, all = "";
  for (;;) {
    const r = await api("apply?from=" + at);
    if (r.name !== "apply" || r.running) return "";
    all += r.text;
    if (r.next === at) return all;
    at = r.next;
  }
}

async function showTrail(place, box) {
  let text = "";
  try { text = await applyLog(); } catch { return; }      // no log to read: nothing to show
  const flat = text.replace(/\s+/g, " ");
  const last = flat.slice(flat.lastIndexOf("Nothing was changed. Not explained:"));
  const word = TRAIL_CODE.exec(last);
  const items = [...last.matchAll(TRAIL_BREAK)].map(([, first, end, before, from, to, kind]) => {
    const values = { first: first || before, last: end, from: from === "start" ? SW.t("features_trail_start") : from, to };
    const where = SW.t(first ? "features_trail_break" : "features_trail_none", values);
    return h("li", { textContent: [where, SW.t(`features_trail_kind_${kind}`)].join(": ") });
  });
  if (!word || !items.length) return;
  const field = SW.field({ label: SW.t("features_trail_field", { code: word[1] }), mono: true, name: "trail_word" });
  place.replaceChildren(
    h("p", { textContent: SW.t("features_trail_title") }),
    h("ul", { class: "features__trail" }, ...items),
    h("p", { textContent: SW.t("features_trail_meaning") }),
    h("p", { textContent: SW.t("features_trail_leave") }),
    field,
    h("div", { class: "actions" }, SW.btn(SW.t("features_trail_button"), { cls: "btn--danger", run: async () => {
      const typed = field._control.value.trim().toUpperCase();
      SW.fieldError(field, typed === word[1] ? "" : SW.t("features_trail_wrong"));
      if (typed !== word[1]) return;
      const r = await change(box, "apply", { trail_word: typed }, () => say(box, SW.t("features_applying_again"), "info"), null, null, applySent);
      if (r) { place.replaceChildren(); followApply(true, r); applySent(); refreshHook(); }
    } })));
}

// ----- applying again (the job strip is SW_JOBS', wired in setup_tabs.js) -----
export function applyCard() {
  const box = boxFor("apply");
  const trail = h("div", { class: "features__breaks", "aria-live": "polite" });
  showTrail(trail, box);
  return h("div", { class: "features__apply" }, trail, h("p", { class: "muted", textContent: SW.t("features_apply_note") }),
    h("div", { class: "actions" }, SW.btn(SW.t("features_apply_again"), { cls: "btn--ghost", run: async () => {
      const r = await change(box, "apply", {}, () => say(box, SW.t("features_applying_again"), "info"), null, null, applySent);
      if (r) { followApply(true, r); applySent(); refreshHook(); }
    } })), box);
}

// a change in one of these draws the other with it: the cards go dark together while the apply runs, and the counts agree
modesCard.also = modulesCard;
modulesCard.also = modesCard;
