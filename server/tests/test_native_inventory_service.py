import sqlite3
import csv
import io
import json
from contextlib import closing

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from spoolwarden.inventory_database import import_inventory
from spoolwarden.native_inventory_service import create_app


NATIVE_API = "/api/v1/"


def test_native_http_inventory_lifecycle(tmp_path):
    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
    with TestClient(create_app(path), base_url="http://localhost") as client:
        base = NATIVE_API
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
    from spoolwarden import inventory_backends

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
    from spoolwarden import native_inventory_service, pairing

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


def _stocked_store(tmp_path):
    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[{"id": 1, "name": "Beta"}, {"id": 2, "name": "alpha"}],
                         filaments=[{"id": 1, "vendor_id": 1, "name": "PLA", "diameter": 1.75, "density": 1.24},
                                    {"id": 2, "vendor_id": 2, "name": "ABS"}],
                         spools=[{"id": 1, "filament_id": 1, "initial_weight": 1000, "remaining_weight": 300},
                                 {"id": 2, "filament_id": 2, "initial_weight": 1000, "remaining_weight": 900},
                                 {"id": 3, "filament_id": 2, "initial_weight": 1000, "archived": True}])
    return path


def test_kit_field_definitions_equal_the_built_in_list():
    from spoolwarden import inventory_meta
    from spoolwarden.spoolman import EXTRA_FIELDS

    assert list(inventory_meta.KIT_FIELDS) == EXTRA_FIELDS


def test_internal_routes_page_sort_and_count_lists(tmp_path):
    with TestClient(create_app(_stocked_store(tmp_path)), base_url="http://localhost") as client:
        reply = client.get("/api/v1/spool")
        assert [s["id"] for s in reply.json()] == [1, 2] and reply.headers["x-total-count"] == "2"
        reply = client.get("/api/v1/spool?allow_archived=true&limit=1&offset=1&sort=id:desc")
        assert [s["id"] for s in reply.json()] == [2] and reply.headers["x-total-count"] == "3"
        assert client.get("/api/v1/spool/1").json()["filament"]["vendor"]["name"] == "Beta"
        reply = client.get("/api/v1/vendor?sort=name:asc")
        assert [v["name"] for v in reply.json()] == ["alpha", "Beta"] and reply.headers["x-total-count"] == "2"
        assert client.get("/api/v1/filament?limit=1").headers["x-total-count"] == "2"
        for query in ("sort=payload:asc", "limit=x", "offset=-1", "limit=-3"):
            assert client.get("/api/v1/spool?" + query).status_code == 422
        assert client.get("/api/v1/health").json() == {"status": "healthy"}


def test_internal_routes_update_vendor_delete_unused_and_archive_spools(tmp_path):
    with TestClient(create_app(_stocked_store(tmp_path)), base_url="http://localhost") as client:
        assert client.patch("/api/v1/vendor/1", json={"name": "Renamed"}).json()["name"] == "Renamed"
        assert client.patch("/api/v1/vendor/99", json={"name": "x"}).status_code == 404
        reply = client.delete("/api/v1/filament/2")
        assert reply.status_code == 409 and reply.json()["used_by"] == 2 and "message" in reply.json()
        assert client.delete("/api/v1/vendor/2").json()["used_by"] == 1
        assert client.delete("/api/v1/spool/1").json()["archived"] is True
        assert [s["id"] for s in client.get("/api/v1/spool").json()] == [2]
        assert client.get("/api/v1/spool/1").json()["archived"] is True       # archived, never deleted
        spare = client.post("/api/v1/filament", json={"name": "Spare"}).json()["id"]
        assert client.delete(f"/api/v1/filament/{spare}").status_code == 204
        assert client.get(f"/api/v1/filament/{spare}").status_code == 404
        lonely = client.post("/api/v1/vendor", json={"name": "Lonely"}).json()["id"]
        assert client.delete(f"/api/v1/vendor/{lonely}").status_code == 204
        assert client.delete("/api/v1/vendor/" + str(lonely)).status_code == 404


