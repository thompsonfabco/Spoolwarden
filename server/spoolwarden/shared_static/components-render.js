// Spoolwarden shared components: status, buttons, tooltips, results, toasts, menus, swatches, progress, banners, states, appearance, copy.
import {
  ANNOUNCE_DELAY_MS,
  APPEAR,
  BANNER_ICON,
  COPY_RESET_MS,
  KIND_SHAPE,
  LOADING_SLOW_MS,
  LOADING_TIMEOUT_MS,
  MENU_TYPEAHEAD_MS,
  THEMES,
  TOAST_DURATION_MS,
  TOAST_LONG_DURATION_MS,
  TOAST_MIN_REMAINING_MS,
  TOOLTIP_HIDE_DELAY_MS,
  TOOLTIP_SHOW_DELAY_MS,
  WORDS,
} from "./constants.js";
import {
  $,
  $$,
  AH,
  E,
  attr,
  clamp01,
  doc,
  focusTitle,
  h,
  hm,
  icon,
  on,
  pad,
  phone,
  renumber,
  root,
  sec,
  shape,
  store,
  t,
  uid,
  up,
} from "./components-core.js";
import { openModal, sheet } from "./components-modal.js";

// ----- status badge (7.1), confidence mark (7.2), spinner (8.1) -----
export function status(word, o = {}) {
  const [id, kind, key] = WORDS[word];
  return E("span", `status status--${kind}${o.small ? " status--s" : ""}${o.cls ? " " + o.cls : ""}`, shape(id),
    o.prefix ? E("span", "sr", t("status_prefix")) : null, o.text || t(key), o.count != null ? " " + o.count : null);
}

export const spinner = (alone) => (alone
  ? h("span", { class: "spinner spinner--alone", role: "status" }, E("span", "sr", t("common_working")))
  : h("span", { class: "spinner", ...AH }));

// ----- tooltip (4.3): inside an icon button (aria-hidden), else after its target -----
export function tooltip(target, text) {
  const tip = h("span", { class: "tooltip", role: "tooltip", id: uid("tip"), hidden: true, text });
  let node = target, timer = 0;
  if (target.tagName === "BUTTON") { attr(tip, "aria-hidden", "true"); target.append(tip); }
  else { node = E("span", "tip", target, tip); attr(target, "aria-describedby", tip.id); }
  const show = () => {
    clearTimeout(timer); tip.hidden = false;
    tip.dataset.place = target.getBoundingClientRect().top < tip.offsetHeight + 16 ? "below" : "above";
  };
  const hide = () => { clearTimeout(timer); tip.hidden = true; };
  const later = (fn, ms) => () => { clearTimeout(timer); timer = setTimeout(fn, ms); };
  on(target, "mouseenter", later(show, TOOLTIP_SHOW_DELAY_MS));
  on(target, "mouseleave", later(hide, TOOLTIP_HIDE_DELAY_MS));
  on(tip, "mouseenter", () => clearTimeout(timer)); on(tip, "mouseleave", hide);
  on(target, "focus", () => { if (target.matches(":focus-visible")) show(); });
  on(target, "blur", hide); on(target, "click", hide);
  on(target, "keydown", (e) => { if (e.key === "Escape" && !tip.hidden) { hide(); e.stopPropagation(); } });
  return node;
}

// ----- buttons (4.1) -----
export const btn = (label, o = {}) => h("button", { class: "btn" + (o.cls ? " " + o.cls : ""), type: o.type || "button",
  "aria-label": o.name, data: { action: o.action }, on: o.run ? { click: o.run } : null }, o.icon ? icon(o.icon, "icon--s") : null, label);

export function iconBtn(name, label, o = {}) {
  const b = h("button", { class: "btn btn--ghost btn--icon" + (o.cls ? " " + o.cls : ""), type: "button", "aria-label": label,
    data: { action: o.action }, on: o.run ? { click: o.run } : null }, icon(name));
  tooltip(b, label);
  return b;
}

