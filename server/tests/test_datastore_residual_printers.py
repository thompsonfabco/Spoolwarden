"""Printer views and slot selection must distinguish a native refusal from an unavailable report."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.api import middleware, routes_printers
from spoolwarden.bridge import auto_slot
from spoolwarden.inventory_client import InventoryError
from spoolwarden.setup_console import printers_tab


@pytest.mark.parametrize("path", ["model", "summary", "status", "setup", "adapter", "sealed"])
def test_native_refusal_reaches_printer_caller(monkeypatch, path, caplog):
    printer = SimpleNamespace(serial="printer", family="klipper", configured=True, state="online", model="fallback")
    manager = Mock()
    refusal = dm.DatastoreRefused("migrating", mode=dm.MIGRATING)
    error = InventoryError("private-location", 503, dm.refusal_fields(refusal))
    if path == "sealed":
        read = Mock(side_effect=error)
        monkeypatch.setattr(auto_slot.storage, "current", read)
    else:
        method = {"model": "model", "adapter": "model", "setup": "status"}.get(path, path)
        read = getattr(manager, method)
        read.side_effect = error

    with pytest.raises(dm.DatastoreRefused) as caught:
        if path == "sealed":
            auto_slot._sealed(None)
        elif path == "adapter":
            auto_slot._adapter_for(manager, printer.serial, printer)
        elif path == "model":
            routes_printers._klipper_model_name(printer, manager)
        elif path == "setup":
            printers_tab.printer_states(SimpleNamespace(printers=manager), [vars(printer)])
        else:
            routes_printers._printer_view(printer, manager)

    read.assert_called_once()
    response = middleware._to_response(caught.value)
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["reason"] == "migrating" and body["action"] == refusal.action
    assert "private-location" not in caplog.text and b"private-location" not in response.body


def test_ordinary_printer_outage_keeps_best_effort_views(monkeypatch):
    printer = SimpleNamespace(serial="printer", family="klipper", configured=True, state="offline", model="fallback")
    manager = Mock()
    error = InventoryError("offline", 503, {})
    manager.model.side_effect = manager.status.side_effect = error
    monkeypatch.setattr(auto_slot.storage, "current", Mock(side_effect=error))
    assert routes_printers._klipper_model_name(printer, manager) == "fallback"
    assert auto_slot._adapter_for(manager, printer.serial, printer) is None
    assert auto_slot._sealed(None) == auto_slot.loading.SEALED
    row, = printers_tab.printer_states(SimpleNamespace(printers=manager), [vars(printer)])
    assert row["slots"] is None and row["job"] is None
