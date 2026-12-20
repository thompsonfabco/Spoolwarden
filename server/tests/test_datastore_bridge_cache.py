"""A refused inventory read must reach the printer export without refreshing stale slots."""
from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import csv_io, datastore_mode as dm
from spoolwarden.bridge import connection
from spoolwarden.bridge.klipper import manager
from spoolwarden.inventory_client import InventoryError


@pytest.fixture(params=["bambu", "klipper"])
def bridge(request, monkeypatch):
    printer = SimpleNamespace(serial="P1", name="Printer", configured=True, ip="", model="", family=request.param)
    monkeypatch.setattr(csv_io.registry, "load", lambda: {"P1": printer})
    if request.param == "bambu":
        module = connection
        family = connection.Manager(connection.paho_client, Mock())
        family._conns["P1"] = SimpleNamespace(report=lambda: {})
    else:
        module = manager
        family = manager.KlipperFamily(Mock())
        family._conns["P1"] = SimpleNamespace(lock=Lock(), status={}, updated=0, message="",
                                              effective_state=lambda: "connected")
        monkeypatch.setattr(family, "slots", lambda pid: [])
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=clock))
    read = Mock(return_value=[{"id": 1}])
    monkeypatch.setattr(module, "inventory_provider", lambda sm: SimpleNamespace(list_spools=read))
    return family, clock, read


def _snapshot(family):
    if isinstance(family, connection.Manager):
        return family._spools_at, list(family._spools)
    return family._spools[0], list(family._spools[1])


@pytest.mark.parametrize("expired", [False, True], ids=["cold", "expired"])
@pytest.mark.parametrize("native", [False, True], ids=["direct", "native"])
def test_printer_export_refuses_and_retries_immediately(bridge, expired, native):
    family, clock, read = bridge
    if expired:
        assert family._spool_list() == [{"id": 1}]
        clock.return_value += max(connection.SPOOL_TTL, manager.SPOOL_CACHE) + 1
    else:
        clock.return_value = 10.0  # A cold cache at early boot has no successful read yet.
    before = _snapshot(family)
    refusal = dm.DatastoreRefused("migrating", mode=dm.MIGRATING)
    error = InventoryError("maintenance", 503, dm.refusal_fields(refusal)) if native else refusal
    read.side_effect = [error, [{"id": 2}]]
    with pytest.raises(dm.DatastoreRefused) as caught:
        csv_io.export_csv("printers", printers_mgr=family)
    assert caught.value.reason == "migrating" and caught.value.action == refusal.action
    assert _snapshot(family) == before
    assert family._spool_list() == [{"id": 2}]
    assert _snapshot(family)[0] == clock.return_value


def test_ordinary_outage_keeps_cached_spools_and_retry_delay(bridge):
    family, clock, read = bridge
    assert family._spool_list() == [{"id": 1}]
    clock.return_value += max(connection.SPOOL_TTL, manager.SPOOL_CACHE) + 1
    read.side_effect = [InventoryError("offline", 503, {}), [{"id": 2}]]
    assert family._spool_list() == [{"id": 1}]
    assert family._spool_list() == [{"id": 1}]
    assert read.call_count == 2
    clock.return_value += (connection.SPOOL_TTL if isinstance(family, connection.Manager) else manager.SPOOL_RETRY) + 1
    assert family._spool_list() == [{"id": 2}]


@pytest.mark.parametrize("bridge", ["klipper"], indirect=True)
def test_klipper_early_outage_at_zero_cache_timestamp_keeps_retry_delay(bridge):
    family, clock, read = bridge
    clock.return_value = 25.0  # Backdating a failed read by 30 minus 5 seconds yields zero.
    read.side_effect = [InventoryError("offline", 503, {}), [{"id": 2}]]
    assert family._spool_list() == []
    assert read.call_count == 1
    clock.return_value = 29.0
    assert family._spool_list() == []
    assert read.call_count == 1
    clock.return_value = 30.0
    assert family._spool_list() == [{"id": 2}]
    assert read.call_count == 2
