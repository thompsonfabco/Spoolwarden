"""History refusals after an inventory save must retain all the newly created spool IDs."""
from unittest.mock import Mock

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import config, datastore_mode as dm, intake_history, inventory, pairing
from spoolwarden.api import create_app
from spoolwarden.inventory_client import InventoryClient


@pytest.mark.parametrize("source,wrapped,at_link", [
    (source, wrapped, False) for source in ("phone", "station", "web") for wrapped in (False, True)
] + [("station", True, True)])
def test_history_refusal_after_save_keeps_created_ids(source, wrapped, at_link, monkeypatch, tmp_path, fake_inventory):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    config.save({"placement": {"box_count": 2}})
    sm = InventoryClient(fake_inventory)
    sm.ensure_fields()
    ids = [31] if source == "station" else [31, 32]
    item = {"vendor": "SUNLU", "name": "PETG Grey", "material": "PETG", "net": 1000,
            "tare": 155, "density": 1.27, "count": len(ids), "sealed": True}
    result = inventory.AddResult(spool_ids=ids, saved=[{"spool_ids": ids, "values": item, "filament_id": 1}])
    add = Mock(return_value=result)
    monkeypatch.setattr(inventory, "add_and_link", add)
    monkeypatch.setattr(inventory, "by_tag", lambda sm, uid: None)

    def refuse(saved, **kwargs):
        assert saved == result.saved and kwargs["source"] == source
        add.assert_called_once()
        refusal = dm.DatastoreRefused("sealed_source", "/private/history", mode=dm.HOME)
        if wrapped:
            raise inventory.AddFailed("wrapped refusal", inventory.AddResult()) from refusal
        raise refusal

    if at_link:
        def refuse_link(*args, **kwargs):
            refusal = dm.DatastoreRefused("sealed_source", "/private/history", mode=dm.HOME)
            raise inventory.AddFailed("wrapped refusal", result) from refusal

        add.side_effect = refuse_link
    monkeypatch.setattr(intake_history, "record_save", refuse)
    body = {"items": [item], "dry_run": False}
    if source == "web":
        from spoolwarden.web.intake.app import IntakeApp
        from spoolwarden.web.mcp_tools import Tools

        web = IntakeApp.__new__(IntakeApp)
        web.tools = Tools(sm)
        web.history = True
        web._lan = web._origin_ok = lambda request: True
        web._public_policy = lambda: None
        app = Starlette(routes=[Route("/api/add", web.api(web.add), methods=["POST"])])
        response = TestClient(app).post("/api/add", json=body)
    else:
        pairing.make_cert("fkhost", [], tmp_path / "etc")
        token = pairing.redeem_code(pairing.issue("station" if source == "station" else "phone").code)
        path = "/api/intake/add"
        if source == "station":
            path = "/api/station/save"
            body = {"uid": "a:b:c:d:e:f:1", "item": item, "gross_g": 1180}
        response = TestClient(create_app(sm=sm)).post(path, headers={"Authorization": f"Bearer {token}"}, json=body)

    assert response.status_code == 503, response.text
    payload = response.json()
    assert payload["code" if source == "web" else "error"] == dm.REFUSAL_CODE
    assert payload["reason"] == "sealed_source" and payload["action"] == dm.ACTIONS["sealed_source"]
    assert payload["partial_spool_ids"] == ids
    if source == "station":
        assert payload["display"][0] == f"Saved #{ids[0]}"
    assert "/private/history" not in response.text
    add.assert_called_once()
