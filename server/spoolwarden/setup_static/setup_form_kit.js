// Shared modal, form row, and save/dirty-state helpers for Hub sections.
import { h, api, needCode, theCode, say, working, gone, sentWith } from "./setup_core.js";

const SW = globalThis.SW;
let refreshFn = async () => {};

export function registerFormKitHooks({ refresh }) {
  if (refresh) refreshFn = refresh;
}

// A one-time secret (service account token, SCIM token, CSR) is held here until the person dismisses it, because the panel it
// belongs to is drawn again by the refresh that follows the save.
const heldSecrets = new Map();      // kind -> { head, note, text }

function paintSecret(out, kind) {
  const held = heldSecrets.get(kind);
  out.replaceChildren(...(held ? [held.head ? h("h3", { textContent: held.head }) : null, held.note ? h("p", { class: "muted", textContent: held.note }) : null,
    h("pre", { class: "code__text", tabindex: "0", textContent: held.text }), SW.btn(SW.t("common_dismiss"), { cls: "btn--ghost", run: () => dropSecret(kind) })] : []));
}

function dropSecret(kind) {
  heldSecrets.delete(kind);
  for (const out of document.querySelectorAll(`[data-secret="${kind}"]`)) paintSecret(out, kind);
}

export function secretSlot(kind) {
  const out = h("div", { "data-secret": kind });
  paintSecret(out, kind);
  return out;
}

export function holdSecret(kind, text, note, head) {
  heldSecrets.set(kind, { head, note, text });
  for (const out of document.querySelectorAll(`[data-secret="${kind}"]`)) paintSecret(out, kind);
}

// Drops every held secret: on lock, and on an Enterprise sign-out or a change of signed-in user (setup.js), so the next person on
// this tab never sees the previous person's token.
export function dropAllSecrets() {
  for (const kind of [...heldSecrets.keys()]) dropSecret(kind);
}

document.addEventListener("sw:lock", () => { if (SW.lock && SW.lock.state === "locked") dropAllSecrets(); });

// `applied` runs once the Hub has taken the change, before the region is read again
export async function change(box, path, body, done, clear, failed, applied) {
  let out = null;
  const sent = sentWith(document.activeElement);
  await needCode(async () => {
    working(box, SW.t("common_saving"));
    let r;
    try { r = await api(path, { ...body, code: theCode() }); } catch (e) {
      if (e.locked) { SW.result(box, null); throw e; }
      if (!(failed && await failed(e))) say(box, e.message, false);
      return;
    }
    for (const inp of clear || []) inp.value = "";
    if (applied) applied();
    await refreshFn(box, sent);
    box._said = null;
    if (done) done(r); else say(box, "Saved.", true);
    gone(box);
    out = r;
  });
  return out;
}

// (`path` may be a function, async too: the address is read when the request is sent, after any unlock; `box` may be a function: the
// message box is read after the save)
export async function asking(box, path, o, body = () => ({}), done) {
  const out = await SW.ask({ ...o, run: async (values, { result }) => {
    let r = null;
    await needCode(async () => {
      try { r = await api(typeof path === "function" ? await path() : path, { ...body(values), code: theCode() }); } catch (e) {
        if (e.locked) throw e;
        const at = (o.fields || []).find((f) => e.data && e.data.field && f._control.name === e.data.field);
        if (at) { SW.fieldError(at, e.message); at._control.focus(); } else SW.result(result, "bad", e.message);
      }
    });
    return r || false;
  } });
  if (!out) return null;
  if (typeof box === "function") box = box();             // the row was drawn again while the code was asked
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
