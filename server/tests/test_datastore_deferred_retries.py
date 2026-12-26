"""Refusals in CSV exports and optional printer updates after a completed move."""
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest
from test_setup_page import CODE, app, client, env, helper, manager  # noqa: F401 (fixtures)

from spoolwarden import csv_io, datastore_mode as dm
from spoolwarden.bridge.klipper import loads
from spoolwarden.inventory_backends import CompatibleClient
from spoolwarden.inventory_client import InventoryError


@pytest.fixture(params=["direct", "native"])
def refused(request):
    exc = dm.DatastoreRefused("sealed_source", "/private/store", mode=dm.HOME)
    if request.param == "native":
        return InventoryError("/private/store", 503, dm.refusal_fields(exc))
    return exc


@pytest.mark.parametrize("name", ["inventory-spools", "spoolman-spools", "spoolman-filaments"])
def test_long_http_refusal_survives_export(monkeypatch, name):
    exc = dm.DatastoreRefused("cutover_row", "/private/db", mode=dm.RECOVERY_REQUIRED)
    fields = dm.refusal_fields(exc)
    fields["action"] = "Restore the record. " * 24
    body = io.BytesIO(json.dumps(fields).encode())
    sm = SimpleNamespace(base_url="http://inventory.invalid", timeout=2)
    error = HTTPError(sm.base_url, 503, "unavailable", {}, body)
    monkeypatch.setattr(csv_io.urllib.request, "urlopen", Mock(side_effect=error))
    with pytest.raises(dm.DatastoreRefused) as caught:
        csv_io.export_csv(name, sm=sm)
    assert caught.value.reason == "cutover_row"
    assert caught.value.action == fields["action"]


def test_compatible_export_retains_refusal(refused):
    transport = Mock(side_effect=refused)
    sm = CompatibleClient("http://inventory.invalid", 2, Mock(), csv_export=transport)
    with pytest.raises(dm.DatastoreRefused) as caught:
        csv_io.export_csv("inventory-spools", sm=sm)
    transport.assert_called_once()
    assert caught.value.reason == "sealed_source"
    assert caught.value.action == dm.ACTIONS["sealed_source"]


@pytest.mark.parametrize("live", [False, True])
def test_printer_export_reports_refused_slots(monkeypatch, refused, live):
    printer = SimpleNamespace(serial="p", ip="", configured=True, model="test")
    monkeypatch.setattr(csv_io.registry, "load", lambda: {"p": printer})
    monkeypatch.setattr(csv_io.registry, "display_name", lambda p: "Printer")
    monkeypatch.setattr(csv_io.inventory, "view_context", Mock())
    read = Mock(side_effect=refused)
    monkeypatch.setattr(csv_io, "inventory_provider", lambda sm: SimpleNamespace(list_spools=read))
    manager = SimpleNamespace(status=read) if live else None
    with pytest.raises(dm.DatastoreRefused) as caught:
        csv_io.export_csv("printers", sm=Mock(), printers_mgr=manager)
    read.assert_called_once()
    assert caught.value.reason == "sealed_source"
    assert caught.value.action == dm.ACTIONS["sealed_source"]


@pytest.fixture
def worker(monkeypatch):
    k = loads.LoadsMixin()
    k.add_listener = Mock()
    k._loads_init()
    k.sm = Mock()
    k.sm.list_spools.return_value = []      # no spool is at any slot's location
    k._conn = lambda pid: SimpleNamespace(state="offline")
    k._location = lambda pid, label: "Printer-" + label
    k.forget_spools = Mock()
    k._seen["p"] = {"T0": 7}
    printer = loads.registry.Printer("p", name="Printer", family="klipper", configured=True)
    monkeypatch.setattr(loads.registry, "load", lambda: {"p": printer})
    monkeypatch.setattr(loads, "inventory_provider", lambda sm: sm)
    monkeypatch.setattr(loads.loading, "inventory_provider", lambda sm: sm)
    k.sm.get_spool.return_value = {
        "id": 7, "location": "Shelf", "remaining_weight": 750, "extra": {},
        "filament": {"id": 3, "name": "Grey", "material": "PLA", "weight": 1000},
    }
    return k


def _assert_warning(caplog):
    assert "publish lane_data refused" in caplog.text
    assert "sealed_source" in caplog.text and dm.ACTIONS["sealed_source"] in caplog.text
    assert "/private/store" not in caplog.text


@pytest.mark.parametrize("operation", ["unload", "clear", "return_spool"])
def test_offline_move_survives_model_refusal(monkeypatch, worker, caplog, operation):
    worker.model = Mock(side_effect=dm.DatastoreRefused("sealed_source", "M26 /private/store"))
    spool = {"id": 7, "location": "Printer-T0"}
    if operation == "return_spool":
        monkeypatch.setattr(loads.loading, "_spool", lambda sm, sid: spool)
        move = Mock(return_value={"location": "Shelf"})
        monkeypatch.setattr(loads.inventory, "return_spool", move)
        assert worker.return_spool(worker.sm, "p", 7)["printer_notified"] is False
        assert worker._returned["p"]["T0"] == 7
    else:
        monkeypatch.setattr(loads.loading, "occupants", lambda sm, loc: [spool])
        move = Mock(return_value=[{"id": 7, "location": "Shelf"}])
        monkeypatch.setattr(loads.loading, "send_back", move)
        getattr(worker, operation)(worker.sm, "p", "T0", dry=False)
    move.assert_called_once()
    assert worker._seen["p"]["T0"] is None
    _assert_warning(caplog)


