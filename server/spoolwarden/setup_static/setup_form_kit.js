// Shared modal, form row, and save/dirty-state helpers for Hub sections.
import { h, api, needCode, theCode, say, working, gone, sentWith } from "./setup_core.js";

const SW = globalThis.SW;
let refreshFn = async () => {};

export function registerFormKitHooks({ refresh }) {
  if (refresh) refreshFn = refresh;
}

export async function change(box, path, body, done, clear) {
  let out = null;
  const sent = sentWith(document.activeElement);
  await needCode(async () => {
    working(box, SW.t("common_saving"));
    let r;
    try { r = await api(path, { ...body, code: theCode() }); } catch (e) {
      if (e.locked) { SW.result(box, null); throw e; }
      say(box, e.message, false);
      return;
    }
    for (const inp of clear || []) inp.value = "";
    await refreshFn(box, sent);
    box._said = null;
    if (done) done(r); else say(box, "Saved.", true);
    gone(box);
    out = r;
  });
  return out;
}

export async function asking(box, path, o, body = () => ({}), done) {
  const out = await SW.ask({ ...o, run: async (values, { result }) => {
    let r = null;
    await needCode(async () => {
      try { r = await api(path, { ...body(values), code: theCode() }); } catch (e) {
        if (e.locked) throw e;
        const at = (o.fields || []).find((f) => e.data && e.data.field && f._control.name === e.data.field);
        if (at) { SW.fieldError(at, e.message); at._control.focus(); } else SW.result(result, "bad", e.message);
      }
    });
    return r || false;
  } });
  if (!out) return null;
  await refreshFn(box);
  box._said = null;
  if (done) done(out); else say(box, "Saved.", true);
  gone(box);
  return out;
}

export const destroy = (title, text, confirm, vars) => ({
  kind: "destructive",
  title: SW.t(title, vars),
  text: SW.t(text, vars),
  confirm: SW.t(confirm),
});

export const entryField = (o, error) => SW.field({
  ...o,
  check: (v) => (v.trim() ? null : SW.t(error)),
});

export const kvRow = (k, ...v) => h("div", { class: "kv__row" }, h("dt", { class: "kv__key" }, k), h("dd", { class: "kv__value" }, ...v));

export const formRow = (label, control, note) => h("div", { class: "row" },
  label ? h("label", { class: "row__label" }, label) : null,
  control,
  note ? h("p", { class: "muted" }, note) : null);

export const isDirtyForm = (root) => !!(root && root.querySelector('form[data-state="dirty"]'));

export function markDirtyState(form, dirty) {
  if (dirty) form.dataset.state = "dirty";
  else delete form.dataset.state;
  form.dispatchEvent(new CustomEvent("sw:dirty", { bubbles: true }));
}

export const saveAction = (box, path, body, done, clear) => change(box, path, body, done, clear);
