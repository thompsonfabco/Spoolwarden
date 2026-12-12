"""Every consumer works beside a filament named 5 and a vendor named 7, as v0.8.1's local create could store them
(RTA-X0358): the inventory is read as text once, where its rows come in."""
import pytest

from spoolwarden import intake_history, inventory, shopping_list
from spoolwarden.inventory import queries
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.inventory_port import inventory_provider

RULES = {"pla_location": "Rack 1", "box_prefix": "Box ", "box_count": 2,
         "overflow": "Over", "sealed_location": "Sealed"}    # the old-keys storage rules `add_spools` takes


@pytest.fixture
def legacy(fake_inventory):
    """An inventory client holding vendor 7, its filament 5 and a spool of it, all stored with numbers as names."""
    sm = InventoryClient(fake_inventory)
    vendor = sm.post("vendor", {"name": 7})
    fil = sm.post("filament", {"name": 5, "vendor_id": vendor["id"], "material": "PLA", "density": 1.24, "diameter": 1.75})
    sm.post("spool", {"filament_id": fil["id"], "initial_weight": 1000, "remaining_weight": 900})
    sm.legacy_filament = fil["id"]            # the number an add names the filament by
    return sm


def _item(**kw):
    return {"vendor": "Acme", "name": "PLA", "material": "PLA", "net": 1000, "tare": 200, "density": 1.24, "count": 1, **kw}


CONSUMERS = {      # label -> what that consumer does with the inventory client
    "add by name": lambda sm: inventory.add_spools(sm, [_item()], RULES, dry=True),
    "add by existing_filament_id": lambda sm: inventory.add_spools(
        sm, [_item(existing_filament_id=sm.legacy_filament)], RULES, dry=True),
    "filament list": lambda sm: queries.filaments(sm, ""),
    "vendor list": lambda sm: queries.vendors(sm),
    "spool search": lambda sm: queries.search(sm, "5", False),
    "intake history filament": lambda sm: intake_history._find_filament(sm, {"vendor": "Acme", "name": "PLA"}),
    "intake history vendor": lambda sm: intake_history._vendor(sm, "7", None),
    "shopping list": lambda sm: shopping_list.project(
        inventory_provider(sm).list_spools(), [], {}, catalog=inventory_provider(sm).list_filaments()),
}


@pytest.mark.parametrize("consumer", sorted(CONSUMERS))
def test_a_consumer_works_beside_rows_with_number_names(legacy, consumer):
    CONSUMERS[consumer](legacy)


def test_the_names_read_as_text_and_the_stored_row_is_unchanged(legacy):
    assert [f["name"] for f in legacy.get("filament")] == ["5"]
    assert [v["name"] for v in legacy.get("vendor")] == ["7"]
