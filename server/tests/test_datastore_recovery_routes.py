"""Preserve printer outcomes and forward datastore refusals through inventory and device fallbacks."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import datastore_mode as dm, pairing, work_admission
from spoolwarden.api import middleware, router, routes_inventory
from spoolwarden.inventory_client import InventoryError


@pytest.mark.parametrize("phase", ["initial", "locked", "mark", "exit", "command_error"])
def test_barrier_refusal_preserves_command_outcome(phase, monkeypatch, caplog):
    refused = dm.DatastoreRefused("sealed_source", "private-path")
    # the guard runs before the lease, under it, for the mark file, and then twice more at exit (barrier, mark file)
    passed = {"initial": 0, "locked": 1, "mark": 2, "exit": 3, "command_error": 3}[phase]
    guard = Mock(side_effect=[None] * passed + [refused])
    write = Mock()
    monkeypatch.setattr(work_admission, "_guard_barrier", guard)
    monkeypatch.setattr(work_admission, "lease", lambda path: nullcontext())
    monkeypatch.setattr(work_admission.operational_state, "write", write)
    if phase in ("initial", "locked", "mark"):
        with pytest.raises(dm.DatastoreRefused) as caught:
            with work_admission.command("p"):
                pytest.fail("refused command was dispatched")
        assert caught.value is refused
        assert write.call_count == (phase == "mark")       # the barrier is written, its mark file refused
        return
    if phase == "command_error":
        with pytest.raises(RuntimeError, match="printer offline"):
            with work_admission.command("p"):
                raise RuntimeError("printer offline")
    else:
        with work_admission.command("p"):
            pass
    assert write.call_count == 2                            # the barrier and its mark, at entry only
    assert "sealed_source" in caplog.text and "private-path" not in caplog.text


@pytest.mark.parametrize("native", [True, False])
def test_inventory_state_cannot_report_a_refusal_as_nonempty(monkeypatch, native):
    refused = dm.DatastoreRefused("sealed_source", "private-path")
    error = InventoryError("unavailable", 503, dm.refusal_fields(refused)) if native else refused
    sm = SimpleNamespace(get=Mock(side_effect=error))
    monkeypatch.setattr(routes_inventory, "get_ctx", lambda request: SimpleNamespace(sm=sm))
    monkeypatch.setattr(routes_inventory, "_report", lambda: None)
    monkeypatch.setattr(routes_inventory.config, "load", lambda: {})
    monkeypatch.setattr(pairing, "authorize", lambda token, client=None: ("phone", None))
    client = TestClient(Starlette(routes=router.mount_routes(routes_inventory.ROUTES)))
    reply = client.get("/api/inventory/state", headers={"Authorization": "Bearer paired"})
    sm.get.assert_called_once_with("vendor?limit=1")
    assert reply.status_code == 503 and reply.headers["cache-control"] == "no-store"
    body = reply.json()
    assert body["error"] == dm.REFUSAL_CODE and body["reason"] == refused.reason
    assert body["action"] == refused.action and "private-path" not in reply.text


@pytest.mark.parametrize("lookup, default", [(middleware._device_name, "phone"), (middleware._is_intake_device, False)])
def test_device_lookup_falls_back_only_on_ordinary_errors(monkeypatch, lookup, default):
    refused = dm.DatastoreRefused("sealed_source")
    monkeypatch.setattr(pairing, "devices", Mock(side_effect=[OSError(), refused]))
    assert lookup("phone") == default
    with pytest.raises(dm.DatastoreRefused) as caught:
        lookup("phone")
    assert caught.value is refused


def test_inventory_state_still_tolerates_ordinary_errors():
    assert routes_inventory._safe("empty", Mock(side_effect=OSError()), False) is False
