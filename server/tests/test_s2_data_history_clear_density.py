"""X0180: clearing net or density in an intake-history correction keeps the filament's own value instead of writing
null, which left the filament unable to take usage by length (422)."""
import pytest

from spoolwarden.intake_history import _filament_patch


@pytest.mark.parametrize("field, store_key", [("density", "density"), ("net", "weight")])
def test_a_cleared_value_is_not_written_as_null(field, store_key):
    body = _filament_patch({field: None, "material": "ABS"}, [field, "material"])
    assert store_key not in body
    assert body["material"] == "ABS"


def test_a_new_value_is_still_written():
    assert _filament_patch({"density": 1.04, "net": 750}, ["density", "net"]) == {"density": 1.04, "weight": 750}
