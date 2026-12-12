"""RTA-X0175: a bulk move to a place that is not one of the storage locations is refused with that reason, not
reported as "unavailable" for every spool."""
from contextlib import closing
import sqlite3

import pytest
from starlette.testclient import TestClient

from spoolwarden import storage
from spoolwarden.inventory import bulk
from spoolwarden.inventory_backends import NATIVE_URL
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.inventory_database import import_inventory
from spoolwarden.inventory_identity import authority_id
from spoolwarden.native_inventory_service import create_app
from spoolwarden.setup_page import Refused

CFG = {"inventory_backend": "native", "spoolman_url": NATIVE_URL}      # the Hub's own inventory


@pytest.fixture
def move(tmp_path, monkeypatch):
    """`move(location, apply=False)`: a bulk move of spool 1 to `location`, on a store holding that one spool."""
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))       # the Hub's state and settings stay in this test's folder
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    filament = {"id": 1, "name": "PLA", "material": "PLA", "weight": 400}
    row = {"id": 1, "filament": filament, "initial_weight": 400, "used_weight": 20, "location": "Box",
           "registered": "2026-01-01T00:00:00Z", "extra": {}}
    path = tmp_path / "stock.sqlite"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[filament], spools=[row])
    with TestClient(create_app(path), base_url="http://localhost") as http:
        monkeypatch.setattr(InventoryClient, "get", lambda sm, route: http.get("/api/v1/" + route).json())
        monkeypatch.setattr(InventoryClient, "patch", lambda sm, route, body: http.patch("/api/v1/" + route, json=body).json())

        def run(location, apply=False):
            body = {"operation": "move", "authority": authority_id(CFG), "items": [{"id": 1, "location": location}]}
            return bulk.perform(body, apply, CFG)["items"]
        yield run


def test_a_place_that_is_not_a_storage_location_is_refused(move):
    with pytest.raises(Refused) as refused:
        move("No Such Place")
    assert refused.value.status == 400 and "storage location" in str(refused.value)


def test_a_storage_location_is_previewed(move):
    place = storage.current().choosable()[0]
    assert [r["status"] for r in move(place)] == ["eligible"]
