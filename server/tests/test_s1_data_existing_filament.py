"""An add that names an existing filament (`existing_filament_id`) joins it, on every way in (RTA-X0290)."""
import pytest

from spoolwarden import inventory
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.web.intake.upload import _parse_add_items

RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2,
         "overflow": "Overflow", "sealed_location": "Sealed stock"}   # the old-keys storage rules `add_spools` takes


def item(**kw):
    base = {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000,
            "tare": 213, "density": 1.27, "count": 1}
    base.update(kw)
    return base


@pytest.fixture
def sm(fake_inventory):
    s = InventoryClient(fake_inventory)
    s.ensure_fields()
    return s


def test_the_phone_web_app_keeps_the_filament_it_named():
    items, problems = _parse_add_items([item(existing_filament_id=3)])
    assert not problems and items[0]["existing_filament_id"] == 3


def test_a_value_that_is_not_a_filament_number_is_dropped_not_refused():
    items, problems = _parse_add_items([item(existing_filament_id="x"), item(existing_filament_id=True)])
    assert not problems and all("existing_filament_id" not in it for it in items)


def test_the_named_filament_is_joined_even_when_the_name_was_edited(sm):
    inventory.add_spools(sm, [item()], RULES, dry=False)
    (fid,) = [f["id"] for f in sm.get("filament")]
    r = inventory.add_spools(sm, [item(name="PLA+ Gray", existing_filament_id=fid)], RULES, dry=False)
    assert len(sm.get("filament")) == 1 and len(sm.get("vendor")) == 1
    assert {s["filament"]["id"] for s in sm.get("spool")} == {fid}
    assert any(f"existing filament F{fid}" in ln for ln in r.lines)


def test_a_filament_number_that_is_gone_falls_back_to_the_name(sm):
    r = inventory.add_spools(sm, [item(existing_filament_id=999)], RULES, dry=False)
    assert len(sm.get("filament")) == 1 and len(r.spool_ids) == 1
