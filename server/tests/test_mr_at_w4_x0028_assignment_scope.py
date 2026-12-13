"""MR-AT-X0028: the assignment page works on the rule of the scope that is selected, not on whichever published rule comes
first (RTA-X0028). Two published rules in different scopes; the Auto-assign switch shows the mode of the selected scope's
rule, and a change of it is sent for that rule's own logical id, owner (the signed-in user's own rule), project_key and pool_id (rules_api.py POST /rules,
assignment_rules.py _validate_scope). Real Hub page in a headless Chromium; the Hub's production routes are answered by the
test (this Hub has no Enterprise database)."""
from __future__ import annotations

import pytest

from test_hub_analytics import _drive
from test_hub_page_audit import hub, hub_app  # noqa: F401

pytestmark = pytest.mark.browser_audit  # Schedule with the bounded browser worker partition.

# page script: two published rules (an unscoped one first, then one of project proj-a / pool pool-1 in auto-assign), the
# project and pool fields of the page filled in, the Auto-assign switch turned off, and the requests read back
DRIVE = r"""
await until(() => window.S && window.api, "Hub ready");
window.S.modules.push({name:"print_management", on:true});
window.S.enterprise = { user:{id:"admin-1", role:"administrator"}, permissions:{
  "production.assignment.manage":2, "production.rules.view":1, "production.rules.simulate":2, "production.rules.publish":2 } };
const sent = [];
const rawApi = window.api;
const rule = (id, extra) => ({ rule_set_id:id, logical_id:"l-" + id, revision:3, owner_id:"admin-1", project_key:"", pool_id:null, name:"Rule " + id,
  status:"published", mode:"shadow", definition:{ schema_version:1, mode:"shadow" }, ...extra });
window.api = async (path, opts) => {
  if (!path.startsWith("production/")) return rawApi(path, opts);
  if (path.startsWith("production/status")) return { state:"ENABLED", draining:false, capabilities:["assignment"], assignment_enabled:true };
  if (path.split("?")[0] === "production/rules" && opts === undefined) return { outcome:"ok", items:[
    rule("11111111-1111-4111-8111-111111111111", {}),
    rule("22222222-2222-4222-8222-222222222222", { project_key:"proj-a", pool_id:"pool-1", mode:"auto_assign", definition:{ schema_version:1, mode:"auto_assign" } })] };
  sent.push([path, opts]);
  return { outcome:"ok", rule_set_id:"33333333-3333-4333-8333-333333333333", revision:4 };
};
location.hash = "#production?view=assignment";
await until(() => document.querySelector('[data-rule-id]'), "the rules");
const box = (name) => document.querySelector('[data-production] [name="' + name + '"]');
const enter = (el, v) => { el.value = v; el.dispatchEvent(new Event("input", { bubbles:true })); el.dispatchEvent(new Event("change", { bubbles:true })); };
const out = { unscoped: box("auto_assign").checked };
await until(() => box("project_key") && box("pool_id"), "the scope fields");
enter(box("project_key"), "proj-a"); enter(box("pool_id"), "pool-1");
await new Promise((r) => setTimeout(r, 200));
out.scoped = box("auto_assign").checked;
box("auto_assign").click();
await new Promise((r) => setTimeout(r, 3000));
out.toasts = [...document.querySelectorAll("[role=status], .toast")].map((e) => e.textContent.trim()).filter(Boolean);
out.sent = sent;
return out;
"""


def test_the_switch_and_its_save_use_the_rule_of_the_selected_scope(hub, tmp_path):
    out = _drive(hub, tmp_path, DRIVE, width=1280, look="console")
    assert out["unscoped"] is False, "the unscoped rule is in shadow mode"
    assert out["scoped"] is True, "the rule of the selected scope is in auto-assign mode"
    assert len(out["sent"]) == 2, out
    (path, body), (publish, _) = out["sent"][0], out["sent"][1]
    assert path == "production/rules"
    assert (body["logical_id"], body["owner_id"], body["project_key"], body["pool_id"], body["mode"]) == (
        "l-22222222-2222-4222-8222-222222222222", "admin-1", "proj-a", "pool-1", "shadow"), body
    assert publish == "production/rules/33333333-3333-4333-8333-333333333333/publish"
