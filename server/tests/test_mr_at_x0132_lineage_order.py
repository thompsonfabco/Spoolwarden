"""MR-AT-X0132: pressing the Slicer presets lineage button for one slicer and then for another, the older answer arriving last does
not replace the newer one (RTA-X0132). Real Hub page. Transport controls: the lineage route is answered by the test, one
answer per slicer, and the answers are held and released newest first; the presets answer is given a build so the card shows."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

ARM = """
window.__hold["POST /setup/api/presets/lineage"] = [];
window.__fake["POST /setup/api/presets/lineage"] = (call) => {
  const target = JSON.parse(call.body).target;
  return { json: { build_id: "build-" + target, presets: [{ name: "Preset of " + target, state: "confirmed", lineage: null }] } };
};
window.__patch["GET /setup/api/presets"] = (json) => ({ ...json, on: true, build: json.build || { stamp: "20260101-0000", problems: 0 } });
"""  # transport controls: lineage answers named after the slicer asked, held; the presets answer always carries a build

DRIVE = """
location.hash = "#presets";
await pageUp();
await unlockWithCode();
const lineageBtn = await until(() => $$("button").find((b) => b.textContent.trim() === T("presets_lineage_title")), "the lineage button");
const row = lineageBtn.parentElement;
const target = $("select", row);
const held = window.__hold["POST /setup/api/presets/lineage"];
target.value = "bambu_studio"; target.dispatchEvent(new Event("change", { bubbles: true }));
lineageBtn.click();
await until(() => held.length >= 1, "the first lineage read");
target.value = "orca"; target.dispatchEvent(new Event("change", { bubbles: true }));
lineageBtn.click();
await until(() => held.length >= 2, "the second lineage read");
held[1]();                                                  // the newer press (Orca) answers first
await until(() => held.length >= 3, "the detail read of the newer answer");
held[2]();
await until(() => document.body.textContent.includes("build-orca"), "the newer answer");
held[0]();                                                  // then the older one (Bambu Studio) arrives
await sleep(600);
const text = document.body.textContent;
return { orca: text.includes("Preset of orca"), bambu: text.includes("Preset of bambu_studio") };
"""  # page script: two lineage presses released newest first, then which answer the page shows


def test_an_older_lineage_answer_does_not_replace_a_newer_one(hub, tmp_path):
    out = drive(hub, tmp_path, "x0132", DRIVE, ARM)
    assert out["orca"] and not out["bambu"], out
