import { webhookControls } from "./setup_webhooks.js";
import { kioskControls } from "./setup_display_controls.js";
import { unitControls } from "./setup_display_units.js";
// Settings groups: Appearance, General, Language, Demo, and Label Reader.
import { h, api, S, setState, needCode, theCode, say, working, boxFor, slot, hubText } from "./setup_core.js";
import { later, fill } from "./setup_regions.js";
import { destroy } from "./setup_form_kit.js";
import { startDemoLeave, startDemoSend, startDemoRefusal } from "./setup_start.js";
import { CORR_KEY, corrSwitch, correctionsCard } from "./setup_corrections.js";
import {
  sbox, badge, offNote, heading, whole, plainField, requiredField, megabytes,
  setGroup, setRefusal, sender, wireGroup, settingAct, confirmed, runJob, callLoadGroup, callPaintList,
} from "./setup_settings_ui.js";

const SW = globalThis.SW;
let refreshHook = async () => {};
let appearanceHooks = { APPEARANCE: [["light", "sun"], ["dark", "moon"], ["system", "half-circle"]], appearanceNow: () => "system" };
export function registerSettingsGeneralHooks({ refresh, APPEARANCE, appearanceNow }) {
  if (refresh) refreshHook = refresh;
  if (APPEARANCE && appearanceNow) appearanceHooks = { APPEARANCE, appearanceNow };
}

const SET_STUB = {
  settings_reader_cert_fp: "Certificate fingerprint", settings_reader_cert_changed: "The Label Reader's certificate changed.",
  settings_reader_cert_old: "Old fingerprint", settings_reader_cert_new: "New fingerprint",
  settings_reader_trust: "Trust the new certificate", settings_reader_trust_title: "Trust the new certificate of the Label Reader?",
  settings_reader_trust_body: "The Hub accepts the certificate the Label Reader at {address} shows now, in place of the one it saved. Do this only after the reader was reinstalled or moved.",
  settings_network_port_hint: "443, or 1024 to 65535.", settings_network_port_empty: "Enter a port number.",
  settings_catalog_other: "Other", settings_catalog_other_material: "Material name", settings_catalog_choose_material: "Choose…",
  settings_catalog_more: "More (optional)", settings_catalog_nozzle_min: "Nozzle min (°C)", settings_catalog_nozzle_max: "Nozzle max (°C)",
  settings_catalog_bed_min: "Bed min (°C)", settings_catalog_bed_max: "Bed max (°C)", settings_catalog_mvs: "Max volumetric speed (mm³/s)",
  settings_catalog_added: "Added. Slicer presets are rebuilt in a minute.", settings_catalog_error_brand: "Enter the brand.",
  settings_catalog_error_name: "Enter the filament name.", settings_catalog_error_material: "Choose a material.",
  settings_catalog_error_other_material: "Enter the material name.", settings_catalog_see_entries: "See custom entries",
  settings_catalog_entries_title: "Custom catalog entries", settings_catalog_entries_empty: "You have no entries of your own yet.",
  settings_catalog_col_added: "Added", settings_catalog_remove_title: "Remove {brand} {name} from your own entries?",
  settings_catalog_remove_body: "Slicer presets are rebuilt.", settings_catalog_removed: "Removed.",
  settings_catalog_entries_error: "Could not load custom entries.",
  settings_language_title: "Language", settings_language_hub_hint: "The language of the Hub's own texts and of devices set to Automatic.",
  settings_language_done: "Language: {name}.", settings_language_machine: "{name} (machine-translated)",
  settings_language_complete: "{percent} % translated", settings_language_more: "Get more languages",
  settings_language_install: "Install", settings_language_installed: "Installed", settings_language_remove: "Remove",
  settings_language_installed_done: "{name} installed.", settings_language_removed_done: "{name} removed.",
  settings_language_not_installed: "{name} was not installed: {reason}",
  settings_language_is_hub: "{name} is the Hub's language. Choose another one for the Hub first.",
  settings_language_none_more: "This release has no other languages.", settings_language_error: "Could not read the list of languages. {text}",
  settings_language_demo: "Not in the demo.", settings_language_device: "Language", settings_language_auto: "Automatic",
  settings_language_device_hint: "Automatic uses this browser's language if the Hub has it, otherwise the Hub's language.",
  settings_demo_title: "Demo", settings_demo_hint: "Look around the whole product on made-up data. Only on a Hub with no spools and no printers.",
  settings_demo_try: "Try the demo", settings_demo_leave: "Leave demo", settings_demo_on: "The demo is on.", settings_demo_off: "The demo is off.",
};
export const setT = (key, vars) => {
  const got = SW.t(key, vars);
  if (got !== key || !Object.hasOwn(SET_STUB, key)) return got;
  return SET_STUB[key].replace(/\{(\w+)\}/g, (_, k) => (vars && vars[k] !== undefined ? vars[k] : `{${k}}`));
};

