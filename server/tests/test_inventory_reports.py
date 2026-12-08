"""The inventory sheet and CSV use the selected authority and current spool filters."""
import csv
import io
import sqlite3
from contextlib import closing

import httpx
import pytest
from starlette.testclient import TestClient

from spoolwarden import config
from spoolwarden import inventory_backends
from spoolwarden.inventory_database import import_inventory
from spoolwarden.native_inventory_service import create_app
from spoolwarden.setup_console import inventory_report_tab, spools_tab
from spoolwarden.setup_page import Refused
from fakes.workshop_hub import hub_app  # noqa: F401
from test_setup_page import CODE


def test_real_spoolman_filter_export_and_redaction(hub_app, spoolman_url):
    aid = httpx.get(spoolman_url + "/api/v1/filament").json()[0]["id"]
    spool = httpx.post(spoolman_url + "/api/v1/spool", json={
        "filament_id": aid, "location": '=Shelf, "East"', "remaining_weight": 424, "extra": {"nfc_id": '"aabbcc"'}, "lot_nr": "private-lot"}).json()
    with TestClient(hub_app[0], base_url="https://127.0.0.1", client=("127.0.0.1", 50000)) as hub:
        query = {"q": "shelf", "sort": "id_desc"}
        listing = hub.get("/setup/api/spools", params=query).json()
        assert spool["id"] in [r["id"] for r in listing["spools"]]
        body = {**query, "authority": listing["authority"], "ids": [spool["id"]], "columns": ["id", "location", "remaining_g"]}
        url = "/setup/api/spools/export/report"
        headers = {"Origin": "https://127.0.0.1", "X-Setup-Code": CODE}
        assert hub.post(url, json=body, headers={"Origin": "https://127.0.0.1"}).status_code == 403
        sheet = hub.post(url, json=body, headers=headers)
        assert sheet.status_code == 200, sheet.text
        data = sheet.json()
        assert data["generated_at"].endswith("+00:00") and data["rows"] == [
            {"id": spool["id"], "location": '=Shelf, "East"', "remaining_g": 424}]
        exported = hub.post(url, json={**body, "format": "csv"}, headers=headers)
        assert list(csv.DictReader(io.StringIO(exported.text))) == [
            {"id": str(spool["id"]), "location": '\'=Shelf, "East"', "remaining_g": str(data["rows"][0]["remaining_g"])}]
        lossless = hub.post(url, json={**body, "format": "json"}, headers=headers)
        assert lossless.json()["rows"] == data["rows"] and "attachment" in lossless.headers["content-disposition"]
        assert "aabbcc" not in exported.text and "private-lot" not in sheet.text
        assert hub.post(url, json={**body, "columns": ["tag"]}, headers=headers).status_code == 400
        assert hub.post(url, json={**body, "authority": "stale"}, headers=headers).status_code == 409


def test_selected_native_report_and_unavailable_authority(hub_app, tmp_path, monkeypatch):
    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 9, "name": "N", "weight": 1000}],
                         spools=[{"id": 11, "filament_id": 9, "initial_weight": 1000, "used_weight": 750,
                                  "location": "@Native"}])
    cfg = config.load()
    cfg.update(spoolman_url=inventory_backends.NATIVE_URL, inventory_backend="native")   # the address the hub_app fake answers on
    monkeypatch.setattr(config, "load", lambda: cfg.copy())
    with TestClient(create_app(path), base_url="http://localhost") as native:
        class Client:
            def __init__(self, url):
                assert url == inventory_backends.NATIVE_URL

            def get(self, path):
                response = native.get("/api/v1/" + path)
                response.raise_for_status()
                return response.json()

        monkeypatch.setattr(spools_tab, "Spoolman", Client)
        with TestClient(hub_app[0], base_url="https://127.0.0.1", client=("127.0.0.1", 50000)) as hub:
            listing = hub.get("/setup/api/spools", params={"q": "Native"}).json()
            body = {"authority": listing["authority"], "q": "Native", "format": "csv", "columns": ["id", "location"]}
            endpoint = "/setup/api/spools/export/report"
            headers = {"Origin": "https://127.0.0.1", "X-Setup-Code": CODE}
            value = hub.post(endpoint, json=body, headers=headers)
            assert value.status_code == 200, value.text
            assert list(csv.reader(io.StringIO(value.text))) == [["id", "location"], ["11", "'@Native"]]
            cfg["inventory_backend"] = "unavailable"
            assert hub.post(endpoint, json=body, headers=headers).status_code == 400


def test_projection_only_accepts_public_rows_and_permitted_columns():
    def listing(q, flt, offset, limit, url, sort, fid, authority, visible):
        assert offset == 0 and limit is None
        return {"spools": [r for r in [{"id": 1}, {"id": 2, "owner_id": "private"}] if visible(r)]}
    body = {"authority": "active", "columns": ["id"], "format": "json"}
    assert inventory_report_tab.projection(body, listing)["rows"] == [{"id": 1}]
    for key in ("tag", "extra", "owner_id", "access_code"):
        with pytest.raises(Refused):
            inventory_report_tab.projection({**body, "columns": [key]}, listing)
