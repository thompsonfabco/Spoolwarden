"""MR-AT-W4L-X0028 (task 3, owner decision 2A): the assignment page lists only the rules of the selected printer pool, the
same scope as the Auto-assign switch and new drafts, says when other pools' rules are left out, and follows a change of the
pool field. Reading the paged rules list stops when the Hub answers the same page again (RTA-X0028). Real Hub page in a
headless Chromium; the Hub's production routes are answered by the test (this Hub has no Enterprise database)."""
from __future__ import annotations

import json

import pytest

from test_hub_analytics import _drive
from test_hub_page_audit import hub, hub_app  # noqa: F401
from test_hub_presets_ui import T  # noqa: F401

pytestmark = pytest.mark.browser_audit  # Schedule with the bounded browser worker partition.

ME = "admin-1"  # the signed-in user of every case

# page script: the rules list answered page by page from %PAGES% (with %REPEAT% true, every request gets the first page, as a
# Hub that ignores `after` would); the listed rule ids are read, then again after the pool field is set to %POOL%
DRIVE = r"""
await until(() => window.S && window.api, "Hub ready");
window.S.modules.push({name:"print_management", on:true});
window.S.enterprise = { user:{id:"%ME%", role:"administrator"}, permissions:{
  "production.assignment.manage":2, "production.rules.view":1, "production.rules.simulate":2, "production.rules.publish":2 } };
const pages = %PAGES%, repeat = %REPEAT%;
const listed = [];
const rawApi = window.api;
window.api = async (path, opts) => {
  if (!path.startsWith("production/")) return rawApi(path, opts);
  if (path.startsWith("production/status")) return { state:"ENABLED", draining:false, capabilities:["assignment"], assignment_enabled:true };
  if (path.split("?")[0] === "production/rules" && opts === undefined) {
    listed.push(path);
    if (listed.length > 300) throw new Error("the page kept asking for the same page");
    const after = new URLSearchParams(path.split("?")[1] || "").get("after");
    const at = repeat || !after ? 0 : pages.findIndex((pg) => pg.length && pg[pg.length - 1].rule_set_id === after) + 1;
    return { outcome:"ok", items: pages[at] || [] };
  }
  return { outcome:"ok" };
};
location.hash = "#production?view=assignment";
await until(() => document.querySelector('[data-production] [name="auto_assign"]') && listed.length, "the switch");
await new Promise((r) => setTimeout(r, 800));
const root = document.querySelector("[data-production]");
const ruleIds = () => [...root.querySelectorAll("[data-rule-id]")].map((e) => e.dataset.ruleId);
const out = { listed: listed.length, before: ruleIds(), textBefore: root.innerText };
const pool = root.querySelector('[name="pool_id"]');
pool.value = "%POOL%";
pool.dispatchEvent(new Event("input", { bubbles: true }));
pool.dispatchEvent(new Event("change", { bubbles: true }));
await new Promise((r) => setTimeout(r, 500));
out.after = ruleIds();
out.textAfter = root.innerText;
return out;
"""


def _rule(n: int, pool: str | None, status: str = "draft") -> dict:
    rid = f"{n:08d}-0000-4000-8000-000000000000"
    return {"rule_set_id": rid, "logical_id": "l-" + rid, "revision": 1, "owner_id": ME, "project_key": "",
            "pool_id": pool, "name": f"Rule {n}", "status": status, "mode": "shadow",
            "definition": {"schema_version": 1, "mode": "shadow"}}


def _run(hub, tmp_path, pages, pool, repeat=False):
    script = (DRIVE.replace("%ME%", ME).replace("%PAGES%", json.dumps(pages)).replace("%POOL%", pool)
              .replace("%REPEAT%", "true" if repeat else "false"))
    return _drive(hub, tmp_path, script, width=1280, look="console")


def test_only_the_selected_pools_rules_are_listed(hub, tmp_path):
    no_pool, p1, p2 = _rule(1, None), _rule(2, "p1", "published"), _rule(3, "p2")
    out = _run(hub, tmp_path, [[no_pool, p1, p2]], "p1")
    assert out["before"] == [no_pool["rule_set_id"]], "with no pool chosen, other pools' rules are listed: " + str(out["before"])
    assert T("prod_rule_other_pools") in out["textBefore"], "the page does not say other pools' rules are left out"
    assert out["after"] == [p1["rule_set_id"]], "the list does not follow the pool field: " + str(out["after"])


def test_a_pool_without_rules_says_so(hub, tmp_path):
    out = _run(hub, tmp_path, [[_rule(1, "p1")]], "p9")
    assert out["after"] == [], out["after"]
    assert T("prod_rule_empty_pool") in out["textAfter"] and T("prod_rule_other_pools") in out["textAfter"], out["textAfter"][-400:]


def test_a_repeated_page_ends_the_read(hub, tmp_path):
    page = [_rule(n, None) for n in range(1, 101)]                                  # a full page the Hub sends for every `after`
    out = _run(hub, tmp_path, [page], "", repeat=True)
    assert out["listed"] == 2, f"the page asked {out['listed']} times for a list that does not move on"
    assert len(out["before"]) == len(set(out["before"])) == 100, "the repeated page was listed twice"