def test_internal_field_and_setting_routes_use_the_meta_file(tmp_path):
    from spoolwarden import inventory_meta

    path = _stocked_store(tmp_path)
    with TestClient(create_app(path), base_url="http://localhost") as client:
        # No meta file yet (a store made before it existed): the built-in fields and the default currency answer.
        assert {f["key"] for f in client.get("/api/v1/field/spool").json()} >= {"nfc_id", "box_humidity"}
        assert client.get("/api/v1/setting/currency").json()["is_set"] is False
        assert client.post("/api/v1/field/spool/shelf", json={"field_type": "text"}).status_code == 503
    inventory_meta.create(tmp_path / "inventory-meta.db")
    with TestClient(create_app(path), base_url="http://localhost") as client:
        made = client.post("/api/v1/field/spool/shelf", json={"field_type": "text", "name": "Shelf", "order": 2})
        assert made.status_code == 200 and made.json()["name"] == "Shelf"
        assert "shelf" in [f["key"] for f in client.get("/api/v1/field/spool").json()]
        assert client.post("/api/v1/field/spool/shelf", json={"field_type": "float"}).status_code == 422
        assert client.get("/api/v1/field/printer").status_code == 404
        assert client.delete("/api/v1/field/spool/shelf").status_code == 405
        assert client.post("/api/v1/setting/currency", json={"value": "USD"}).json()["value"] == '"USD"'
        assert client.post("/api/v1/setting/currency", json={"value": '"GBP"'}).json()["value"] == '"GBP"'
        assert client.post("/api/v1/setting/currency", json={"value": "dollars"}).status_code == 422
        assert client.get("/api/v1/setting/currency").json() == {"value": '"GBP"', "is_set": True, "type": "string"}
        assert client.post("/api/v1/setting/round_prices", json={"value": "true"}).status_code == 405
        assert client.get("/api/v1/setting/round_prices").status_code == 404
    (tmp_path / "inventory-meta.db").write_bytes(b"not a meta file" * 50)
    with TestClient(create_app(path), base_url="http://localhost") as client:
        assert client.get("/api/v1/field/spool").status_code == 422


def test_init_empty_creates_missing_files_and_checks_existing_ones(tmp_path, monkeypatch, capsys):
    import sys
    from spoolwarden import inventory_meta, native_inventory_service
    from spoolwarden.inventory_database import is_empty

    store, meta = tmp_path / "inventory.db", tmp_path / "inventory-meta.db"

    def run(*extra):
        monkeypatch.setattr(sys, "argv", ["native-inventory", "--init-empty", "--db", str(store), *extra])
        native_inventory_service.main()

    run()
    with closing(sqlite3.connect(store)) as db:
        assert is_empty(db)
    inventory_meta.open_meta(meta).close()
    before = (store.read_bytes(), meta.read_bytes())
    run("--meta", str(meta))                                # nothing missing: no change, exit 0
    assert (store.read_bytes(), meta.read_bytes()) == before
    meta.unlink()
    run()                                                   # only the missing file is made
    assert store.read_bytes() == before[0] and meta.exists()
    store.write_bytes(b"garbage" * 100)
    with pytest.raises(SystemExit) as stop:
        run()
    assert stop.value.code == 1
    error = capsys.readouterr().err
    assert len(error.strip().splitlines()) == 1 and "inventory" in error
    store.unlink()
    (tmp_path / "inventory.db-wal").write_bytes(b"")
    with pytest.raises(SystemExit):
        run()
    assert not store.exists()


PRINTER = "192.168.50.18"       # a registered printer's address in the listener tests
PRINTER_HOST = "http://print-hub.home.arpa:7912"        # what a printer sends as its host
EDIT = "/api/v1/spool/1"            # the spool a printer edits in the switch test


