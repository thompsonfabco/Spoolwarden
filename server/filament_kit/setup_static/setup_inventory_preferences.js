import { api, hubText, needCode, theCode } from "./setup_core.js";

export function inventoryPreferences({ current, apply }) {
  const { h, t } = globalThis.SW;
  const content = h("div");
  const status = h("p", { role: "status" });
  const details = h("details", { class: "inventory-preferences" },
    h("summary", {}, t("inv_pref_title")), content, status);
  let data, generation = 0;
  const button = (label, run) => h("button", { class: "btn", type: "button", on: { click: run } }, label);

  async function refresh() {
    const mine = ++generation;
    try {
      const result = await api("spools/preferences");
      if (mine === generation) render(result);
    } catch (e) {
      if (mine === generation) {
        data = null;
        content.replaceChildren(button(t("common_try_again"), refresh));
        status.textContent = hubText(e.message);
      }
    }
  }

  function update(change) {
    if (!data) return;
    const { authority, revision } = data;
    needCode(async () => {
      const mine = ++generation;
      content.inert = true;
      try {
        const result = await api("spools/preferences", { ...change, authority, revision, code: theCode() });
        if (mine === generation) render(result);
      } catch (e) {
        if (e.locked) throw e;
        if (mine === generation) { await refresh(); status.textContent = hubText(e.message); }
      } finally { content.inert = false; }
    });
  }

  function render(result) {
    data = result;
    status.textContent = "";
    const byId = new Map(data.filaments.map(f => [f.id, f]));
    const title = f => [f.vendor, f.name, "#" + f.id].filter(Boolean).join(" ");
    const favorites = h("ul");
    for (const id of data.favorites) {
      const value = title(byId.get(id));
      favorites.append(h("li", {}, button(value, () => apply({ q: "", filter: "", filament_id: id,
        sort: "id_asc", authority: data.authority })), " ",
        button(t("inv_pref_remove", { name: value }), () => update({ action: "unfavorite", filament_id: id }))));
    }
    const pick = globalThis.SW.field({ type: "select", label: t("inv_pref_filament"),
      options: data.filaments.filter(f => !data.favorites.includes(f.id)).map(f => ({ value: String(f.id), label: title(f) })) });
    const favorite = button(t("inv_pref_add"), () => update({ action: "favorite", filament_id: Number(pick._control.value) }));
    favorite.disabled = !pick._control.options.length;
    const sort = globalThis.SW.field({ type: "select", label: t("inv_pref_sort"), value: current().sort || "id_asc",
      options: [{ value: "id_asc", label: t("inv_pref_ascending") }, { value: "id_desc", label: t("inv_pref_descending") }] });
    const name = globalThis.SW.field({ label: t("inv_pref_name"), max: 60 });
    const searches = h("ul");
    for (const [label, search] of Object.entries(data.searches)) {
      const run = button(label, () => apply({ ...search, authority: data.authority }));
      if (search.filament_id != null && !byId.has(search.filament_id)) {
        run.disabled = true;
        run.title = t("inv_pref_missing");
      }
      searches.append(h("li", {}, run, " ",
        button(t("inv_pref_remove", { name: label }), () => update({ action: "delete_search", name: label }))));
    }
    const save = button(t("inv_pref_save"), () => {
      const { q, filter, filament_id } = current();
      if (!name._control.value.trim()) { name._control.focus(); return; }
      update({ action: "save_search", name: name._control.value, query: { q, filter, filament_id, sort: sort._control.value } });
    });
    content.replaceChildren(h("h3", {}, t("inv_pref_favorites")), favorites, pick, " ", favorite,
      h("h3", {}, t("inv_pref_searches")), searches, name, " ", sort, " ", save,
      button(t("inv_pref_clear"), () => apply({ q: "", filter: "", sort: "id_asc", filament_id: null })));
  }
  details.addEventListener("toggle", () => { if (details.open) refresh(); });
  return details;
}
