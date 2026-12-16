"""A refused count query must not hide saved locations or undo an acknowledged save."""
from unittest.mock import Mock

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_setup_page import env, post  # noqa: F401
from test_storage_api import FakeSm, _app_client, body_of, hub, listing, saved  # noqa: F401

from spoolwarden import config, datastore_mode as dm, inventory, pairing, storage, storage_api
from spoolwarden.inventory_client import InventoryError
from spoolwarden.web import mcp_tools
from spoolwarden.web.intake import IntakeApp


@pytest.fixture(autouse=True)
def storage_paths(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))


@pytest.fixture(params=["direct", "native"])
def refusal(request):
    exc = dm.DatastoreRefused("sealed_source", "/private/store", mode=dm.HOME)
    if request.param == "native":
        return InventoryError("/private/store", 503, dm.refusal_fields(exc))
    return exc


def _assert_partial(reply):
    assert reply["counts_unavailable"]
    assert reply["counts_refusal"] == dm.refusal_fields(dm.DatastoreRefused("sealed_source", mode=dm.HOME))
    assert reply["locations"][1]["name"] == "Rack 1"
    assert reply["locations"][1]["used"] is None and reply["locations"][1]["free"] is None
    assert reply["order_by_material"] and reply["everything_else"]


@pytest.mark.parametrize("surface", ["api", "web"])
def test_storage_reads_still_refuse(monkeypatch, refusal, surface):
    storage.save(listing())
    sm = FakeSm([])
    monkeypatch.setattr(inventory, "_used_locations", Mock(side_effect=refusal))
    if surface == "api":
        pairing.make_cert("fkhost", [], config.paths().etc)
        token = pairing.redeem_code(pairing.issue().code)
        response = _app_client(sm).get("/api/storage", headers={"Authorization": f"Bearer {token}"})
    else:
        routes = IntakeApp(mcp_tools.Tools(sm), public_url=None, lan_cidrs=["192.168.1.0/24"], push=False,
                           host_ok=lambda r: True).routes()
        client = TestClient(Starlette(routes=routes), base_url="https://hub.local:8710", client=("192.168.1.20", 50000))
        response = client.get("/intake/api/storage")
    assert response.status_code == 503
    assert response.json()["reason"] == "sealed_source"
    assert response.json()["action"] == dm.ACTIONS["sealed_source"]
    assert "/private/store" not in response.text


def test_setup_keeps_list_but_requires_counts_for_validation(hub, monkeypatch, refusal):
    monkeypatch.setattr(inventory, "_used_locations", Mock(side_effect=refusal))
    response = hub.get("/setup/api/settings/storage")
    assert response.status_code == 200
    _assert_partial(response.json())
    assert "/private/store" not in response.text
    blocked = post(hub, "settings/storage", body_of(response.json()))
    assert blocked.status_code == 503
    assert blocked.json()["reason"] == "sealed_source"
    assert "/private/store" not in blocked.text


def test_post_save_refusal_preserves_completed_save(hub, monkeypatch, refusal):
    body = body_of(storage_api.view(storage.current(), {}))
    body["locations"][1]["limit"] = 7

    def counts(sm):
        if storage.current().locations[1].limit == 7:
            raise refusal
        return {}

    monkeypatch.setattr(inventory, "_used_locations", counts)
    response = post(hub, "settings/storage", body)
    assert response.status_code == 200
    reply = response.json()
    assert reply["ok"] and reply["saved"] and reply["locations"][1]["limit"] == 7
    assert storage.current().locations[1].limit == 7
    _assert_partial(reply)


def test_display_keeps_pending_rename_and_propagates_base_refusal(monkeypatch):
    storage.save(listing())
    denied = dm.DatastoreRefused("migrating")
    monkeypatch.setattr(inventory, "_used_locations", Mock(side_effect=denied))
    monkeypatch.setattr(inventory, "pending_rename", lambda: {"renames": [("Rack 1", "PLA rack", False)]})
    assert storage_api.display_view(FakeSm([]))["locations"][1]["name"] == "PLA rack"
    monkeypatch.setattr(inventory, "pending_rename", Mock(side_effect=denied))
    with pytest.raises(dm.DatastoreRefused):
        storage_api.display_view(FakeSm([]))
