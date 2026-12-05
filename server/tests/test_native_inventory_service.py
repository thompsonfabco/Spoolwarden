import sqlite3
from contextlib import closing

from starlette.testclient import TestClient

from filament_kit.inventory_database import import_inventory
from filament_kit.native_inventory_service import create_app


def test_native_http_inventory_lifecycle(tmp_path):
    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
    with TestClient(create_app(path), base_url="http://localhost") as client:
        base = "/api/v1/"
        vid = client.post(base + "vendor", json={"name": "Workshop"}).json()["id"]
        fid = client.post(base + "filament", json={"vendor_id": vid, "weight": 900}).json()["id"]
        spool = client.post(base + "spool", json={"filament_id": fid}).json()
        resource = base + f"spool/{spool['id']}"
        assert client.put(resource + "/use", json={"use_weight": 8}).json()["remaining_weight"] == 892
        assert client.patch(resource, json={"archived": True}).is_success
        assert client.get(base + "spool").json() == []
        assert client.get(base + "spool?allow_archived=true").json()[0]["used_weight"] == 8
        assert client.get(base + "field/spool").json()
        assert client.get(base + "info", headers={"host": "another.example"}).status_code == 400
        assert client.put(resource + "/use", headers={"origin": "https://another.example"},
                          json={"use_weight": 20}).status_code == 415
        assert client.get(resource).json()["remaining_weight"] == 892


def test_service_does_not_initialize_missing_database(tmp_path):
    path = tmp_path / "missing.db"
    with TestClient(create_app(path), base_url="http://localhost") as client:
        assert client.get("/api/v1/info").status_code == 503
    assert not path.exists()
