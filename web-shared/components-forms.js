// Spoolwarden shared components: form fields, checkboxes, toggles, segmented controls, and form groups.
import { SEARCH_DEBOUNCE_MS } from "./constants.js";
import {
  $,
  $$,
  AH,
  E,
  attr,
  conf,
  doc,
  errText,
  guard,
  h,
  icon,
  on,
  sec,
  shape,
  t,
  uid,
  up,
} from "./components-core.js";
import { btn, busy, idle, result, spinner, status } from "./components-render.js";
import { ask, leaveAsk } from "./components-modal.js";

// ----- fields (5.1 to 5.10) -----
function createFieldControl(kind, id, o) {
  const control = kind === "select" ? h("select", null, (o.options || []).map((op) => h("option", { value: op.value, text: op.label })))
    : kind === "textarea" ? h("textarea", { rows: 3 }) : h("input", { type: kind === "secret" ? "password" : kind === "number" ? "text" : kind });
  Object.assign(control, { className: "field__control" + (o.mono ? " mono" : ""), id });
  if (o.name) control.name = o.name;
  const a = Object.assign(kind === "select" || kind === "file" ? {} : { autocomplete: "off" },
    o.optional || o.disabled || kind === "search" ? {} : { "aria-required": "true" },
    kind === "number" ? { inputmode: o.decimal ? "decimal" : "numeric" } : kind === "search" ? { inputmode: "search", enterkeyhint: "search" } : {}, o.attrs);
  for (const [k, v] of Object.entries(a)) control.setAttribute(k, v);
  if (o.accept) control.accept = o.accept;
  if (o.placeholder) control.placeholder = o.placeholder;
  if (o.value != null) control.value = o.value;
  if (o.max) control.maxLength = o.max;
  if (o.disabled) control.disabled = true;
  if (o.effect) control.dataset.effect = o.effect;
  return control;
}

function wireSecretField(box, control, id, labelText) {
  const show = h("button", { class: "btn btn--ghost field__action", type: "button", "aria-controls": id, "aria-pressed": "false" });
  const set = (showText) => {
    control.type = showText ? "text" : "password";
    attr(show, "aria-pressed", String(showText));
    show.textContent = t(showText ? "common_hide" : "common_show");
    attr(show, "aria-label", t(showText ? "common_hide_named" : "common_show_named", { name: labelText }));
  };
  set(false);
  on(show, "click", () => set(control.type === "password"));
  box.append(show);
  on(box, "focusout", (e) => { if (!box.contains(e.relatedTarget)) set(false); });
}

function wireSearchField(wrap, box, control, onSearch) {
  let timer = 0;
  const go = () => { clearTimeout(timer); onSearch(control.value.trim()); };
  on(control, "input", () => { clearTimeout(timer); if (control.value.trim().length >= 2 || !control.value) timer = setTimeout(go, SEARCH_DEBOUNCE_MS); });
  on(control, "keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); go(); } else if (e.key === "Escape" && control.value) { control.value = ""; go(); }
  });
  wrap._cancel = () => clearTimeout(timer);
  wrap._busy = (onBusy) => { const s = $(".spinner", box); if (onBusy && !s) box.append(spinner()); if (!onBusy && s) s.remove(); };
}

function wireFileField(box, control, hint) {
  box.classList.add("field__drop");
  on(control, "change", () => {
    const f = control.files[0], n = f ? f.size : 0;
    hint.textContent = f ? `${f.name} · ${n < 1048576 ? Math.max(1, Math.round(n / 1024)) + " KiB" : (n / 1048576).toFixed(1) + " MB"}` : t("common_no_file");
  });
  for (const ev of ["dragenter", "dragover", "dragleave", "drop"]) on(box, ev, () => attr(box, "data-state", /enter|over/.test(ev) ? "drag" : null));
}