export function busy(b, label) {
  if (b.getAttribute("aria-busy") === "true") return false;
  b.style.setProperty("--btn-min", b.offsetWidth + "px");
  b._kept = { kids: [...b.childNodes], name: b.getAttribute("aria-label"), was: b.getAttribute("aria-disabled") };
  attr(b, "aria-busy", "true"); attr(b, "aria-disabled", "true");
  if (b._kept.name) attr(b, "aria-label", label);
  b.replaceChildren(spinner(), label);
  return true;
}

export function idle(b) {
  const k = b._kept;
  if (!k) return;
  b.replaceChildren(...k.kids); b._kept = null;
  attr(b, "aria-busy", null); attr(b, "aria-disabled", k.was); attr(b, "aria-label", k.name);
  b.style.removeProperty("--btn-min");
}

export function disable(b, reason) {
  let r = b._reason;
  const ids = (b.getAttribute("aria-describedby") || "").split(" ").filter((x) => x && (!r || x !== r.id));
  if (reason == null) {
    attr(b, "aria-disabled", null); attr(b, "aria-describedby", ids.join(" ") || null);
    if (r) r.remove();
    b._reason = null;
    return;
  }
  if (!r) { r = b._reason = h("span", { class: "btn__reason", id: uid("why") }); b.after(r); }
  r.textContent = reason;
  attr(b, "aria-disabled", "true"); attr(b, "aria-describedby", ids.concat(r.id).join(" "));
}

on(doc, "click", (e) => {
  const b = up(e, '[aria-disabled="true"]');
  if (b && b.matches("button, a, [role^=menuitem]")) { e.preventDefault(); e.stopImmediatePropagation(); if (b._refused) b._refused(); }
  else if (b && b.matches("select, input[type=checkbox], input[type=radio]")) { e.preventDefault(); e.stopImmediatePropagation(); }
}, true);

on(doc, "keydown", (e) => {
  const c = up(e, 'select[aria-disabled="true"], input[type=checkbox][aria-disabled="true"], input[type=radio][aria-disabled="true"]');
  if (c && e.key !== "Tab" && e.key !== "Escape") { e.preventDefault(); e.stopImmediatePropagation(); }
}, true);

// ----- the inline result (8.6) -----
const pending = new WeakMap();
export function result(el, kind, content, o = {}) {
  clearTimeout(pending.get(el));
  el.replaceChildren();
  const row = el.closest(".coll__row--result");
  if (row) renumber(row, !kind);
  if (!kind) { attr(el, "data-state", null); return el; }
  el.dataset.state = kind;
  const d = new Date(), kids = [kind === "run" ? spinner() : shape(KIND_SHAPE[kind] || "s-hollow"), E("span", "result__text", content)];
  if (o.bar != null) kids.push(progress({ value: o.bar, valuetext: o.barText, name: o.barText }));
  if (kind !== "run") {
    const tm = h("time", { class: "result__time muted", tabindex: "0", datetime: d.toISOString() }, " · " + hm(d));
    kids.push(tooltip(tm, `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm(d)}`));
  }
  if (o.action) kids.push(btn(o.action.label, { name: o.action.name, run: o.action.run }));
  pending.set(el, setTimeout(() => el.append(...kids), ANNOUNCE_DELAY_MS));
  return el;
}

on(window, "hashchange", (e) => {
  if (sec(e.oldURL) !== sec(e.newURL)) for (const r of $$(".result[data-state]")) result(r, null);
});

// A modal dialog makes the rest of the page inert, so a toast shown over one lives inside it (and goes back to the page when it closes).
export const toastHome = () => [...doc.querySelectorAll("dialog[open]")].filter((d) => d.matches(":modal")).pop() || doc.body;

