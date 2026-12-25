"""A spool number that belonged to another spool before: what Recently added and the usage log still name is not taken
for the spool that has the number now."""
import pytest
from test_labels import FakeSm, spool

from spoolwarden import inventory

BEFORE = "2020-01-01T00:00:00Z"     # earlier than the fake spool's `registered`
AFTER = "2027-01-01T00:00:00Z"      # later than it


@pytest.mark.parametrize("entry, named", [
    ({"at": BEFORE}, False),
    ({"ended": 1577836800.0}, False),
    ({"at": AFTER, "spool_registered": BEFORE}, False),
    ({"at": AFTER}, True),
    ({"at": BEFORE, "spool_registered": "2026-11-12T14:05:03Z"}, True),
])
def test_the_usage_log_names_a_spool_only_on_its_own_entries(entry, named):
    got = inventory.with_spools([{"spool_id": 214, **entry}], FakeSm(spool(214)))[0]
    assert got["spool_id"] == 214 and (got["spool"] is not None) is named