def _listener(tmp_path, *, edits=False, armed=True):
    path = _stocked_store(tmp_path)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"bind": "0.0.0.0", "clients": [PRINTER], "armed": armed}), encoding="utf-8")
    flag = {"on": edits}
    app = create_app(path, legacy_policy=policy, printer_edits=lambda: flag["on"])
    return path, app, flag


def test_listener_serves_the_nested_spool_and_the_picker_reads(tmp_path):
    _, app, _ = _listener(tmp_path)
    with TestClient(app, base_url=PRINTER_HOST, client=(PRINTER, 4000)) as printer:
        spool = printer.get("/api/v1/spool/1").json()
        assert spool["filament"]["vendor"]["name"] == "Beta" and spool["remaining_weight"] == 300
        assert printer.get("/api/v1/spool/99").status_code == 404
        reply = printer.get("/api/v1/spool?limit=1&sort=remaining_weight:desc&allow_archived=true")
        assert [s["id"] for s in reply.json()] == [2] and reply.headers["x-total-count"] == "3"
        assert printer.get("/api/v1/filament").headers["x-total-count"] == "2"
        assert printer.get("/api/v1/vendor").json()[0]["name"] == "Beta"
        assert printer.get("/api/v1/info").json()["name"] == "Spoolwarden inventory"
        assert "store" not in printer.get("/api/v1/info?writer_authority=true").json()
        assert printer.get("/api/v1/health").json() == {"status": "healthy"}
        assert printer.get("/api/v1/field/spool").status_code == 200
        assert printer.get("/api/v1/setting/currency").json()["type"] == "string"
        assert printer.head("/api/v1/spool/1").status_code == 200
        for path in ("/api/v1/export/spools", "/api/v1/filament/1", "/api/v1/nothing"):
            assert printer.get(path).status_code in (404, 405)
        assert printer.get("/admin").status_code == 404
        assert printer.get("/api/v1/spool", headers={"Origin": PRINTER_HOST}).status_code == 403


def test_listener_edits_only_with_the_switch_and_writes_nothing_else(tmp_path):
    path, app, flag = _listener(tmp_path)
    with TestClient(app, base_url=PRINTER_HOST, client=(PRINTER, 4000)) as printer:
        assert printer.put("/api/v1/spool/1/use", json={"use_length": 1000}).json() == {"id": 1}
        assert printer.patch("/api/v1/spool/1", json={"location": "Shelf"}).status_code == 403
        flag["on"] = True
        edited = printer.patch("/api/v1/spool/1", json={"location": "Shelf"})
        assert edited.status_code == 200 and edited.json()["location"] == "Shelf" and edited.json()["filament"]["id"] == 1
        assert printer.patch("/api/v1/spool/1", json={"id": 5}).status_code == 422
        assert printer.patch("/api/v1/spool/1", json={"filament_id": 99}).status_code == 404
        assert printer.patch("/api/v1/spool/1", content=b"{" + b" " * 20000 + b"}",
                             headers={"content-type": "application/json"}).status_code == 413
        for method, target, body in (
            ("PATCH", "/api/v1/filament/1", {"name": "x"}), ("PATCH", "/api/v1/vendor/1", {"name": "x"}),
            ("POST", "/api/v1/spool", {"filament_id": 1}), ("POST", "/api/v1/vendor", {"name": "x"}),
            ("POST", "/api/v1/field/spool/shelf", {"field_type": "text"}), ("POST", "/api/v1/setting/currency", {"value": "USD"}),
            ("DELETE", "/api/v1/spool/1", None), ("DELETE", "/api/v1/filament/1", None), ("DELETE", "/api/v1/vendor/1", None),
            ("PUT", "/api/v1/spool/1", {"remaining_weight": 1}), ("PUT", "/api/v1/vendor/1/use", {"use_length": 1}),
        ):
            assert printer.request(method, target, json=body).status_code == 403, (method, target)
        flag["on"] = False
        assert printer.patch("/api/v1/spool/1", json={"location": "Other"}).status_code == 403
    with closing(sqlite3.connect(path)) as db:
        from spoolwarden.inventory_database import NativeInventory
        spool = NativeInventory(db).get_spool(1)
        assert spool["location"] == "Shelf" and spool["remaining_weight"] < 300
        assert [v["name"] for v in NativeInventory(db).list_vendors()] == ["Beta", "alpha"]