// ----- the toast (8.7): toast(text, kind, {action: {label, name, run}}) -----
export function toast(text, kind = "ok", o = {}) {
  let box = $(".toasts"), timer = 0, left = o.action || kind === "bad" ? TOAST_LONG_DURATION_MS : TOAST_DURATION_MS, started = 0;
  const home = toastHome();
  if (!box) home.append(box = h("div", { class: "toasts", "aria-live": "polite" }));
  else if (box.parentElement !== home) home.append(box);
  const close = () => { clearTimeout(timer); el.remove(); };
  const el = h("div", { class: "toast", data: { state: kind } }, shape(KIND_SHAPE[kind] || "s-filled"), E("span", "toast__text", text));
  el._close = close;
  if (o.action) el.append(btn(o.action.label, { name: o.action.name, run: () => { o.action.run(); close(); } }));
  el.append(h("button", { class: "btn btn--icon btn--ghost", type: "button", "aria-label": t("common_close"), on: { click: close } }, icon("close")));
  const start = () => { clearTimeout(timer); started = Date.now(); timer = setTimeout(close, left); };
  const pause = () => { if (timer) left = Math.max(TOAST_MIN_REMAINING_MS, left - (Date.now() - started)); clearTimeout(timer); timer = 0; };
  const resume = (e) => { if (!el.matches(":hover") && !el.contains(e.type === "focusout" ? e.relatedTarget : doc.activeElement)) start(); };
  for (const [ev, fn] of [["mouseenter", pause], ["mouseleave", resume], ["focusin", pause], ["focusout", resume]]) on(el, ev, fn);
  box.prepend(el);
  while (box.children.length > 3) {
    const old = box.lastElementChild;
    if (old._close) old._close(); else old.remove();
  }
  start();
  return el;
}

// ----- appearance control and theme picker (3.3, 3.4): a choice applies at once -----
const appearanceValue = () => { const v = root.getAttribute("data-theme"); return v === "light" || v === "dark" ? v : "system"; };
const paintMetas = () => { const surface = getComputedStyle(root).getPropertyValue("--surface").trim(); for (const m of $$('meta[name^="theme-"]')) m.content = surface; };

export function setAppearance(v) {
  attr(root, "data-theme", v === "system" ? null : v);
  const kept = v === "system" ? store.del("spoolwarden.appearance") : store.set("spoolwarden.appearance", v);
  paintMetas();
  for (const i of $$(".appearance .segmented__input")) i.checked = i.value === v;
  for (const b of $$(".appearance--menu")) {
    attr(b, "aria-label", t("appearance_name", { choice: t(APPEAR[v][1]) }));
    attr($("use", b), "href", "#i-" + APPEAR[v][0]);
  }
  return kept;
}
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", paintMetas);

export function setLook(look) {
  attr(root, "data-look", look);
  paintMetas();
  for (const i of $$(".theme-picker__input")) i.checked = i.value === look;
  return store.set("spoolwarden.look", look);
}

export function setLangCookie(code) {
  const secAttr = location.protocol === "https:" ? "; Secure" : "";
  const clean = code && code !== "auto" ? String(code) : "";
  const intakePath = "/intake";
  doc.cookie = `spoolwarden_lang=; path=${intakePath}; max-age=0; SameSite=Lax${secAttr}`;
  doc.cookie = clean
    ? `spoolwarden_lang=${encodeURIComponent(clean)}; path=/; max-age=31536000; SameSite=Lax${secAttr}`
    : `spoolwarden_lang=; path=/; max-age=0; SameSite=Lax${secAttr}`;
}

on(window, "storage", (e) => {
  if (e.key === "spoolwarden.appearance" || e.key === null) {
    const v = e.key === null ? store.get("spoolwarden.appearance") : e.newValue;
    setAppearance(v === "light" || v === "dark" ? v : "system");
  }
  if (e.key === "spoolwarden.look" || e.key === null) {
    const v = e.key === null ? store.get("spoolwarden.look") : e.newValue;
    setLook(THEMES.includes(v) ? v : "console");
  }
});

