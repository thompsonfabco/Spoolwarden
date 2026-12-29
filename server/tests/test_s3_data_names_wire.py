"""A name stored as a number reads as text for every client: a trusted plugin backend's client and the local service's
listing and export (review notes N1 and N2 of RTA-X0358). The stored row is not changed."""
import sqlite3
from contextlib import closing

import pytest

from spoolwarden import demo, inventory_backends as backends
from spoolwarden.inventory_database import NativeInventory, import_inventory

PAGE_KINDS = ("vendor", "filament")          # kinds whose listing carries a name of its own


@pytest.fixture
def store(tmp_path):
    """A native store holding vendor 7 and its filament 5, both with a number for the name (as v0.8.1 could store)."""
    db = sqlite3.connect(tmp_path / "inventory.db")
    import_inventory(db, vendors=[{"id": 1, "name": 7}],
                     filaments=[{"id": 1, "name": 5, "material": "PLA", "density": 1.24, "diameter": 1.75, "vendor_id": 1}],
                     spools=[])
    with closing(db):
        yield NativeInventory(db, compat=True)


def test_a_plugin_backend_client_reads_number_names_as_text(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    rows = {"vendor": [{"id": 1, "name": 7}], "filament": [{"id": 1, "name": 5, "vendor": {"id": 1, "name": 7}}]}
    client = backends.CompatibleClient("http://inventory", 2, lambda method, path, body: rows[path])
    assert [v["name"] for v in client.get("vendor")] == ["7"]
    got = client.get("filament")
    assert [(f["name"], f["vendor"]["name"]) for f in got] == [("5", "7")]


@pytest.mark.parametrize("kind", PAGE_KINDS)
def test_the_local_listing_serves_a_number_name_as_text(store, kind):
    found, total = store.page(kind)
    assert total == 1 and found[0]["name"] in ("5", "7")


def test_the_local_listing_serves_the_nested_vendor_name_as_text(store):
    found, _ = store.page("filament")
    assert found[0]["vendor"]["name"] == "7"


@pytest.mark.parametrize("kind", ("filaments",))
def test_the_local_export_serves_a_number_name_as_text(store, kind):
    rows = list(store.export_rows(kind))
    assert rows[0]["name"] == "5" and rows[0]["vendor"]["name"] == "7"


def test_the_stored_row_keeps_its_number(store):
    store.page("vendor")
    stored = store.repo.db.execute("SELECT payload FROM vendor").fetchone()[0]
    assert '"name":7' in stored
