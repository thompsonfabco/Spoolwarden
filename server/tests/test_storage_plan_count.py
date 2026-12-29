"""Container capacity follows the location ID through a pending rename."""
import pytest

from spoolwarden import csv_io, event_sink, storage, storage_api as api
from test_s1_data_locations_csv import DownSm, HEAD
from test_storage_atomic import body, locations  # noqa: F401
from test_storage_plan_compat import Inventory


def setup_plan(positions, *, size=3, numbers=(3,)):
    saved = storage.load()
    saved.by_name("Box").count = size
    storage.save(saved)
    intent = {"renames": [["Box ", "Case ", True]],
              "spools": [[i, f"Box {n:02d}", f"Case {n:02d}"] for i, n in enumerate(numbers, 1)]}
    storage.set_rename_plan(intent)
    return Inventory(positions), intent, saved.by_name("Box").id


def shrink(sm, count):
    return csv_io.import_locations(HEAD + f"Box,containers,,{count},,any,,no,no,no\n", dry_run=False, sm=sm)


def finish(sm, ident, size, locations, moves):
    with event_sink.acting({"type":"user","id":"finisher"}):
        assert api.save(sm, body(sm))["saved"]
    final = storage.load()
    row = final.by_name("Case")
    assert not final.rename_pending and (row.id,row.count,row.prefix) == (ident,size,"Case ")
    assert sm.moves == moves
    ev, = locations.read()["events"]
    assert ev["kind"] == "location.renamed" and ev["actor"]["id"] == "finisher"


def test_csv_after_move(locations):
    sm, intent, ident = setup_plan(["Case 03"])
    original = storage._file().read_bytes()
    with pytest.raises(csv_io.CsvError) as refused:
        shrink(sm, 2)
    assert refused.value.status == 409
    assert storage._file().read_bytes() == original and storage.load().rename_plan == intent
    assert not locations.last_id() and not sm.moves
    finish(sm, ident, 3, locations, [])


def test_reopen_inconsistent_plan(locations):
    sm, intent, ident = setup_plan(["Case 03", "Box 01"],size=2,numbers=(3,1))
    original = storage._file().read_bytes()
    prior = sm.get("spool")
    with pytest.raises(api.StorageRefused) as refused:
        api.save(sm, body(sm))
    print("refused",refused.value.status,"moves",sm.moves,"plan",storage.load().rename_plan,"events",locations.last_id())
    assert refused.value.status == 409
    assert storage._file().read_bytes() == original and storage.load().rename_plan == intent
    assert not sm.moves and sm.get("spool") == prior and not locations.last_id()


def test_recorded_destination_must_match_the_exact_move(locations):
    sm = Inventory(["Box 01"])
    intent = {"renames":[["Box ", "Case ", True]], "spools":[[1,"Box 01","Case 03"]]}
    storage.set_rename_plan(intent)
    original = storage._file().read_bytes()
    with pytest.raises(csv_io.CsvError) as refused:
        shrink(None, 2)
    assert refused.value.status == 409
    with pytest.raises(api.StorageRefused) as stale:
        api.save(sm, body(sm))
    assert stale.value.status == 409
    assert storage._file().read_bytes() == original and not sm.moves and not locations.last_id()


@pytest.mark.parametrize("where", ["source","mixed","missing","no_client","offline","hundred","live_old","live_new"])
def test_floor_after_partial_rename(locations, where):
    high = 100 if where == "hundred" else 3
    numbers = (1,) if where.startswith("live_") else (high,1)
    positions = {
        "source": ["Box 03","Box 01"], "mixed": ["Case 03","Box 01"], "missing": [],
        "no_client": ["Case 03","Case 01"], "offline": ["Case 03","Case 01"],
        "hundred": ["Case 100","Box 01"], "live_old": ["Case 01","Box 03"],
        "live_new": ["Case 01","Case 03"],
    }[where]
    sm, intent, ident = setup_plan(positions, size=high, numbers=numbers)
    original = storage._file().read_bytes()
    client = None if where == "no_client" else DownSm() if where == "offline" else sm
    with pytest.raises(csv_io.CsvError) as refused:
        shrink(client, high-1)
    assert refused.value.status in (400,409)
    assert storage._file().read_bytes() == original and storage.load().rename_plan == intent
    assert not sm.moves and not locations.last_id()
    moves = [(f"spool/{sid}", new) for sid,old,new in intent["spools"]
             if sid <= len(positions) and positions[sid-1] == old]
    finish(sm, ident, high, locations, moves)


