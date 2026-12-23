"""X0346. The role editor offers the approved profile without changing authorization."""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from spoolwarden import config, demo
from spoolwarden.enterprise import rbac
from spoolwarden.plugins.print_management import service
from spoolwarden.setup_console.enterprise.context import _rbac_schema

SERVER = Path(__file__).resolve().parents[1]   # where the page script's relative path starts
# Renders the roles page from the list reply, clicks every radio of every control, then presses every Save: prints the
# control names, the controls whose radios are all marked unavailable and refuse the click, the texts and the posts.
PAGE = r"""
const fs=require("fs");
const data=JSON.parse(fs.readFileSync(0,"utf8"));
const src=fs.readFileSync("spoolwarden/setup_static/setup_enterprise_users.js","utf8");
const names=[], saves=[], posts=[], segs=[], texts=[];
globalThis.SW={t:k=>k,empty:()=>({}),btn:(k,b)=>{if(k==="ent_role_save")saves.push(b.run);return b;},
  segmented:({name})=>{names.push(name);
    const inputs=["NA","RO","RW"].map(value=>({value,attrs:{},clicks:[],setAttribute(k,v){this.attrs[k]=v;},addEventListener(k,f){if(k==="click")this.clicks.push(f);}}));
    segs.push({name,inputs});return {addEventListener:()=>{},querySelectorAll:()=>inputs};}};
const run=new Function("h","boxFor","secretSlot","change",src.replace(/^import .*;$/gm,"").replace("export function entUsersPanel","function entUsersPanel")+"\nreturn entUsersPanel;");
run((tag,attrs)=>{if(attrs&&attrs.textContent)texts.push(attrs.textContent);return {};},()=>({}),()=>({}),(_,path,body)=>posts.push({path,body}))(data,{replaceChildren(){}});
const refuses=i=>{let stopped=false;i.clicks.forEach(f=>f({preventDefault:()=>{stopped=true;}}));return i.attrs["aria-disabled"]==="true"&&stopped;};
const locked=segs.filter(s=>s.inputs.every(refuses)).map(s=>s.name);
saves.forEach(save=>save());
console.log(JSON.stringify({names,locked,texts,posts}));
"""


@pytest.fixture
def profile(monkeypatch):
    cfg = {"modules": {"server": True, "enterprise": True, "print_management": True},
           "print_management": {"profile": "observe_only"}}
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(config, "print_management_activation", lambda: service.policy_record(cfg))
    return cfg


def test_disabled_or_unapproved_production_has_no_editor_section(profile, monkeypatch):
    profile["modules"]["print_management"] = False
    assert "production" not in _rbac_schema()["sections"]
    profile["modules"]["print_management"] = True
    monkeypatch.setattr(config, "print_management_activation", lambda: None)
    assert "production" not in _rbac_schema()["sections"]


def test_profile_choices_and_builtin_templates(profile):
    expected = set()
    additions = {
        "observe_only": "fleet.view jobs.view jobs.manage_all artifacts.download events.view gateway.status gateway.manage",
        "manual_core": ("fleet.ready circuits.manage jobs.submit jobs.approve jobs.manage submissions.reconcile "
                        "assignment.manage execution.stage execution.start execution.pause_cancel execution.reconcile "
                        "reservations.view reservations.resolve maintenance.manage quality.record"),
        "manual_assignment_analytics": "rules.view rules.publish rules.simulate analytics.view analytics.export",
        "native_manual": "gateway.submit gateway.control gateway.camera",
        "full_production": "automation.arm automation.disarm fleet.configure meters.view meters.manage",
    }
    for name, actions in additions.items():
        expected.update("production." + action for action in actions.split())
        profile["print_management"] = {"profile": name, "extensions": ["webhooks"], "draining": True}
        schema = _rbac_schema()
        assert schema["sections"]["production"] == tuple(k for k in rbac.SECTIONS["production"] if k in expected)
        for key in ("administrator", "operator", "viewer"):
            grants = rbac.BUILTIN_ROLES[key]["functions"]
            assert schema["builtin_roles"][key]["functions"] == {
                k: v for k, v in grants.items() if not k.startswith("production.") or k in expected}
    assert set(rbac.SECTIONS["production"]) - expected == {"production.settings.manage"}
    profile["print_management"]["profile"] = "observe_only"
    assert len(_rbac_schema()["sections"]["production"]) == 7
    profile["print_management"]["profile"] = "full_production"
    assert set(_rbac_schema()["sections"]["production"]) == expected


