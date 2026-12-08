"""Exercise linked-record visibility through the actual inventory transports and Hub routes."""
from contextlib import closing
import csv
import io
import json
import os
import sqlite3
import subprocess
import time

import httpx
import pytest
from starlette.testclient import TestClient

from spoolwarden import config, inventory_backends
from spoolwarden.inventory_database import import_inventory
from spoolwarden.native_inventory_service import create_app
from fakes import serving
from fakes.workshop_hub import hub_app  # noqa: F401
from test_setup_page import CODE


@pytest.fixture
def upstream_workshop():
    image = os.environ.get("SPOOLWARDEN_TEST_SPOOLMAN_IMAGE")
    if not image:
        pytest.skip("Set SPOOLWARDEN_TEST_SPOOLMAN_IMAGE to run upstream Spoolman v0.27.0 in a disposable container")
    docker = ["sudo", "-n", "docker"] if os.environ.get("SPOOLWARDEN_TEST_SPOOLMAN_SUDO") == "1" else ["docker"]
    # The container has its own blank SQLite volume and a random published loopback port.
    cid = subprocess.check_output([*docker, "run", "--detach", "--rm", "--pull=never", "--publish",
                                   "127.0.0.1::8000", "--env", "SPOOLMAN_PORT=8000", image],
                                  text=True, timeout=45).strip()
    assert len(cid) == 64 and all(c in "0123456789abcdef" for c in cid)
    try:
        published = subprocess.check_output([*docker, "port", cid, "8000/tcp"], text=True, timeout=10).strip()
        host, port = published.split(":")
        assert host == "127.0.0.1" and port.isdigit()
        url = f"http://{host}:{port}"
        _wait_upstream(url)
        yield url
    finally:
        subprocess.run([*docker, "rm", "--force", "--volumes", cid], check=True, timeout=20)


def _wait_upstream(url):
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url + "/api/v1/info", timeout=1)
            if response.status_code == 200:
                assert response.json()["version"] == "0.27.0"
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    pytest.fail("Isolated upstream Spoolman did not start before the timeout")


def _records():
    vendors = [{"id": 1, "name": "Shared brand"},
               {"id": 2, "name": "Vendor canary", "extra": {"project_id": json.dumps("private-work")}}]
    filaments = [{"id": 1, "vendor_id": 1, "name": "Shared product"},
                 {"id": 2, "vendor_id": 1, "name": "Filament canary", "extra": {"scope": json.dumps("private")}},
                 {"id": 3, "vendor_id": 2, "name": "Vendor-owned product"}]
    for f in filaments:
        f.update(material="PLA", weight=1000, diameter=1.75, density=1.24)
    spools = [{"id": i, "filament_id": i, "initial_weight": 1000, "used_weight": 100, "location": f"Rack {i}"} for i in (1, 2, 3)]
    return vendors, filaments, spools


@pytest.fixture(params=["native", "spoolman"])
def selected_workshop(request, tmp_path, monkeypatch):
    backend = request.param
    vendors, filaments, spools = _records()
    if backend == "native":
        path = tmp_path / "inventory.sqlite"
        with closing(sqlite3.connect(path)) as db:
            import_inventory(db, vendors=vendors, filaments=filaments, spools=spools)
        server = serving.start(create_app(path))
        monkeypatch.setattr(inventory_backends, "NATIVE_URL", server.url)
        try:
            yield backend, server.url
        finally:
            server.stop()
        return
    url = request.getfixturevalue("upstream_workshop")
    with httpx.Client(base_url=url + "/api/v1/", timeout=10) as api:
        for owner, key in (("vendor", "project_id"), ("filament", "scope")):
            api.post(f"field/{owner}/{key}", json={"name": key, "order": 0, "field_type": "text"}).raise_for_status()
        for kind, rows in (("vendor", vendors), ("filament", filaments), ("spool", spools)):
            for row in rows:
                body = {k: v for k, v in row.items() if k != "id"}
                result = api.post(kind, json=body)
                result.raise_for_status()
                assert result.json()["id"] == row["id"]
    yield backend, url


def test_nested_visibility_at_export_preferences_and_advice_routes(hub_app, selected_workshop, monkeypatch):
    backend, base = selected_workshop
    cfg = config.load()
    cfg.update(inventory_backend=backend, spoolman_url=base)
    monkeypatch.setattr(config, "load", lambda: cfg.copy())
    raw = {r["id"]: r for r in httpx.get(base + "/api/v1/spool").json()}
    assert json.loads(raw[2]["filament"]["extra"]["scope"]) == "private"
    assert json.loads(raw[3]["filament"]["vendor"]["extra"]["project_id"]) == "private-work"
    origin = "https://127.0.0.1"
    headers = {"Origin": origin, "X-Setup-Code": CODE}
    with TestClient(hub_app[0], base_url=origin, client=("127.0.0.1", 50000)) as hub:
        prefs = hub.get("/setup/api/spools/preferences").json()
        assert [f["id"] for f in prefs["filaments"]] == [1]
        authority = prefs["authority"]
        for fid in (2, 3):
            denied = hub.post("/setup/api/spools/preferences", headers=headers,
                              json={"action": "favorite", "filament_id": fid, "revision": prefs["revision"],
                                    "authority": authority, "code": CODE})
            assert denied.status_code == 409
        advice = hub.get("/setup/api/spools/advice").json()
        assert [p["id"] for p in advice["products"]] == [1]
        samples = hub.post("/setup/api/spools/advice/samples", headers=headers, json={"authority": authority})
        assert samples.status_code == 200, samples.text
        assert [r["id"] for r in samples.json()["spools"]] == [1]
        for fmt in ("sheet", "csv", "json"):
            exported = hub.post("/setup/api/spools/export/report", headers=headers, json={
                "format": fmt, "ids": [1, 2, 3], "columns": ["id", "location", "name", "vendor"], "authority": authority})
            assert exported.status_code == 200, exported.text
            rows = list(csv.DictReader(io.StringIO(exported.text))) if fmt == "csv" else exported.json()["rows"]
            assert [int(row["id"]) for row in rows] == [1]
            assert all(canary not in exported.text for canary in ("Filament canary", "Vendor canary", "Vendor-owned product"))
