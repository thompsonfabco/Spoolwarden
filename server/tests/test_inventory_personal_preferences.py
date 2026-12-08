"""Favorite identities and typed saved searches through the selected inventory authority."""
import sqlite3
from contextlib import closing

import pytest
from starlette.testclient import TestClient

from spoolwarden.inventory_database import import_inventory
from spoolwarden.native_inventory_service import create_app
from spoolwarden.setup_console.inventory_preferences_tab import preferences
from spoolwarden.setup_page import Refused
from fakes.workshop_hub import hub_app  # noqa: F401 -- disposable Spoolman and guarded Hub
from test_setup_page import CODE


def test_native_favorites_search_replay_and_account_boundary(tmp_path):
    database, store = tmp_path / "inventory.db", tmp_path / "preferences.db"
    with closing(sqlite3.connect(database)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 44, "name": "PLA"}], spools=[])
    with TestClient(create_app(database), base_url="http://localhost") as native:
        class Transport:
            def get(self, path):
                response = native.get("/api/v1/" + path)
                response.raise_for_status()
                return response.json()

        def fetch(account="one", authority="native", **change):
            return preferences(Transport(), account, authority, change or None, store=store)

        current = fetch()
        change = {"action": "favorite", "filament_id": 44, "revision": current["revision"], "authority": "native"}
        result = preferences(Transport(), "one", "native", change, store=store)
        assert fetch()["favorites"] == [44]
        assert fetch("two")["favorites"] == []
        with pytest.raises(Refused):
            preferences(Transport(), "two", "native", change, store=store)
        query = {"q": "PLA", "filter": "sealed", "filament_id": 44, "sort": "id_desc"}
        result = preferences(Transport(), "one", "native", {"action": "save_search", "name": "Sealed",
                             "authority": "native", "revision": result["revision"], "query": query}, store=store)
        assert result["searches"]["Sealed"] == {"version": 1, **query}
        assert fetch(authority="new-store")["favorites"] == []
        with pytest.raises(Refused):
            preferences(Transport(), "one", "new-store", change, store=store)
        with pytest.raises(Refused):
            preferences(Transport(), "one", "native", {"action": "save_search", "name": "Bad",
                        "query": {"sort": "random()"}, "authority": "native", "revision": result["revision"]}, store=store)


def test_deleted_filament_is_removed_persistently(tmp_path):
    class Catalog:
        def get(self, path):
            assert path == "filament"
            return records

    records = [{"id": 7}]
    def call(body=None):
        return preferences(Catalog(), "one", "store", body, store=tmp_path / "p.sqlite")

    snapshot = call()
    call({"authority": "store", "revision": snapshot["revision"], "action": "favorite", "filament_id": 7})
    records.clear()
    assert call()["favorites"] == []
    records.append({"id": 7})
    assert call()["favorites"] == []


def test_real_spoolman_route_round_trip_and_selected_query(hub_app):  # noqa: F811
    with TestClient(hub_app[0], base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as hub:
        url = "/setup/api/spools/preferences"
        answer = hub.get(url).json()
        fid = answer["filaments"][0]["id"]
        change = {"authority": answer["authority"], "revision": answer["revision"], "action": "favorite", "filament_id": fid}
        headers = {"Origin": "https://127.0.0.1"}
        assert hub.post(url, headers=headers, json=change).status_code != 200
        saved = hub.post(url, headers=headers, json={**change, "code": CODE})
        assert saved.status_code == 200, saved.text
        assert hub.get(url).json()["favorites"] == [fid]
        normal = hub.get("/setup/api/spools", params={"filament_id": fid, "sort": "id_desc", "authority": answer["authority"]})
        assert normal.status_code == 200
        assert all(s["filament_id"] == fid for s in normal.json()["spools"])
        assert hub.get("/setup/api/spools", params={"filament_id": fid, "authority": "obsolete"}).status_code == 409