export function groupAppearance() {
  const res = sbox(), hint = h("p", { class: "field__hint", textContent: SW.t("settings_appearance_mode_hint") });
  const choice = SW.segmented({ legend: SW.t("settings_appearance_mode"), cls: "appearance", name: "appearance-device", value: appearanceHooks.appearanceNow(),
    options: appearanceHooks.APPEARANCE.map(([value, icon]) => ({ value, icon, label: SW.t("appearance_" + value) })) });
  choice.addEventListener("change", () => setTimeout(callPaintList, 0));
  const look = SW.themePicker({ legend: true });
  look.addEventListener("change", () => setTimeout(callPaintList, 0));
  return setGroup("appearance", { desc: SW.t("settings_appearance_desc"), body: [h("div", { class: "settings__choice" }, choice, hint, res),
    h("div", { class: "settings__choice" }, look, sbox()), setLangChoice(), newDevices()] });
}

const NEW_LOOKS = ["console", "workbench", "palette", "panes"];
function newDevices() {
  let saved = (S.appearance && S.appearance.theme) || "console";
  const box = sbox();
  const pick = SW.field({ type: "select", name: "appearance.theme", label: SW.t("appearance_theme_default_title"), hint: SW.t("settings_appearance_new_devices_hint"),
    value: saved, optional: false, options: NEW_LOOKS.map((v) => ({ value: v, label: SW.t("theme_" + v + "_name") })) });
  const save = SW.btn(SW.t("settings_appearance_save"), { cls: "btn--primary", action: "save-theme", run: () => {
    const value = pick._control.value;
    if (value === saved) return;
    return settingAct(box, "settings/general", { values: { "appearance.theme": value } }, async () => {
      saved = value;
      try { setState(await api("state")); } catch { /* keep */ }
      sync(); say(box, SW.t("common_saved"), true);
    });
  } });
  const sync = () => SW.disable(save, pick._control.value === saved ? SW.t("common_nothing_changed") : null);
  pick._control.addEventListener("change", () => { SW.result(box, null); sync(); });
  sync();
  return h("div", { class: "settings__choice" }, pick, h("div", { class: "actions" }, save), box);
}

export function groupGeneral({ g }) {
  const v = g.values;
  const fields = [requiredField({ name: "server_name", label: SW.t("settings_general_name"), value: v.server_name == null ? "" : String(v.server_name),
    check: (x) => (x.trim() ? null : SW.t("settings_general_name_required")) })];
  fields.push(plainField({ name: "log_level", type: "select", label: SW.t("set_log_level_label"), hint: SW.t("set_log_level_note"),
    value: v.log_level || "info", optional: false, attrs: { "data-key": "log_level", "data-effect": "" },
    options: ["error", "warning", "info", "debug"].map((lvl) => ({ value: lvl, label: SW.t("set_log_level_" + lvl) })) }));
  const el = setGroup("general", { desc: SW.t("settings_general_desc"), save: SW.t("settings_general_save"), body: fields });
  el._after = h("div", { class: "group__after" }, setLangBlock(), unitControls(), kioskControls(), webhookControls(), setDemoRow());
  const o = { send: null };
  o.send = sender(() => el, () => o.group, {});
  wireGroup(el, "general", o);
  return el;
}