def test_listener_still_refuses_unlisted_peers_and_closed_policy(tmp_path):
    _, app, _ = _listener(tmp_path, edits=True, armed=False)
    with TestClient(app, base_url=PRINTER_HOST, client=(PRINTER, 4000)) as printer:
        assert printer.get("/api/v1/spool/1").status_code == 503
        assert printer.patch("/api/v1/spool/1", json={"location": "x"}).status_code == 503
    (tmp_path / "again").mkdir()
    _, app, _ = _listener(tmp_path / "again", edits=True)
    with TestClient(app, base_url=PRINTER_HOST, client=("192.168.50.90", 4000)) as other:
        assert other.get("/api/v1/spool/1").status_code == 403
        assert other.patch("/api/v1/spool/1", json={"location": "x"},
                           headers={"X-Forwarded-For": PRINTER}).status_code == 403


def test_printer_edits_switch_reads_the_policy_file_and_fails_closed(tmp_path, monkeypatch):
    from spoolwarden import native_inventory_service as service

    policy = tmp_path / "policy.json"
    monkeypatch.setattr(service, "SWITCH_TTL", 0.0)
    read = service.printer_edits_from_policy(policy)
    assert read() is False                                  # a missing file means off
    policy.write_text(json.dumps({"armed": True, "printer_edits": True}), encoding="utf-8")
    assert read() is True
    policy.write_text(json.dumps({"armed": True}), encoding="utf-8")
    assert read() is False                                  # absent means off
    policy.write_text(json.dumps({"armed": True, "printer_edits": "yes"}), encoding="utf-8")
    assert read() is False                                  # only a real true turns it on
    policy.write_text("{not json", encoding="utf-8")
    assert read() is False                                  # an invalid file fails closed
    policy.write_text("[true]", encoding="utf-8")
    assert read() is False
    policy.write_text(json.dumps({"printer_edits": True, "pad": "x" * service.POLICY_READ_CAP}), encoding="utf-8")
    assert read() is False                                  # an oversized file fails closed


def test_listener_edits_follow_the_policy_file_switch(tmp_path, monkeypatch):
    from spoolwarden import native_inventory_service as service

    monkeypatch.setattr(service, "SWITCH_TTL", 0.0)
    path = _stocked_store(tmp_path)
    policy = tmp_path / "policy.json"
    base = {"bind": "0.0.0.0", "clients": [PRINTER], "armed": True}

    def write(**extra):
        policy.write_text(json.dumps({**base, **extra}), encoding="utf-8")

    write(printer_edits=True)
    app = create_app(path, legacy_policy=policy, printer_edits=service.printer_edits_from_policy(policy))
    with TestClient(app, base_url=PRINTER_HOST, client=(PRINTER, 4000)) as printer:
        assert printer.patch(EDIT, json={"location": "Shelf"}).status_code == 200
        write()
        assert printer.patch(EDIT, json={"location": "Other"}).status_code == 403     # switch off
        write(printer_edits="yes")
        assert printer.patch(EDIT, json={"location": "Other"}).status_code == 503     # invalid policy: closed, no edit
        write(printer_edits=True)
        assert printer.patch(EDIT, json={"location": "Other"}).status_code == 200
    # A policy file that is missing or invalid: the reader says off, so the switch never allows an edit.
    policy.unlink()
    assert service.printer_edits_from_policy(policy)() is False