@pytest.mark.parametrize("size",[3,4])
def test_safe_shrink_and_unrelated_edit(locations, size):
    sm, intent, ident = setup_plan(["Case 03", "Box 01"], size=5,numbers=(3,1))
    assert shrink(sm,size)["change"] == 1
    csv_io.import_locations(HEAD + "Extra,bulk,8,,,any,,no,no,no\n",sm=sm,dry_run=False)
    merged = storage.load()
    assert merged.rename_plan == intent and merged.by_name("Box").count == size
    assert not sm.moves and not locations.last_id()
    finish(sm, ident, size, locations, [("spool/2","Case 01")])
    assert storage.load().by_name("Extra").id == merged.by_name("Extra").id


@pytest.mark.parametrize("last",["Box ", "Third "],ids=["swap","chain"])
@pytest.mark.parametrize("moved",[True,False])
def test_count_tracks_the_original_id_across_shared_prefixes(locations,last,moved):
    saved = storage.load()
    saved.by_name("Box").count = 5
    saved.locations.append(storage.Location("Case", storage.CONTAINERS, count=5, prefix="Case "))
    storage.save(saved)
    intent = {"renames":[["Box ","Case ",True],["Case ",last,True]],
              "spools":[[1,"Box 03","Case 03"],[2,"Case 01",last+"01"]]}
    storage.set_rename_plan(intent)
    sm = Inventory(["Case 03" if moved else "Box 03","Case 01"])
    assert csv_io.import_locations(HEAD + "Case,containers,,1,,any,,no,no,no\n",sm=sm,dry_run=False)["change"] == 1
    original = storage._file().read_bytes()
    with pytest.raises(csv_io.CsvError):
        shrink(sm,2)
    assert storage._file().read_bytes()==original and not sm.moves and not locations.last_id()
    assert shrink(sm,3)["change"] == 1
    with event_sink.acting({"type":"user","id":"finisher"}):
        assert api.save(sm,body(sm))["saved"]
    after = storage.load()
    assert not after.rename_pending
    assert after.by_name("Case").id == saved.by_name("Box").id and after.by_name("Case").count == 3
    assert after.by_name(last.rstrip()).id == saved.by_name("Case").id and after.by_name(last.rstrip()).count == 1
    assert sm.moves == ([] if moved else [("spool/1","Case 03")]) + [("spool/2",last+"01")]
    assert [(e["actor"]["id"],e["data"]["to"]) for e in locations.read()["events"]] == [
        ("finisher","Case "),("finisher",last)]


@pytest.mark.parametrize("last", ["Box", "Third"], ids=["swap","chain"])
@pytest.mark.parametrize("custom", [False,True])
def test_interrupted_display_rename(locations, monkeypatch, last, custom):
    saved = storage.load()
    saved.by_name("Box").prefix = "Shelf  " if custom else "Box "
    saved.locations.append(storage.Location("Case", storage.CONTAINERS, count=3, prefix="Case "))
    storage.save(saved)
    saved = storage.load()
    box, case = saved.by_name("Box"), saved.by_name("Case")
    sm = Inventory([box.prefix + "01","Case 02"])
    request = body(sm)
    for row in request["locations"]:
        if row["id"] == box.id:
            row["name"] = "Case"
        elif row["id"] == case.id:
            row["name"] = last

    def interrupt(*args, **kwargs):
        assert kwargs["finish_rename"]
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "save", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            api.save(sm, request)
    storage._cache = None
    pending = storage.load()
    assert pending.rename_plan["containers"] == {box.prefix:[box.id,"Case"], case.prefix:[case.id,last]}
    moves = [("spool/1", "Case 01"), ("spool/2", last+" 02")]
    assert sm.moves == moves and not locations.last_id()
    with event_sink.acting({"type":"user","id":"finisher"}):
        assert api.save(sm, body(sm))["saved"]
    storage._cache = None
    final = storage.load()
    assert not final.rename_pending and sm.moves == moves and locations.last_id() == 2
    assert final.by_name("Case").id == box.id and final.by_name(last).id == case.id
    assert final.by_name("Case").prefix == "Case " and final.by_name(last).prefix == last+" "


@pytest.mark.parametrize("bad", ["foreign","missing_name","missing_id","blank","collision"])
def test_bad_container_intent_preserves_disk(locations, bad):
    import xml.etree.ElementTree as ET

    sm, _, ident = setup_plan(["Box 03"])
    root = ET.fromstring(storage._file().read_text())
    item = root.find("rename/item")
    if bad != "missing_id":
        item.set("location-id", "loc-999" if bad == "foreign" else ident)
    if bad != "missing_name":
        item.set("display-name", {"blank":" ","collision":"Rack"}.get(bad, "Box"))
    original = ET.tostring(root)
    storage._file().write_bytes(original)
    storage._cache = None
    with pytest.raises((storage.StorageError,api.StorageRefused)):
        api.save(sm, {"locations":[]})
    assert storage._file().read_bytes() == original and not sm.moves and not locations.last_id()
