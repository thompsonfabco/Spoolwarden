"""Inventory health evidence, per-authority acknowledgements and correction routes."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest
from starlette.testclient import TestClient

from spoolwarden import inventory, inventory_health as health
from spoolwarden.inventory_backends import NATIVE_URL, configured_client
from spoolwarden.inventory_database import import_inventory
from spoolwarden.native_inventory_service import create_app
from fakes.workshop_hub import hub_app  # noqa: F401 -- setup console with disposable Spoolman
from test_setup_page import CODE


def test_evidence_lifecycle(tmp_path):
    first = {"id": 1, "filament": {"id": 7}, "remaining_weight": None, "location": "Printer - A1",
             "registered": "2025-01-01", "extra": {"nfc_id": json.dumps("00:01:02:03")}}
    second = {"id": 2, "filament": {"id": 7}, "remaining_weight": 100, "location": first["location"],
              "extra": {"nfc_id": json.dumps("00010203")}}
    third = {"id": 3, "filament": {"id": 8}, "remaining_weight": 220, "location": "Rack",
             "extra": {"prev_location": json.dumps("Shelf")}}

    class Records:
        def get(self, path):
            return {"spool": [first, second, third], "filament": [{"id": 7}]}[path]

    def dashboard(authority="first", **kw):
        return health.dashboard(Records(), authority, inventory.ViewContext(100, [("Printer - ", "p", "Printer", "klipper")]),
                                store=tmp_path / "health.db", now=datetime(2026, 1, 1, tzinfo=timezone.utc), **kw)

    report = dashboard()
    kinds = {item["kind"]: item for item in report["issues"]}
    assert len(kinds) == len(report["issues"]) == 7
    assert set(kinds) == {"stale", "unknown_mass", "duplicate_tag", "shared_slot",
                          "missing_tag", "checkout_location", "orphan_filament"}
    duplicate = kinds["duplicate_tag"]
    assert duplicate["spools"] == [1, 2]
    fp = duplicate["fingerprint"]
    assert dashboard(acknowledge=fp)["acknowledged_count"] == 1
    assert duplicate not in dashboard()["issues"]
    assert dashboard("second")["acknowledged_count"] == 0
    with pytest.raises(health.FindingChanged):
        dashboard("second", acknowledge=fp)
    second["extra"].clear()
    assert dashboard()["acknowledged_count"] == 0
    with pytest.raises(health.FindingChanged):
        dashboard(acknowledge=fp)
    second["extra"]["nfc_id"] = json.dumps("00010203")
    assert duplicate in dashboard()["issues"]


def test_native_health_reads_selected_authority(tmp_path):
    database = tmp_path / "inventory.db"
    with closing(sqlite3.connect(database)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 1}], spools=[{"id": 23, "filament_id": 1}])
    with TestClient(create_app(database), base_url="http://localhost") as native:
        class Transport:
            def __init__(self, url):
                assert url == NATIVE_URL

            def get(self, path):
                response = native.get("/api/v1/" + path)
                response.raise_for_status()
                return response.json()

        sm = configured_client({"inventory_backend": "native", "spoolman_url": NATIVE_URL}, default=Transport)
        report = health.dashboard(sm, "native", inventory.ViewContext(100, []), store=tmp_path / "health.db")
    assert any(row["kind"] == "missing_tag" and row["spools"] == [23] for row in report["issues"])


def test_hub_health_requires_authorized_acknowledgement(hub_app):  # noqa: F811
    client = TestClient(hub_app[0], base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    url = "/setup/api/spools/health"
    report = client.get(url).json()
    finding = next(row for row in report["issues"] if row["kind"] == "missing_tag")
    assert client.get(f"/setup/api/spools/{finding['spools'][0]}").status_code == 200
    body = {"fingerprint": finding["fingerprint"], "authority": report["authority"]}
    headers = {"Origin": "https://127.0.0.1"}
    assert client.post(url + "/acknowledge", json=body, headers=headers).status_code != 200
    body["code"] = CODE
    assert client.post(url + "/acknowledge", json={**body, "authority": "stale"}, headers=headers).status_code == 409
    reply = client.post(url + "/acknowledge", json=body, headers=headers)
    assert reply.status_code == 200
    assert finding not in reply.json()["issues"]
    assert finding not in client.get(url).json()["issues"]
