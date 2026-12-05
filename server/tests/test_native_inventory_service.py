import sqlite3
import csv
import io
import json
from contextlib import closing

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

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


def test_moonraker_local_connection_and_extrusion_report(tmp_path):
    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 1, "diameter": 1.75, "density": 1.24}],
                         spools=[{"id": 3, "filament_id": 1, "initial_weight": 100}])
    with TestClient(create_app(path), base_url="http://localhost") as client:
        socket = "ws://localhost/api/v1/spool"
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(socket, headers={"origin": "https://example.com"}):
                pytest.fail("unexpected browser connection")
        with client.websocket_connect(socket):
            use = "/api/v1/spool/3/use"
            assert client.get("/api/v1/spool/3").status_code == 200
            assert client.put(use, json={"use_length": 1000}).json()["remaining_weight"] == 97.017
            assert client.put(use, json={"use_length": 1000, "use_weight": 50}).status_code == 422
            client.patch("/api/v1/filament/1", json={"density": 0}).raise_for_status()
            assert client.put(use, json={"use_length": 1000}).status_code == 422
            assert client.get("/api/v1/spool/3").json()["remaining_weight"] == 97.017


def test_native_csv_export_preserves_relationships_extras_and_archived_stock(tmp_path, monkeypatch):
    from filament_kit import inventory_backends

    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[{"id": 5, "name": "Maker"}],
                         filaments=[{"id": 8, "name": "Blue, PLA", "vendor_id": 5}],
                         spools=[{"id": 11, "filament_id": 8, "location": "=example", "archived": True,
                                  "extra": {"batch": "A"}}])
    with TestClient(create_app(path), base_url="http://localhost") as client:
        def records(kind):
            response = client.get(f"/api/v1/export/{kind}?fmt=csv")
            assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
            return list(csv.DictReader(io.StringIO(response.text)))

        spool, = records("spools")
        assert (spool["id"], spool["filament_name"], spool["location"]) == ("11", "Blue, PLA", "'=example")
        assert json.loads(spool["additional_fields"])["extra"] == {"batch": "A"}
        filament, = records("filaments")
        assert (filament["vendor_id"], filament["vendor_name"]) == ("5", "Maker")
        assert client.get("/api/v1/export/spools?fmt=other").status_code == 422
        monkeypatch.setattr(inventory_backends, "MAX_CSV_BYTES", 12)
        assert client.get("/api/v1/export/spools?fmt=csv").status_code == 413


def test_remote_moonraker_requires_client_tls_and_only_accepts_extrusion(tmp_path, monkeypatch):
    import ssl
    import sys
    import httpx
    import uvicorn
    from websockets.sync.client import connect
    from fakes import serving
    from filament_kit import native_inventory_service, pairing

    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 1, "diameter": 1.75, "density": 1.24}],
                         spools=[{"id": 3, "filament_id": 1, "initial_weight": 100}])
    server, printer = tmp_path / "server", tmp_path / "client"
    pairing.make_cert("inventory", [], server)
    pairing.make_cert("printer", [], printer)
    listeners = []
    def serve(app, *, host, port, **options):
        assert host == "127.0.0.1"
        listeners.append(serving.start(app, **options))
    monkeypatch.setattr(uvicorn, "run", serve)
    argv = ["native-inventory", str(path), "--moonraker-bind", "127.0.0.1"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit):
        native_inventory_service.main()
    assert not listeners
    argv.extend(["--server-cert", str(server / "cert.pem"), "--server-key", str(server / "key.pem"),
                 "--client-ca", str(printer / "cert.pem")])
    native_inventory_service.main()
    listener, = listeners
    url = f"https://localhost:{listener.port}/api/v1"
    try:
        ctx = ssl.create_default_context(cafile=str(server / "cert.pem"))
        with httpx.Client(verify=ctx, trust_env=False) as anonymous, pytest.raises(httpx.TransportError):
            anonymous.get(url + "/spool/3")
        ctx.load_cert_chain(printer / "cert.pem", printer / "key.pem")
        with connect(f"wss://localhost:{listener.port}/api/v1/spool", ssl=ctx, proxy=None) as channel:
            assert channel.ping().wait(5)
        with httpx.Client(verify=ctx, trust_env=False) as client:
            spool = url + "/spool/3"
            assert client.get(spool).json() == {"id": 3}
            assert client.get(url + "/spool/7").status_code == 404
            assert client.get(url + "/export/spools").status_code == 404
            assert client.patch(spool, json={"archived": True}).status_code == 405
            assert client.put(spool + "/use", json={"use_weight": -5}).status_code == 422
            assert client.put(spool + "/use", json={"use_length": 1000}).json() == {"id": 3}
        with TestClient(create_app(path), base_url="http://localhost") as local:
            assert local.get("/api/v1/spool/3").json()["remaining_weight"] == 97.017
    finally:
        listener.stop()