const SET_LANG_KEY = "spoolwarden.language";
let setLangSeen = null;
let setLangRefused = false;      // the browser did not keep the cookie of the last choice, so the Hub never gets it
let setLangAsked = null;      // the stored choice the last question to the Hub was made with: another choice (a second tab) asks again
let setLangAsking = null;      // the newest question that still waits for its answer; an older answer counts for nothing
let setLangTold = false;      // the last message under the picker was the one about refused cookies
let setLangRenote = () => {};      // brings the picker and the message of the present Appearance group up to date, after every answer of the Hub
let setLangMemory = "";      // this page's choice, kept here while the browser refuses storage, so a later cookie write can still follow it
const setLangStored = () => { try { return localStorage.getItem(SET_LANG_KEY) || ""; } catch { return setLangMemory; } };
const setLangKeep = (code) => {
  setLangMemory = code;
  try { if (code) localStorage.setItem(SET_LANG_KEY, code); else localStorage.removeItem(SET_LANG_KEY); } catch { /* storage refused */ }
  const secure = location.protocol === "https:" ? "; Secure" : "";
  document.cookie = code ? "spoolwarden_lang=" + encodeURIComponent(code) + "; path=/; max-age=31536000; SameSite=Lax" + secure : "spoolwarden_lang=; path=/; max-age=0; SameSite=Lax" + secure;
  setLangRefused = !!code && !document.cookie.includes("spoolwarden_lang=");
};
const setLangName = (l) => (l.reviewed === false ? setT("settings_language_machine", { name: l.name }) : l.name);
const setLangHave = (d) => [{ code: "en", name: "English", reviewed: true, installed: true, complete: 100 }, ...d.languages.filter((l) => l.installed && l.code !== "en")];
const setLangPage = document.documentElement.lang || "en";      // the language the texts of this page were loaded in; only a new load changes it
// The choice is stored at once; the texts come with the next load. True while the stored choice differs from the language of this page.
const setLangDue = () => (setLangSeen && setLangSeen.next || setLangPage) !== setLangPage;      // `next`: the language the Hub will make the page in, by its own rule
// The lasting message under the picker: it is drawn again by every redraw of the group until the page is loaded or the old language is chosen.
function setLangNote(box, name) {
  if (setLangRefused && !setLangStored()) setLangRefused = false;      // nothing is chosen any more (the old language was chosen in another tab): no cookie is wanted
  if (setLangRefused && setLangStored()) {      // cookies may be allowed again: write the stored choice once more, and ask what the Hub makes of it
    setLangKeep(setLangStored());
    if (!setLangRefused) setLangApply(true).catch(() => {});
  }
  setLangTold = setLangRefused;
  if (setLangRefused) { say(box, setT("settings_language_no_cookie"), "warn"); return; }
  if (!setLangDue()) { SW.result(box, null); return; }
  const reload = SW.btn(setT("settings_language_reload"), { cls: "btn--ghost", action: "language-reload", run: () => location.reload() });
  say(box, [setT("settings_language_later"), " ", reload], "warn");
  if (name) SW.announce(setT("settings_language_saved", { name }) + " " + setT("settings_language_later"));
}
export async function setLangApply(fresh) {
  const own = setLangStored();
  let written = false;      // the cookie was written just now, so the last answer of the Hub was made without it
  if (own && !document.cookie.includes("spoolwarden_lang=")) { setLangKeep(own); written = !setLangRefused; }      // a stored choice whose cookie is gone: the Hub must get it again
  if (fresh || written || own !== setLangAsked || (!setLangSeen && !setLangAsking)) {
    setLangAsked = own;
    const ask = setLangAsking = api("languages").then((d) => { if (setLangAsking === ask) { setLangSeen = d; setLangRenote(); } },
      (e) => { if (setLangAsking === ask) { setLangAsked = null; throw e; } }).finally(() => { if (setLangAsking === ask) setLangAsking = null; });
  }
  while (setLangAsking) await setLangAsking;      // a newer question may follow while this one waits
  return setLangSeen;
}
globalThis.setLangApply = setLangApply;
// A language panel whose list could not be read keeps its English-only picker and says why under it.
function langUnread(holder, e) {
  if (e && e.locked) return;
  holder.querySelector(":scope > .lang__unread")?.remove();
  holder.append(h("p", { class: "muted lang__unread", role: "status", textContent: setT("settings_language_error", { text: hubText(e && e.message) }).trim() }));
}
async function setLangSend(box, path, body, ok, bad) {
  let sent = false, answer = null;      // `sent` is the answer of the Hub once it took the change
  await needCode(async () => {
    working(box, SW.t("common_working"));
    try { answer = await api(path, { ...body, code: theCode() }); } catch (e) { if (e.locked) { SW.result(box, null); throw e; } say(box, bad ? bad(e) : hubText(e.message), false); return; }
    sent = answer || true; say(box, ok, true);
  });
  return sent;
}
const setLangSentence = (m) => { const s = hubText(m), i = s.search(/[.!?](\s|$)/); return i < 0 ? s : s.slice(0, i + 1); };

