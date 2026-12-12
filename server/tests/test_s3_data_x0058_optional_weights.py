"""RTA-X0058 / RTA-X0064: an add that leaves out `tare` or `density` (the add card calls both optional) is not refused:
the density is the material's usual one and the tare is the filament's, else the vendor's, else a usual spool."""
import pytest

from spoolwarden import inventory
from spoolwarden.inventory_client import InventoryClient

RULES = {"pla_location": "Rack 1", "box_prefix": "Box ", "box_count": 2,
         "overflow": "Over", "sealed_location": "Sealed"}    # the old-keys storage rules `add_spools` takes


@pytest.fixture
def sm(fake_inventory, tmp_path, monkeypatch):
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))       # the Hub's state and settings stay in this test's folder
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    return InventoryClient(fake_inventory)


def _item(**kw):
    """The smallest add: no tare and no density."""
    return {"vendor": "Acme", "name": "Grey", "material": "ABS", "net": 1000, "count": 1, **kw}


def test_an_add_without_density_takes_the_materials_usual_density(sm):
    inventory.add_spools(sm, [_item()], RULES, dry=False)
    assert [f["density"] for f in sm.get("filament")] == [1.04]


def test_an_add_without_tare_and_a_new_vendor_takes_a_usual_spool(sm):
    inventory.add_spools(sm, [_item()], RULES, dry=False)
    assert [s["spool_weight"] for s in sm.get("filament")] == [200]
    assert [v["empty_spool_weight"] for v in sm.get("vendor")] == [200]


def test_an_add_without_tare_takes_the_vendors_empty_spool_weight(sm):
    sm.post("vendor", {"name": "Acme", "empty_spool_weight": 140})
    inventory.add_spools(sm, [_item()], RULES, dry=False)
    assert [f["spool_weight"] for f in sm.get("filament")] == [140]


def test_an_add_without_tare_joins_the_filaments_own_tare(sm):
    vendor = sm.post("vendor", {"name": "Acme", "empty_spool_weight": 140})
    sm.post("filament", {"name": "Grey", "vendor_id": vendor["id"], "material": "ABS", "density": 1.04,
                         "diameter": 1.75, "weight": 1000, "spool_weight": 250})
    inventory.add_spools(sm, [_item()], RULES, dry=False)
    assert [s["spool_weight"] for s in sm.get("spool")] == [250]


def test_a_preview_without_tare_or_density_is_not_refused(sm):
    assert inventory.add_spools(sm, [_item()], RULES, dry=True).lines


def test_a_weight_that_is_given_but_wrong_is_still_refused(sm):
    with pytest.raises(inventory.ItemsInvalid):
        inventory.add_spools(sm, [_item(tare=-5)], RULES, dry=True)


def test_a_gross_weight_is_checked_against_the_tare_that_is_used(sm):
    sm.post("vendor", {"name": "Acme", "empty_spool_weight": 140})
    with pytest.raises(inventory.ItemsInvalid):
        inventory.add_spools(sm, [_item(sealed=False, gross=100)], RULES, dry=True)
    assert inventory.add_spools(sm, [_item(sealed=False, gross=600)], RULES, dry=True).lines


def test_the_phone_web_add_takes_an_item_without_tare_or_density():
    from spoolwarden.web.intake.upload import _parse_add_items
    items, problems = _parse_add_items([_item()])
    assert not problems
    assert "tare" not in items[0] and "density" not in items[0]
