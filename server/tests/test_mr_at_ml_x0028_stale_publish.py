"""MR-AT-ML-X0028: a rule publish the Hub refuses because a newer revision of the same rule is already published (409
`{"error":"stale_revision"}`) is said in a plain sentence and the rules list is read again, from the row's Publish button
and from the Auto-assign switch (RTA-X0028, page half of the stale-revision refusal). Before, the page showed the raw
"Stale_revision." and kept the old list. A plain 409 conflict keeps its old handling (the Hub's text, no such sentence).
Real Hub page in a headless Chromium; the Hub's production routes are answered by the test (this Hub has no Enterprise
database), the publish with the refusal each case names."""
from __future__ import annotations

import json

import pytest

from test_hub_analytics import _drive
from test_hub_page_audit import hub, hub_app  # noqa: F401
from test_hub_presets_ui import T

pytestmark = pytest.mark.browser_audit  # scheduled with the bounded browser worker partition

ME = "admin-1"  # the signed-in user
PUBLISHED = {"rule_set_id": "00000001-0000-4000-8000-000000000000", "logical_id": "l-1", "revision": 2, "owner_id": ME,
             "project_key": "", "pool_id": None, "name": "Rule 1", "status": "published", "mode": "auto_assign",
             "definition": {"schema_version": 1, "mode": "auto_assign"}}  # my published rule: the switch shows it on
DRAFT = {**PUBLISHED, "rule_set_id": "00000002-0000-4000-8000-000000000000", "revision": 1, "status": "draft",
         "mode": "shadow", "definition": {"schema_version": 1, "mode": "shadow"}}  # an older draft of it: the row has Publish

# page script: presses %PATH% ("row": the draft's Publish, "switch": the Auto-assign switch) while every publish is refused
# with 409 %ERROR%; reads the page's words, how often the rules list was read, and the switch
DRIVE = r"""
await until(() => window.S && window.api, "Hub ready");
window.S.modules.push({name:"print_management", on:true});
window.S.enterprise = { user:{id:"%ME%", role:"administrator"}, permissions:{
  "production.assignment.manage":2, "production.rules.view":1, "production.rules.simulate":2, "production.rules.publish":2 } };
const items = %ITEMS%;
let listed = 0;
const sent = [];
const rawApi = window.api;
window.api = async (path, opts) => {
  if (!path.startsWith("production/")) return rawApi(path, opts);
  if (path.startsWith("production/status")) return { state:"ENABLED", draining:false, capabilities:["assignment"], assignment_enabled:true };
  if (path.split("?")[0] === "production/rules" && opts === undefined) { listed++; return { outcome:"ok", items }; }
  sent.push(path);
  if (path.endsWith("/publish")) throw window.hubError(409, { error:"%ERROR%" });
  return { outcome:"ok", rule_set_id:"99999999-9999-4999-8999-999999999999", revision:3 };
};
location.hash = "#production?view=assignment";
const root = await until(() => { const r = document.querySelector("[data-production]"); return r && r.querySelector('[name="auto_assign"]') && r.querySelector("[data-rule-id]") ? r : null; }, "the switch and the rules");
await new Promise((r) => setTimeout(r, 500));
const before = listed;
if ("%PATH%" === "row") (await until(() => root.querySelector('[data-rule-id="%DRAFT%"] [data-action="publish-rule"]'), "the draft's Publish")).click();
else root.querySelector('[name="auto_assign"]').click();
await until(() => sent.some((p) => p.endsWith("/publish")), "the publish");
await new Promise((r) => setTimeout(r, 1500));
return { reads: listed - before, text: document.body.innerText, on: root.querySelector('[name="auto_assign"]').checked, sent };
"""


def _run(hub, tmp_path, path, error):
    script = (DRIVE.replace("%ME%", ME).replace("%ITEMS%", json.dumps([PUBLISHED, DRAFT])).replace("%PATH%", path)
              .replace("%ERROR%", error).replace("%DRAFT%", DRAFT["rule_set_id"]))
    return _drive(hub, tmp_path, script, width=1280, look="console")


@pytest.mark.parametrize("path", ["row", "switch"])
def test_a_stale_publish_is_said_plainly_and_the_list_is_read_again(hub, tmp_path, path):
    out = _run(hub, tmp_path, path, "stale_revision")
    assert T("prod_rule_stale") in out["text"], out["text"][-600:]
    assert "Stale_revision" not in out["text"] and "stale_revision" not in out["text"], "the Hub's code is shown"
    assert out["reads"] >= 1, "the rules list was not read again"
    assert out["on"] is True, "the switch does not show the published rule after the refusal"


@pytest.mark.parametrize("path", ["row", "switch"])
def test_a_plain_conflict_keeps_its_old_handling(hub, tmp_path, path):
    out = _run(hub, tmp_path, path, "conflict")
    assert "Conflict." in out["text"], out["text"][-600:]
    assert T("prod_rule_stale") not in out["text"], "a plain conflict was called a newer published version"