function setLangBlock() {
  const holder = h("div", { class: "settings__choice" }), box = sbox();
  const paint = (d) => {
    const have = setLangHave(d);
    let now = have.some((l) => l.code === d.hub) ? d.hub : "en";
    const pick = SW.field({ type: "select", name: "general.language", label: setT("settings_language_title"), hint: setT("settings_language_hub_hint"),
      value: now, optional: false, options: have.map((l) => ({ value: l.code, label: setLangName(l) })) });
    pick._control.addEventListener("change", async () => {
      const code = pick._control.value, name = have.find((l) => l.code === code).name, chosen = setLangStored();      // `chosen`: this browser's choice the change was sent with
      const sent = await setLangSend(box, "settings/language", { hub: code }, setT("settings_language_done", { name }));
      if (!sent) { pick._control.value = now; return; }
      now = code;
      if (setLangStored() !== chosen) {      // this browser's choice changed meanwhile: the Hub's answer to the change knows nothing of it, so ask again
        setLangSeen = { ...(setLangSeen || d), hub: code };
        setLangApply(true).catch(() => {});
        return;
      }
      setLangAsking = null;      // an answer still on its way was made before this change
      setLangSeen = { ...(setLangSeen || d), hub: code, ...(sent.next ? { next: sent.next } : {}) };
      setLangRenote();
    });
    holder.replaceChildren(pick, h("div", { class: "actions" }, SW.btn(setT("settings_language_more"), { cls: "btn--ghost", action: "language-more", run: (ev) => setLangMore(ev.currentTarget) })), box);
  };
  paint({ hub: "en", languages: [] });
  later(setLangApply(true).then((d) => { if (d && holder.isConnected) paint(d); }, (e) => { if (holder.isConnected) langUnread(holder, e); }));
  return holder;
}

function setLangMore(opener) {
  const region = h("div", { class: "settings__lang" }), box = sbox(), title = setT("settings_language_more");
  const paint = async (fresh) => {
    if (S && S.demo) { region.replaceChildren(h("p", { class: "muted", textContent: setT("settings_language_demo") })); return; }
    const L = SW.loading(region, { thing: title, items: 3, onTry: () => paint(true), title });
    let d = null, text = "";
    try { d = await setLangApply(fresh); } catch (e) { text = hubText(e.message); }
    if (d && d.problem) { text = hubText(d.problem); d = null; }
    if (!d) return L.done(h("p", { class: "muted", textContent: setT("settings_language_error", { text }).trim() }), h("div", { class: "actions" }, SW.btn(SW.t("common_try_again"), { cls: "btn--ghost", action: "language-again", run: () => paint(true) })));
    const rows = (d.available || []).filter((l) => l.code !== "en").map((l) => {
      const have = (d.languages || []).some((x) => x.code === l.code && x.installed), name = l.name, route = "languages/" + encodeURIComponent(l.code) + "/";
      const act = have ? [SW.status("ok", { small: true, text: setT("settings_language_installed") }),
        SW.btn(setT("settings_language_remove"), { cls: "btn--ghost btn--small", action: "language-remove-" + l.code, run: async () => {
          if (l.code === d.hub) return say(box, setT("settings_language_is_hub", { name }), false);
          if (await setLangSend(box, route + "remove", {}, setT("settings_language_removed_done", { name }))) await paint(true);
        } })]
        : [SW.btn(setT("settings_language_install"), { cls: "btn--primary btn--small", action: "language-install-" + l.code, run: async () => {
          const ok = await setLangSend(box, route + "install", {}, setT("settings_language_installed_done", { name }),
            (e) => setT("settings_language_not_installed", { name, reason: setLangSentence(e.message) }));
          if (ok) await paint(true);
        } })];
      return h("li", { class: "settings__lang-row", "data-code": l.code }, h("span", { class: "settings__name", textContent: setLangName(l) }),
        h("span", { class: "muted" }, l.complete != null ? setT("settings_language_complete", { percent: l.complete }) : null), h("span", { class: "actions" }, ...act));
    });
    L.done(rows.length ? h("ul", { class: "settings__lang-list" }, rows) : h("p", { class: "muted", textContent: setT("settings_language_none_more") }));
  };
  const body = h("div", {}, region, box);
  if (SW.phone()) SW.openModal(SW.sheet({ title, body }), opener); else SW.ask({ kind: "info", wide: true, title, body, opener });
  paint(true);
}

function setDemoRow() {
  const holder = h("div", { class: "settings__choice" }), box = boxFor("settings:demo");
  let drawn = null;      // what the row shows now: "on", "off" or "none" (not offered)
  const paint = () => {
    const on = !!(S && S.demo);
    // no demo can start on this Hub (`demo_available` not true; no flag counts as none): the row is not offered
    drawn = on ? "on" : S && S.demo_available !== true ? "none" : "off";
    if (drawn === "none") { holder.replaceChildren(); holder.hidden = true; return; }
    holder.hidden = false;
    const act = on ? SW.btn(setT("settings_demo_leave"), { cls: "btn--ghost", action: "settings-leave-demo", run: () => startDemoLeave(() => { if (holder.isConnected) paint(); say(box, setT("settings_demo_off"), true); }) })
      : SW.btn(setT("settings_demo_try"), { cls: "btn--primary", action: "settings-try-demo", run: async () => {
        working(box, SW.t("common_working"));
        try {
          if (!(await startDemoSend(true))) return SW.result(box, null);
          say(box, setT("settings_demo_on"), true); await refreshHook();
          if (holder.isConnected) paint();
        } catch (e) { if (e.locked) SW.result(box, null); else say(box, startDemoRefusal(e), false); }
      } });
    holder.replaceChildren(h("span", { class: "field__label", textContent: setT("settings_demo_title") }),
      h("p", { class: "field__hint", textContent: on ? setT("settings_demo_on") : setT("settings_demo_hint") }), h("div", { class: "actions" }, act), box);
  };
  paint();
  // The demo can end elsewhere (the banner's Leave demo): the row follows each read of the state, and keeps its button while nothing changed.
  const follow = () => {
    if (!holder.isConnected) { document.removeEventListener("sw:state-ready", follow); document.removeEventListener("sw:demo-changed", follow); return; }
    const now = S && S.demo ? "on" : S && S.demo_available !== true ? "none" : "off";
    if (now !== drawn) paint();
  };
  document.addEventListener("sw:state-ready", follow);
  document.addEventListener("sw:demo-changed", follow);
  return holder;
}