def test_native_station_receipt_recovery_is_loopback_read_only_and_generation_bound(tmp_path):
    from spoolwarden.inventory_database import NativeInventory, station_snapshot_digest, upgrade_station_receipts

    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 2, "weight": 1000}],
                         spools=[{"id": 3, "filament_id": 2, "initial_weight": 1000,
                                  "remaining_weight": 800, "extra": {"nfc_id": json.dumps("a:b:c:d")}}])
    resource = NATIVE_API + "station-receipts/station-a/action-1"
    query = "?authority=" + "a" * 64
    with TestClient(create_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        assert local.get(resource + query).status_code == 503
    with closing(sqlite3.connect(path)) as db:
        upgrade_station_receipts(db)
        native = NativeInventory(db)
        expected = native.station_weight_receipt("station-a", "action-1", "a" * 64,
            uid="a:b:c:d", spool_id=3, expected_digest=station_snapshot_digest(native.get_spool(3)), remaining_g=600)
    with TestClient(create_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        found = local.get(resource + query)
        assert found.status_code == 200 and found.json() == expected
        assert found.headers["cache-control"] == "no-store"
        assert local.get(resource + "?authority=" + "b" * 64).status_code == 404
        assert local.get(resource.replace("station-a", "station-b") + query).status_code == 404
        assert local.get(resource).status_code == 422
        assert local.get(resource + query + "&authority=" + "b" * 64).status_code == 422
        assert local.get(resource + query, headers={"Origin": "https://other.example"}).status_code == 403
        assert local.post(resource + query, json={}).status_code == 405
    with TestClient(create_app(path), base_url="http://localhost", client=("192.0.2.1", 4000)) as remote:
        assert remote.get(resource + query).status_code == 403
    with TestClient(create_app(path, moonraker_only=True), base_url="http://localhost") as printer:
        assert printer.get(resource + query).status_code == 404

def test_native_station_action_capability_and_atomic_submit(tmp_path):
    from spoolwarden.inventory_database import NativeInventory, station_snapshot_digest, upgrade_station_receipts

    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 2, "weight": 1000}],
                         spools=[{"id": 3, "filament_id": 2, "remaining_weight": 800,
                                  "initial_weight": 1000, "extra": {"nfc_id": json.dumps("a:b:c:d")}}])
    capability = NATIVE_API + "station-actions"
    with TestClient(create_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        assert local.get(capability).status_code == 503
    with closing(sqlite3.connect(path)) as db:
        upgrade_station_receipts(db)
        digest = station_snapshot_digest(NativeInventory(db).get_spool(3))
    resource = capability + "/station-a/action-1"
    with TestClient(create_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        cap = local.get(capability).json()
        assert cap["version"] == 2
        args = {"authority": "a"*64, "store": cap["store"], "uid": "a:b:c:d", "spool_id": 3,
                "expected_digest": digest, "remaining_g": 600, "intent_digest": "b"*64}
        assert local.post(resource, json={**args, "store": "0"*64}).status_code == 409
        assert local.post(resource, json=args, headers={"Origin": "https://other.example"}).status_code == 415
        first = local.post(resource, json=args)
        assert first.status_code == 200, first.text
        assert first.json()["outcome"] == "effects_pending"
        assert local.post(resource, json=args).json() == first.json()
        assert local.post(resource, json={**args, "intent_digest": "c"*64}).status_code == 409
        assert local.get(NATIVE_API + "spool/3").json()["remaining_weight"] == 600
        assert local.get(NATIVE_API + "station-receipts/station-a/action-1?authority=" + "a"*64).json() == first.json()
    with TestClient(create_app(path), base_url="http://localhost", client=("192.0.2.1", 4000)) as remote:
        assert remote.post(resource, json=args).status_code == 403
    with TestClient(create_app(path, moonraker_only=True), base_url="http://localhost") as printer:
        assert printer.post(resource, json=args).status_code == 404

def test_native_station_catalog_and_create_are_private_and_atomic(tmp_path):
    from spoolwarden.inventory_database import upgrade_station_receipts

    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        upgrade_station_receipts(db)
    endpoint = NATIVE_API + "station-actions"
    with TestClient(create_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        result = local.get(endpoint + "/catalog")
        assert result.status_code == 200
        reviewed = result.json()
        assert reviewed["catalog"] == {"vendors": [], "filaments": [], "spools": []}
        plan = {"vendor": {"values": {"name": "Maker", "empty_spool_weight": 155}},
                "filament": {"values": {"name": "Blue", "material": "PLA", "density": 1.24, "diameter": 1.75,
                                        "weight": 1000, "spool_weight": 155, "comment": "", "extra": {}}},
                "spool": {"initial_weight": 1000, "spool_weight": 155, "remaining_weight": 600,
                          "location": "Shelf", "comment": ""}, "sealed": False}
        args = {"store": reviewed["store"], "authority": "a"*64, "uid": "a:b:c:d",
                "expected_digest": reviewed["digest"], "intent_digest": "b"*64, "plan": plan}
        route = endpoint + "/station-a/create-1"
        assert local.post(route, json={**args, "store": "0"*64}).status_code == 409
        first = local.post(route, json=args)
        assert first.status_code == 200, first.text
        assert first.json()["outcome"] == "effects_pending"
        assert local.post(route, json=args).json() == first.json()
        assert len(local.get(NATIVE_API + "spool").json()) == 1
        assert local.post(route, json={**args, "intent_digest": "c"*64}).status_code == 409
    with TestClient(create_app(path), base_url="http://localhost", client=("192.0.2.1", 4000)) as remote:
        assert remote.get(endpoint + "/catalog").status_code == 403
        assert remote.post(route, json=args).status_code == 403

def test_station_fence_route_restricts_peers_and_preserves_rejected_receipt(tmp_path):
    from spoolwarden.inventory_database import upgrade_station_receipts
    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        upgrade_station_receipts(db)
    endpoint = NATIVE_API + "station-actions"
    route = endpoint + "/station-a/unknown/fence"
    with TestClient(create_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        store = local.get(endpoint).json()["store"]
        body = {"authority": "a"*64, "store": store}
        assert local.post(route, json={**body, "store": "0"*64}).status_code == 409
        assert local.post(route, json=body, headers={"Origin": "https://other.example"}).status_code == 415
        found = local.post(route, json=body)
        assert found.status_code == 200 and found.json()["outcome"] == "rejected"
        assert local.post(route, json=body).json() == found.json()
        assert local.get(NATIVE_API + "station-receipts/station-a/unknown?authority=" + "a"*64).json() == found.json()
    with TestClient(create_app(path), base_url="http://localhost", client=("192.0.2.1", 4000)) as remote:
        assert remote.post(route, json=body).status_code == 403
    with TestClient(create_app(path, moonraker_only=True), base_url="http://localhost") as printer:
        assert printer.post(route, json=body).status_code == 404

def test_station_pending_listing_is_private_bounded_and_generation_scoped(tmp_path):
    from spoolwarden.inventory_database import NativeInventory, station_snapshot_digest, upgrade_station_receipts

    path = tmp_path / "inventory.db"
    route = NATIVE_API + "station-receipts"
    authority = "a"*64
    query = "?authority=" + authority
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 2, "weight": 1000}],
                         spools=[{"id": 3, "filament_id": 2, "initial_weight": 1000,
                                  "remaining_weight": 800, "extra": {"nfc_id": json.dumps("a:b:c:d")}}])
    with TestClient(create_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        assert local.get(route + query).status_code == 503
    with closing(sqlite3.connect(path)) as db:
        upgrade_station_receipts(db)
        inv = NativeInventory(db)
        def write(device, action, generation, grams):
            return inv.station_weight_receipt(device, action, generation, uid="a:b:c:d", spool_id=3,
                        expected_digest=station_snapshot_digest(inv.get_spool(3)), remaining_g=grams)
        second = write("b"*12, "b-action", authority, 750)
        first = write("a"*12, "a-action", authority, 700)
        write("c"*12, "old-generation", "b"*64, 650)
        inv.station_fence_receipt("a"*12, "fenced", authority)
    with TestClient(create_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        page = local.get(route + query + "&limit=1")
        cursor = "a"*12 + "/a-action"
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
        assert page.json() == {"receipts": [{"device": "a"*12, **first}], "next": cursor}
        next_page = local.get(route + query + "&limit=1&after=" + cursor)
        assert next_page.json() == {"receipts": [{"device": "b"*12, **second}], "next": None}
        assert local.get(route + query + "&after=" + "b"*12 + "/b-action").json() == {"receipts": [], "next": None}
        for suffix in ("&limit=0", "&limit=101", "&limit=1&limit=2", "&after=invalid", "&after=a/b/c", "&extra=1"):
            assert local.get(route + query + suffix).status_code == 422
        assert local.get(route + query, headers={"Origin": "https://other.example"}).status_code == 403
        assert local.post(route + query, json={}).status_code == 405
        assert local.get(NATIVE_API + "spool/3").json()["remaining_weight"] == 650
    with TestClient(create_app(path), base_url="http://localhost", client=("192.0.2.1", 4000)) as remote:
        assert remote.get(route + query).status_code == 403
    with TestClient(create_app(path, moonraker_only=True), base_url="http://localhost") as printer:
        assert printer.get(route + query).status_code == 404



def test_station_effect_routes_and_profile_queue_retry(tmp_path, monkeypatch):
    from spoolwarden import station_effects
    from spoolwarden.inventory_database import (NativeInventory, station_snapshot_digest,
                                               upgrade_station_receipts, upgrade_station_effects)
    from spoolwarden.inventory_client import InventoryError
    from spoolwarden.profiles import builds

    path = tmp_path / "inventory.db"
    authority = "a"*64
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        upgrade_station_receipts(db)
        upgrade_station_effects(db)
        inv = NativeInventory(db)
        plan = {"vendor": {"values": {"name": "Maker", "empty_spool_weight": 155}},
                "filament": {"values": {"name": "Blue", "material": "PLA", "density": 1.24,
                                        "diameter": 1.75, "weight": 1000, "spool_weight": 155,
                                        "comment": "", "extra": {}}},
                "spool": {"initial_weight": 1000, "spool_weight": 155, "remaining_weight": 600,
                          "location": "Shelf", "comment": ""}, "sealed": False}
        for action, uid in [("one", "a:b:c:d"), ("two", "1:2:3:4")]:
            result = inv.station_create_receipt("station-a", action, authority, uid=uid,
                expected_digest=station_snapshot_digest(inv.station_catalog()), plan=plan, intent_digest="b"*64,
                context={"item": {"vendor": "Maker", "name": "Blue", "material": "PLA"},
                         "read_id": None, "gross_g": 755})
            assert result["outcome"] == "effects_pending"
    route = NATIVE_API + "station-effects"
    query = "?authority=" + authority
    with TestClient(create_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        assert local.get(route + query).status_code == 200
        assert local.get(route + query).headers["cache-control"] == "no-store"
        assert len(local.get(route + query + "&limit=1").json()["effects"]) == 1
        assert local.get(route + query + "&limit=51").status_code == 422
        assert local.get(route + query + "&kind=unknown").status_code == 422
        assert local.get(route + query, headers={"origin": "http://localhost"}).status_code == 403
        assert local.get(route + "?authority=" + "c"*64).json()["effects"] == []
        capability = local.get(NATIVE_API + "station-actions/status").json()
        assert capability["version"] == 3
        rows = local.get(route + query + "&kind=profile_rebuild&pending=true").json()["effects"]
        assert len(rows) == 2
        body = {"authority": authority, "store": "c"*64, "sequences": [rows[0]["seq"]]}
        assert local.post(route + "/profile-queued", json=body).status_code == 409

        class Transport:
            def get(self, suffix):
                response = local.get(NATIVE_API + suffix)
                if not response.is_success:
                    raise InventoryError("test request failed", status=response.status_code)
                return response.json()

            def post(self, suffix, data):
                response = local.post(NATIVE_API + suffix, json=data)
                if not response.is_success:
                    raise InventoryError("test request failed", status=response.status_code)
                return response.json()

        calls = []
        monkeypatch.setattr(station_effects, "receipt_authority", lambda _: authority)
        def fail(_):
            raise OSError("queue unavailable")
        monkeypatch.setattr(builds, "request_rebuild", fail)
        assert station_effects.queue_profile_rebuilds(Transport()) == 0
        assert local.get(route + query + "&kind=profile_rebuild&pending=true").json()["effects"] == rows
        monkeypatch.setattr(builds, "request_rebuild", calls.append)
        assert station_effects.queue_profile_rebuilds(Transport()) == 2
        assert len(calls) == 1
        assert station_effects.queue_profile_rebuilds(Transport()) == 0
        assert len(calls) == 1
        assert local.get(route + query + "&kind=profile_rebuild&pending=true").json()["effects"] == []
        assert len(local.get(route + query + "&pending=true").json()["effects"]) == 6

        from spoolwarden.profiles import lines

        monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
        monkeypatch.setattr(builds, "system_store", lambda: None)
        line_rows = local.get(route + query + "&kind=profile_lines&pending=true").json()["effects"]
        assert len(line_rows) == 2
        line_body = {"authority": authority, "store": capability["store"], "sequences": [line_rows[0]["seq"]]}
        assert local.post(route + "/profile-queued", json=line_body).status_code == 409
        assert local.post(route + "/profile-lines-reconciled",
                          json={**line_body, "sequences": [rows[0]["seq"]]}).status_code == 409
        assert local.post(route + "/profile-lines-reconciled",
                          json={**line_body, "store": "c"*64}).status_code == 409
        # Native write middleware rejects browser requests before endpoint authorization.
        assert local.post(route + "/profile-lines-reconciled", json=line_body,
                          headers={"origin": "http://localhost"}).status_code == 415

        monkeypatch.setattr(builds, "request_rebuild", fail)
        assert station_effects.reconcile_profile_lines(Transport()) == (0, 0)
        line = lines.load()[lines.line_id_for("Maker", "Blue")]
        generated_id = line.filament_id
        assert line.filaments == sorted({row["payload"]["filament_id"] for row in line_rows})
        assert local.get(route + query + "&kind=profile_lines&pending=true").json()["effects"] == line_rows

        class LostAcknowledgement(Transport):
            def post(self, suffix, data):
                if suffix == "station-effects/profile-lines-reconciled":
                    raise InventoryError("acknowledgement unavailable", status=503)
                return super().post(suffix, data)

        monkeypatch.setattr(builds, "request_rebuild", calls.append)
        assert station_effects.reconcile_profile_lines(LostAcknowledgement()) == (0, 0)
        assert local.get(route + query + "&kind=profile_lines&pending=true").json()["effects"] == line_rows
        assert station_effects.reconcile_profile_lines(Transport()) == (2, 0)
        assert station_effects.reconcile_profile_lines(Transport()) == (0, 0)
        assert lines.load()[line.line_id].filament_id == generated_id
        assert local.get(route + query + "&kind=profile_lines&pending=true").json()["effects"] == []
        assert len(local.get(route + query + "&pending=true").json()["effects"]) == 4
        assert len(local.get(NATIVE_API + "spool").json()) == 2
    with TestClient(create_app(path), base_url="http://localhost", client=("192.0.2.1", 4000)) as remote:
        assert remote.get(route + query).status_code == 403
        assert remote.post(route + "/profile-lines-reconciled", json=line_body).status_code == 403
