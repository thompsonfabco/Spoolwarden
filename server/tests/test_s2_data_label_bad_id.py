"""X0400: a spool number the inventory refuses as invalid (400/422, e.g. 0) is "no such spool" (None, then 404), not
"the inventory is down" (502)."""
import pytest

from spoolwarden import labels
from spoolwarden.inventory_client import InventoryError


@pytest.mark.parametrize("status", [400, 404, 422])
def test_an_invalid_number_is_not_found(monkeypatch, status):
    class Inv:
        def get_spool(self, n):
            raise InventoryError("bad id", status=status)
    monkeypatch.setattr("spoolwarden.inventory_port.inventory_provider", lambda sm: Inv())
    assert labels.fetch(object(), 0) is None


def test_a_down_inventory_is_still_a_502(monkeypatch):
    class Inv:
        def get_spool(self, n):
            raise InventoryError("down", status=503)
    monkeypatch.setattr("spoolwarden.inventory_port.inventory_provider", lambda sm: Inv())
    with pytest.raises(labels.LabelError) as e:
        labels.fetch(object(), 3)
    assert e.value.status == 502