export function themePicker(o = {}) {
  const now = root.getAttribute("data-look") || "console", chosen = THEMES.includes(now) ? now : null;
  const fs = h("fieldset", { class: "theme-picker" }, h("legend", { class: o.legend ? "theme-picker__legend" : "sr" }, t("appearance_theme_title")));
  for (const look of THEMES) {
    const line = uid("look");
    fs.append(h("label", { class: "theme-picker__tile" },
      h("input", { class: "theme-picker__input", type: "radio", name: "look", value: look, checked: look === chosen, "aria-describedby": line }),
      h("span", { class: "theme-picker__preview", "data-look": look, "aria-hidden": "true" },
        h("span", { class: "theme-picker__bar" }), h("span", { class: "theme-picker__nav" }), h("span", { class: "theme-picker__rows" })),
      h("span", { class: "theme-picker__name" }, t(`theme_${look}_name`)),
      h("span", { class: "theme-picker__line", id: line }, t(`theme_${look}_line`)),
      icon("check", "icon--s theme-picker__check")));
  }
  return fs;
}

on(doc, "change", (e) => {
  const i = e.target, fs = up(e, ".appearance, .theme-picker");
  if (!fs) return;
  const look = fs.classList.contains("theme-picker"), kept = look ? setLook(i.value) : setAppearance(i.value);
  const res = fs.parentElement.querySelector(":scope > .result");
  if (res) result(res, kept ? "ok" : "warn", !kept ? t("appearance_storage_blocked") : look
    ? t("appearance_theme_saved", { name: $(".theme-picker__name", i.closest("label")).textContent }) : t("appearance_saved", { choice: t(APPEAR[i.value][1]) }));
});

export const appearanceMenu = (b) => menu(b, () => [{ heading: t("appearance_title") }, ...Object.entries(APPEAR).map(([v, [ic, key]]) =>
  ({ label: t(key), icon: ic, checked: appearanceValue() === v, run: () => setAppearance(v) }))], { label: t("appearance_title") });

// ----- overflow menu (4.2): menu(trigger, items | () => items, {label}) -----
function buildMenuItems(items, trigger, close) {
  return (typeof items === "function" ? items() : items).map((it) => (it.heading
    ? h("p", { class: "menu__heading", role: "presentation", text: it.heading }) : it.separator
      ? h("div", { class: "menu__separator", role: "separator" })
      : h("button", { class: "menu__item" + (it.danger ? " menu__item--danger" : ""), type: "button", tabindex: "-1",
        role: it.checked != null ? "menuitemradio" : "menuitem", "aria-checked": it.checked != null ? String(!!it.checked) : null,
        "aria-disabled": it.disabled ? "true" : null, data: { action: it.action },
        on: { click: () => { if (trigger.getAttribute("aria-disabled") === "true") { close(true); return; } if (!it.disabled) { close(true); if (it.run) it.run(); } } } },
      it.icon ? icon(it.icon, "icon--s") : null, E("span", "menu__label", it.label, it.reason ? E("span", "menu__desc", it.reason) : null),
      it.checked ? icon("check", "icon--s menu__check") : null)));
}

function menuKeyHandler(list, close, state) {
  return (e) => {
    const l = list(), i = l.indexOf(doc.activeElement), k = e.key;
    const to = { ArrowDown: (i + 1) % l.length, ArrowUp: (i - 1 + l.length) % l.length, Home: 0, End: l.length - 1 }[k];
    if (to != null) { e.preventDefault(); if (l[to]) l[to].focus(); }
    else if (k === "Escape") { e.preventDefault(); e.stopPropagation(); close(true); }
    else if (k === "Tab") close(false);
    else if (k.length === 1 && /\S/.test(k)) {
      state.typed = (Date.now() - state.typedAt < MENU_TYPEAHEAD_MS ? state.typed : "") + k.toLowerCase();
      state.typedAt = Date.now();
      const hit = l.slice(i + 1).concat(l.slice(0, i + 1)).find((b) => b.textContent.trim().toLowerCase().startsWith(state.typed));
      if (hit) hit.focus();
    }
  };
}

