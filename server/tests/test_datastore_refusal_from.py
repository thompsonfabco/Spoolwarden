"""Malformed native refusal fields still produce upstream failures."""
import json

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.api import middleware
from spoolwarden.inventory.spoolman_client import AddFailed, AddResult
from spoolwarden.inventory_client import InventoryError


def _assert_upstream_failure(exc):
    assert dm.refusal_from(exc) is None
    response = middleware._to_response(exc)
    assert response.status_code == 502
    body = json.loads(response.body)
    assert body["error"] == "spoolman_error"
    assert "private" not in body["message"]
    return body


@pytest.mark.parametrize("field", ["reason", "action", "hint", "mode"])
@pytest.mark.parametrize("bad", [
    ["private"], {"private": True}, None, 42, "private" + "x" * 10000,
    "private\x00", "private\n", "private\x7f", "private\x85",
], ids=["list", "object", "null", "number", "oversize", "nul", "newline", "delete", "c1"])
def test_malformed_native_fields_fail_closed(field, bad):
    body = dm.refusal_fields(dm.DatastoreRefused("sealed_source", mode=dm.HOME))
    body.update(action="private instructions", hint="private hint", message="private message")
    body[field] = bad
    exc = InventoryError("offline", 503, body)
    _assert_upstream_failure(exc)
    assert exc.status == 503


@pytest.mark.parametrize("fields", [{}, {"reason": "private_unknown"}])
def test_missing_or_unknown_reason_is_an_upstream_failure(fields):
    _assert_upstream_failure(InventoryError("offline", 503, {"code": dm.REFUSAL_CODE, **fields}))


def test_partial_add_keeps_ids_when_native_refusal_is_malformed():
    cause = InventoryError("offline", 503, {"code": dm.REFUSAL_CODE, "reason": []})
    with pytest.raises(AddFailed) as caught:
        raise AddFailed("add stopped", AddResult(spool_ids=[7])) from cause
    assert _assert_upstream_failure(caught.value)["partial_spool_ids"] == [7]
    assert caught.value.partial.spool_ids == [7]
    assert caught.value.__cause__.status == 503


@pytest.mark.parametrize("reason, action", [
    ("migrating", dm.BUSY_ACTION),
    ("recovery_required", dm.HOME_PG_ACTION),
    ("sealed_source", dm.RECORD_ACTIONS["sealed_source"]),
    ("cutover_row", dm.ACTIONS["cutover_row"]),
])
def test_valid_native_refusal_retains_specific_action(reason, action):
    direct = dm.DatastoreRefused(reason, "private path", action=action)
    assert dm.refusal_from(direct) is direct
    fields = dm.refusal_fields(direct)
    got = dm.refusal_from(InventoryError("offline", 503, dict(fields, hint="Try again later")))
    assert dm.refusal_fields(got) == fields


def test_optional_diagnostics_can_be_absent():
    body = {"code": dm.REFUSAL_CODE, "reason": "record_missing"}
    got = dm.refusal_from(InventoryError("offline", 503, body))
    assert got.mode == ""
    reparsed = dm.refusal_from(InventoryError("offline", 503, dm.refusal_fields(got)))
    assert dm.refusal_fields(reparsed) == dm.refusal_fields(got)
    assert got.reason == "record_missing" and got.action == dm.ACTIONS["record_missing"]


@pytest.mark.parametrize("status, code", [(502, dm.REFUSAL_CODE), (None, dm.REFUSAL_CODE), (503, "offline")])
def test_ordinary_errors_are_not_reclassified(status, code):
    assert dm.refusal_from(InventoryError("offline", status, {"code": code, "reason": []})) is None
