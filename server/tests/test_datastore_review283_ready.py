"""Restore readiness must reach inventory even when database diagnostics precede it."""
import pytest

from spoolwarden import hub_ready, status


@pytest.mark.parametrize("marker", [False, True])
@pytest.mark.parametrize("key", ["hub.inventory", "hub.inventory-unfinished"])
def test_restore_reaches_inventory_and_stops_before_slow_checks(monkeypatch, marker, key):
    failure = status.Row(status.FAIL, "inventory unavailable", key=key)

    def rows(cfg, *, live_key):
        assert live_key is False
        yield status.Row(status.OK, "API answering", key="hub.api")
        yield status.Row(status.FAIL, "database diagnostic", key="hub.datastore-mode")
        if marker:
            yield status.Row(status.FAIL, "ignored override", key="hub.ignored-emergency-files")
        if key == "hub.inventory-unfinished":
            yield status.Row(status.OK, "inventory answering", key="hub.inventory")
        yield failure
        yield status.Row(status.FAIL, "certificate missing", key="hub.certificate")
        pytest.fail("restore continued into slow checks")

    monkeypatch.setattr(status, "rows", rows)
    assert hub_ready.failing() == [failure]