export function menu(trigger, items, o = {}) {
  const id = uid("menu"), state = { typed: "", typedAt: 0 };
  let pop = null;
  attr(trigger, "aria-haspopup", "menu"); attr(trigger, "aria-expanded", "false"); attr(trigger, "aria-controls", id);
  const list = () => $$(".menu__item", pop);
  const outside = (e) => { if (pop && !pop.contains(e.target) && !trigger.contains(e.target)) close(false); };
  function close(focus) {
    if (!pop) return;
    if (pop.tagName === "DIALOG") { pop._noReturn = !focus; pop.close(); return; }
    pop.remove(); pop = null;
    doc.removeEventListener("click", outside, true);
    attr(trigger, "aria-expanded", "false");
    if (focus) trigger.focus();
  }
  const onKey = menuKeyHandler(list, close, state);
  function open(at) {
    const kids = buildMenuItems(items, trigger, close), many = kids.filter((k) => k.classList.contains("menu__item")).length > 4;
    const box = h("div", { class: "menu" + (many && phone() ? " menu--sheet" : ""), id, role: "menu", "aria-label": o.label }, kids);
    on(box, "keydown", onKey);
    if (many && phone()) pop = openModal(sheet({ title: o.label, body: box, onClose: () => { attr(trigger, "aria-expanded", "false"); pop = null; } }), trigger);
    else {
      pop = box; trigger.parentElement.classList.add("menu-anchor"); trigger.after(pop);
      const r = trigger.getBoundingClientRect(), p = pop.getBoundingClientRect();
      if (r.bottom + p.height > innerHeight && r.top > p.height) pop.dataset.place = "above";
      if (r.right - p.width < 0) pop.dataset.align = "start";
      setTimeout(() => on(doc, "click", outside, true));
    }
    attr(trigger, "aria-expanded", "true");
    const l = list(), target = at === "last" ? l[l.length - 1] : l[0];
    if (target) target.focus();
  }
  new MutationObserver(() => { if (pop && trigger.getAttribute("aria-disabled") === "true") close(pop.contains(doc.activeElement)); })
    .observe(trigger, { attributes: true, attributeFilter: ["aria-disabled"] });
  on(trigger, "click", () => (pop ? close(true) : open("first")));
  on(trigger, "keydown", (e) => {
    if (trigger.getAttribute("aria-disabled") === "true") return;
    if ((e.key === "ArrowDown" || e.key === "ArrowUp") && !pop) { e.preventDefault(); open(e.key === "ArrowUp" ? "last" : "first"); }
  });
  return { open, close };
}

// ----- copy (6.3, 7.7): data-action="copy" buttons -----
export async function copy(text, res, source) {
  try {
    await navigator.clipboard.writeText(text);
    result(res, "ok", t("common_copied"));
    setTimeout(() => result(res, null), COPY_RESET_MS);
  } catch (e) {
    if (source) getSelection().selectAllChildren(source);
    result(res, "warn", t("common_copy_blocked"));
  }
}

on(doc, "click", (e) => {
  const b = up(e, '[data-action="copy"]');
  if (!b) return;
  const code = b.closest(".code"), src = code ? $(".code__text", code) : b.closest(".kv__value");
  const res = (code || b.parentElement).querySelector(".result");
  if (res) copy(b.dataset.copy != null ? b.dataset.copy : src.textContent, res, src);
});

// ----- swatch and spool ring (7.3, 7.4): checked colour as --swatch, amount as --level -----
const HEX6 = /^#[0-9A-Fa-f]{6}$/;
export function paint(el, hex, level) {
  const ok = HEX6.test(hex || "");
  if (ok) el.style.setProperty("--swatch", hex); else el.style.removeProperty("--swatch");
  if (level != null) el.style.setProperty("--level", String(clamp01(level)));
  return ok;
}

export function swatch(hex, o = {}) {
  const el = h("span", { class: "swatch" + (o.size ? " swatch--" + o.size : "") + (o.level != null ? " swatch--level" : ""), ...AH },
    o.level != null && !o.empty ? E("span", "swatch__fill") : null);
  if (o.empty) el.classList.add("swatch--empty");
  else if (!paint(el, hex, o.level)) el.classList.add("swatch--none");
  return el;
}

