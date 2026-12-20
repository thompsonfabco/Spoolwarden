"""Preview and job feedback for storage changes with numbered destinations."""
import pytest

from spoolwarden import storage, storage_api as api
from test_storage_atomic import body, locations  # noqa: F401
from test_storage_plan_compat import Inventory


def draft(sm, count=3):
    request = body(sm)
    request["locations"][1].update(name="Case", count=count)
    return request


def wait_job():
    assert api._lock.acquire(timeout=10)
    api._lock.release()
    return api.job_state()


def test_preview_reports_the_independent_destination(locations):
    sm = Inventory(["Box 01", "Case 04"])
    original = storage._file().read_bytes()
    reply = api.preview(sm, draft(sm))
    print("preview",reply["ok"],reply["errors"])
    assert storage._file().read_bytes() == original and not sm.moves and not locations.last_id()
    assert reply["dry_run"] and not reply["ok"]
    error, = reply["errors"]
    assert (error["row"], error["field"], error["id"]) == (1,"count","loc-2")
    assert error["error"] == api.say("storage_error_container_in_use", name="Case 04", least=4)
    assert error["fix"] == api.say("storage_fix_containers_in_use", count=3, least=4)


def test_job_without_a_plan_does_not_offer_resume(locations):
    sm = Inventory(["Box 01"]*21 + ["Case 04"])
    original = storage._file().read_bytes()
    assert api.save(sm, draft(sm))["saved"] is False
    result = wait_job()
    print("job",result)
    assert result["state"] == "failed" and storage._file().read_bytes() == original
    assert not storage.load().rename_pending and not sm.moves and not locations.last_id()
    assert api.say("storage_error_rename_unfinished") not in result["error"]
    assert api.say("storage_nothing_saved") in result["error"]
    assert api.say("storage_fix_containers_in_use", count=3, least=4) in result["error"]


@pytest.mark.parametrize("last",["Box","Third"])
def test_outgoing_spools_do_not_block_incoming_prefix(locations,last):
    saved = storage.load()
    saved.locations.append(storage.Location("Case",storage.CONTAINERS,count=7,prefix="Case "))
    storage.save(saved)
    sm = Inventory(["Box 01","Case 07"])
    request = draft(sm)
    request["locations"][-1]["name"] = last
    assert api.preview(sm,request)["ok"]
    assert not sm.moves and not storage.load().rename_pending
    assert api.save(sm,request)["saved"]
    assert sm.moves == [("spool/1","Case 01"),("spool/2",last+" 07")]


@pytest.mark.parametrize("n",[0,1,21])
def test_preview_cannot_reserve_a_destination(locations,n):
    sm = Inventory(["Box 01"]*n)
    request = draft(sm)
    original = storage._file().read_bytes()
    assert api.preview(sm,request)["ok"]
    sm.spools.append({"id":n+1,"location":"Case 04"})
    if n > 20:
        assert not api.save(sm,request)["saved"]
        assert api.say("storage_nothing_saved") in wait_job()["error"]
    else:
        with pytest.raises(api.StorageRefused) as exc:
            api.save(sm,request)
        assert exc.value.status == 409
    assert not sm.moves and not locations.last_id() and storage._file().read_bytes() == original
    assert not api.preview(sm,request)["ok"]
    larger = draft(sm,4)
    assert api.preview(sm,larger)["ok"]
    result = api.save(sm,larger)
    if n > 20:
        assert not result["saved"]
        state = wait_job()
        assert state["state"] == "done" and state["error"] is None
    else:
        assert result["saved"]
    assert storage.load().by_name("Case").count == 4 and len(sm.moves)==n


@pytest.mark.parametrize("pending", [False,True])
def test_preview_pending_count_and_conflict(locations,pending):
    sm = Inventory(["Box 01","Case 04"])
    if pending:
        storage.set_rename_plan({"renames":[["Box ","Case ",True]],"spools":[[1,"Box 01","Case 01"]],
                                 "containers":{"Box ":["loc-2","Case"]},"counts":{"Box ":4}})
    else:
        storage.set_rename_plan({"renames":[["Box ","Case ",True]],"spools":[[1,"Box 01","Case 01"]]})
    before = storage._file().read_bytes()
    request = body(sm)
    response = api.preview(sm,request)
    assert response["ok"] == pending
    assert response["locations"][1]["count"] == (4 if pending else 3)
    assert storage._file().read_bytes()==before and not sm.moves
    if pending:
        assert api.save(sm,request)["saved"]
        assert storage.load().by_name("Case").count == 4
    else:
        with pytest.raises(api.StorageRefused) as exc:
            api.save(sm,request)
        assert exc.value.status==409 and storage._file().read_bytes()==before


@pytest.mark.parametrize("stage",["before","during","after"])
def test_job_conflict_advice_tracks_real_progress(locations,monkeypatch,stage):
    sm = Inventory(["Box 01"]*21)
    original = storage.set_rename_plan
    if stage == "after":
        original({"renames":[["Box ","Case ",True]],
                  "spools":[[i,"Box 01","Case 01"] for i in range(1,22)]})
        request = body(sm)
        request["locations"][0]["limit"] = 9
        write = api._write
        def stale(*args):
            peer = storage.load()
            peer.by_name("Rack").limit = 17
            storage.save(peer)
            return write(*args)
        monkeypatch.setattr(api,"_write",stale)
    else:
        request = draft(sm)
        def stale(*args,**kwargs):
            if stage == "during":
                original(*args,**kwargs)
            peer = storage.load()
            peer.by_name("Rack").limit = 17
            storage.save(peer)
            if stage == "before":
                original(*args,**kwargs)
        monkeypatch.setattr(storage,"set_rename_plan",stale)
    assert api.save(sm,request)["saved"] is False
    result = wait_job()
    assert result["state"] == "failed"
    saved = storage.load()
    assert saved.by_name("Rack").limit == 17
    assert saved.rename_pending == (stage=="during")
    assert len(sm.moves) == (21 if stage=="after" else 0)
    if stage=="during":
        assert result["error"] == api.UNFINISHED
    else:
        assert api.say("storage_error_rename_unfinished") not in result["error"]
        assert api.say("storage_nothing_more_saved" if stage=="after" else "storage_nothing_saved") in result["error"]
        assert api.say("restart_reload") in result["error"]