export function field(o) {
  if (!o || !o.label) throw new Error("field(): a field needs a visible label");
  const kind = o.type || "text", id = o.id || uid("f");
  const control = createFieldControl(kind, id, o);
  const label = h("label", { class: "field__label", for: id }, o.label, o.optional ? [" ", E("span", "field__optional", t("common_optional"))] : null);
  const hint = o.hint != null || kind === "file" ? h("p", { class: "field__hint" + (kind === "file" ? " mono" : ""), id: id + "-hint" },
    o.hint != null ? o.hint : t("common_no_file")) : null;
  const unit = o.unit ? h("span", { class: "field__unit", id: id + "-unit", text: o.unit }) : null;
  const error = h("p", { class: "field__error", id: id + "-error", hidden: true });
  attr(control, "aria-describedby", [hint, unit, error].filter(Boolean).map((e) => e.id).join(" "));
  const mods = { secret: " field--secret", number: " field--number", select: " field--select", file: " field--file" }[kind] || "";
  const wrap = h("div", { class: "field" + mods + (o.row ? " field--row" : "") + (o.short ? " field--short" : ""),
    role: kind === "search" ? "search" : null });
  let box = E("div", "field__box", control);
  if (kind === "secret") wireSecretField(box, control, id, o.label);
  else if (unit) box.append(unit);
  else if (kind === "select") box.append(icon("chevron", "icon--s field__chevron"));
  else if (kind === "file") wireFileField(box, control, hint);
  else if (kind !== "search") box = control;
  wrap.append(...[label, box, hint, error].filter(Boolean));
  Object.assign(wrap, { _control: control, _error: error, _hint: hint, _check: o.check ? () => o.check(control.value) : null });
  const recheck = (e) => { if (wrap._check && (e.type === "change" || wrap.dataset.state === "error")) fieldError(wrap, wrap._check() || null); };
  on(control, "input", recheck); on(control, "change", recheck);
  if (kind === "search" && o.onSearch) wireSearchField(wrap, box, control, o.onSearch);
  return wrap;
}

export function fieldError(f, text) {
  f._error.replaceChildren(...(text ? [shape("s-octagon"), E("span", null, text)] : []));
  f._error.hidden = !text;
  attr(f._control, "aria-invalid", text ? "true" : null);
  attr(f, "data-state", text ? "error" : null);
}

export function check(o) {
  const descId = o.desc ? uid("desc") : null;
  const input = h("input", { class: "check__input", type: "checkbox", name: o.name, checked: !!o.checked, disabled: !!o.disabled, "aria-describedby": descId });
  const el = E("label", "check", input, E("span", "check__label" + (o.sr ? " sr" : ""), o.label), o.desc ? h("span", { class: "check__desc", id: descId, text: o.desc }) : null);
  el._control = input;
  return el;
}

export function toggle(o) {
  const hintId = uid("hint");
  const input = h("input", { class: "toggle__input", type: "checkbox", role: "switch", checked: !!o.checked, disabled: !!o.disabled,
    "aria-describedby": o.hint ? hintId : null });
  const word = h("span", { class: "toggle__word", ...AH });
  const badge = o.security ? status("needs_look", { small: true, cls: "toggle__badge" }) : null;
  const res = h("p", { class: "result", role: "status" });
  const el = E("div", "toggle" + (o.security ? " toggle--security" : ""), o.heading ? E("h3", "toggle__heading", o.heading) : null,
    E("label", "toggle__row", input, E("span", "toggle__label", o.label), word, badge),
    o.hint ? h("p", { class: "toggle__hint", id: hintId, text: o.hint }) : null, res);
  const paint = () => { word.textContent = t(input.checked ? "status_on" : "status_off"); if (badge) badge.hidden = input.checked; };
  input._paint = paint;
  paint();
  on(input, "click", (e) => { if (input.getAttribute("aria-busy") === "true") e.preventDefault(); });
  on(input, "change", async () => {
    const isOn = input.checked, back = () => { input.checked = !isOn; paint(); };
    paint();
    if (!o.apply) return;
    const c = o.confirm && o.confirm(isOn);
    if (c && !(await ask(Object.assign({ opener: input }, c)))) return back();
    guard(o.label, async () => {
      attr(input, "aria-busy", "true");
      result(res, "run", t("common_saving"));
      try { result(res, "ok", await o.apply(isOn)); }
      catch (err) { if (err && err.locked) throw err; back(); result(res, "bad", errText(err, t("field_toggle_error"))); }
      finally { attr(input, "aria-busy", null); }
    }, back);
  });
  Object.assign(el, { _control: input, _result: res });
  return el;
}

