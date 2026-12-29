"""CSV spool import: RTA-X0079 (blank tare), X0161 (a row's own line), X0162 (sealed by default),
X0174 (lines recorded), X0242 (preview matches the commit) and X0289 (zero means no price)."""
import pytest

from spoolwarden import csv_io
from spoolwarden.csv_io import _spool_row_to_item
from spoolwarden.inventory import mutations
from spoolwarden.inventory_client import InventoryClient

HEAD = "vendor,name,material,net,count,tare,price_per_kg,bambu_parent,line\n"     # the columns these tests use
ROW = {"vendor": "Acme", "name": "Grey", "material": "PLA", "net": "1000"}         # the smallest row the import takes


@pytest.fixture
def sm(fake_inventory, tmp_path, monkeypatch):
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))       # the Hub's state and settings stay in this test's folder
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    return InventoryClient(fake_inventory)


def test_a_blank_tare_is_left_to_the_add_so_the_vendors_own_tare_applies(sm):
    sm.post("vendor", {"name": "Acme", "empty_spool_weight": 140})
    csv_io.import_spools(sm, HEAD + "Acme,Grey,PLA,1000,1,,,,\n", dry_run=False)
    assert "tare" not in _spool_row_to_item({**ROW, "tare": ""})[0]
    assert [f["spool_weight"] for f in sm.get("filament")] == [140]


def test_a_tare_in_the_file_still_wins(sm):
    csv_io.import_spools(sm, HEAD + "Acme,Grey,PLA,1000,1,175,,,\n", dry_run=False)
    assert [f["spool_weight"] for f in sm.get("filament")] == [175]


@pytest.mark.parametrize(("header", "cell", "sealed"), [
    ("", "", True),
    (",sealed", ",", True),
    (",sealed", ",false", False),
])
def test_spool_sealed_defaults_to_true_in_preview_and_import(sm, header, cell, sealed):
    data = f"vendor,name,material,net{header}\nAcme,Grey,PLA,1000{cell}\n"
    preview = csv_io.import_spools(sm, data)
    assert preview["add"] == 1
    assert (", opened," in preview["rows"][0]["line"]) is not sealed
    assert sm.get("spool") == []

    csv_io.import_spools(sm, data, dry_run=False)
    spool, = sm.get("spool")
    assert (spool.get("comment") or "") == (mutations.SEALED_COMMENT if sealed else "")


def test_each_row_shows_its_own_line_when_a_new_vendor_is_made(sm):
    out = csv_io.import_spools(sm, HEAD + "Acme,Grey,PLA,1000,1,,,,\nAcme,Blue,PLA,1000,1,,,,\n")
    lines = [r["line"] for r in out["rows"]]
    assert "Grey" in lines[0] and "Blue" in lines[1]
    assert "new vendor" not in lines[0] and "new vendor" not in lines[1]


def test_the_lines_of_an_imported_item_are_recorded(sm, monkeypatch):
    seen = []
    monkeypatch.setattr(mutations, "_record_lines", lambda items: seen.extend(items))
    csv_io.import_spools(sm, HEAD + "Acme,Grey,PLA,1000,1,200,,,\n", dry_run=False)
    assert [(i["vendor"], i["name"]) for i in seen] == [("Acme", "Grey")]


def test_a_preview_adds_what_the_commit_adds_when_a_row_is_refused_by_the_add(sm):
    vendor = sm.post("vendor", {"name": "Blue Co"})
    sm.post("filament", {"name": "Blue", "vendor_id": vendor["id"], "material": "PLA", "density": 1.24, "diameter": 1.75,
                         "weight": 1000, "spool_weight": 250})      # its spool weighs 250 g: a 150 g gross is below it
    data = "vendor,name,material,net,count,tare,gross\nAcme,Grey,PLA,1000,1,200,\nBlue Co,Blue,PLA,1000,1,100,150\n"
    dry = csv_io.import_spools(sm, data)
    with pytest.raises(csv_io.CsvError):
        csv_io.import_spools(sm, data, dry_run=False)
    assert sm.get("spool") == []
    assert dry["add"] == 0


@pytest.mark.parametrize("price", ["-3", "-0.5"])
def test_a_price_below_zero_is_a_problem_on_its_row(price):
    item, problems = _spool_row_to_item({**ROW, "price_per_kg": price})
    assert item is None and [p["column"] for p in problems] == ["price_per_kg"]


def test_a_price_of_zero_means_no_price_and_a_price_adds():
    assert "price_per_kg" not in _spool_row_to_item(ROW)[0]
    assert "price_per_kg" not in _spool_row_to_item({**ROW, "price_per_kg": "0"})[0]
    assert _spool_row_to_item({**ROW, "price_per_kg": "21.5"})[0]["price_per_kg"] == 21.5


def test_the_add_refuses_a_price_below_zero():
    with pytest.raises(mutations.ItemsInvalid):
        mutations._validate([{**ROW, "net": 1000, "count": 1, "price_per_kg": -3}])
