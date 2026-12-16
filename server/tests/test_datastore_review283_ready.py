"""Restore checks include database mode and inventory even with an ignored emergency file."""
import pytest

from spoolwarden import hub_ready, status


@pytest.mark.parametrize("marker", [False, True])
@pytest.mark.parametrize("mode_state, inventory_failure, expected", [
    (status.OK, None, []),
    (status.FAIL, None, ["hub.datastore-mode"]),
    (status.OK, "hub.inventory", ["hub.inventory"]),
    (status.OK, "hub.inventory-unfinished", ["hub.inventory-unfinished"]),
    (status.FAIL, "hub.inventory", ["hub.datastore-mode", "hub.inventory"]),
    (status.FAIL, "hub.inventory-unfinished", ["hub.datastore-mode", "hub.inventory-unfinished"]),
])
def test_restore_reaches_inventory_and_stops_before_slow_checks(monkeypatch, marker, mode_state,
                                                               inventory_failure, expected):
    def rows(cfg, *, live_key):
        assert live_key is False
        yield status.Row(status.OK, "API answering", key="hub.api")
        yield status.Row(mode_state, "database mode", key="hub.datastore-mode")
        if marker:
            yield status.Row(status.FAIL, "ignored override", key="hub.ignored-emergency-files")
        if inventory_failure != "hub.inventory":
            yield status.Row(status.OK, "inventory answering", key="hub.inventory")
        if inventory_failure:
            yield status.Row(status.FAIL, "inventory unavailable", key=inventory_failure)
        yield status.Row(status.FAIL, "certificate missing", key="hub.certificate")
        pytest.fail("restore continued into slow checks")

    monkeypatch.setattr(status, "rows", rows)
    assert [row.key for row in hub_ready.failing()] == expected