export function segmented(o) {
  const name = o.name || uid("seg");
  const fs = E("fieldset", "segmented" + (o.wide ? " segmented--wide" : "") + (o.cls ? " " + o.cls : ""),
    E("legend", o.legendSr ? "sr" : "field__label", o.legend));
  let was = o.value;
  for (const op of o.options) {
    const id = uid("opt");
    const input = h("input", { class: "segmented__input", type: "radio", name, id, value: op.value, checked: op.value === o.value, disabled: !!op.disabled });
    const label = h("label", { class: "segmented__option", for: id }, op.icon ? icon(op.icon, "icon--s") : null,
      op.label, op.count != null ? [" ", E("span", "mono", op.count)] : null);
    fs.append(input, label);
    if (o.apply) on(input, "change", () => {
      const back = () => { for (const i of $$("input", fs)) i.checked = i.value === was; };
      const run = async () => {
        const ic = $(".icon", label), sp = spinner();
        attr(input, "aria-busy", "true");
        if (ic) ic.replaceWith(sp); else label.prepend(sp);
        try { await o.apply(input.value); was = input.value; }
        catch (err) { if (err && err.locked && o.write && conf.lock) throw err; back(); if (o.result) result(o.result, "bad", errText(err, t("field_toggle_error"))); }
        finally { attr(input, "aria-busy", null); sp.replaceWith(...(ic ? [ic] : [])); }
      };
      if (o.write) guard(o.legend, run, back); else run();
    });
  }
  return fs;
}

// ----- form group and the saving model (5.11) -----
const groups = new Set();

function readControls(controls) {
  const v = {};
  for (const e of controls()) {
    if (e.type !== "radio") v[e.name] = e.type === "checkbox" ? e.checked : e.value;
    else if (e.checked || !(e.name in v)) v[e.name] = e.checked ? e.value : null;
  }
  return v;
}

function writeControls(controls, vals) {
  for (const e of controls()) if (e.name in vals) {
    if (e.type === "radio") e.checked = e.value === vals[e.name];
    else if (e.type === "checkbox") { e.checked = !!vals[e.name]; if (e._paint) e._paint(); }
    else e.value = vals[e.name];
  }
}

async function sendFormKeys(form, o, io, keys) {
  const { controls, read, snap, labelOf, effect, save, res, paint } = io;
  const order = ["", "applies", "restarts"].flatMap((fx) => keys.filter((k) => effect(k) === fx));
  const cur = read(), saved = [], names = (ks) => ks.map(labelOf).join(", ");
  let failed = null, restarted = false, unknown = "", later = null;
  const ro = (onRo) => {
    for (const e of controls()) {
      if (e.matches("select, [type=checkbox], [type=radio]")) attr(e, "aria-disabled", onRo ? "true" : null);
      else e.readOnly = onRo;
    }
  };
  busy(save, t("common_saving"));
  ro(true);
  try {
    for (const k of order) {
      let reply;
      try { reply = await o.send(k, cur[k]); }
      catch (err) {
        if (err && err.locked) throw err;
        failed = err || {};
        const f = err && err.field && form.elements[err.field];
        if (f && f.closest) fieldError(f.closest(".field"), err.text(""));
        break;
      }
      saved.push(k); snap[k] = cur[k];
      if (reply && reply.restarts) {
        restarted = true;
        result(res, "run", saved.length < order.length ? t("form_saved_partial", { done: saved.length, total: order.length, name: labelOf(k) })
          : t("form_saved_restarts"));
        if (conf.waitHub) await conf.waitHub();
      } else if (reply && reply.applies) {
        result(res, "run", t("common_saved_applying"));
        const end = conf.waitJob && await conf.waitJob(reply.job_run);
        if (end && end.state === "failed") { failed = {}; break; }
        if (end && end.state === "unknown") { unknown = end.text; later = end.later; break; }
      }
    }
  } finally { idle(save); ro(false); paint(); }
  const rest = order.filter((k) => !saved.includes(k));
  if (unknown) result(res, "warn", rest.length ? `${unknown} ${t("form_saved_not_saved", { saved: names(saved), not_saved: names(rest) })}` : unknown);
  else if (!failed) result(res, "ok", restarted ? t("restart_saved") : t("form_saved_fields", { fields: names(saved) }));
  else tellFailed();
  // the job that gave no result ended after all: its real end takes the place of that message, unless something newer is said there
  const told = res.firstChild;
  if (unknown && later) later.then((end) => {
    if (res.firstChild !== told || end.state === "unknown") return;
    if (end.state === "failed") { failed = {}; tellFailed(); } else if (!rest.length) result(res, "ok", t("form_saved_fields", { fields: names(saved) }));
    else result(res, "warn", t("form_saved_not_saved", { saved: names(saved), not_saved: names(rest) }));
  });
  function tellFailed() {
    result(res, "bad", saved.length ? t("form_saved_not_saved", { saved: names(saved), not_saved: names(rest) })
      : errText(failed, t("common_hub_no_answer")));
  }
  if (o.onSaved) o.onSaved(saved);
}

