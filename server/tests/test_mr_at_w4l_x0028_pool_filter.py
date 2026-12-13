"""MR-AT-W4L-X0028 (task 3, owner decision 2A, review 3): the assignment page lists only the rules of the selected scope, the
project and pool of the Auto-assign switch and new drafts, says how many rules of other scopes are left out, and follows a
change of the scope fields; so a draft of another project cannot be published from it. A manager also sees other users'
rules of the scope: they are listed with their owner and never acted on by the switch. Reading the paged rules list stops
when the Hub answers the same page again (RTA-X0028). Real Hub page in a headless Chromium; the Hub's production routes are
answered by the test (this Hub has no Enterprise database)."""
from __future__ import annotations

import json

import pytest

from test_hub_analytics import _drive
from test_hub_page_audit import hub, hub_app  # noqa: F401
from test_hub_presets_ui import T  # noqa: F401

pytestmark = pytest.mark.browser_audit  # Schedule with the bounded browser worker partition.

ME = "admin-1"  # the signed-in user of every case
OTHER = "other-9"  # another user whose rules a manager also sees

# page script: the rules list answered page by page from %PAGES% (with %REPEAT% true, every request gets the first page, as a
# Hub that ignores `after` would); the rows are read, then again after the project and pool fields are set to %PROJECT% and
# %POOL%; with %CLICK% true the switch is pressed once after that and the requests it sent are read back
DRIVE = r"""
await until(() => window.S && window.api, "Hub ready");
window.S.modules.push({name:"print_management", on:true});
window.S.enterprise = { user:{id:"%ME%", role:"administrator"}, permissions:{
  "production.assignment.manage":2, "production.rules.view":1, "production.rules.simulate":2, "production.rules.publish":2 } };
const pages = %PAGES%, repeat = %REPEAT%;
const listed = [], sent = [];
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
  sent.push([path, opts]);
  return { outcome:"ok", rule_set_id:"99999999-9999-4999-8999-999999999999", revision:4 };
};
location.hash = "#production?view=assignment";
await until(() => document.querySelector('[data-production] [name="auto_assign"]') && listed.length, "the switch");
await new Promise((r) => setTimeout(r, 800));
const root = document.querySelector("[data-production]");
const rows = () => [...root.querySelectorAll("[data-rule-id]")].map((e) => ({ id: e.dataset.ruleId, text: e.innerText,
  publish: !!e.querySelector('[data-action="publish-rule"]') }));
const ruleIds = () => rows().map((r) => r.id);
const out = { listed: listed.length, before: ruleIds(), textBefore: root.innerText };
for (const [name, value] of [["project_key", "%PROJECT%"], ["pool_id", "%POOL%"]]) {
  const f = root.querySelector('[name="' + name + '"]');
  f.value = value;
  f.dispatchEvent(new Event("input", { bubbles: true }));
  f.dispatchEvent(new Event("change", { bubbles: true }));
}
await new Promise((r) => setTimeout(r, 500));
out.after = ruleIds();
out.rows = rows();
out.textAfter = root.innerText;
out.on = root.querySelector('[name="auto_assign"]').checked;
if (%CLICK%) { root.querySelector('[name="auto_assign"]').click(); await new Promise((r) => setTimeout(r, 3000)); }
out.sent = sent;
return out;
"""


def _rule(n: int, pool: str | None, status: str = "draft", project: str = "", owner: str = ME, mode: str = "shadow") -> dict:
    rid = f"{n:08d}-0000-4000-8000-000000000000"
    return {"rule_set_id": rid, "logical_id": "l-" + rid, "revision": 1, "owner_id": owner, "project_key": project,
            "pool_id": pool, "name": f"Rule {n}", "status": status, "mode": mode,
            "definition": {"schema_version": 1, "mode": mode}}


