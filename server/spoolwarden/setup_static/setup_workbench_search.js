import { api, hubText } from "./setup_core.js";

export function workbenchSearch() {
  const { h, t, field, btn } = globalThis.SW;
  const input = field({ type: "search", label: t("workbench_search"), max: 100 });
  const list = h("ul", {}), status = h("p", { role: "status" });
  let version = 0, timer = null;
  async function search() {
    const request = ++version, query = input._control.value.trim();
    clearTimeout(timer); list.replaceChildren(); status.textContent = "";
    if (query.length < 2) return;
    try {
      const data = await api("workbench/search?q=" + encodeURIComponent(query));
      if (request !== version) return;
      list.replaceChildren(...data.results.map(r => h("li", {}, h("a", { href: r.href },
        t("workbench_kind_" + r.kind) + " · " + r.label))));
      status.textContent = t("workbench_matches", { count: data.results.length });
    } catch (e) { if (request === version) status.textContent = hubText(e.message); }
  }
  input._control.oninput = () => {
    version++; clearTimeout(timer); list.replaceChildren(); status.textContent = "";
    timer = setTimeout(search, 250);
  };
  const form = h("form", { role: "search" }, input, btn(t("workbench_search"), { run: search }), status, list);
  form.onsubmit = e => { e.preventDefault(); search(); };
  return form;
}
