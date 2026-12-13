"""MR-AT-W4L-X0028 (rework 1): a published rule is unique per owner, project and pool (0028_production_assignment.sql), and
a manager lists every owner's rules. The Auto-assign switch works on the signed-in user's own rule of the selected scope,
never on another user's, and the page reads every page of the rules list (GET production/rules pages by `after`, at most
100 rows a page) before it picks (RTA-X0028). Real Hub page in a headless Chromium; the Hub's production routes are answered
by the test (this Hub has no Enterprise database)."""
from __future__ import annotations

import json

import pytest

from test_hub_analytics import _drive
from test_hub_page_audit import hub, hub_app  # noqa: F401
from test_hub_presets_ui import T  # noqa: F401

pytestmark = pytest.mark.browser_audit  # Schedule with the bounded browser worker partition.

ME = "admin-1"  # the signed-in user of every case
OTHER = "other-9"  # another user whose rules a manager also sees

# page script: the rules list answered page by page from %PAGES% (a list of pages, each a list of rules), the switch read and,
# when %CLICK% is true, pressed once; the requests the page made are read back
DRIVE = r"""
await until(() => window.S && window.api, "Hub ready");
window.S.modules.push({name:"print_management", on:true});
window.S.enterprise = { user:{id:"%ME%", role:"administrator"}, permissions:{
  "production.assignment.manage":2, "production.rules.view":1, "production.rules.simulate":2, "production.rules.publish":2 } };
const pages = %PAGES%;
const sent = [], listed = [];
const rawApi = window.api;
window.api = async (path, opts) => {
  if (!path.startsWith("production/")) return rawApi(path, opts);
  if (path.startsWith("production/status")) return { state:"ENABLED", draining:false, capabilities:["assignment"], assignment_enabled:true };
  if (path.split("?")[0] === "production/rules" && opts === undefined) {
    listed.push(path);
    const after = new URLSearchParams(path.split("?")[1] || "").get("after");
    const at = after ? pages.findIndex((pg) => pg.length && pg[pg.length - 1].rule_set_id === after) + 1 : 0;
    return { outcome:"ok", items: pages[at] || [] };
  }
  sent.push([path, opts]);
  return { outcome:"ok", rule_set_id:"99999999-9999-4999-8999-999999999999", revision:4 };
};
location.hash = "#production?view=assignment";
await until(() => document.querySelector('[data-production] [name="auto_assign"]') && listed.length, "the switch");
await new Promise((r) => setTimeout(r, 500));
const box = (name) => document.querySelector('[data-production] [name="' + name + '"]');
const out = { on: box("auto_assign").checked, listed, text: document.querySelector("[data-production]").innerText };
if (%CLICK%) { box("auto_assign").click(); await new Promise((r) => setTimeout(r, 3000)); }
out.sent = sent;
return out;
"""


def _rule(n: int, owner: str, mode: str = "shadow", status: str = "published") -> dict:
    rid = f"{n:08d}-0000-4000-8000-000000000000"
    return {"rule_set_id": rid, "logical_id": "l-" + rid, "revision": 3, "owner_id": owner, "project_key": "",
            "pool_id": None, "name": f"Rule {n}", "status": status, "mode": mode,
            "definition": {"schema_version": 1, "mode": mode}}


def _run(hub, tmp_path, pages, click):
    script = DRIVE.replace("%ME%", ME).replace("%PAGES%", json.dumps(pages)).replace("%CLICK%", "true" if click else "false")
    return _drive(hub, tmp_path, script, width=1280, look="console")


def test_two_owners_in_one_scope_the_switch_works_on_my_rule(hub, tmp_path):
    other, mine = _rule(1, OTHER, "shadow"), _rule(2, ME, "auto_assign")      # another user's rule is listed first
    out = _run(hub, tmp_path, [[other, mine]], True)
    assert out["on"] is True, "the switch does not show the signed-in user's own rule"
    assert out["sent"], "pressing the switch sent nothing: " + json.dumps(out)
    body = out["sent"][0][1]
    assert (body["logical_id"], body.get("owner_id", ME), body["mode"]) == (mine["logical_id"], ME, "shadow"), body
    assert not any(OTHER in json.dumps(b) or other["logical_id"] in json.dumps(b) for _, b in out["sent"]), out["sent"]


def test_only_another_users_rule_in_the_scope_is_not_mine_to_switch(hub, tmp_path):
    out = _run(hub, tmp_path, [[_rule(1, OTHER, "auto_assign")]], False)
    assert out["on"] is False, "the switch shows another user's rule as the signed-in user's"
    assert T("prod_assign_scope_others") in out["text"], "the page does not say that other users' rules are left alone"


def test_the_rule_on_a_later_page_of_the_list_is_found(hub, tmp_path):
    first = [_rule(n, ME, status="draft") for n in range(1, 101)]              # a full first page of drafts
    out = _run(hub, tmp_path, [first, [_rule(101, ME, "auto_assign")]], False)
    assert any("after=" + first[-1]["rule_set_id"] in p for p in out["listed"]), "the second page was never read: " + str(out["listed"])
    assert out["on"] is True, "the published rule on the second page was not picked"