def _run(hub, tmp_path, pages, pool, project="", repeat=False, click=False):
    script = (DRIVE.replace("%ME%", ME).replace("%PAGES%", json.dumps(pages)).replace("%POOL%", pool)
              .replace("%PROJECT%", project).replace("%REPEAT%", "true" if repeat else "false")
              .replace("%CLICK%", "true" if click else "false"))
    return _drive(hub, tmp_path, script, width=1280, look="console")


def _left_out(n):  # the page's note for `n` rules of other scopes
    return T("prod_rule_other_scopes").replace("{count}", str(n))


def test_only_the_selected_pools_rules_are_listed(hub, tmp_path):
    no_pool, p1, p2 = _rule(1, None), _rule(2, "p1", "published"), _rule(3, "p2")
    out = _run(hub, tmp_path, [[no_pool, p1, p2]], "p1")
    assert out["before"] == [no_pool["rule_set_id"]], "with no pool chosen, other pools' rules are listed: " + str(out["before"])
    assert _left_out(2) in out["textBefore"], "the page does not say how many rules are left out"
    assert out["after"] == [p1["rule_set_id"]], "the list does not follow the pool field: " + str(out["after"])


def test_a_scope_without_rules_says_so(hub, tmp_path):
    out = _run(hub, tmp_path, [[_rule(1, "p1")]], "p9")
    assert out["after"] == [], out["after"]
    assert T("prod_rule_empty_scope") in out["textAfter"] and _left_out(1) in out["textAfter"], out["textAfter"][-400:]


def test_two_projects_sharing_a_pool_list_only_the_selected_projects_rules(hub, tmp_path):
    # review 3 probe: project proj-a, pool p1
    b_pub = _rule(1, "p1", "published", "proj-b")
    a_pub = _rule(2, "p1", "published", "proj-a", mode="auto_assign")
    b_draft = _rule(3, "p1", "draft", "proj-b")
    a_other_pool = _rule(4, "p2", "draft", "proj-a")
    out = _run(hub, tmp_path, [[b_pub, a_pub, b_draft, a_other_pool]], "p1", project="proj-a", click=True)
    assert out["after"] == [a_pub["rule_set_id"]], "rules of another project are listed: " + str(out["after"])
    assert _left_out(3) in out["textAfter"], out["textAfter"][-400:]
    assert out["on"] is True, out
    published = [p for p, _ in out["sent"] if p.endswith("/publish")]          # the switch publishes its own new revision only
    assert not any(r["rule_set_id"] in p for p in published for r in (b_pub, b_draft, a_other_pool)), published
    assert all(b.get("logical_id") == a_pub["logical_id"] for p, b in out["sent"] if b and "logical_id" in b), out["sent"]


def test_another_users_rule_of_the_scope_is_listed_with_its_owner_and_left_alone(hub, tmp_path):
    other = _rule(1, "p1", "published", "proj-a", owner=OTHER, mode="shadow")
    mine = _rule(2, "p1", "published", "proj-a", mode="auto_assign")          # on: the press turns it off, which needs no preview
    out = _run(hub, tmp_path, [[other, mine]], "p1", project="proj-a", click=True)
    assert out["after"] == [other["rule_set_id"], mine["rule_set_id"]], out["after"]
    owner_line = T("prod_rule_owner").replace("{owner}", OTHER)
    assert owner_line in out["rows"][0]["text"], "another user's rule does not name its owner: " + out["rows"][0]["text"]
    assert owner_line not in out["rows"][1]["text"], out["rows"][1]["text"]
    assert out["on"] is True, "the switch does not show the signed-in user's own rule"
    assert out["sent"] and not any(OTHER in json.dumps(b) or other["logical_id"] in json.dumps(b) for _, b in out["sent"]), out["sent"]


def test_a_repeated_page_ends_the_read(hub, tmp_path):
    page = [_rule(n, None) for n in range(1, 101)]                                  # a full page the Hub sends for every `after`
    out = _run(hub, tmp_path, [page], "", repeat=True)
    assert out["listed"] == 2, f"the page asked {out['listed']} times for a list that does not move on"
    assert len(out["before"]) == len(set(out["before"])) == 100, "the repeated page was listed twice"