def test_unavailable_profile_keeps_other_choices(profile, monkeypatch):
    def unavailable():
        raise OSError("approval unavailable")

    monkeypatch.setattr(demo, "is_on", lambda: True)
    assert "production" not in _rbac_schema()["sections"]
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(config, "print_management_activation", unavailable)
    schema = _rbac_schema()
    assert "production" not in schema["sections"]
    assert "printers.manage" in schema["sections"]["printers"]
    for template in schema["builtin_roles"].values():
        assert "production" not in template["sections"]
        assert not any(k.startswith("production.") for k in template["functions"])


def test_profile_changes_do_not_mutate_grants_or_route_checks(profile):
    original = copy.deepcopy(rbac.BUILTIN_ROLES)
    all_sections = copy.deepcopy(rbac.SECTIONS)
    sections = _rbac_schema()["sections"]
    assert "production.fleet.view" in sections["production"]
    assert "production.meters.view" not in sections["production"]
    assert "production.analytics.view" not in sections["production"]
    assert "production.execution.start" not in sections["production"]
    assert {k: v for k, v in sections.items() if k != "production"} == {
        k: v for k, v in all_sections.items() if k != "production"}
    profile["print_management"]["profile"] = "manual_assignment_analytics"
    actions = _rbac_schema()["sections"]["production"]
    assert "production.analytics.view" in actions and "production.meters.view" not in actions
    profile["print_management"]["profile"] = "full_production"
    assert "production.meters.view" in _rbac_schema()["sections"]["production"]
    assert rbac.SECTIONS == all_sections and rbac.BUILTIN_ROLES == original
    assert rbac.route_permission("GET", "/api/production/v1/fleet") == ("production.fleet.view", rbac.RO)


def _page(data):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    out = subprocess.run([node, "-e", PAGE], input=json.dumps(data), text=True, cwd=SERVER,
                         stdout=subprocess.PIPE, timeout=15, check=True)
    return json.loads(out.stdout)


def _functions(names, role_id):
    """The function ids of one role card, from its control names (`fn-<role>-<section>-<function>`)."""
    return {n.rsplit("-", 1)[1] for n in names if n.startswith(f"fn-{role_id}-")}


def test_builtin_cards_are_read_only_and_custom_cards_save(profile):
    schema = _rbac_schema()
    listed = {"id": "device", "name": "Paired phone or PC", "builtin": True, "baseline": "0" * 64}   # a seeded row
    crew = {"id": "crew", "name": "Crew", "builtin": False, "baseline": "1" * 64}
    page = _page({"roles": [listed, crew], "builtin_roles": schema["builtin_roles"], "sections": schema["sections"]})
    expected = {fn for fns in schema["sections"].values() for fn in fns}
    assert "production.fleet.view" in expected
    builtin_ids = [*schema["builtin_roles"], "device"]
    for role_id in builtin_ids:
        assert _functions(page["names"], role_id) == expected
    assert set(page["locked"]) == {n for n in page["names"] if n.split("-")[1] in builtin_ids}
    assert page["texts"].count("ent_role_builtin_hint") == len(builtin_ids)
    assert [post["body"]["id"] for post in page["posts"]] == ["crew"]     # the only Save on the page
    assert page["posts"][0]["body"]["baseline"] == crew["baseline"]


def test_the_page_fallback_sections_match_the_role_schema():
    role = {"id": "crew", "name": "Crew", "sections": {}, "functions": {}}   # one custom card to read the rows from
    page = _page({"roles": [role], "sections": {}})
    assert _functions(page["names"], "crew") == {
        fn for sec, fns in rbac.SECTIONS.items() if sec != "production" for fn in fns}
    assert {n.split("-", 2)[2] for n in page["names"] if n.startswith("master-crew-")} == set(rbac.SECTIONS) - {"production"}
