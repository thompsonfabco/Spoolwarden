import { api, hubText, needCode, theCode } from "./setup_core.js";

export function inventoryHealth() {
  const { h, t } = globalThis.SW;
  const list = h("div", { "aria-live": "polite" });
  const retry = h("button", { type: "button", class: "btn" }, t("common_try_again"));
  const details = h("details", { class: "inventory-health" }, h("summary", {}, t("inventory_health_title")), list);
  let generation = 0;

  function failure(error) {
    list.replaceChildren(h("p", {}, hubText(error.message)), retry);
  }

  function paint(data) {
    const items = h("ul", {});
    for (const issue of data.issues) {
      const description = t("inventory_health_" + issue.kind, {
        detail: Array.isArray(issue.detail) ? issue.detail[0] : issue.detail,
        days: data.stale_days,
      });
      const row = h("li", {}, h("p", {}, description));
      for (const id of issue.spools) {
        row.append(h("a", { href: "#spools/" + id }, t("spools_show", { id })), " ");
      }
      const button = h("button", { type: "button", class: "btn" }, t("inventory_health_ack"));
      button.addEventListener("click", () => needCode(async () => {
        button.disabled = true;
        const mine = ++generation;
        try {
          const fresh = await api("spools/health/acknowledge", {
            authority: data.authority, fingerprint: issue.fingerprint, code: theCode(),
          });
          if (mine === generation) paint(fresh);
        } catch (error) {
          button.disabled = false;
          if (error.locked) throw error;
          if (mine === generation) failure(error);
        }
      }));
      row.append(button);
      items.append(row);
    }
    list.replaceChildren(items.childElementCount ? items : h("p", {}, t("inventory_health_clear")));
    if (data.acknowledged_count) {
      list.append(h("p", { class: "muted" }, t("inventory_health_hidden", { count: data.acknowledged_count })));
    }
  }

  async function load() {
    const mine = ++generation;
    list.replaceChildren(h("p", {}, t("common_loading", { title: t("inventory_health_title") })));
    try {
      const result = await api("spools/health");
      if (mine === generation) paint(result);
    } catch (error) {
      if (mine === generation) failure(error);
    }
  }
  details.addEventListener("toggle", () => { if (details.open) load(); });
  retry.addEventListener("click", load);
  return details;
}
