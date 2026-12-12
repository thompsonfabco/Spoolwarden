"""A create on the local inventory route refuses a value of the wrong kind instead of storing it (RTA-X0358)."""
import sqlite3
from contextlib import closing

import pytest
from starlette.testclient import TestClient

from spoolwarden.inventory_database import import_inventory
from spoolwarden.native_inventory_service import create_app


ROUTES = "/api/" + "v1" + "/"          # the route prefix of the local inventory service


@pytest.fixture
def client(tmp_path):
    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
    with TestClient(create_app(path), base_url="http://localhost") as c:
        yield c


@pytest.mark.parametrize("kind,body", [
    ("filament", {"name": 5, "density": 1.24, "diameter": 1.75}),
    ("filament", {"name": "PLA", "density": "heavy", "diameter": 1.75}),
    ("vendor", {"name": 7}),
])
def test_a_wrong_kind_of_value_is_refused_and_nothing_is_stored(client, kind, body):
    r = client.post(f"{ROUTES}{kind}", json=body)
    assert r.status_code == 422
    assert client.get(f"{ROUTES}{kind}").json() == []


def test_a_filament_with_a_name_still_lists(client):
    assert client.post(ROUTES + "filament", json={"name": "PLA", "density": 1.24, "diameter": 1.75}).is_success
    assert [f["name"] for f in client.get(ROUTES + "filament").json()] == ["PLA"]


def test_a_filament_without_density_or_diameter_is_refused(client):
    assert client.post(ROUTES + "filament", json={"name": "PLA"}).status_code == 422
    assert client.get(ROUTES + "filament").json() == []


class _Legacy:
    """An inventory holding a row the v0.8.1 create route stored: a number for a name (and for a vendor's)."""

    def get(self, path):
        if path == "filament":
            return [{"id": 1, "name": 5, "material": "PLA", "vendor": {"id": 1, "name": 7}},
                    {"id": 2, "name": "Grey", "material": "PLA", "vendor": None}]
        if path == "vendor":
            return [{"id": 1, "name": 7}]
        return []


def test_an_add_works_beside_a_stored_row_with_a_number_for_a_name():
    from spoolwarden import inventory
    item = {"vendor": "Acme", "name": "PLA", "material": "PLA", "net": 1000, "tare": 200, "density": 1.24, "count": 1}
    rules = {"pla_location": "Rack 1", "box_prefix": "Box ", "box_count": 2, "overflow": "Over", "sealed_location": "Sealed"}
    assert inventory.add_spools(_Legacy(), [item], rules, dry=True).lines


def test_a_stored_row_with_a_number_for_a_name_still_lists():
    from spoolwarden.inventory import queries
    rows = queries.filaments(_Legacy(), "")
    assert sorted(str(r["name"]) for r in rows) == ["5", "Grey"]
    assert [v["name"] for v in queries.vendors(_Legacy())] == ["7"]