function setLangChoice() {
  const holder = h("div", { class: "settings__choice" }), res = sbox();
  let shown = null;      // the picker on the page now: every paint makes a new one
  const paint = (d) => {
    const have = d ? setLangHave(d) : [{ code: "en", name: "English", reviewed: true }];
    const pick = SW.field({ type: "select", name: "appearance.language", label: setT("settings_language_device"), hint: setT("settings_language_device_hint"),
      value: have.some((l) => l.code === setLangStored()) ? setLangStored() : "", optional: false,
      options: [{ value: "", label: setT("settings_language_auto") }, ...have.map((l) => ({ value: l.code, label: setLangName(l) }))] });
    pick._control.addEventListener("change", async () => {
      const code = pick._control.value, one = have.find((l) => l.code === code);
      setLangKeep(code);
      await setLangApply().catch(() => {});      // deliberate: the Hub says what the choice gives; when it cannot be read the message waits for the next answer
      if (code !== setLangStored() && code !== pick._control.value) return;      // another choice followed: its own answer speaks
      setLangNote(res, one ? one.name : setT("settings_language_auto"));
    });
    shown = pick._control;
    holder.replaceChildren(pick, res);
  };
  paint(setLangSeen);
  setLangNote(res);
  setLangRenote = () => {
    const own = setLangStored();
    shown.value = [...shown.options].some((o) => o.value === own) ? own : "";
    setLangNote(res);
  };
  const follow = () => {      // every read of the state: cookies may have been allowed again since the message was drawn
    if (!holder.isConnected) { document.removeEventListener("sw:state-ready", follow); return; }
    if (setLangRefused || setLangTold) setLangNote(res);      // also when something else already wrote the cookie: the old message must go
  };
  document.addEventListener("sw:state-ready", follow);
  if (!setLangSeen || setLangStored() !== setLangAsked) later(setLangApply().then((d) => { if (d && holder.isConnected && !holder.contains(document.activeElement)) { paint(d); setLangNote(res); } },
    (e) => { if (holder.isConnected) langUnread(holder, e); }));
  return holder;
}

const ORDERS = [["auto", "auto"], ["local-then-cloud", "local_cloud"], ["cloud-then-local", "cloud_local"], ["cloud", "cloud"], ["local", "local"]];
function readerBadge(into) {
  api("settings/local-intake").then((r) => into.replaceChildren(SW.t("settings_reader_badge_local"), " ", r.ok ? SW.status("ok", { small: true }) : SW.status("needs_look", { small: true }), r.ok ? "" : " " + SW.t("settings_reader_local_down")),
    () => into.replaceChildren(SW.t("settings_reader_badge_local"), " ", SW.status("needs_look", { small: true }), " " + SW.t("settings_reader_local_down")));
}