// ----- determinate bar (8.3) -----
export function progress(o = {}) {
  const lid = uid("pl"), role = !(o.decorative || o.indeterminate);
  const el = h("div", { class: "progress" + (o.indeterminate ? " progress--indeterminate" : ""), "aria-hidden": role ? null : "true",
    data: { state: o.failed ? "failed" : null } }, o.label ? h("p", { class: "progress__label", id: lid }, o.label) : null,
  h("div", { class: "progress__track", role: role ? "progressbar" : null, "aria-valuemin": role ? "0" : null, "aria-valuemax": role ? "100" : null,
    "aria-labelledby": o.label ? lid : null, "aria-label": o.label ? null : o.name }, E("span", "progress__fill")));
  setProgress(el, o.value || 0, o.valuetext);
  return el;
}

export function setProgress(el, v, text) {
  el.style.setProperty("--level", String(clamp01(v)));
  const tr = $(".progress__track", el);
  if (tr.getAttribute("role") !== "progressbar") return;
  attr(tr, "aria-valuenow", String(Math.round(clamp01(v) * 100)));
  attr(tr, "aria-valuetext", text || null);
}

// ----- banner, empty state, error state, loading skeleton (8.8, 10.1 to 10.3) -----
export function banner(o) {
  const key = o.dismiss ? "spoolwarden.dismissed." + o.dismiss : null, ver = String(o.version || 1);
  if (key && store.get(key) === ver) return null;
  const el = h("div", { class: `banner banner--${o.kind}` + (o.inline ? " banner--inline" : ""), role: o.late ? (o.kind === "bad" ? "alert" : "status") : null },
    icon(BANNER_ICON[o.kind]), E("p", "banner__text", o.title ? [E("b", null, o.title), " "] : null, o.text),
    o.actions ? E("div", "actions", o.actions) : null,
    key && !o.inline ? iconBtn("close", t("common_dismiss"), { action: "dismiss", run: () => { store.set(key, ver); el.remove(); focusTitle(); } }) : null);
  return el;
}

export const empty = (o) => E("div", "empty", h("span", { class: "empty__disc", ...AH }, o.shape ? shape(o.shape) : icon(o.icon || "info", "icon--l")),
  E("h" + (o.level || 2), "empty__title", o.title), o.text ? E("p", "empty__text", o.text) : null, o.actions ? E("div", "actions", o.actions) : null);

export function errorState(o) {
  const tb = o.onTry ? btn(t("common_try_again"), { cls: "btn--primary", action: "try-again" }) : null;
  if (tb) on(tb, "click", async () => { busy(tb, t("common_trying")); try { await o.onTry(); } finally { idle(tb); } });
  return h("div", { class: "error-state", role: o.alert ? "alert" : null }, h("span", { class: "error-state__disc", ...AH }, shape("s-octagon")),
    E("h" + (o.level || 2), "error-state__title", o.title), E("p", "error-state__text", o.text || t("common_hub_no_answer")), tb,
    o.details ? E("details", "error-state__details", E("summary", null, t("common_details")), E("pre", "mono", o.details)) : null);
}

export function loading(region, o = {}) {
  if (region._swCancelLoading) region._swCancelLoading();
  attr(region, "aria-busy", "true");
  const sk = E("div", "skeleton", E("span", "sr", t("common_loading_thing", { thing: o.thing || "" })),
    Array.from({ length: o.items || 5 }, () => h("div", { class: "skeleton__item", ...AH },
      E("span", "skeleton__line skeleton__line--title"), E("span", "skeleton__line"))));
  region.replaceChildren(sk);
  const slow = setTimeout(() => sk.append(E("p", "skeleton__slow", t("common_slow"), " ", o.onTry ? btn(t("common_try_again"), { run: o.onTry }) : null)), LOADING_SLOW_MS);
  const late = setTimeout(() => done(errorState({ title: o.title || t("common_timeout"), text: t("common_timeout"), onTry: o.onTry })), LOADING_TIMEOUT_MS);
  function cancel() { clearTimeout(slow); clearTimeout(late); if (region._swCancelLoading === cancel) region._swCancelLoading = null; }
  region._swCancelLoading = cancel;
  function done(...content) { cancel(); attr(region, "aria-busy", "false"); region.replaceChildren(...content); }
  return { done, cancel };
}
