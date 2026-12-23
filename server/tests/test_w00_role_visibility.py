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
# Renders the roles page from the list reply, then presses every Save: prints the control names, each card as the
# element tree the page built, and the posts. A control appears in the tree as {"control": <name>}.
PAGE = r"""
const fs=require("fs");
const data=JSON.parse(fs.readFileSync(0,"utf8"));
const src=fs.readFileSync("spoolwarden/setup_static/setup_enterprise_users.js","utf8");
const names=[], saves=[], posts=[], cards=[];
globalThis.SW={t:k=>k,empty:()=>({}),btn:(k,b)=>{if(k==="ent_role_save")saves.push(b.run);return b;},
  segmented:({name})=>{names.push(name);return {control:name,addEventListener:()=>{}};}};
const run=new Function("h","boxFor","secretSlot","change",src.replace(/^import .*;$/gm,"").replace("export function entUsersPanel","function entUsersPanel")+"\nreturn entUsersPanel;");
const h=(tag,props,...kids)=>{const el={tag,props:props||{},kids:kids.flat()};if(el.props.class==="ent__role-card")cards.push(el);return el;};
run(h,()=>({}),()=>({}),(_,path,body)=>posts.push({path,body}))(data,{replaceChildren(){}});
saves.forEach(save=>save());
console.log(JSON.stringify({names,cards,posts}));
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


def _walk(el):
    """Every element of a card, the card itself first."""
    if isinstance(el, dict):
        yield el
        for kid in el.get("kids", []):
            yield from _walk(kid)


def _by_class(el, name):
    return [e for e in _walk(el) if e.get("props", {}).get("class") == name]


def test_builtin_cards_are_plain_text_and_custom_cards_save(profile):
    schema = _rbac_schema()
    listed = {"id": "device", "name": "Paired phone or PC", "builtin": True, "baseline": "0" * 64,   # a seeded row
              "functions": {"printers.manage": "RW", "printers.slots": "RO"}}
    crew = {"id": "crew", "name": "Crew", "builtin": False, "baseline": "1" * 64}
    page = _page({"roles": [listed, crew], "builtin_roles": schema["builtin_roles"], "sections": schema["sections"]})
    expected = [fn for fns in schema["sections"].values() for fn in fns]
    assert "production.fleet.view" in expected
    builtin_ids = {*schema["builtin_roles"], "device"}
    assert {n.split("-")[1] for n in page["names"]} == {"crew"}     # no control at all on a built-in card
    assert _functions(page["names"], "crew") == set(expected)
    cards = {_by_class(card, "ent__role-name")[0]["props"]["textContent"]: card for card in page["cards"]}
    assert len(cards) == len(builtin_ids) + 1
    for name, card in cards.items():
        if name == "Crew":
            assert not {"role", "aria-labelledby", "aria-describedby"} & set(card["props"])
            continue
        title, hints = _by_class(card, "ent__role-name")[0], _by_class(card, "field__hint")
        assert card["props"]["role"] == "group"
        assert card["props"]["aria-labelledby"] == title["props"]["id"]
        assert [h["props"]["textContent"] for h in hints] == ["ent_role_builtin_hint"]     # once per card
        assert card["props"]["aria-describedby"] == hints[0]["props"]["id"]
        rows = _by_class(card, "ent__func-row")
        assert [_by_class(row, "ent__func-name")[0]["props"]["textContent"] for row in rows] == expected
        for row in rows:     # the level is a word beside its function
            level, = _by_class(row, "ent__func-level")
            assert level["props"]["textContent"] in {"ent_perm_na", "ent_perm_ro", "ent_perm_rw"}
        masters = len([s for s in schema["sections"] if s != "production"])
        assert len(_by_class(card, "ent__func-level")) == len(expected) + masters
    levels = {_by_class(row, "ent__func-name")[0]["props"]["textContent"]:
              _by_class(row, "ent__func-level")[0]["props"]["textContent"]
              for row in _by_class(cards["Paired phone or PC"], "ent__func-row")}
    assert (levels["printers.manage"], levels["printers.slots"], levels["printers.camera"]) == (
        "ent_perm_rw", "ent_perm_ro", "ent_perm_na")
    ids = [e["props"]["id"] for card in page["cards"] for e in _walk(card) if "id" in e.get("props", {})]
    assert len(ids) == len(set(ids)) == 2 * len(builtin_ids)
    assert [post["body"]["id"] for post in page["posts"]] == ["crew"]     # the only Save on the page
    assert page["posts"][0]["body"]["baseline"] == crew["baseline"]


def test_the_page_fallback_sections_match_the_role_schema():
    role = {"id": "crew", "name": "Crew", "sections": {}, "functions": {}}   # one custom card to read the rows from
    page = _page({"roles": [role], "sections": {}})
    assert _functions(page["names"], "crew") == {
        fn for sec, fns in rbac.SECTIONS.items() if sec != "production" for fn in fns}
    assert {n.split("-", 2)[2] for n in page["names"] if n.startswith("master-crew-")} == set(rbac.SECTIONS) - {"production"}
