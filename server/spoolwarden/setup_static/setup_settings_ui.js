// Shared Settings UI helpers: group framing, field builders, sender/wireGroup, and setting actions.
import { h, api, needCode, theCode, say, working, hubText } from "./setup_core.js";
import { followApply } from "./setup_tabs.js";

const SW = globalThis.SW;

export const SET_KEY = {
  appearance: "settings_group_appearance",
  general: "settings_group_general",
  storage: "settings_group_storage",
  inventory: "settings_group_inventory",
  alerts: "settings_group_alerts",
  "label-reader": "settings_group_label_reader",
  backups: "settings_group_backups",
  network: "settings_group_network",
  security: "settings_group_security",
  catalog: "settings_group_catalog",
  voice: "settings_group_voice",
};

export const SET_ICON = {
  appearance: "half-circle",
  general: "settings",
  storage: "spool",
  inventory: "spool",
  alerts: "warning",
  "label-reader": "camera",
  backups: "download",
  network: "plug",
  security: "lock",
  catalog: "tag",
  voice: "scale",
};

export const setSeen = { g: null, lib: null, st: null, al: null, cw: null, tr: null };

let loadGroupHook = () => {};
let paintListHook = () => {};

export function registerSettingsUiHooks({ loadGroup, paintList }) {
  if (loadGroup) loadGroupHook = loadGroup;
  if (paintList) paintListHook = paintList;
}

export const callLoadGroup = (id, opts) => loadGroupHook(id, opts);
export const callPaintList = () => paintListHook();

export const sbox = () => h("p", { class: "result", role: "status" });
export const badge = (nameKey, word, o) => h("span", { class: "settings__badge" }, SW.t(nameKey), " ", SW.status(word, { small: true, ...o }));
export const offNote = (key) => SW.banner({
  kind: "info",
  inline: true,
  text: SW.t(key),
  actions: [h("a", { class: "btn btn--primary", href: "#features", textContent: SW.t("common_go_to_features") })],
});
export const heading = (key) => h("h3", { class: "settings__heading" }, SW.t(key));
export const whole = (min, max, key) => (v) => (/^\d+$/.test(v.trim()) && +v >= min && (max == null || +v <= max) ? null : SW.t(key));
export const plainField = (o) => SW.field({ row: true, ...o, attrs: { ...(o.optional === false ? {} : { "aria-required": "false" }), ...o.attrs } });
export const requiredField = (o) => SW.field({ row: true, ...o });
export const megabytes = (n) => (n < 1048576 ? Math.max(1, Math.ceil(n / 1024)) + " KB" : (n / 1048576).toFixed(1) + " MB");
export const codeBlock = (text, name) => h("div", { class: "code" },
  h("div", { class: "code__bar" }, h("span", { class: "result", role: "status" }), SW.btn(SW.t("common_copy"), { cls: "btn--ghost", icon: "copy", action: "copy" })),
  h("pre", { class: "code__text", tabindex: "0", "aria-label": name, textContent: text }));

export function setGroup(id, o) {
  const tid = "set-" + id + "-title", saves = !!o.save;
  const dirty = SW.status("needs_look", { small: true, cls: "settings__dirty", text: SW.t("common_unsaved_changes") });
  dirty.hidden = true;
  const head = h("div", { class: "group__head" }, SW.icon(SET_ICON[id], "icon--s"),
    h("div", {}, h("h2", { class: "group__title", id: tid, tabindex: "-1", textContent: SW.t(SET_KEY[id]) }),
      o.desc ? h("p", { class: "group__desc", textContent: o.desc }) : null),
    h("div", { class: "settings__badges" }, ...(o.badges || []), dirty));
  const foot = saves ? h("div", { class: "group__foot" }, sbox(), h("button", { class: "btn btn--primary", type: "submit", textContent: o.save })) : null;
  return h(saves ? "form" : "section", { class: "group", id: "set-" + id, "aria-labelledby": tid, novalidate: saves ? true : undefined },
    head, h("div", { class: "group__body" }, ...o.body), foot);
}

