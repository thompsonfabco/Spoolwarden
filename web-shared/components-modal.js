// Spoolwarden shared components: dialogs, confirmation prompts, and sheets.
import {
  AH,
  E,
  attr,
  conf,
  doc,
  errText,
  guard,
  h,
  on,
  returnFocus,
  t,
  uid,
} from "./components-core.js";
import { btn, busy, disable, iconBtn, idle, result, toastHome } from "./components-render.js";
import { field, fieldError } from "./components-forms.js";

// ----- dialogs and sheets (9.1, 9.2) -----
export function openModal(dlg, opener) {
  if (!dlg.isConnected) doc.body.append(dlg);
  dlg._opener = opener || doc.activeElement;
  if (!dlg.open) dlg.showModal();
  const toasts = doc.querySelector(".toasts");
  if (toasts) {
    dlg.append(toasts);
    on(dlg, "close", () => { if (toasts.parentElement === dlg) toastHome().append(toasts); }, { once: true });
  }
  return dlg;
}

export function modal(dlg, o = {}) {
  on(dlg, "close", () => {
    if (!dlg._noReturn) returnFocus(dlg._opener);
    dlg._noReturn = false;
    if (o.temp) dlg.remove();
    if (o.onClose) o.onClose();
  });
  if (o.scrim) on(dlg, "click", (e) => { if (e.target === dlg && !dlg._busy) quit(dlg); });
  return dlg;
}

const quit = (dlg) => { if (dlg.dispatchEvent(new Event("cancel", { cancelable: true }))) dlg.close(); };

function buildAskDialog(o) {
  const id = uid("dlg"), danger = o.kind === "destructive" || o.kind === "typed", fields = (o.fields || []).slice();
  const typed = t("common_type_word", { word: o.word });
  const word = o.kind === "typed" ? field({ label: typed, attrs: { autocapitalize: "off", spellcheck: "false" } }) : null;
  if (word) fields.push(word);
  const text = o.text != null ? h("p", { class: "dialog__text", id: id + "-text" }, o.text) : null;
  const res = h("p", { class: "result result--block dialog__result", role: "status" });
  const cancel = o.kind === "info" ? null : btn(o.cancel || t("common_cancel"), { action: "cancel", run: () => quit(dlg) });
  const go = btn(o.confirm || t("common_close"), { type: "submit", action: "confirm",
    cls: o.style != null ? o.style : danger ? "btn--danger btn--solid" : "btn--primary" });
  const x = iconBtn("close", t("common_close"), { action: "cancel", run: () => quit(dlg) });
  const form = h("form", { class: "dialog__form", method: "dialog", novalidate: true },
    E("div", "dialog__head", h("h2", { class: "dialog__title", id: id + "-title", text: o.title }), x),
    E("div", "dialog__body", text, o.body, fields, o.after, res), E("div", "dialog__foot", o.extra, cancel, go));
  const dlg = h("dialog", { class: "dialog" + (o.wide ? " dialog--wide" : ""), role: danger ? "alertdialog" : null,
    "aria-labelledby": id + "-title", "aria-describedby": text ? id + "-text" : null }, form);
  return { dlg, form, fields, word, typed, res, cancel, go };
}

function submitAsk(o, ui, setAnswer) {
  const { dlg, fields, word, res, go } = ui;
  const values = () => fields.map((f) => f._control.value);
  const wrong = () => word && word._control.value.trim() !== o.word;
  const ro = (onRo) => {
    for (const f of fields) {
      const c = f._control;
      if (c.matches("select, [type=checkbox], [type=radio]")) attr(c, "aria-disabled", onRo ? "true" : null);
      else c.readOnly = onRo;
    }
  };
  return (e) => {
    e.preventDefault();
    if (dlg._busy) return;
    if (wrong()) return go._refused();
    const bad = fields.filter((f) => { const err = f._check && f._check(); fieldError(f, err || null); return !!err; });
    if (bad.length) return bad[0]._control.focus();
    if (!o.run) { setAnswer(o.kind === "entry" ? values() : true); return dlg.close(); }
    const run = async () => {
      dlg._busy = true; busy(go, o.busy || t("common_working")); ro(true); result(res, null);
      try {
        const r = await o.run(values(), { result: res, dialog: dlg });
        if (r !== false) { setAnswer(r === undefined ? true : r); dlg._busy = false; dlg.close(); }
      } catch (err) {
        if (err && err.locked && o.write && conf.lock) throw err;
        result(res, "bad", errText(err, o.failed || t("common_hub_no_answer")));
      } finally { dlg._busy = false; idle(go); ro(false); }
    };
    if (o.write) guard(o.title, run); else run();
  };
}

export function ask(o) {
  return new Promise((resolve) => {
    let answer = null;
    const ui = buildAskDialog(o);
    const { dlg, form, fields, word, typed, res, cancel, go } = ui;
    const kept = () => fields.filter((f) => f !== word).map((f) => f._control.value).join("\n"), first = kept();
    const sync = () => disable(go, word && word._control.value.trim() !== o.word ? typed : null);
    if (word) { go._refused = () => word._control.focus(); on(word._control, "input", sync); sync(); }
    on(dlg, "cancel", (e) => {
      if (dlg._busy) { result(res, "warn", t("common_busy_wait")); return e.preventDefault(); }
      if (!(o.kind === "entry" && fields.length < 2) && kept() !== first) {
        e.preventDefault();
        leaveAsk(o.title).then((leave) => { if (leave) dlg.close(); });
      }
    });
    on(form, "submit", submitAsk(o, ui, (v) => { answer = v; }));
    modal(dlg, { temp: true, onClose: () => resolve(answer) });
    (o.open || openModal)(dlg, o.opener);
    const f1 = word || fields[0];
    if (f1 && (o.kind === "entry" || o.kind === "typed")) { f1._control.focus(); if (f1._control.select) f1._control.select(); }
    else (o.kind === "destructive" ? cancel : go).focus();
  });
}

export const leaveAsk = (changes) => ask({
  kind: "destructive",
  title: t("common_leave_title"),
  text: t("form_leave_body", { changes }),
  confirm: t("common_leave_without_saving"),
  cancel: t("common_stay"),
});

export function sheet(o) {
  const id = uid("sheet");
  const dlg = h("dialog", { class: "sheet" + (o.cls ? " " + o.cls : ""), "aria-labelledby": id },
    h("div", { class: "sheet__handle", ...AH }),
    E("div", "sheet__head", h("h2", { class: "sheet__title", id, text: o.title }),
      iconBtn("close", t("common_close"), { action: "close", run: () => quit(dlg) })),
    h(o.bodyTag || "div", { class: "sheet__body", "aria-label": o.bodyLabel }, o.body), o.foot ? E("div", "sheet__foot", o.foot) : null);
  return modal(dlg, { temp: true, scrim: true, onClose: o.onClose });
}
