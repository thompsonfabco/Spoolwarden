import { h, api, say, hubText } from "./setup_core.js";
import { sbox, setGroup } from "./setup_settings_ui.js";
import { inventoryScreens, openScreen } from "./setup_inventory_screens.js";

const SW = globalThis.SW;

export function inventoryGroup({ g: data }) {
  const box = sbox(), body = [];
  const screens = h("div", { class: "inventory-screens" });
  body.push(screens, box);
  api("inventory/state").then((state) => { screens.replaceChildren(...inventoryScreens(state)); openScreen(screens); })
    .catch((e) => say(box, hubText(e.message), false));
  return setGroup("inventory", {
    desc: SW.t(data.native_inventory ? "settings_inventory_native" : "settings_inventory_spoolman"), body,
  });
}
