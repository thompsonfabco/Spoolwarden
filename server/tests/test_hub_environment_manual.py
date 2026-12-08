"""Exercise manual drying without any telemetry, sensor or physical dryer."""
import pytest

from spoolwarden import config
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import _drive
from test_hub_spools import PRELUDE, hub  # noqa: F401

pytestmark = pytest.mark.browser_audit  # Use the existing headless-browser lane.


def test_manual_drying_from_overview(hub, tmp_path):  # noqa: F811
    cfg = config.load()
    cfg["modules"]["environment_monitoring"] = True
    config.save(cfg)
    page = _drive(hub, tmp_path, PRELUDE + """
await ready("console"); await unlock();
const id = rows()[0].dataset.id;
location.hash = "#overview";
const details = await until(() => $(".environment__history"), "environment widget");
details.querySelector("summary").click();
const begin = await until(() => details.querySelector("button[type=submit]:not(:disabled)"), "manual history");
const form = details.querySelector("form"); form.querySelector("input[type=text]").value = id;
begin.click();
const finish = await until(() => [...details.querySelectorAll("li button")].find(b => b.textContent === "Confirm session completed"), "manual session");
finish.click();
await until(() => details.querySelector("li")?.textContent.includes("Completion confirmed"), "completed session");
return {unknown:details.querySelector("li").textContent.includes("Unknown temperature"), remaining:details.querySelectorAll("li button").length};
""")
    assert page == {"unknown": True, "remaining": 0}


def test_manual_storage_bands_persist_without_sensor(hub, tmp_path):  # noqa: F811
    cfg = config.load()
    cfg["modules"]["environment_monitoring"] = True
    config.save(cfg)
    page = _drive(hub, tmp_path, PRELUDE + """
await ready("console"); await unlock();
location.hash = "#overview";
const panel = await until(() => [...document.querySelectorAll("details")].find(
  d => d.querySelector('[name="min_temp_c"]')), "storage band policy");
panel.querySelector("summary").click();
await until(() => panel.querySelector("ul"), "loaded policy");
const form = panel.querySelector("form");
for (const [name, value] of Object.entries({material:"PETG", source:"Workshop shelf card", warn_rh:55, clear_rh:45,
  min_temp_c:12.5, max_temp_c:28, max_gap_s:120, sustained_s:300, min_coverage_pct:60, reminder_cooldown_days:5}))
  form.elements.namedItem(name).value = value;
form.requestSubmit();
await until(() => panel.querySelector("li")?.textContent.includes("12.5"), "stored temperature range");
const policy = await (await fetch("/setup/api/environment/policies")).json();
return policy.thresholds[0];
""")
    assert page["min_temp_c"] == 12.5 and page["max_temp_c"] == 28 and page["material"] == "PETG"
    assert page["source"] == "Workshop shelf card" and page["revision"] == 1
