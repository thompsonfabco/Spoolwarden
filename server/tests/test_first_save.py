"""Validate the recoverable projection before committing the first rename plan."""
import pytest
from spoolwarden import csv_io, event_sink, storage, storage_api as api
from test_s1_data_locations_csv import HEAD
from test_storage_atomic import body, locations  # noqa: F401
from test_storage_plan_compat import Inventory


def request_change(sm, csv, count):
    if csv:
        return csv_io.import_locations(HEAD + f"Box,containers,,{count},Case ,any,,no,no,no\n",
                                       sm=sm, dry_run=False)
    request = body(sm)
    request["locations"][1].update(name="Case", count=count)
    return api.save(sm, request)


@pytest.mark.parametrize("csv", [False, True], ids=["api", "csv"])
def test_destination_full(locations, csv):
    sm = Inventory(["Box 01", "Case 04"])
    original = storage._file().read_bytes()
    prior = sm.get("spool")
    with event_sink.acting({"type":"user","id":"operator"}):
        with pytest.raises((csv_io.CsvError, api.StorageRefused)) as refused:
            request_change(sm, csv, 3)
    storage._cache = None
    print("status", refused.value.status, "plan", storage.load().rename_plan,
          "moves", sm.moves, "events", locations.last_id())
    assert refused.value.status == 409
    assert storage._file().read_bytes() == original and not storage.load().rename_pending
    assert not sm.moves and sm.get("spool") == prior and not locations.last_id()


@pytest.mark.parametrize("csv",[True,False])
@pytest.mark.parametrize("source,initial_count,count", [(True,4,4),(True,3,4),(False,3,3),(False,3,4)])
def test_occupied_destination(locations, csv, source, initial_count, count):
    if initial_count == 4:
        # The existing-capacity case starts high enough without an increase in this request.
        original = storage.load()
        original.by_name("Box").count = 4
        storage.save(original)
    sm = Inventory((["Box 01"] if source else []) + ["Case 04","Unrelated 80"])
    initial = storage._file().read_bytes()
    if count == 3:
        with pytest.raises((api.StorageRefused, csv_io.CsvError)) as err:
            request_change(sm,csv,count)
        assert err.value.status == 409 and storage._file().read_bytes() == initial
        assert not sm.moves and not locations.last_id()
        return
    with event_sink.acting({"type":"user","id":"operator"}):
        request_change(sm,csv,count)
    storage._cache = None
    saved = storage.load()
    row = saved.by_name("Box" if csv else "Case")
    assert (row.id,row.prefix,row.count) == ("loc-2","Case ",4)
    assert not saved.rename_pending and locations.last_id() == 1
    assert sm.moves == ([("spool/1","Case 01")] if source else [])
    assert [r["location"] for r in sm.spools][-2:] == ["Case 04","Unrelated 80"]


@pytest.mark.parametrize("csv",[True, False])
@pytest.mark.parametrize("stop",["before","after","resume"])
def test_interrupted_increase(locations,monkeypatch,csv,stop):
    sm = Inventory(["Box 01","Case 04"])
    stale = body(sm)
    real = sm.patch

    def fail(*args):
        if stop == "after":
            real(*args)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(sm,"patch",fail)
        with pytest.raises(RuntimeError,match="interrupted"):
            request_change(sm,csv,4)
    storage._cache = None
    pending = storage.load()
    assert pending.by_name("Box").count == 3 and pending.rename_pending
    before = storage._file().read_bytes()
    draft = body(sm)
    assert draft["locations"][1]["count"] == 4
    with pytest.raises(api.StorageRefused) as refusal:
        api.save(sm,stale)
    assert refusal.value.status == 409 and storage._file().read_bytes() == before
    if stop == "resume":
        with monkeypatch.context() as patch:
            def fail_resume(*args, **kwargs):
                assert kwargs["finish_rename"]
                raise RuntimeError("before replace")
            patch.setattr(storage, "save", fail_resume)
            with pytest.raises(RuntimeError,match="before replace"):
                api.save(sm,draft)
        assert storage._file().read_bytes() == before
    assert not locations.last_id()
    other = storage.load()
    other.by_name("Rack").limit = 9
    storage.save(other)
    assert storage.load().rename_plan == pending.rename_plan
    with event_sink.acting({"type":"user","id":"finisher"}):
        assert api.save(sm,body(sm))["saved"]
    storage._cache = None
    final = storage.load()
    row = final.by_name("Box" if csv else "Case")
    assert (row.id,row.prefix,row.count) == ("loc-2","Case ",4)
    assert not final.rename_pending and final.by_name("Rack").limit == 9
    assert sm.moves == [("spool/1","Case 01")] and sm.spools[1]["location"] == "Case 04"
    event, = locations.read()["events"]
    assert event["kind"] == "location.renamed" and event["actor"]["id"] == "finisher"


