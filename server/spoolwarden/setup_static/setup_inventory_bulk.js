import { api, hubText, needCode, theCode } from "./setup_core.js";

export function openInventoryBulk(opener, ids, authority, refresh, names = new Map()) {
  const { h, t, btn, field, uid, modal, openModal } = globalThis.SW;
  const title = uid("bulk"), list = h("ul", { class: "bulk" }), feedback = h("p", { role: "status" });
  const operation = field({ label: t("bulk_operation"), type: "select", options:
    ["move", "empty", "tag"].map(value => ({ value, label: t("bulk_" + value) })) });
  const location = field({ label: t("common_field_location") });
  const rows = new Map(ids.map(id => [id, { id, status: "pending" }]));
  const finished = r => ["confirmed", "current"].includes(r.status);
  let busy = false, touched = false;
  const describe = facts => Object.entries(facts || {}).map(([key, value]) => t("bulk_fact_" + key) + " " + (value ?? t("common_unknown"))).join(" · ");
  function render() {
    const op = operation._control.value;
    location.hidden = op !== "move";
    list.replaceChildren(...[...rows.values()].map(row => {
      const preview = btn(t(op === "tag" ? "bulk_scan" : "bulk_preview"), { run: () => submit([row], false) });
      preview.disabled = busy || finished(row);
      const confirm = btn(t("bulk_confirm"), { run: () => submit([row], true) });
      confirm.disabled = busy || row.status !== "eligible";
      const name = names.get(row.id);
      return h("li", { class: "bulk__row" }, h("strong", {}, "#" + row.id + (name ? " · " + name : "") + " · " + t("bulk_" + row.status)),
        row.before ? h("p", {}, describe(row.before) + " → " + describe(row.after)) : null,
        h("span", { class: "bulk__actions" }, preview, confirm));
    }));
    operation._control.disabled = location._control.disabled = busy || [...rows.values()].some(finished);
    all.hidden = apply.hidden = op === "tag";
    all.disabled = busy || ![...rows.values()].some(r => !finished(r));
    apply.disabled = busy || ![...rows.values()].some(r => r.status === "eligible");
  }
  async function submit(items, applyChanges) {
    if (busy || !items.length) return;
    busy = true; render();
    try {
      await needCode(async () => {
        const res = await api("spools/bulk/" + (applyChanges ? "apply" : "preview"), {
          authority, operation: operation._control.value, code: theCode(),
          items: items.map(r => ({ ...r, location: location._control.value })) });
        res.items.forEach(r => rows.set(r.id, r));
        if (applyChanges) touched = true;
        feedback.textContent = t("bulk_outcomes");
      });
    } catch (err) { feedback.textContent = hubText(err.message); }
    finally { busy = false; render(); }
  }
  const all = btn(t("bulk_preview_remaining"), { run: () => submit([...rows.values()].filter(r => !finished(r)), false) });
  const apply = btn(t("bulk_apply_ready"), { run: () => submit([...rows.values()].filter(r => r.status === "eligible"), true) });
  const reset = () => { ids.forEach(id => rows.set(id, { id, status: "pending" })); render(); };
  operation._control.addEventListener("change", reset);
  location._control.oninput = reset;
  const dlg = h("dialog", { class: "dialog dialog--wide", "aria-labelledby": title },
    h("div", { class: "dialog__head" }, h("h2", { id: title, class: "dialog__title" }, t("bulk_title"))),
    h("div", { class: "dialog__body" }, h("p", {}, t("bulk_help")), operation, location, feedback, all, apply, list),
    h("div", { class: "dialog__foot" }, btn(t("common_close"), { run: () => dlg.close() })));
  modal(dlg, { temp: true, onClose: () => { if (touched) refresh(); } });
  render(); openModal(dlg, opener);
}
