"""Serial comparisons of actual CSV import and list-owner recovery."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import pytest
from spoolwarden import config, csv_io, datastore_mode, storage, storage_api as api
HEAD = "name,type,limit,count,prefix,fill,materials,overflow,default_overflow,sealed\n"  # the column row of a storage CSV

SUFFIXES = ("01", "07", "101")  # the slots of the box that is renamed

PEER = HEAD + "Peer,bulk,17,,,any,,no,no,no\n"  # an unrelated change, to import while the rename is pending


def state(name):
    return config.paths().state / name


class Inventory:
    def get(self, key):
        assert key == "spool"
        return json.loads(state("inventory.json").read_bytes())

    def patch(self, path, body):
        rows = self.get("spool")
        sid = int(path.split("/")[1])
        row = rows[sid-1]
        with state("patches").open("a") as f:
            print(json.dumps([sid, row["location"], body["location"]]), file=f)
        row.update(body)
        state("inventory.json").write_text(json.dumps(rows))


def child(stop, target):
    csv = HEAD + f'Box,containers,,110,"{target}",any,,no,no,no\n'
    assert datastore_mode.read_mode().mode == datastore_mode.HOME
    real = os.replace
    def replace(src, dst, *args, **kwargs):
        if dst == storage._file():
            prepared = storage.from_xml(Path(src).read_text())
            if not prepared.rename_pending:
                assert storage.load().rename_pending
                state("prepared.xml").write_bytes(Path(src).read_bytes())
                if stop:
                    os._exit(77)
        return real(src, dst, *args, **kwargs)
    os.replace = replace
    response = csv_io.import_locations(csv, sm=Inventory(), dry_run=False)
    assert response["change"] == 1 and response["add"] == 0 and response["rows"][0]["ok"]


@pytest.mark.parametrize("target", ["Annex ", "Annex  "])
@pytest.mark.parametrize("prefix,clash,stop", [
    (prefix, clash, stop)
    for prefix in (None, "Shelf -  ")
    for clash in (False, True)
    for stop in (False, True)
])
def test_prefix(target, prefix, clash, stop, tmp_path, monkeypatch):
    for k in ("state", "etc", "opt"):
        folder = tmp_path/k
        folder.mkdir(exist_ok=True)
        for env in ("FK_", "SPOOLWARDEN_"):
            monkeypatch.setenv(env+k.upper(), str(folder))
    config.save({"modules":{"enterprise":False}})
    assert storage._file() == tmp_path/"state"/"storage.xml"
    L = storage.Location
    locs = [L("Peer", limit=10, fill=storage.ANY),
            L("Box", storage.CONTAINERS, count=110, prefix=prefix, fill=storage.ANY),
            L("Overflow", overflow=True, default_overflow=True), L("Sealed", sealed=True)]
    if clash:
        locs.append(L("Annex",limit=9))
    storage.save(storage.Storage(locs))
    saved = storage.load()
    ids = [x.id for x in saved.locations]
    old = prefix if prefix is not None else "Box "
    assert saved.locations[1].container_prefix() == old
    moves = [[i,old+s,target+s] for i,s in enumerate(SUFFIXES,1)]
    plan = {"renames":[[old,target,True]],"spools":moves, "containers":{old:[ids[1],"Box"]}}
    before = [{"id":i,"location":src} for i,src,_ in moves] + [{"id":4,"location":old+"notes"}]
    after = [{"id":i,"location":dst} for i,_,dst in moves] + before[-1:]
    state("inventory.json").write_text(json.dumps(before))
    child_run = subprocess.run([sys.executable, "-c",
        "import runpy,sys; runpy.run_path(sys.argv[1])['child'](sys.argv[2]=='True',sys.argv[3])",
        str(Path(__file__).resolve()),str(stop), target], timeout=30)
    assert child_run.returncode == (77 if stop else 0)
    candidate = storage.from_xml(state("prepared.xml").read_text())
    assert candidate.locations[1].name == "Box" and candidate.locations[1].prefix == target
    assert not candidate.rename_pending and candidate.locations[1].id == ids[1]
    sm = Inventory()
    def verify_inventory():
        assert sm.get("spool") == after
        assert [json.loads(line) for line in state("patches").read_text().splitlines()] == moves
    verify_inventory()
    storage._cache = None
    reopened = storage.load()
    assert reopened.rename_plan == (plan if stop else None)
    assert reopened.locations[1].name == "Box"
    assert reopened.locations[1].container_prefix() == (old if stop else target)
    original = storage._file().read_bytes()
    edit = "ok"
    try:
        assert csv_io.import_locations(PEER, sm=sm, dry_run=False)["change"] == 1
    except csv_io.CsvError as exc:
        edit = (exc.status,exc.code)
        assert storage._file().read_bytes() == original
    assert storage.load().rename_plan == reopened.rename_plan
    projected = api.current_view(sm)["locations"]
    assert projected[1]["name"] == "Box" and projected[1]["prefix"] == target
    result = "clean"
    if stop:
        draft = copy.deepcopy(projected)
        draft[0]["limit"] = 17
        try:
            result = api.save(sm, {"base_locations":projected, "locations":draft})["saved"]
        except (storage.StorageError,api.StorageRefused) as exc:
            result = (type(exc).__name__,str(exc))
    storage._cache = None
    final = storage.load()
    verify_inventory()
    assert [x.id for x in final.locations] == ids
    assert not clash or final.locations[-1].name == "Annex" and final.locations[-1].limit == 9
    print("PREFIX", repr(old), "clash", clash, "child",child_run.returncode, "prepared",
          (candidate.locations[1].name,candidate.locations[1].prefix), "edit",edit,
          "projected", [(x["id"],x["name"],x["prefix"]) for x in projected],
          "result",result,"final", [(x.id,x.name,x.prefix,x.limit) for x in final.locations],
          "pending", final.rename_plan, "moves",moves)
    candidate.locations[0].limit = 17
    assert final == candidate
    if not stop:
        assert edit == "ok" and final.locations[0].limit == 17
        assert final.locations[1].name == "Box" and final.locations[1].prefix == target
        assert not final.rename_pending
    else:
        assert result is True and edit == "ok"
