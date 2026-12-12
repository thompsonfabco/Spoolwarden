"""Server wave 2, auth group: route rules the Operator role and the inventory screens agree on (RTA-X0080, RTA-X0081)."""
from __future__ import annotations

import pytest

from spoolwarden.enterprise import rbac

# the Hub page's inventory read routes that must have an RBAC rule (X0080)
INVENTORY_READS = ("/setup/api/inventory/state", "/setup/api/inventory/restore-preview", "/setup/api/inventory/klipper",
                   "/setup/api/inventory/fields/spool", "/setup/api/inventory/currency", "/setup/api/inventory/vendors")


@pytest.mark.parametrize("path", INVENTORY_READS)
def test_x0080_inventory_reads_have_a_rule_and_the_operator_and_viewer_pass(path):
    perm = rbac.route_permission("GET", path)
    assert perm is not None, path
    for role in ("administrator", "operator", "viewer"):
        assert rbac.allows(role, *perm), (role, path, perm)


@pytest.mark.parametrize("path", ("/setup/api/inventory/currency", "/setup/api/inventory/fields/spool/colour",
                                  "/setup/api/inventory/vendors/3"))
def test_x0080_inventory_writes_keep_the_settings_right(path):
    assert rbac.route_permission("POST", path) == ("system.settings", rbac.RW)
    assert not rbac.allows("viewer", "system.settings", rbac.RW)


def test_x0081_web_intake_read_takes_the_same_right_as_the_kit_api_read():
    assert rbac.route_permission("POST", "/intake/api/read") == rbac.route_permission("POST", "/api/intake/read")
    assert rbac.allows("operator", *rbac.route_permission("POST", "/intake/api/read"))


def test_x0081_the_reader_token_routes_keep_the_readers_right():
    assert rbac.route_permission("GET", "/api/readers")[0] == "devices.readers"
