import { h, api, say, hubText } from "./setup_core.js";
import { followApply } from "./setup_tabs.js";
import { confirmed, sbox, setGroup } from "./setup_settings_ui.js";
import { inventoryScreens, openScreen } from "./setup_inventory_screens.js";

const SW = globalThis.SW;

export function inventoryGroup({ g: data }) {
  const box = sbox(), body = [];
  if (data.inventory_migration_available) {
    const label = SW.t("inventory_migrate_button");
    body.push(h("div", { class: "actions" }, SW.btn(label, {
      cls: "btn--primary", action: "migrate-inventory", run: (event) => confirmed({
        kind: "destructive", opener: event.currentTarget, title: label, confirm: label,
        text: SW.t("inventory_migrate_prompt"),
      }, "job", { name: "inventory_migrate", confirm: "migrate" }, () => {
        say(box, SW.t("inventory_migrate_started"), "run");
        followApply(true);
      }),
    })), box);
  } else if (!data.native_inventory) {
    body.push(h("p", { class: "muted", textContent: SW.t("inventory_migrate_unavailable") }));
  }
  const screens = h("div", { class: "inventory-screens" });
  body.push(screens);
  api("inventory/state").then((state) => { screens.replaceChildren(...inventoryScreens(state)); openScreen(screens); })
    .catch((e) => say(box, hubText(e.message), false));
  return setGroup("inventory", {
    desc: SW.t(data.native_inventory ? "settings_inventory_native" : "settings_inventory_spoolman"), body,
  });
}
