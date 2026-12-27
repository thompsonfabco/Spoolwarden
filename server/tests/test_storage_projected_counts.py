"""The list and its occupancy must use the same pending-rename snapshot."""
import pytest

from spoolwarden import datastore_mode, inventory_identity, storage, storage_api
from spoolwarden.inventory_client import InventoryError
from test_storage_api import FakeSm, listing, spools
from test_storage_authority import BIRTH, Client, client, interrupt


def used(data):
    return {row["name"]: row["used"] for row in data["locations"]}


def compare(sm):
    actual = storage_api.display_view(sm)
    draft = storage_api.preview(sm, {"locations": actual["locations"]})
    assert draft["ok"], draft["errors"]
    assert actual["locations"] == draft["locations"]
    assert storage_api.current_view(sm) == actual
    return used(actual)


def test_matching_native_partial(client, tmp_path, monkeypatch):
    storage.save(listing())
    sm = Client(tmp_path / "two.db", ("Annex", "Rack 1"))
    origin = inventory_identity.client_authority(sm)
    plan = {"authority": origin, "registered": {i: BIRTH[i] for i in (1, 2)},
            "renames": [["Rack 1", "Annex", False]], "spools": [[i, "Rack 1", "Annex"] for i in (1, 2)]}
    storage.set_rename_plan(plan)
    original = storage._file().read_bytes()
    physical = storage.current()
    assert used(storage_api.current_view(sm, physical))["Rack 1"] == 1
    assert used(storage_api.display_view(sm, physical))["Rack 1"] == 1
    calls = []
    get = sm.get

    def listing_once(key):
        calls.append(key)
        return get(key)

    monkeypatch.setattr(sm, "get", listing_once)
    actual = storage_api.display_view(sm)
    assert calls == ["spool"]
    preview = storage_api.preview(sm, {"locations": actual["locations"]})
    assert preview["ok"] and used(preview)["Annex"] == 2
    assert used(actual)["Annex"] == 2
    assert storage_api.current_view(sm) == actual
    assert storage._file().read_bytes() == original and not sm.moves
    assert inventory_identity.client_authority(sm) == origin


@pytest.mark.parametrize("target", ["Rack 1", "Annex"])
def test_simultaneous_swap_and_chain(client, target):
    storage.save(listing())
    storage.set_rename_plan({"renames": [["Rack 1", "Rack 2", False], ["Rack 2", target, False]],
                             "spools": [[1, "Rack 1", "Rack 2"], [2, "Rack 2", target],
                                        [3, "Rack 1", "Rack 2"], [4, "Rack 2", target],
                                        [8, "Rack 1", "Rack 2"]]})
    # 1 arrived, 2 and 3 remain, 4 moved elsewhere, 5 shares a destination, 8 disappeared.
    sm = FakeSm(spools("Rack 2", "Rack 2", "Rack 1", "Overflow", "Rack 2"))
    counts = compare(sm)
    assert counts["Rack 2"] == 3 and counts[target] == 1 and counts["Overflow"] == 1
    assert sum(counts.values()) == 5


def test_prefix_and_unavailable(client, monkeypatch):
    interrupt(client)
    assert compare(client)["Box"] == 3
    assert not storage_api.preview(client, {"locations": None})["ok"]

    def down(key):
        raise InventoryError("down", 500)

    monkeypatch.setattr(client, "get", down)
    data = storage_api.display_view(client)
    assert data["counts_unavailable"] and all(row["used"] is None for row in data["locations"])


def test_one_saved_snapshot(client, monkeypatch):
    storage.save(listing())
    sm = FakeSm(spools("Rack 1", "Rack 1"))
    calls = []
    read = storage.load

    def count_reads():
        calls.append(1)
        return read()

    monkeypatch.setattr(storage, "load", count_reads)
    assert used(storage_api.display_view(sm))["Rack 1"] == 2
    assert len(calls) == 1


def test_swap_with_shared_source_and_refusal(client, monkeypatch):
    storage.save(listing())
    storage.set_rename_plan({"renames": [["Rack 1", "Rack 2", False], ["Rack 2", "Rack 1", False]],
                             "spools": [[1, "Rack 1", "Rack 2"], [2, "Rack 2", "Rack 1"]]})
    sm = FakeSm(spools("Rack 2", "Rack 2", "Rack 2"))
    counts = compare(sm)
    assert (counts["Rack 1"], counts["Rack 2"]) == (1, 2)
    refusal = datastore_mode.DatastoreRefused("sealed_source", "/private/store")

    def denied(key):
        raise refusal

    monkeypatch.setattr(sm, "get", denied)
    with pytest.raises(datastore_mode.DatastoreRefused):
        storage_api.current_view(sm)
    data = storage_api.display_view(sm)
    assert data["counts_refusal"] == datastore_mode.refusal_fields(refusal)
    assert all(row["used"] is None for row in data["locations"])