def test_follow_records_success_despite_registry_refusal(monkeypatch, worker, caplog):
    worker._seen["p"]["T0"] = None
    worker._move = Mock()
    refusal = dm.DatastoreRefused("sealed_source", "S04 /private/store")
    monkeypatch.setattr(loads.registry, "load", Mock(side_effect=refusal))
    assert worker._follow_slot("p", "T0", 7)
    worker._move.assert_called_once_with("p", "T0", 7, dry=False)
    assert worker._seen["p"]["T0"] == 7 and not worker._follow_fail
    _assert_warning(caplog)


def test_publish_spool_refusal_is_redacted(monkeypatch, worker, refused, caplog):
    worker.model = lambda pid: (None, None, object())
    monkeypatch.setattr(loads.lanes, "should_publish", lambda p, adapter: True)
    worker.slots = lambda pid: [SimpleNamespace(slots=[SimpleNamespace(spool_id=7)])]
    worker.sm.get_spool.side_effect = refused
    worker._publish("p")
    worker.sm.get_spool.assert_called_once_with(7)
    _assert_warning(caplog)


def test_location_counts_preserve_refusal(monkeypatch, refused):
    from spoolwarden import storage_api

    read = Mock(side_effect=refused)
    monkeypatch.setattr(storage_api.inventory, "_used_locations", read)
    with pytest.raises(dm.DatastoreRefused) as caught:
        storage_api.taken_or_unknown(Mock())
    assert caught.value.reason == "sealed_source"
    read.side_effect = InventoryError("offline", 503, {})
    assert storage_api.taken_or_unknown(Mock()) is None


@pytest.mark.parametrize("surface", ["cli", "api", "setup"])
def test_export_surfaces_report_native_refusal(monkeypatch, capsys, surface, app):
    from starlette.testclient import TestClient
    from spoolwarden import cli, config, history_cli, output, pairing
    from spoolwarden.api import create_app
    from spoolwarden.setup_console import history_tab
    from spoolwarden.inventory_client import InventoryClient

    sm = InventoryClient("http://inventory.invalid")
    fields = dm.refusal_fields(dm.DatastoreRefused("cutover_row", "/private/db", mode=dm.RECOVERY_REQUIRED))
    fields["message"] = "database /private/db refused"
    error = HTTPError(sm.base_url, 503, "unavailable", {}, io.BytesIO(json.dumps(fields).encode()))
    http = Mock(side_effect=error)
    monkeypatch.setattr(csv_io.urllib.request, "urlopen", http)
    if surface == "cli":
        monkeypatch.setattr(history_cli, "_need_root", lambda *_: None)
        capsys.readouterr()
        rc = cli.main(["--json", "export", "spoolman-spools"], sm_factory=lambda: sm)
        assert rc == output.FAILED
        reply = json.loads(capsys.readouterr().out)
    else:
        if surface == "setup":
            monkeypatch.setattr(history_tab, "_spoolman", lambda page: sm)
            response = client(app).get("/setup/api/export/spoolman-spools.csv", headers={"X-Setup-Code": CODE})
        else:
            pairing.make_cert("fkhost", [], config.paths().etc)
            api = TestClient(create_app(sm=sm))
            headers = {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue().code)}
            response = api.get("/api/export/inventory-spools.csv", headers=headers)
        assert response.status_code == 503, response.text
        reply = response.json()
    assert http.called
    assert reply["reason"] == "cutover_row" and reply["action"] == fields["action"]
    assert "/private/db" not in json.dumps(reply)


@pytest.mark.parametrize("reason,mode,action", [
    ("recovery_required", dm.HOME, dm.HOME_PG_ACTION),
    ("migrating", dm.MIGRATING, dm.BUSY_ACTION),
    ("recovery_required", dm.HOME, "read /private/store"),
])
def test_compatible_export_allows_only_known_actions(reason, mode, action):
    exc = dm.DatastoreRefused(reason, "/private/store", mode=mode, action=action)
    transport = Mock(side_effect=InventoryError("/private/store", 503, dm.refusal_fields(exc)))
    sm = CompatibleClient("http://inventory.invalid", 2, Mock(), csv_export=transport)
    with pytest.raises(dm.DatastoreRefused) as caught:
        csv_io.export_csv("inventory-spools", sm=sm)
    assert caught.value.reason == reason and caught.value.mode == mode
    assert caught.value.action == (dm.ACTIONS[reason] if "/private/" in action else action)
    assert "/private/store" not in json.dumps(dm.refusal_fields(caught.value))


def test_connected_return_survives_refused_target(monkeypatch, worker, caplog):
    worker._conn = lambda pid: SimpleNamespace(state="connected")
    worker._publish = Mock()
    spool = {"id": 7, "location": "Printer-T0"}
    monkeypatch.setattr(loads.loading, "_spool", lambda sm, sid: spool)
    move = Mock(return_value={"location": "Shelf"})
    monkeypatch.setattr(loads.inventory, "return_spool", move)

    def refused_target(pid, label):
        move.assert_called_once()
        raise dm.DatastoreRefused("sealed_source", "M26 /private/store")

    worker._target = refused_target
    result = worker.return_spool(worker.sm, "p", 7)
    assert result["printer_notified"] is False and result["location"] == "Shelf"
    assert worker._returned["p"]["T0"] == 7 and worker._seen["p"]["T0"] is None
    worker._publish.assert_called_once_with("p")
    assert "clear printer after return refused" in caplog.text
    assert "sealed_source" in caplog.text and dm.ACTIONS["sealed_source"] in caplog.text
    assert "/private/store" not in caplog.text
