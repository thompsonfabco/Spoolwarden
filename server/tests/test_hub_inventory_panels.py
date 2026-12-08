"""Browser interactions for the inventory health panel and personalized Overview."""
import pytest

from test_hub_page_audit import hub_app  # noqa: F401 -- fixture for hub
from test_hub_presets_ui import _drive
from test_hub_spools import PRELUDE, hub  # noqa: F401 -- disposable Hub server

pytestmark = pytest.mark.browser_audit  # These interactions require the shared headless-browser lane.


def test_inventory_health_ack_and_return(hub, tmp_path):  # noqa: F811
    result = _drive(hub, tmp_path, PRELUDE + """
await ready("console"); await unlock();
const panel = $(".inventory-health");
panel.querySelector("summary").click();
const issue = await until(() => [...panel.querySelectorAll("li")].find(row => row.textContent.includes("No NFC tag")), "missing tag");
const link = issue.querySelector("a").hash;
issue.querySelector("button").click();
await until(() => panel.textContent.includes("Acknowledged findings: 1"), "acknowledgement");
panel.querySelector("summary").click();
await sleep(100); panel.querySelector("summary").click();
await until(() => panel.textContent.includes("Acknowledged findings: 1"), "persisted acknowledgement");
return { link, missing: [...panel.querySelectorAll("li")].some(row => row.textContent.includes("No NFC tag") && row.querySelector("a").hash === link) };
""")
    assert result["link"].startswith("#spools/") and not result["missing"]


@pytest.mark.parametrize("theme", ["console", "workbench"])
def test_widget_keyboard_order_and_disabled_module_restoration(hub, tmp_path, theme):  # noqa: F811
    result = _drive(hub, tmp_path, PRELUDE + f'await ready("{theme}"); await unlock();\n' + """
const { dashboardWidgets } = await import("/setup/setup_dashboard_widgets.js");
const area = document.createElement("div"); document.body.append(area);
function mount(available) {
  const cards = Object.fromEntries(available.map(id => [id, Object.assign(document.createElement("div"), {textContent: id})]));
  const [content, editor] = dashboardWidgets(cards); area.replaceChildren(content, editor); editor.open = true;
  return { content, editor };
}
let pair = mount(["start", "environment", "usage"]);
async function settled() { await until(() => pair.editor.querySelector("input"), "layout controls"); }
await settled();
const control = pair.editor.querySelector('[data-move="environment-1"]');
control.focus();
control.dispatchEvent(new KeyboardEvent("keydown", {key:"ArrowUp",altKey:true,bubbles:true}));
const focused = pair.editor.contains(document.activeElement);
const save = [...pair.editor.querySelectorAll("button")].find(b => b.textContent === "Save layout");
save.click(); await until(() => pair.editor.textContent.includes("Dashboard layout saved"), "save layout");
const before = pair.content.textContent;
pair = mount(["start", "usage"]); await settled(); const off = pair.content.textContent;
pair = mount(["start", "environment", "usage"]); await settled(); const on = pair.content.textContent;
[...pair.editor.querySelectorAll("button")].find(b => b.textContent === "Restore default layout").click();
await until(() => pair.editor.textContent.includes("Dashboard layout saved"), "reset");
return {before, off, on, reset:pair.content.textContent, focused};
""")
    assert result == {"before": "startenvironmentusage", "off": "startusage", "on": "startenvironmentusage",
                      "reset": "startusageenvironment", "focused": True}
