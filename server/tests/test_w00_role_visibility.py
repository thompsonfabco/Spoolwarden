"""X0346. The role editor offers the approved profile without changing authorization."""
from __future__ import annotations

import copy

import pytest

from spoolwarden import config, demo
from spoolwarden.enterprise import rbac
from spoolwarden.plugins.print_management import service
from spoolwarden.setup_console.enterprise.context import _rbac_schema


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
