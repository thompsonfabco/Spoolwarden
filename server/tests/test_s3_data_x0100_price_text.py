"""RTA-X0100: a price that is not a number in an intake add is a problem on that item, not an unhandled error."""
import pytest

from spoolwarden.web.intake.upload import _parse_add_items

ITEM = {"vendor": "Acme", "name": "Grey", "material": "PLA", "net": 1000, "tare": 200, "density": 1.24, "count": 1}    # a complete item to add


@pytest.mark.parametrize("price", ["cheap", [1], {"a": 1}])
def test_a_price_that_is_not_a_number_is_a_problem_on_the_item(price):
    items, problems = _parse_add_items([{**ITEM, "price_per_kg": price}])
    assert items == []
    assert [(p["item"], p["field"]) for p in problems] == [(0, "price_per_kg")]


def test_a_numeric_price_text_still_adds_its_price_line():
    items, problems = _parse_add_items([{**ITEM, "price_per_kg": "19.5"}])
    assert not problems and items[0]["price_line"].startswith("Price: $19.5/kg")