async function testReader(out, fpBox, addr, tier, saved) {
  const url = addr._control.value.trim();
  const formatFp = (fp) => (String(fp || "").replace(/\s+/g, "").match(/.{1,4}/g) || []).join(" ");
  const paintFp = (r) => { if (r && r.fp) fpBox.replaceChildren(h("span", { class: "muted", textContent: setT("settings_reader_cert_fp") }), " ", h("span", { class: "mono settings__fp-code", textContent: formatFp(r.fp) })); };
  const runRemoteTest = async (trust) => {
    const picked = tier.querySelector("input:checked");
    await needCode(async () => {
      try { const payload = { url, tier: picked ? picked.value : "auto", code: theCode() }; if (trust) payload.trust = true; show(await api("settings/local-intake/test", payload)); }
      catch (e) { if (e.locked) throw e; failed(e); }
    }, () => { SW.result(out, null); fpBox.replaceChildren(); });
  };
  const fpRows = (r) => [["settings_reader_cert_old", r.pinned], ["settings_reader_cert_new", r.fp]].filter(([, fp]) => fp)
    .map(([key, fp]) => h("div", { class: "settings__fp-row" }, h("span", { class: "muted", textContent: setT(key) }), " ", h("span", { class: "mono settings__fp-code", textContent: formatFp(fp) })));
  const show = (r) => {
    fpBox.replaceChildren();
    if (r.pin === "changed") {
      say(out, setT("settings_reader_cert_changed"), false);
      fpBox.append(...fpRows(r), SW.btn(setT("settings_reader_trust"), { action: "trust-reader-cert", run: async (e) => {
        const yes = await SW.ask({ kind: "confirm", opener: e.currentTarget, title: setT("settings_reader_trust_title"), text: setT("settings_reader_trust_body", { address: url }), body: h("div", { class: "settings__fp" }, ...fpRows(r)), confirm: setT("settings_reader_trust") });
        if (!yes) return;
        working(out, SW.t("settings_reader_testing")); await runRemoteTest(true);
        const again = addr.parentElement && addr.parentElement.querySelector('[data-action="test-reader"]');
        if (again) again.focus();
      } }));
      return;
    }
    paintFp(r);
    const list = new Intl.ListFormat("en", { type: "conjunction" }).format(Object.entries(r.tiers || {}).filter(([, t1]) => t1.usable).map(([k]) => k.toUpperCase()));
    if (!r.ok) { say(out, SW.t("settings_reader_test_none", { address: url }), false); return; }
    if (r.degraded) { say(out, SW.t("settings_reader_test_degraded", { reason: String(r.error || "").replace(/[.]$/, "") }), "warn"); return; }
    say(out, SW.t("settings_reader_test_ok", { version: r.version || "?", api: r.api_version, tiers: list, corrections: SW.t(r.revise ? "settings_reader_corrections_yes" : "settings_reader_corrections_no") }), true);
  };
  const failed = (e) => {
    if (e.data && e.data.pin === "changed") { show(e.data); return; }      // the Hub names a changed certificate in an error answer too
    fpBox.replaceChildren();
    say(out, e.status === 409 ? SW.t("settings_reader_test_off") : hubText(e.message), false);
  };
  fpBox.replaceChildren(); working(out, SW.t("settings_reader_testing"));
  if (url === saved) { try { show(await api("settings/local-intake")); } catch (e) { failed(e); } return; }
  await runRemoteTest(false);
}

function readerInstall(g) {
  const arrived = !!globalThis.__swReaderArrived;
  if (arrived) globalThis.__swReaderArrived = false;
  const have = g.local_intake_installed, box = sbox(), install = sbox(), tokBox = sbox(), out = h("div"), check = () => runJob(box, "local_intake_plan");
  api("settings/local-intake/plan").then((r) => {
    const s = r.saved;
    if (!s) { if (arrived && !have) check(); return; }
    const p = s.plan, t1 = p.tiers[p.tier], label = SW.t(p.upgrade ? "settings_reader_plan_upgrade" : p.same ? "settings_reader_plan_reinstall" : "settings_reader_plan_install");
    const name = SW.t("settings_reader_plan_button", { label, version: p.version, tier: p.tier });
    fill(out, h("p", { class: "muted", textContent: SW.t("settings_reader_plan_checked", { when: new Date(s.at * 1000).toLocaleString() }) }),
      ...s.text.map((line) => h("p", { textContent: line })),
      t1 && s.fresh && !p.downgrade ? SW.btn(name, { cls: "btn--primary", action: "install-reader", run: (e) => runJob(install, "local_intake_install", { kind: "confirm",
        title: SW.t("settings_local_install_title", { version: p.version }), text: s.text.filter((l) => !l.startsWith("Installed") && !l.startsWith("Other")).join(" "),
        confirm: name, opener: e.currentTarget }) }) : null,
      install, !s.fresh ? h("p", { class: "muted", textContent: SW.t("settings_reader_plan_old") }) : null, h("p", { class: "muted", textContent: SW.t("settings_reader_plan_tier") }));
    if (arrived && !have && !s.fresh) check();
  }).catch((e) => say(out, hubText(e.message), false));
  const tok = SW.field({ row: true, type: "secret", label: SW.t("settings_reader_token"), attrs: { "aria-required": "false" } }), set = S.local_intake_token && S.local_intake_token.set;
  const tokSet = SW.btn(SW.t(set ? "common_replace" : "settings_reader_token_set"), { action: "set-token", run: () => settingAct(tokBox, "local_intake_token", { token: tok._control.value },
    () => callLoadGroup("label-reader", { quiet: true, fresh: true, result: ["ok", SW.t("common_saved")] }), [tok._control]) });
  tok._control.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); tokSet.click(); } });
  return h("div", { class: "settings__reader", ...(arrived ? { "data-arrived": "1" } : {}) },
    h("p", { class: "muted", textContent: have ? SW.t("settings_reader_local_installed", { version: have.version, tier: have.tier }) : SW.t("settings_reader_local_not_installed") }),
    h("div", { class: "actions" }, SW.btn(SW.t(have ? "settings_reader_check_upgrade" : "settings_reader_check_install"), { action: "check-reader", run: check }),
      have ? SW.btn(SW.t("settings_reader_local_remove"), { cls: "btn--ghost btn--danger", action: "remove-reader", run: (e) => runJob(box, "local_intake_remove", { ...destroy("settings_local_remove_title",
        "settings_local_remove_body", "common_remove"), opener: e.currentTarget }) }) : null), box, out,
    h("p", { class: "field__label" }, SW.t("settings_reader_token"), " ", SW.status(set ? "set" : "not_set", { small: true })),
    h("p", { class: "muted", textContent: SW.t("settings_reader_token_hint") }), tok,
    h("div", { class: "actions" }, tokSet, set ? SW.btn(SW.t("common_remove"), { cls: "btn--ghost btn--danger", action: "remove-token", run: (e) => confirmed({ ...destroy("settings_reader_token", "settings_reader_token_hint", "common_remove"), opener: e.currentTarget },
      "local_intake_token/remove", {}, () => callLoadGroup("label-reader", { quiet: true, fresh: true, result: ["ok", SW.t("common_saved")] })) }) : null), tokBox);
}