const effectOf = (form, key) => { const c = form.elements[key]; return (c && c.dataset && c.dataset.effect) || ""; };
function fieldValue(form, key) {
  const c = form.elements[key];
  return !c ? "" : c.type === "checkbox" ? c.checked : c.value;
}

export function setRefusal(form, e) {
  if (e.locked) return e;
  const errs = e.data && e.data.errors;
  if (errs) {
    const keys = Object.keys(errs), say1 = (k) => hubText(errs[k].startsWith(k + " ") ? errs[k].slice(k.length + 1) : errs[k]);
    for (const k of keys) { const c = form.elements[k]; if (c && c.closest && c.closest(".field")) SW.fieldError(c.closest(".field"), say1(k)); }
    e.field = keys[0];
    e.text = () => say1(keys[0]);
  } else {
    e.field = e.data && e.data.field;
    e.text = () => hubText(e.message);
  }
  return e;
}

export function sender(getForm, getGroup, own, conv = {}) {
  let plan = {};
  const send = async (key, value) => {
    if (own[key]) return own[key](value);
    const form = getForm(), fx = effectOf(form, key);
    if (!plan[fx]) {
      const keys = getGroup().changed().filter((k) => !own[k] && effectOf(form, k) === fx), values = {};
      for (const k of keys) values[k] = conv[k] ? conv[k](fieldValue(form, k)) : fieldValue(form, k);
      plan[fx] = { left: keys, reply: null };
      try { plan[fx].reply = await api("settings/general", { values, code: theCode() }); } catch (e) { delete plan[fx]; throw setRefusal(form, e); }
    }
    const p = plan[fx];
    p.left = p.left.filter((k) => k !== key);
    return p.left.length ? {} : p.reply;
  };
  send.reset = () => { plan = {}; };
  return send;
}

function settled(form, id, o) {
  const res = form.querySelector(".group__foot .result"), kind = res && res.dataset.state;
  const text = res && res.querySelector(".result__text") ? res.querySelector(".result__text").textContent : null;
  callLoadGroup(id, { quiet: true, fresh: true, result: kind && kind !== "run" && text ? [kind, o.done ? o.done(text) : text] : null });
}

export function wireGroup(form, id, o) {
  let keys = [];
  const g = SW.formGroup(form, { title: SW.t(SET_KEY[id]), send: o.send, onSaved: (saved) => {
    if (saved.length === keys.length) setTimeout(() => settled(form, id, o), 60);
  } });
  const save0 = g.save;
  let running = false;
  g.save = async () => {
    if (running) return;
    running = true;
    try {
      keys = o.keys = g.changed();
      if (!keys.length && o.again && (await o.again()) !== false) return;
      if (keys.length && o.before && !(await o.before(keys))) return;
      if (o.send.reset) o.send.reset();
      return await save0();
    } finally { running = false; }
  };
  if (o.after) o.after(g);
  o.group = g;
  return g;
}

export async function settingAct(box, path, body, done, clear) {
  await needCode(async () => {
    working(box, SW.t("common_saving"));
    let r;
    try { r = await api(path, { ...body, code: theCode() }); } catch (e) {
      if (e.locked) { SW.result(box, null); throw e; }
      say(box, hubText(e.message), false);
      return;
    }
    for (const i of clear || []) i.value = "";
    if (done) done(r); else say(box, SW.t("common_saved"), true);
  });
}

export async function confirmed(q, path, body, done) {
  const out = await SW.ask({ ...q, run: async (values, { result }) => {
    let r = null;
    await needCode(async () => {
      try { r = await api(path, { ...(typeof body === "function" ? body(values) : body), code: theCode() }); } catch (e) {
        if (e.locked) throw e;
        SW.result(result, "bad", hubText(e.message));
      }
    });
    return r || false;
  } });
  if (out && done) done(out);
  return out;
}

export function runJob(box, name, q) {
  const started = (r) => { SW.result(box, null); followApply(true, r); };
  if (q) return confirmed(q, "job", { name }, started);
  return settingAct(box, "job", { name }, started);
}
