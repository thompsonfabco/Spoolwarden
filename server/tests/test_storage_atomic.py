"""Probe two interruptions with the actual location scheduler and XML store."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import pytest
from spoolwarden import config, event_sink, csv_io, datastore_mode, events, inventory, storage, storage_api as api


def path(name):
    return config.paths().state / name


def plan(n):
    return {"renames":[["Rack", "Annex", False]],
            "spools":[[i, "Rack", "Annex"] for i in range(1, n+1)]}


class Synthetic:
    def __init__(self, n, fault=None):
        self.n, self.fault = n, fault

    def get(self, key):
        assert key == "spool"
        return json.loads(path("rows.json").read_bytes())

    def patch(self, key, body):
        sid = int(key.split("/")[1])
        rows = self.get("spool")
        assert body == {"location":"Annex"} and rows[sid-1]["id"] == sid
        rows[sid-1].update(body)
        path("rows.json").write_text(json.dumps(rows))
        with path("moves").open("a") as moves:
            moves.write(str(sid)+"\n")
        if self.fault and sid == self.n:
            assert inventory.pending_rename() == plan(self.n)
            path("last.json").write_text(json.dumps(inventory.pending_rename()))
            if self.fault == "move":
                stop("move")
        return rows[sid-1]


def stop(where):
    path("barrier.json").write_text(json.dumps([where, threading.current_thread().name,
                                              os.getpid(), inventory.pending_rename()]))
    os._exit(77)


def body(sm):
    base = api.current_view(sm)["locations"]
    return {"locations":copy.deepcopy(base), "base_locations":base}


def interrupt(n, where):
    assert datastore_mode.read_mode().mode == datastore_mode.HOME
    sm = Synthetic(n, where)
    request = body(sm)
    request["locations"][1]["name"] = "Annex"
    def stop_at_save(candidate, *args, **kwargs):
        assert where in ("save", "resume") and candidate.locations[1].name == "Annex"
        stop(where)
    storage.save = stop_at_save
    response = api.save(sm, request)
    assert not response["saved"] and response["job"]["steps"] == 2
    assert api._lock.acquire(timeout=12)
    raise AssertionError(api.job_state())


def journal():
    store = events.EventStore()
    return [(row["id"],row["kind"],row["data"]) for row in
            [store.get(i) for i in range(1,store.last_id()+1)]]


@pytest.mark.parametrize("where", ["move", "save"])
@pytest.mark.parametrize("background", [False, True], ids=["foreground","job"])
@pytest.mark.parametrize("stale", [False, True], ids=["matching","stale"])
def test_resume(tmp_path, monkeypatch, where, background, stale):
    for key in ("etc","state","opt"):
        folder = tmp_path/key
        folder.mkdir(exist_ok=True)
        for prefix in ("FK_", "SPOOLWARDEN_"):
            monkeypatch.setenv(prefix+key.upper(), str(folder))
    config.save({"modules":{"enterprise":False}})
    assert datastore_mode.read_mode().mode == datastore_mode.HOME
    assert storage._file() == tmp_path/"state"/"storage.xml"
    L = storage.Location
    storage.save(storage.Storage([L("Sealed stock", sealed=True), L("Rack", limit=60),
                                  L("Peer", limit=10), L("Overflow",overflow=True,default_overflow=True)]))
    ids = [loc.id for loc in storage.load().locations]
    n = inventory.RENAME_BATCH+1 if background else 2
    sm = Synthetic(n)
    path("rows.json").write_text(json.dumps([{"id":i,"location":"Rack"} for i in range(1,n+1)]))
    proc = subprocess.run([sys.executable,"-c",
        "import sys,runpy; runpy.run_path(sys.argv[1])['interrupt'](int(sys.argv[2]),sys.argv[3])",
        str(Path(__file__).resolve()), str(n), where], timeout=25)
    assert proc.returncode == 77
    barrier, thread, pid, recorded = json.loads(path("barrier.json").read_bytes())
    assert barrier == where and pid != os.getpid()
    assert thread == ("storage-rename" if background else "MainThread")
    assert json.loads(path("last.json").read_bytes()) == plan(n)
    assert recorded == inventory.pending_rename()
    assert [int(x) for x in path("moves").read_text().splitlines()] == list(range(1,n+1))
    if not stale:
        # A second process stops inside _finish_recorded after all moves already persisted.
        again = subprocess.run([sys.executable, "-c",
            "import sys,runpy; runpy.run_path(sys.argv[1])['interrupt'](int(sys.argv[2]),'resume')",
            str(Path(__file__).resolve()), str(n)], timeout=25)
        assert again.returncode == 77
        resumed, name, _, durable = json.loads(path("barrier.json").read_bytes())
        assert (resumed, name, durable) == ("resume", "MainThread", plan(n))
        assert inventory.pending_rename() == recorded == durable
    rows = sm.get("spool")
    assert rows == [{"id":i,"location":"Annex"} for i in range(1,n+1)]
    rows[0]["location"] = "Peer"
    path("rows.json").write_text(json.dumps(rows))
    before = storage.load()
    assert before.locations[1].name == "Rack"
    prior = body(sm)
    before.locations[2].limit = 17
    storage.save(before)
    assert inventory.pending_rename() == recorded
    request = prior if stale else body(sm)
    request["locations"][1]["limit"] = 70
    xml = storage._file().read_bytes()
    events_before = journal()
    calls = []
    finish = api._finish_recorded
    def observe(client, step, *args, **kw):
        calls.append(inventory.pending_rename())
        return finish(client, step, *args, **kw)
    monkeypatch.setattr(api, "_finish_recorded", observe)
    if stale:
        with pytest.raises(api.StorageRefused) as exc:
            api.save(sm, request)
        assert exc.value.status == 409 and exc.value.errors[0]["field"] == "base_locations"
        assert storage._file().read_bytes() == xml and journal() == events_before and not calls
        outcome = 409
    else:
        result = api.save(sm, request)
        assert result["saved"] is True
        outcome = ("saved", result["updated"])
    current = storage.load()
    print("BOUNDARY", where, thread, pid, "moves", n, "retained plan", recorded == plan(n),
          "projected", request["base_locations"][1]["name"], "events before", events_before,
          "response",outcome,"finish calls",len(calls),"list",[(r.id,r.name,r.limit) for r in current.locations],
          "pending",current.rename_pending,"events after",journal())
    assert [r.id for r in current.locations] == ids and current.locations[2].limit == 17
    assert current.locations[1].limit == (60 if stale else 70)
    assert [int(x) for x in path("moves").read_text().splitlines()] == list(range(1,n+1))
    assert sm.get("spool") == rows
    if stale:
        assert current.locations[1].name == "Rack" and current.rename_plan == recorded
    else:
        assert current.rename_plan is None and current.locations[1].name == "Annex"
        assert calls == [plan(n)]
    assert recorded == plan(n), "Moved spools require a durable pending plan until the name is saved"


@pytest.fixture
def locations(tmp_path, monkeypatch):
    from test_s1_data_locations_csv import _saved

    for key in ("etc", "state", "opt"):
        folder = tmp_path / key
        folder.mkdir(exist_ok=True)
        monkeypatch.setenv("FK_" + key.upper(), str(folder))
    monkeypatch.setattr(api, "_job", None)
    _saved()
    log = events.EventStore(tmp_path / "state" / "events")
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink(log))
    return log


@pytest.mark.parametrize("n", [2, 21])
def test_event_after_publication(locations, monkeypatch, n):
    from test_s1_data_locations_csv import FakeSm

    sm = FakeSm(["Rack"] * n)
    req = body(sm)
    req["locations"][0].update(name="Annex", limit=40)
    seen = []
    write = locations.write
    def observe(kind, *args, **kw):
        if kind == "location.renamed":
            disk = storage.load()
            seen.append((disk.locations[0].name, disk.rename_plan))
        return write(kind, *args, **kw)
    monkeypatch.setattr(locations, "write", observe)
    with event_sink.acting({"type":"user","id":"operator"}):
        result = api.save(sm, req)
    if n > inventory.RENAME_BATCH:
        assert not result["saved"] and api._lock.acquire(timeout=10)
        api._lock.release()
        assert api.job_state()["state"] == "done"
    assert seen == [("Annex", None)]
    event, = locations.read()["events"]
    assert event["actor"]["id"] == "operator"
    assert event["data"]["spools"] == str(n)


@pytest.mark.parametrize("csv", [True, False])
def test_replace_failure_keeps_exact_intent_until_resume(locations, monkeypatch, csv):
    from test_s1_data_locations_csv import FakeSm, HEAD

    sm = FakeSm(["Box 01"] if csv else ["Rack"])
    req = body(sm)
    req["locations"][0]["name"] = "Annex"
    real = os.replace
    attempts = []
    def fail(src, dst, *args, **kw):
        if dst == storage._file():
            incoming = storage.from_xml(Path(src).read_text())
            if not incoming.rename_pending:
                attempts.append(storage.load().rename_plan)
                raise OSError("before replacement")
        return real(src, dst, *args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(storage.StorageError):
            if csv:
                csv_io.import_locations(HEAD + "Box,containers,,3,Case ,any,,no,no,no\n", sm=sm, dry_run=False)
            else:
                api.save(sm, req)
    old, new = ("Box ", "Case ") if csv else ("Rack", "Annex")
    expected = {"renames":[[old,new,csv]],"spools":[[1,old+"01",new+"01"]] if csv else [[1,old,new]]}
    if csv:
        expected["containers"] = {old: ["loc-2", "Box"]}
    assert attempts == [expected] and inventory.pending_rename() == expected
    assert not locations.last_id() and not list(storage._file().parent.glob("storage.xml.*.tmp"))
    assert sm.spools[0]["location"] == expected["spools"][0][2]
    sm.patch = lambda *args: pytest.fail("already moved")
    with event_sink.acting({"type":"user","id":"operator"}):
        assert api.save(sm, body(sm))["saved"]
    final = storage.load()
    assert not final.rename_pending
    assert (final.locations[1].prefix if csv else final.locations[0].name) == new
    if csv:
        assert (final.locations[1].id, final.locations[1].name) == ("loc-2", "Box")
    event, = locations.read()["events"]
    assert event["kind"] == "location.renamed" and event["actor"]["id"] == "operator"


@pytest.mark.parametrize("change", ["foreign", "edited", "unreadable", "missing"])
def test_changed_storage_cannot_be_finalized(locations, monkeypatch, change):
    from test_s1_data_locations_csv import FakeSm

    sm = FakeSm(["Rack"])
    req = body(sm)
    req["locations"][0]["name"] = "Annex"
    patch = sm.patch
    retained = []
    def intervene(key, data):
        patch(key, data)
        disk = storage.load()
        assert disk.rename_pending
        if change == "edited":
            disk.locations[0].limit = 83
            storage.save(disk)
        elif change == "foreign":
            disk.rename_plan["spools"][0][0] = 97
            storage._file().write_text(storage.to_xml(disk))
        elif change == "missing":
            storage._file().unlink()
        else:
            storage._file().write_text("<storage")
        retained.append(storage._file().read_bytes() if storage._file().exists() else None)
    sm.patch = intervene
    with pytest.raises((api.StorageRefused, storage.Unreadable)) as caught:
        api.save(sm, req)
    if change != "unreadable":
        assert caught.value.status == 409
    assert retained == [storage._file().read_bytes() if storage._file().exists() else None]
    assert not locations.last_id()


@pytest.mark.parametrize("row", ["Rack,bulk,12,,,any,,no,no,no", "Extra,bulk,8,,,any,,no,no,no"])
@pytest.mark.parametrize("change", ["renamed", "pending", "unreadable", "edited"])
def test_csv_list_merge_rechecks_loaded_list(locations, row, change):
    from test_s1_data_locations_csv import FakeSm, HEAD

    sm = FakeSm(["Rack"])
    real_get = sm.get
    boundary = []
    def interleave(key):
        sm.get = real_get
        assert storage.load().locations[0].name == "Rack"
        if change == "renamed":
            request = body(sm)
            request["locations"][0]["name"] = "Annex"
            with event_sink.acting({"type": "user", "id": "winner"}):
                assert api.save(sm, request)["saved"]
        elif change == "pending":
            storage.set_rename_plan(plan(1))
        elif change == "edited":
            other = storage.load()
            other.by_name("Rack").limit = 31
            storage.save(other)
        else:
            storage._file().write_text("<storage")
        boundary.append(storage._file().read_bytes())
        return real_get(key)

    sm.get = interleave
    with pytest.raises(csv_io.CsvError) as caught:
        csv_io.import_locations(HEAD + row + "\n", dry_run=False, sm=sm)
    assert caught.value.status == 409 and caught.value.code == "storage_changed"
    assert boundary == [storage._file().read_bytes()]
    assert not storage._file().with_name("storage.xml.unreadable").exists()
    if change == "unreadable":
        with pytest.raises(storage.Unreadable):
            storage.load()
        return
    current = storage.load()
    if change == "edited":
        assert current.by_name("Rack").limit == 31 and not current.by_name("Extra")
        assert not current.rename_pending and not locations.last_id()
        return
    assert not current.by_name("Extra") and current.locations[0].limit == 4
    if change == "renamed":
        assert current.locations[0].name == "Annex" and current.rename_plan is None
        assert sm.spools == [{"id": 1, "location": "Annex"}]
        event, = locations.read()["events"]
        assert event["kind"] == "location.renamed" and event["actor"]["id"] == "winner"
    else:
        assert current.locations[0].name == "Rack" and current.rename_plan == plan(1)
        assert sm.spools == [{"id": 1, "location": "Rack"}] and not locations.last_id()


def test_csv_ordinary_merge_preserves_matching_pending_intent(locations):
    from test_s1_data_locations_csv import FakeSm, HEAD

    sm = FakeSm(["Rack"])
    storage.set_rename_plan(plan(1))
    rows = HEAD + "Rack,bulk,12,,,any,,no,no,no\nExtra,bulk,8,,,any,,no,no,no\n"
    original = storage._file().read_bytes()
    assert csv_io.import_locations(rows, dry_run=True, sm=sm)["dry"]
    assert storage._file().read_bytes() == original
    result = csv_io.import_locations(rows, dry_run=False, sm=sm)
    assert result["add"] == result["change"] == 1
    after = storage.load()
    assert after.rename_plan == plan(1)
    assert after.by_name("Rack").limit == 12 and after.by_name("Extra").limit == 8
    assert sm.spools == [{"id": 1, "location": "Rack"}] and not locations.last_id()
    assert api.save(sm, body(sm))["saved"]
    final = storage.load()
    assert final.rename_plan is None and final.by_name("Annex").limit == 12
    assert final.by_name("Extra").id == after.by_name("Extra").id
    assert sm.spools == [{"id": 1, "location": "Annex"}]


def test_csv_merge_never_replaces_unreadable_input(locations):
    from test_s1_data_locations_csv import HEAD

    storage._file().write_bytes(b"<storage")
    with pytest.raises(csv_io.CsvError) as caught:
        csv_io.import_locations(HEAD + "Extra,bulk,8,,,any,,no,no,no\n", dry_run=False)
    assert caught.value.status == 409
    assert storage._file().read_bytes() == b"<storage"


def test_csv_list_only_stale_snapshot_and_store_refusal(locations, monkeypatch):
    from test_s1_data_locations_csv import HEAD

    old = storage.load()
    updated = storage.load()
    updated.by_name("Rack").limit = 19
    storage.save(updated)
    original = storage._file().read_bytes()
    rows = HEAD + "Extra,bulk,8,,,any,,no,no,no\n"
    with pytest.raises(csv_io.CsvError) as conflict:
        csv_io.import_locations(rows, dry_run=False, before=old)
    assert conflict.value.status == 409
    refuse = datastore_mode.DatastoreRefused("sealed_source")
    def block(*args, **kwargs):
        raise refuse
    monkeypatch.setattr(datastore_mode, "guard_store", block)
    with pytest.raises(datastore_mode.DatastoreRefused) as caught:
        csv_io.import_locations(rows, dry_run=False, before=updated)
    assert caught.value is refuse and storage._file().read_bytes() == original