export function formGroup(form, o = {}) {
  const foot = $(".group__foot", form), res = $(".result", foot), save = $('[type="submit"]', form);
  let undo = $('[data-action="undo-changes"]', foot), mark = $(".group__dirty", foot);
  if (!undo) save.before(undo = btn(t("common_undo_changes"), { cls: "btn--ghost", action: "undo-changes" }));
  if (!mark) res.before(mark = status("needs_look", { cls: "group__dirty", text: t("common_unsaved_changes") }));
  const controls = () => [...form.elements].filter((e) => e.name && !/^(submit|button|file)$/.test(e.type));
  const find = (k) => controls().find((c) => c.name === k);
  const read = () => readControls(controls), snap = read();
  const changed = () => { const cur = read(); return Object.keys(cur).filter((k) => cur[k] !== snap[k]); };
  const labelOf = (k) => {
    const e = find(k), l = e && (e.type === "radio" ? $("legend", e.closest("fieldset")) : e.labels[0]);
    return l ? ($(".check__label, .toggle__label", l) || l).firstChild.textContent.trim() : k;
  };
  const effect = (k) => (find(k) && find(k).dataset.effect) || "";
  const g = { form, changed, dirty: () => changed().length > 0 };
  const paint = () => {
    const dirty = g.dirty();
    attr(form, "data-state", dirty ? "dirty" : form.dataset.state === "dirty" ? null : form.dataset.state);
    undo.hidden = mark.hidden = !dirty;
    form.dispatchEvent(new CustomEvent("sw:dirty", { bubbles: true, detail: dirty }));
  };
  g.reset = () => { writeControls(controls, snap); for (const f of $$(".field", form)) fieldError(f, null); paint(); };
  on(form, "input", paint);
  on(form, "change", paint);
  on(undo, "click", () => { g.reset(); result(res, null); });
  on(form, "submit", (e) => { e.preventDefault(); g.save(); });
  const io = { controls, read, snap, labelOf, effect, save, res, paint };
  g.save = () => {
    if (save.getAttribute("aria-busy") === "true") return Promise.resolve();
    // `o.resend` names the keys that a save without a change sends all the same: for work that only another save finishes.
    const now = changed(), keys = now.length || !o.resend ? now : o.resend(), fields = $$(".field", form), old = $(".group__summary", form);
    if (!keys.length) return Promise.resolve(result(res, "neutral", t("common_nothing_changed")));
    const bad = fields.filter((f) => { const err = f._check && f._check(); fieldError(f, err || null); return !!err; });
    if (old) old.remove();
    if (bad.length) {
      if (fields.length > 6 && bad.length > 1) $(".group__body", form).prepend(h("div", { class: "group__summary", role: "alert" },
        h("p", { text: t("field_error_summary", { count: bad.length }) }), h("ul", null, bad.map((f) => h("li", null,
          h("a", { href: "#" + f._control.id, text: $(".field__label", f).firstChild.textContent,
            on: { click: (e) => { e.preventDefault(); f._control.focus(); } } }))))));
      bad[0]._control.focus();
      return Promise.resolve();
    }
    return guard(o.title || labelOf(keys[0]), () => sendFormKeys(form, o, io, keys));
  };
  undo.hidden = mark.hidden = true;
  groups.add(g);
  return g;
}

export const dirtyGroups = () => [...groups].filter((g) => g.form.isConnected && g.dirty());
export const leaveText = (list = dirtyGroups()) => list.map((g, i) => t(i ? "form_leave_next" : "form_leave_first",
  { count: g.changed().length, group: $(".group__title", g.form).textContent })).join(", ");
const leave = (to) => leaveAsk(leaveText()).then((ok) => { if (ok) { for (const g of dirtyGroups()) g.reset(); location.hash = to; } });

on(doc, "click", (e) => {
  const a = up(e, 'a[href^="#"]');
  if (!a || !a.hash || a.closest(".subnav, .group__summary") || sec(a.href) === sec(location.href) || !dirtyGroups().length) return;
  e.preventDefault();
  leave(a.hash);
}, true);

on(window, "hashchange", (e) => {
  if (sec(e.oldURL) === sec(e.newURL) || !dirtyGroups().length) return;
  e.stopImmediatePropagation();
  history.pushState(null, "", e.oldURL);
  leave(new URL(e.newURL).hash);
}, true);

on(window, "beforeunload", (e) => { if (dirtyGroups().length) { e.preventDefault(); e.returnValue = ""; } });
