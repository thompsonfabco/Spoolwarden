"""The locations CSV import keeps the rules of a saved list (RTA-X0044): the exact prefix text, the refusals about spools
in use, and the rename of the spools of a set whose prefix changes."""
from __future__ import annotations

import pytest

from spoolwarden import csv_io, storage
from spoolwarden.inventory_client import InventoryError
from spoolwarden.storage import ANY, BULK, CONTAINERS, Location, Storage

HEAD = "name,type,limit,count,prefix,fill,materials,overflow,default_overflow,sealed\n"   # the header row of a locations CSV


class FakeSm:
    """The spools as the inventory lists them: `get("spool")` and `patch("spool/<id>")` (as in test_storage_api)."""

    def __init__(self, places):
        self.spools = [{"id": i, "location": p} for i, p in enumerate(places, 1)]

    def get(self, path):
        assert path == "spool"
        return [dict(s) for s in self.spools]

    def patch(self, path, body):
        sid = int(path.split("/")[1])
        next(s for s in self.spools if s["id"] == sid).update(body)


class DownSm:
    """An inventory that does not answer."""

    def get(self, path):
        raise InventoryError("not reachable")


@pytest.fixture(autouse=True)
def state_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))


def _saved():
    st = Storage([
        Location("Rack", BULK, limit=4, fill=ANY, id="loc-1"),
        Location("Box", CONTAINERS, count=3, prefix="Box ", fill=ANY, id="loc-2"),
        Location("Overflow", BULK, overflow=True, default_overflow=True, id="loc-3"),
        Location("Sealed", BULK, sealed=True, id="loc-4"),
    ])
    storage.save(st)
    return storage.current()


def test_prefix_text_is_kept_exactly():
    _saved()
    csv_io.import_locations(HEAD + "Drawer,containers,,4,Drawer no. ,any,,no,no,no\n", dry_run=False)
    assert storage.current().by_name("Drawer").prefix == "Drawer no. "


def test_type_change_with_spools_in_it_is_refused_and_nothing_saved():
    _saved()
    sm = FakeSm(["Rack", "Rack"])
    csv_text = HEAD + "Rack,containers,,2,Rack ,any,,no,no,no\n"
    dry = csv_io.import_locations(csv_text, sm=sm)
    assert not dry["rows"][0]["ok"]
    with pytest.raises(csv_io.CsvError):
        csv_io.import_locations(csv_text, sm=sm, dry_run=False)
    assert storage.current().by_name("Rack").type == BULK


def test_fewer_containers_than_in_use_is_refused():
    _saved()
    sm = FakeSm(["Box 03"])
    with pytest.raises(csv_io.CsvError):
        csv_io.import_locations(HEAD + "Box,containers,,2,Box ,any,,no,no,no\n", sm=sm, dry_run=False)
    assert storage.current().by_name("Box").count == 3


def test_prefix_change_renames_the_spools_of_the_set():
    _saved()
    sm = FakeSm(["Box 01", "Box 02", "Rack"])
    csv_io.import_locations(HEAD + "Box,containers,,3,Case ,any,,no,no,no\n", sm=sm, dry_run=False)
    assert [s["location"] for s in sm.spools] == ["Case 01", "Case 02", "Rack"]
    assert storage.current().by_name("Box").prefix == "Case "


def test_empty_prefix_keeps_the_prefix_of_an_existing_set():
    _saved()
    sm = FakeSm(["Box 01"])
    csv_io.import_locations(HEAD + "Box,containers,,5,,any,,no,no,no\n", sm=sm, dry_run=False)
    assert storage.current().by_name("Box").prefix == "Box "
    assert sm.spools[0]["location"] == "Box 01"


def test_an_inventory_that_is_down_still_takes_new_locations_but_no_rename():
    _saved()
    csv_io.import_locations(HEAD + "Shelf,bulk,5,,,any,,no,no,no\n", sm=DownSm(), dry_run=False)
    assert storage.current().by_name("Shelf") is not None
    with pytest.raises(csv_io.CsvError) as e:
        csv_io.import_locations(HEAD + "Box,containers,,3,Case ,any,,no,no,no\n", sm=DownSm(), dry_run=False)
    assert e.value.status == 502
    assert storage.current().by_name("Box").prefix == "Box "
