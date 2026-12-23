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
  segmented:({name,options})=>{names.push(name);return {control:name,words:options.map(o=>o.label),addEventListener:()=>{}};}};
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


def _level_words(role, functions):
    """The wording a built-in card owes each function: the level the stored role gives it."""
    levels = rbac.permission_levels(role["sections"], role["functions"])
    words = {rbac.NA: "ent_perm_na_title", rbac.RO: "ent_perm_ro_title", rbac.RW: "ent_perm_rw_title"}
    return {fn: words[levels[fn]] for fn in functions}


def test_builtin_cards_are_plain_text_and_custom_cards_save(profile):
    schema = _rbac_schema()
    devices = [{**role, "baseline": "0" * 64} for role in rbac.DEVICE_ROLES.values()]     # listed as seeded rows
    crew = {"id": "crew", "name": "Crew", "builtin": False, "baseline": "1" * 64}
    page = _page({"roles": [*devices, crew], "builtin_roles": schema["builtin_roles"], "sections": schema["sections"]})
    expected = [fn for fns in schema["sections"].values() for fn in fns]
    assert "production.fleet.view" in expected
    stored = {role["name"]: role for role in (*schema["builtin_roles"].values(), *devices)}
    assert len(stored) == 11
    assert {n.split("-")[1] for n in page["names"]} == {"crew"}     # no control at all on a built-in card
    assert _functions(page["names"], "crew") == set(expected)
    # no control that sets every production function at once
    assert {n.split("-", 2)[2] for n in page["names"] if n.startswith("master-crew-")} == set(schema["sections"]) - {"production"}
    cards = {_by_class(card, "ent__role-name")[0]["props"]["textContent"]: card for card in page["cards"]}
    assert set(cards) == {*stored, "Crew"}
    for name, card in cards.items():
        actions = _by_class(card, "ent__actions")[0]["kids"]
        if name == "Crew":
            assert [button["cls"] for button in actions] == ["btn--primary", "danger"]     # Save, Delete
            assert not {"role", "aria-labelledby", "aria-describedby"} & set(card["props"])
            controls = [e for e in _walk(card) if "control" in e]     # they keep the short words, not the full ones
            assert len(controls) == len(page["names"])
            assert all(c["words"] == ["ent_perm_na", "ent_perm_ro", "ent_perm_rw"] for c in controls)
            continue
        assert actions == [None, None], name     # neither Save nor Delete
        title, hints = _by_class(card, "ent__role-name")[0], _by_class(card, "field__hint")
        assert card["props"]["role"] == "group"
        assert card["props"]["aria-labelledby"] == title["props"]["id"]
        assert [h["props"]["textContent"] for h in hints] == ["ent_role_builtin_hint"]     # once per card
        assert card["props"]["aria-describedby"] == hints[0]["props"]["id"]
        for head in _by_class(card, "ent__section-head"):     # the section's name alone, no level
            assert [kid["props"]["class"] for kid in head["kids"] if kid] == ["ent__section-title"], name
        rows = _by_class(card, "ent__func-row")
        assert [_by_class(row, "ent__func-name")[0]["props"]["textContent"] for row in rows] == expected
        levels = {_by_class(row, "ent__func-name")[0]["props"]["textContent"]:
                  _by_class(row, "ent__func-level")[0]["props"]["textContent"] for row in rows}
        assert levels == _level_words(stored[name], expected), name
        assert len(_by_class(card, "ent__func-level")) == len(expected)
    ids = [e["props"]["id"] for card in page["cards"] for e in _walk(card) if "id" in e.get("props", {})]
    assert len(ids) == len(set(ids)) == 2 * len(stored)
    assert [post["body"]["id"] for post in page["posts"]] == ["crew"]     # the only Save on the page
    assert page["posts"][0]["body"]["baseline"] == crew["baseline"]


def test_the_level_words_have_their_style_rule():
    css = (SERVER / "spoolwarden/setup_static/setup_enterprise.css").read_text(encoding="utf-8")
    rule = ".ent__func-level { font-size: var(--fs-s); line-height: var(--lh-body); font-weight: var(--fw-label); }"
    assert rule in css.splitlines()
    # a level that wraps below its function's name sits closer to that name than to the next row
    row = (".ent__func-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; "
           "gap: var(--s1) var(--s2); }")
    between = ".ent__funcs { display: grid; gap: var(--s2); padding-left: var(--s4); }"
    assert row in css.splitlines() and between in css.splitlines()


def test_the_page_fallback_sections_match_the_role_schema():
    role = {"id": "crew", "name": "Crew", "sections": {}, "functions": {}}   # one custom card to read the rows from
    page = _page({"roles": [role], "sections": {}})
    assert _functions(page["names"], "crew") == {
        fn for sec, fns in rbac.SECTIONS.items() if sec != "production" for fn in fns}
    assert {n.split("-", 2)[2] for n in page["names"] if n.startswith("master-crew-")} == set(rbac.SECTIONS) - {"production"}
