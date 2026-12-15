"""A refused history is neither empty nor a reason to repeat an already saved intake."""
import io
import json
import urllib.error
from unittest.mock import Mock

import pytest

from spoolwarden import config, csv_io, datastore_mode as dm, intake_history, orders_import, reorder
from spoolwarden.cli import config_items
from spoolwarden.setup_console import general_tab
from spoolwarden.web import mcp_tools, slots


@pytest.fixture
def refused():
    return dm.DatastoreRefused("sealed_source", "/private/history", mode=dm.HOME)


@pytest.mark.parametrize("source", ["orders", "usage"])
def test_reorder_preserves_refusal_but_tolerates_missing_data(source, refused, monkeypatch):
    read = Mock(side_effect=refused)
    if source == "orders":
        monkeypatch.setattr(orders_import, "load_orders", read)
        load = reorder._load_orders
    else:
        monkeypatch.setattr(reorder.analytics, "_collect_entries", read)

        def load():
            return reorder._collect_usage(30)

    with pytest.raises(dm.DatastoreRefused) as caught:
        load()
    assert caught.value is refused
    read.side_effect = FileNotFoundError()
    assert load() == []


def test_recent_export_cannot_skip_a_refused_record(monkeypatch, refused):
    ids = ["a" * 12, "b" * 12]
    monkeypatch.setattr(intake_history, "_ids_newest_first", lambda: ids)
    read = Mock(side_effect=[{"id": ids[0]}, refused])
    monkeypatch.setattr(intake_history, "_load", read)
    with pytest.raises(dm.DatastoreRefused) as caught:
        csv_io._export_recent()
    assert caught.value is refused
    assert read.call_count == 2
    read.side_effect = [OSError(), {"id": ids[1]}]
    assert ids[1] in csv_io._export_recent()


@pytest.mark.parametrize("step", ["list_records", "_ids_newest_first", "_size"])
def test_history_totals_never_show_false_zero_on_refusal(step, monkeypatch, refused, tmp_path):
    monkeypatch.setattr(intake_history, "_root", lambda: tmp_path)
    monkeypatch.setattr(intake_history, "_ids_newest_first", lambda: ["a" * 12])
    monkeypatch.setattr(intake_history, step, Mock(side_effect=refused))
    view = config_items if step == "list_records" else general_tab
    with pytest.raises(dm.DatastoreRefused) as caught:
        view._history_use()
    assert caught.value is refused


@pytest.mark.parametrize("partial", [[], [31, 32]])
def test_hub_intake_refusal_keeps_recovery_and_saved_ids(partial, refused, monkeypatch):
    monkeypatch.setattr(config, "load", lambda: {})
    kit = slots.KitApi("http://hub.invalid")
    monkeypatch.setattr(kit, "_token", lambda: "fixture")
    fields = dm.refusal_fields(refused)
    payload = {"error": fields.pop("code"), **fields, "detail": "/private/history"}
    if partial:
        payload["partial_spool_ids"] = partial
    failure = urllib.error.HTTPError("http://hub.invalid", 503, "Unavailable", {}, io.BytesIO(json.dumps(payload).encode()))
    request = Mock(side_effect=failure)
    monkeypatch.setattr(slots, "_http_json", request)
    tools = mcp_tools.Tools(Mock(), kit_api=kit, kit_writes=True)
    monkeypatch.setattr(tools, "_through_hub", lambda: True)
    with pytest.raises(slots.SlotError) as caught:
        tools.add_spools([{"name": "PETG"}], dry_run=False, via_hub=True)
    request.assert_called_once()
    exc = caught.value
    assert exc.http == 503 and exc.code == dm.REFUSAL_CODE
    assert exc.body["reason"] == refused.reason and exc.body["action"] == refused.action
    assert exc.body.get("partial_spool_ids", []) == partial
    assert "/private/history" not in str(exc.body)
    for text in (str(exc), mcp_tools.error_text(exc)):
        assert fields["message"] in text and refused.action in text
        assert "/private/history" not in text
        for sid in partial:
            assert str(sid) in text


def test_newer_hub_refusal_keeps_partial_result_without_unknown_diagnostics():
    exc = slots._datastore_error({"error": dm.REFUSAL_CODE, "reason": "future_reason",
                                  "action": "/private/action", "message": "/private/message",
                                  "partial_spool_ids": [41, 42]})
    assert exc.http == 503 and exc.body["partial_spool_ids"] == [41, 42]
    assert "/private" not in str(exc.body)
    for text in (str(exc), mcp_tools.error_text(exc)):
        assert "Check the Hub before retrying" in text
        assert "spools already added: [41, 42]" in text
        assert "/private" not in text


def test_history_refusal_keeps_other_settings_available(monkeypatch, refused):
    monkeypatch.setattr(config, "load", lambda: {"port": 9001})
    monkeypatch.setattr(general_tab, "_history_use", Mock(side_effect=refused))
    view = general_tab._view()
    assert view["port"] == 9001 and "appearance.theme" in view["values"]
    assert view["intake_history"] == {"available": False, **dm.refusal_fields(refused)}
    assert "/private/history" not in str(view["intake_history"])


def test_phone_keeps_public_refusal_and_already_saved_ids(refused):
    from spoolwarden.web.intake.routes import IntakeRoutesMixin

    fields = dm.refusal_fields(refused)
    body = {**fields, "partial_spool_ids": [45, 46], "detail": "/private/history"}
    exc = slots.SlotError("private message", http=503, code=dm.REFUSAL_CODE, body=body)
    response = IntakeRoutesMixin._kit_refusal(exc)
    assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
    data = json.loads(response.body)
    assert data["error"] == dm.REFUSAL_CODE
    for key in ("code", "mode", "reason", "action", "partial_spool_ids"):
        assert data[key] == body[key]
    assert "private" not in str(data)
