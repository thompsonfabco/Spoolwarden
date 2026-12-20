"""CSV merges must keep every recorded move finishable on the original location."""
import pytest

from spoolwarden import csv_io, event_sink, storage, storage_api as api
from test_s1_data_locations_csv import FakeSm, HEAD
from test_storage_atomic import body, locations, plan  # noqa: F401


class Inventory(FakeSm):
    def __init__(self, places):
        super().__init__(places)
        self.moves = []

    def patch(self, path, values):
        self.moves.append((path, values["location"]))
        super().patch(path, values)


@pytest.mark.parametrize("case", ["Annex", "annex", "type", "prefix"])
def test_conflicting_merge(locations, case):
    prefix = case == "prefix"
    original = storage.load()
    old, new = ("Box ", "Case ") if prefix else ("Rack", "Annex")
    source, target = ("Box 01", "Case 01") if prefix else (old, new)
    intent = {"renames": [[old, new, prefix]], "spools": [[1, source, target]]}
    sm = Inventory([target if case == "type" else source])
    storage.set_rename_plan(intent)
    initial = storage._file().read_bytes()
    rows = HEAD + ("Rack,containers,,3,New ,any,,no,no,no\n" if case == "type" else
                   f"{target if prefix else case},bulk,8,,,any,,no,no,no\n")
    prior = sm.get("spool")
    with pytest.raises(csv_io.CsvError) as refused:
        csv_io.import_locations(rows, sm=sm, dry_run=False)
    assert refused.value.status == 409
    assert storage._file().read_bytes() == initial
    assert storage.load().rename_plan == intent
    assert sm.get("spool") == prior and not sm.moves and not locations.last_id()

    with event_sink.acting({"type": "user", "id": "finisher"}):
        assert api.save(sm, body(sm))["saved"]
    reopened = storage.load()
    assert reopened.rename_plan is None
    assert [x.id for x in reopened.locations] == [x.id for x in original.locations]
    assert reopened.by_name(new.rstrip()).id == original.by_name(old.rstrip()).id
    if prefix:
        assert reopened.by_name("Case").container_prefix() == "Case "
    assert sm.moves == ([] if case == "type" else [("spool/1", target)])
    assert sm.spools == [{"id": 1, "location": target}]
    event, = locations.read()["events"]
    assert event["kind"] == "location.renamed" and event["actor"]["id"] == "finisher"
    assert event["data"] == {"from": old, "to": new, "spools": "1"}


@pytest.mark.parametrize("last", ["Rack", "New place"], ids=["swap", "chain"])
def test_matching_merge_preserves_simultaneous_moves(locations, last):
    original = storage.load()
    original.locations.append(storage.Location("Peer", limit=9))
    storage.save(original)
    sm = Inventory(["Rack", "Peer"])
    intent = {"renames": [["Rack", "Peer", False], ["Peer", last, False]],
              "spools": [[1, "Rack", "Peer"], [2, "Peer", last]]}
    storage.set_rename_plan(intent)
    result = csv_io.import_locations(HEAD + "Extra,bulk,15,,,any,,no,no,no\nRack,bulk,12,,,any,,no,no,no\n",
                                     dry_run=False, sm=sm)
    assert result["add"] == result["change"] == 1
    merged = storage.load()
    assert merged.rename_plan == intent and not sm.moves and not locations.last_id()
    assert merged.by_name("Rack").limit == 12
    with event_sink.acting({"type":"user","id":"finisher"}):
        assert api.save(sm, body(sm))["saved"]
    after = storage.load()
    assert after.rename_plan is None
    assert after.by_name("Extra").id == merged.by_name("Extra").id
    assert after.by_name("Peer").id == original.by_name("Rack").id and after.by_name("Peer").limit == 12
    assert after.by_name(last).id == original.by_name("Peer").id
    assert sm.moves == [("spool/1", "Peer"), ("spool/2", last)]
    assert [(e["actor"]["id"],e["data"]["from"],e["data"]["to"]) for e in locations.read()["events"]] == [
        ("finisher","Rack","Peer"), ("finisher","Peer",last)]


def test_grandfathered_container_clash_survives(locations):
    saved = storage.load()
    saved.locations.append(storage.Location("Box 01"))
    storage.save(saved,before=saved)
    storage.set_rename_plan(plan(1))
    sm = Inventory(["Rack"])
    csv_io.import_locations(HEAD + "Extra,bulk,8,,,any,,no,no,no\n", dry_run=False, sm=sm)
    merged = storage.load()
    assert merged.rename_plan == plan(1) and not sm.moves
    assert api.save(sm, body(sm))["saved"]
    final = storage.load()
    assert final.by_name("Box 01").id == saved.by_name("Box 01").id
    assert final.by_name("Annex").id == saved.by_name("Rack").id
    assert not final.rename_pending and sm.moves == [("spool/1","Annex")]


@pytest.mark.parametrize("change", ["identity", "prefix"])
def test_matching_names_do_not_authorize_another_source_row(locations, change):
    before = storage.load()
    if change == "prefix":
        intent = {"renames":[["Box ", "Dry ", True]], "spools":[[1, "Box 01", "Dry 01"]]}
    else:
        intent = plan(1)
    storage.set_rename_plan(intent)
    before = storage.load()
    original = storage._file().read_bytes()
    edit = storage.copy_of(before)
    if change == "identity":
        a, b = edit.by_name("Rack"), edit.by_name("Box")
        a.id, b.id = b.id, a.id
    else:
        edit.by_name("Box").prefix = "Other "
    with pytest.raises(storage.StorageChanged):
        storage.save(edit, before=before, expected=before)
    assert storage._file().read_bytes() == original and not locations.last_id()