export function groupLabelReader({ g }) {
  const v = g.values, cloud = !!g.ai_intake_on, local = !!g.local_intake_on, hist = g.intake_history || {}, body = [], badges = [];
  if (cloud) badges.push(badge("settings_reader_badge_cloud", S.anthropic.set ? "set" : "not_set"));
  const localBadge = h("span", { class: "settings__badge" }); if (local) badges.push(localBadge);
  if (!cloud && !local) body.push(offNote("settings_reader_off"));
  else if (cloud && local) body.push(plainField({ name: "intake.reader", type: "select", label: SW.t("settings_reader_order"), hint: SW.t("settings_reader_order_hint"),
    value: v["intake.reader"] || "auto", optional: false, options: ORDERS.map(([k, w]) => ({ value: k, label: SW.t("settings_reader_order_" + w) })) }));
  else body.push(h("p", { textContent: SW.t("settings_reader_order_single", { engine: SW.t(cloud ? "settings_reader_engine_cloud" : "settings_reader_group_local") }) }));
  let keyField = null, keyProxy = null;
  if (cloud) {
    const kbox = sbox();
    keyField = SW.field({ row: true, type: "secret", mono: true, label: SW.t("settings_reader_key_new"), placeholder: SW.t("settings_reader_key_placeholder"), attrs: { "aria-required": "false", autocomplete: "new-password" } });
    keyProxy = SW.field({ name: "key", label: SW.t("settings_reader_key_new"), attrs: { "aria-required": "false" } }); keyProxy.hidden = true;
    keyField._control.oninput = () => { keyProxy._control.value = keyField._control.value; };
    const cancel = SW.btn(SW.t("common_cancel"), { cls: "btn--ghost", action: "cancel-key" }), entry = h("div", { class: "settings__entry" }, keyField, cancel); entry.hidden = true;
    const open = SW.btn(SW.t(S.anthropic.set ? "common_replace" : "settings_reader_key_set"), { action: "replace-key", run: () => { entry.hidden = false; open.hidden = true; keyField._control.focus(); } });
    cancel.addEventListener("click", () => { keyField._control.value = keyProxy._control.value = ""; keyField._control.dispatchEvent(new Event("change", { bubbles: true })); entry.hidden = true; open.hidden = false; open.focus(); });
    const checkBtn = SW.btn(SW.t("common_check"), { action: "check-key", run: async () => { working(kbox, SW.t("settings_reader_key_checking")); try { const r = await api("key/check", {}); say(kbox, r.text, r.ok); } catch (e) { say(kbox, e.status === 429 ? SW.t("settings_reader_key_wait") : hubText(e.message), false); } } });
    const remove = S.anthropic.set ? SW.btn(SW.t("common_remove"), { cls: "btn--ghost btn--danger", action: "remove-key", run: (e) => confirmed({ ...destroy("settings_key_remove_title", "settings_key_remove_body", "settings_key_remove_confirm"), opener: e.currentTarget }, "key/remove", {}, () => callLoadGroup("label-reader", { quiet: true, fresh: true })) }) : null;
    body.push(heading("settings_reader_group_cloud"), h("div", { class: "settings__keyrow" }, h("p", { class: "field__label" }, SW.t("settings_reader_key"), " ", SW.status(S.anthropic.set ? "set" : "not_set", { small: true })), h("div", { class: "actions" }, checkBtn, open, remove)), kbox, entry,
      requiredField({ name: "model", mono: true, label: SW.t("settings_reader_model"), value: v.model == null ? "" : String(v.model), effect: "restarts", check: (x) => (x.trim() ? null : SW.t("settings_reader_model_error")) }),
      requiredField({ name: "reads_per_day", type: "number", mono: true, label: SW.t("settings_reader_reads"), value: String(v.reads_per_day == null ? "" : v.reads_per_day), unit: SW.t("settings_reader_reads_unit"), hint: SW.t("settings_reader_reads_hint"), effect: "restarts", check: whole(1, 100000, "settings_reader_reads_error") }));
  } else if (local) body.push(h("p", { class: "muted", textContent: SW.t("settings_reader_key_cloud_off") }));
  if (local) {
    const saved = v["local_intake.url"] || "", out = slot(), fpBox = h("div", { class: "settings__fp" });
    const addr = requiredField({ name: "local_intake.url", mono: true, label: SW.t("settings_reader_address"), value: saved, placeholder: SW.t("settings_reader_address_placeholder"), hint: SW.t("settings_reader_address_hint") });
    const tier = SW.segmented({ legend: SW.t("settings_reader_tier"), name: "local_intake.tier", value: v["local_intake.tier"] || "auto",
      options: [["auto", SW.t("settings_reader_tier_auto")], ["cpu", SW.t("settings_reader_tier_cpu")], ["gpu", SW.t("settings_reader_tier_gpu")]].map(([value, label]) => ({ value, label })) });
    body.push(heading("settings_reader_group_local"), h("div", { class: "settings__withbtn" }, addr, SW.btn(SW.t("settings_reader_test"), { action: "test-reader", run: () => testReader(out, fpBox, addr, tier, saved) })),
      h("div", { class: "settings__test-row" }, out, fpBox), h("div", { class: "settings__choice" }, tier, h("p", { class: "field__hint", textContent: SW.t("settings_reader_tier_hint") })), readerInstall(g));
    readerBadge(localBadge);
  }
  const historyHint = hist.available === false ? [hist.message, hist.action].filter(Boolean).join(" ")
    : SW.t("settings_reader_keep_hint", { count: hist.count || 0, size: megabytes(hist.photo_bytes || 0) });
  body.push(heading("settings_reader_group_recent"), requiredField({ name: "intake.history_keep", type: "number", mono: true, label: SW.t("settings_reader_keep"),
    value: String(v["intake.history_keep"] == null ? 20 : v["intake.history_keep"]), hint: historyHint, check: whole(0, 500, "settings_reader_keep_error") }));
  const share = corrSwitch(g);
  body.push(heading("settings_corr_heading"), share.node);
  if (cloud) body.push(SW.banner({ kind: "warn", inline: true, text: SW.t("settings_reader_restart_warn") }));
  const el = setGroup("label-reader", { desc: SW.t("settings_reader_desc"), save: SW.t("settings_reader_save"), badges, body });
  const o = { send: null };
  if (keyProxy) el.querySelector(".group__body").append(keyProxy);
  const own = { [CORR_KEY]: share.send, key: async (value) => {
    try { await api("key", { key: value, code: theCode() }); } catch (e) { throw setRefusal(el, Object.assign(e, { data: { ...(e.data || {}), field: "key" } })); }
    keyField._control.value = ""; return {};
  } };
  o.send = sender(() => el, () => o.group, own, { "intake.history_keep": (x) => Number(x), reads_per_day: (x) => Number(x) });
  o.before = async (keys) => (await share.before(keys)) && (!(keys.includes("model") || keys.includes("reads_per_day")) || !!(await SW.ask({ kind: "confirm", title: SW.t("settings_restart_title"), text: SW.t("settings_restart_body"), confirm: SW.t("settings_restart_confirm") })));
  o.done = (text) => [share.named(text), o.keys.includes("key") ? SW.t("settings_reader_key_saved") : "", share.done(o.keys)].filter(Boolean).join(" ");
  o.again = share.again; el._after = correctionsCard(!!v[CORR_KEY], local); wireGroup(el, "label-reader", o);
  el.addEventListener("click", (e) => { if (keyField && e.target.closest('[data-action="undo-changes"]')) keyField._control.value = ""; });
  return el;
}