@pytest.mark.parametrize("n", [3,4])
def test_job_admission(locations, n):
    sm = Inventory(["Box 01"]*21 + ["Case 04"])
    original = storage._file().read_bytes()
    with event_sink.acting({"type":"user","id":"job"}):
        assert not request_change(sm, False, n)["saved"]
    assert api._lock.acquire(timeout=15)
    api._lock.release()
    storage._cache = None
    if n == 3:
        assert api.job_state()["state"] == "failed"
        assert storage._file().read_bytes() == original
        assert not sm.moves and not locations.last_id()
    else:
        assert api.job_state()["state"] == "done"
        assert storage.load().by_name("Case").count == 4
        assert len(sm.moves) == 21 and locations.last_id() == 1
    assert sm.spools[-1]["location"] == "Case 04"


@pytest.mark.parametrize("stage", ["admission", "before_move", "publication"])
def test_later_conflict_keeps_intent(locations, monkeypatch, stage):
    sm = Inventory(["Box 01"])
    original = storage._file().read_bytes()
    if stage == "admission":
        # The projected move set and the proposed list can disagree even with a matching source.
        from spoolwarden import inventory
        before = storage.load()
        after = storage.copy_of(before)
        after.by_name("Box").prefix = "Elsewhere "
        with pytest.raises(storage.StorageChanged):
            inventory.rename_locations(sm,[storage.Rename("Box ","Case ",True)],publication=(before,after))
        assert storage._file().read_bytes() == original and not sm.moves and not locations.last_id()
        return
    if stage == "before_move":
        real = storage.set_rename_plan
        def changed(*args, **kwargs):
            real(*args, **kwargs)
            sm.spools.append({"id":2,"location":"Case 04"})
        monkeypatch.setattr(storage,"set_rename_plan",changed)
    else:
        patch = sm.patch
        def changed(*args):
            patch(*args)
            sm.spools.append({"id":2,"location":"Case 04"})
        sm.patch = changed
    with pytest.raises(api.StorageRefused) as refusal:
        request_change(sm,False,3)
    assert refusal.value.status == 409
    storage._cache = None
    saved = storage.load()
    assert saved.rename_pending and saved.by_name("Box").count == 3
    assert not locations.last_id() and sm.spools[-1]["location"] == "Case 04"
    assert sm.moves == ([] if stage == "before_move" else [("spool/1","Case 01")])


@pytest.mark.parametrize("raw", ["0", "1000", "-4", "4.1", "False", ""])
def test_bad_count_keeps_intent(locations,raw):
    import xml.etree.ElementTree as ET

    sm = Inventory(["Box 01","Case 04"])
    def fail(*args):
        raise RuntimeError("before move")
    sm.patch = fail
    with pytest.raises(RuntimeError,match="before move"):
        request_change(sm,False,4)
    root = ET.fromstring(storage._file().read_bytes())
    item = root.find("rename/item")
    assert item.get("target-count") == "4"
    item.set("target-count", raw)
    original = ET.tostring(root)
    storage._file().write_bytes(original)
    storage._cache = None
    with pytest.raises(storage.Unreadable):
        api.save(sm,{"locations":[]})
    assert storage._file().read_bytes() == original
    assert not locations.last_id() and not sm.moves


def test_larger_concurrent_count_survives(locations, monkeypatch):
    sm = Inventory(["Box 01","Case 04"])
    def fail(*args):
        raise RuntimeError("before move")
    with monkeypatch.context() as patch:
        patch.setattr(sm,"patch",fail)
        with pytest.raises(RuntimeError,match="before move"):
            request_change(sm,False,4)
    stale = body(sm)
    other = storage.load()
    other.by_name("Box").count = 6
    storage.save(other)
    with pytest.raises(api.StorageRefused) as refused:
        api.save(sm,stale)
    assert refused.value.status == 409
    assert storage.load().rename_pending and not sm.moves and not locations.last_id()
    assert body(sm)["locations"][1]["count"] == 6
    assert api.save(sm,body(sm))["saved"]
    assert storage.load().by_name("Case").count == 6 and len(sm.moves) == 1
