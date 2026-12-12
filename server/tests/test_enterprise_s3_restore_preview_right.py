"""Server wave 3, auth group: the restore preview (the import report of a pending backup) is a backups read, which the
Viewer role does not have (review note on RTA-X0080)."""
from __future__ import annotations

from spoolwarden.enterprise import rbac


def test_restore_preview_is_a_backups_read_the_viewer_does_not_have():
    perm = rbac.route_permission("GET", "/setup/api/inventory/restore-preview")
    assert perm == ("system.backups", rbac.RO)
    assert not rbac.allows("viewer", *perm)
    assert rbac.allows("operator", *perm) and rbac.allows("administrator", *perm)


def test_the_other_inventory_reads_keep_the_inventory_right():
    assert rbac.route_permission("GET", "/setup/api/inventory/state") == ("spools.inventory", rbac.RO)
