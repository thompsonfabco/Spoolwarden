"""The two filled source Hubs hold what a conversion reads (w01-db-test-plan.md, point 2)."""
from __future__ import annotations

import pytest

from spoolwarden import shopping_list, usage_cost


@pytest.mark.parametrize("name", ["split_enterprise", "home_turned_enterprise"])
def test_the_source_hub_is_filled(request, name):
    source = request.getfixturevalue(name)
    assert (source.inventory / "inventory.db").is_file() and len(source.users) == 3
    assert shopping_list.policies(source.authority)["1"]["revision"] == 1
    assert usage_cost.inventory_currency(source.authority) == "EUR"
    assert (source.root / "state" / "storage.xml").is_file()
