"""The last mends of stage 1: one view context per spool list, what a kept copy and a nightly without a name say,
a mounted single file, a deadlocked trail shut, and an LDAP pass during an update."""
from __future__ import annotations

from spoolwarden import inventory
from test_hub_page_audit import hub_app  # noqa: F401 - a fixture
from test_hub_spools_checked_out import get, made  # noqa: F401 - a fixture and its helper


def test_a_spool_list_reads_the_registry_and_alert_settings_once(hub_app, made, monkeypatch):  # noqa: F811
    reads, real = [], inventory.view_context       # one entry per context built
    monkeypatch.setattr(inventory, "view_context", lambda: (reads.append(1), real())[1])
    answer = get(hub_app, "spools")
    assert answer.status_code == 200 and len(answer.json()["spools"]) > 1, answer.text
    assert len(reads) == 1
