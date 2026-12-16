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
    tools = mcp_tools.Tools(Mock(), kit_writes=True)
    kit = tools.kit()
    kit.base = "http://hub.invalid"
    monkeypatch.setattr(kit, "_token", lambda: "fixture")
    fields = dm.refusal_fields(refused)
    payload = {"error": fields.pop("code"), **fields, "detail": "/private/history"}
    if partial:
        payload["partial_spool_ids"] = partial
    failure = urllib.error.HTTPError("http://hub.invalid", 503, "Unavailable", {}, io.BytesIO(json.dumps(payload).encode()))
    request = Mock(side_effect=failure)
    monkeypatch.setattr(slots, "_http_json", request)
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


@pytest.fixture
def phone(monkeypatch, refused):
    from spoolwarden.web.intake.app import IntakeApp

    monkeypatch.setattr(config, "load", lambda: {})
    web = IntakeApp.__new__(IntakeApp)
    web._lan = web._origin_ok = lambda request: True
    web._public_policy = lambda: None
    web._kit = None
    web.kit.base = "http://hub.invalid"
    monkeypatch.setattr(web.kit, "_token", lambda: "fixture")
    payload = {**dm.refusal_fields(refused), "error": dm.REFUSAL_CODE, "message": "/private/history",
               "partial_spool_ids": [81]}

    def refuse(*args, **kwargs):
        raise urllib.error.HTTPError("http://hub.invalid", 503, "Unavailable", {}, io.BytesIO(json.dumps(payload).encode()))

    monkeypatch.setattr(slots, "_http_json", refuse)
    monkeypatch.setattr(slots.urllib.request, "urlopen", refuse)
    return web


def _check_phone_response(endpoint, path, refused, *, url=None, body=None):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    client = TestClient(Starlette(routes=[Route(path, endpoint, methods=["GET", "POST"])]))
    response = client.get(url or path) if body is None else client.post(url or path, json=body)
    assert response.status_code == 503, response.text
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["code"] == dm.REFUSAL_CODE and data["partial_spool_ids"] == [81]
    assert data["reason"] == refused.reason and data["mode"] == refused.mode and data["action"] == refused.action
    assert "/private" not in response.text


@pytest.mark.parametrize("handler,operation", [
    ("line_add", "add_filaments_to_line"), ("line_new", "add_line"), ("generate", "generate"),
    ("updates_accept", "accept_preset_updates"), ("restore_deleted", "restore_deleted_presets"),
])
def test_preset_proxy_keeps_hub_refusal(phone, refused, handler, operation):
    phone.tools = Mock()
    getattr(phone.tools, operation).side_effect = lambda *args: phone.kit.post("/api/presets", {})
    body = {"line": "PLA", "ids": [1], "name": "PLA", "vendor": "Example", "bs_template": "PLA"}
    _check_phone_response(phone.api(getattr(phone, handler)), "/intake/api/" + handler, refused, body=body)


@pytest.mark.parametrize("name", ["usage.csv", "recent.csv"])
def test_export_preserves_sanitized_raw_refusal(phone, refused, name):
    _check_phone_response(phone.api(phone.export_twin), "/intake/api/export/{name}", refused,
                          url="/intake/api/export/" + name)


@pytest.mark.parametrize("stage", ["orders", "cap"])
def test_label_read_refusal_is_not_an_empty_history_or_bad_request(phone, refused, stage):
    async def read(request):
        return phone._orders() if stage == "orders" else phone._make_cap_charge()()

    _check_phone_response(phone.api(read), "/intake/api/read", refused, body={})
    phone.kit.get = Mock(side_effect=slots.SlotError("offline", code="unreachable"))
    assert phone._orders() == []


def test_non_auto_printer_proxy_keeps_hub_refusal(phone, refused):
    from spoolwarden.web.printers_app import PrintersApp

    printers = PrintersApp.__new__(PrintersApp)
    printers.intake, printers._kit = phone, phone.kit
    _check_phone_response(printers.guard(printers.usage), "/intake/api/printers/{id}/usage", refused,
                          url="/intake/api/printers/example/usage")


def test_reader_settings_remain_open_on_history_refusal(monkeypatch, refused):
    from spoolwarden import share_corrections
    from spoolwarden.cli import config_menu

    monkeypatch.setattr(intake_history, "list_records", Mock(side_effect=refused))
    monkeypatch.setattr(share_corrections, "state", lambda cfg: {})
    menu = config_menu._ConfigMenu(config.load(), Mock())
    screen, targets = menu.group_screen("reader")
    text = screen.rows[targets.index("keep")].value
    assert refused.action in text and "Now 0" not in text and "/private" not in text
    assert "share_corrections" in targets


@pytest.mark.parametrize("store", ["S15", "S10"])
def test_setup_state_keeps_unaffected_sections_available(monkeypatch, refused, store, tmp_path):
    from spoolwarden import cli, modules
    from test_setup_page import Helper, client, make

    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setenv("SPOOLWARDEN_SETUP_RUN", str(tmp_path / "run"))
    cfg = config.load()
    modules.native_settings(cfg)
    cfg["modules"] = {n: n in modules.MODES["server"] for n in modules.MODULES}
    cfg["web"] = {**cfg["web"], "lan": ["192.0.2.0/24"]}
    config.save(cfg)
    hub = client(make([], Helper()))
    if store == "S15":
        monkeypatch.setattr(intake_history, "newest_spool", Mock(side_effect=refused))
    else:
        monkeypatch.setattr(cli, "_reads_today", Mock(side_effect=refused))
    response = hub.get("/setup/api/state")
    assert response.status_code == 200, response.text
    state = response.json()
    assert state["summaries"]["settings"] and "/private/history" not in response.text
    if store == "S15":
        assert state["summaries"]["recent"] == "Unavailable"
    else:
        reads = state["cloud_reads"]
        assert reads["available"] is False and reads["used"] is None and reads["limit"] == cfg["reads_per_day"]
        assert reads["reason"] == refused.reason and reads["action"] == refused.action
