"""Server wave 3, auth group: route rules that match their Hub API twin (RTA-X0292, RTA-X0293)."""
from __future__ import annotations

import pytest

from spoolwarden.enterprise import rbac


def test_x0292_a_vendor_rename_takes_the_same_right_on_the_page_and_the_hub_api():
    page = rbac.route_permission("POST", "/setup/api/inventory/vendors/3")
    assert page == rbac.route_permission("PATCH", "/api/vendors/3") == ("spools.inventory", rbac.RW)
    assert rbac.allows("operator", *page) and not rbac.allows("viewer", *page)


@pytest.mark.parametrize("path", ("/setup/api/inventory/vendors/3/delete", "/setup/api/inventory/filaments/3/delete"))
def test_x0292_the_page_deletes_keep_the_settings_right_like_the_hub_api(path):
    assert rbac.route_permission("POST", path) == ("system.settings", rbac.RW)
    assert rbac.route_permission("DELETE", "/api/vendors/3") == ("system.settings", rbac.RW)


def test_x0293_the_phone_web_apps_preset_updates_list_takes_the_hub_api_twins_right():
    web = rbac.route_permission("GET", "/intake/api/updates")
    assert web == rbac.route_permission("GET", "/api/profiles/updates") == ("presets.manage", rbac.RO)
    for role in ("device-intake", "operator", "viewer"):
        assert rbac.allows(role, *web), role


def test_x0293_accepting_preset_updates_keeps_its_right():
    assert rbac.route_permission("POST", "/intake/api/updates_accept") == ("presets.manage", rbac.RW)
