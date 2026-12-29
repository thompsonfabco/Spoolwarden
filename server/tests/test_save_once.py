"""A save across real stops of the Hub. A child process runs `save_once` against the real inventory service and is ended with
`os._exit` at the n-th step that leaves the process (a file written or renamed, a folder flushed, a request to the
inventory, an event), before or after it. Two more processes then start with only the keeper, and a third sends the same
save again. An observer reads the inventory's file, the events, the history and the records from outside."""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

STOP = 73  # the exit code of a child ended at its cut
SAVE_ID = "8efe3008-fde2-4e3b-b9a0-e8e7305f35db"  # the save of every case
UID = "A:B:C:D:E:F:1"  # the tag of the tagged one
RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2, "overflow": "Overflow",
         "sealed_location": "Sealed stock"}  # where spools go
PLA = {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000, "tare": 213, "density": 1.27}  # one product
CASES = {  # the name of a save -> its items, its tag, its spools
    "three": ([{**PLA, "count": 2}, {**PLA, "name": "PETG Red", "material": "PETG", "count": 1}], None, 3),
    "tagged": ([{**PLA, "count": 1, "sealed": False}], UID, 1)}
STEPS = {"three": 60, "tagged": 50}  # at least as many cuts as each save has (`test_the_sweep_covers_every_step`)
WANTED = {  # what the sweep must have stopped at, of the design's table of steps
    "three": ["record", "POST vendor", "POST filament", "POST spool/save", "history", "publish history", "event"],
    "tagged": ["record", "POST spool/save", "PATCH spool", "history", "publish history", "event"]}


# ---------------------------------------------------------------- the child process

def _child(root: Path, step: dict) -> None:
    from fakes.local_inventory import Local, make_inventory
    from starlette.testclient import TestClient

    from spoolwarden import event_sink, events, intake_history, pairing, safe_fs
    from spoolwarden.inventory import save_records, save_replay
    from spoolwarden.native_inventory_service import create_app

    items, uid, _ = CASES[step["case"]]
    db, seen = root / "native.db", []
    if not db.exists():
        make_inventory(db)
    armed = []

    def tick(name):
        if armed:
            seen.append(name)
            if step.get("cut") in (len(seen), name):
                (root / "cut.txt").write_text(name)
                os._exit(STOP)

    def around(module, attribute, name):
        real = getattr(module, attribute)

        def wrapped(*args, **kw):
            label = name(*args)
            if label is None:
                return real(*args, **kw)
            tick("before " + label)
            result = real(*args, **kw)
            tick("after " + label)
            return result
        setattr(module, attribute, wrapped)

    def file_kind(path, *_):
        parts = Path(path).parts
        if save_records.FOLDER in parts:
            return "record"
        return "history" if intake_history.HISTORY in parts else None
    for module in (pairing, intake_history):
        around(module, "_write_atomic", file_kind)
    around(safe_fs, "rename", lambda src, dst: "publish history" if intake_history.HISTORY in Path(dst).parts else None)
    around(safe_fs, "fsync_dir", lambda path: "record folder" if Path(path).name == save_records.FOLDER else None)
    around(save_records, "remove", lambda key: "record removal")
    around(events.EventStore, "write", lambda store, kind, *_: "event " + kind)
    event_sink.set_sink(event_sink.StoreSink(events.EventStore()))
    save_replay.RETRY_S = 0.05

    answer = None
    with TestClient(create_app(db), base_url="http://localhost") as service:
        client = Local(service)
        client.before = lambda method, path, body: method != "GET" and tick(f"before {method} {path}")
        client.after = lambda method, path, body: method != "GET" and tick(f"after {method} {path}")
        if step["phase"] == "save":
            save_records.keys()
            armed.append(1)
            try:
                made = save_replay.save_once(client, items, RULES, uid, save_id=SAVE_ID, scope="device:one",
                                             history={"source": "phone", "device": "a phone", "read_id": None, "tag": uid})
                answer = {"ids": made.spool_ids, "finishing": made.finishing, "history": made.history_id}
            except save_replay.SaveError as e:
                answer = {"code": e.code}
            armed.clear()
        else:                               # the Hub starts and nobody asks for the save
            if step.get("cut"):
                armed.append(1)
            keeper = save_replay.Keeper(client)
            keeper.start()
            end = time.monotonic() + 30
            # A look's thread may still be removing files when its record is already gone: the process must not end before it does.
            while (any(getattr(t, "function", None) == keeper._look for t in threading.enumerate())     # planned or running
                   or save_replay._FINISH.locked() or _is_open(save_records)):
                assert time.monotonic() < end, "the keeper did not finish: a look is planned or running, or a save is still open"
                time.sleep(0.02)
            keeper._look()                  # and whatever it is doing now is over
            keeper.stop()
    (root / "result.json").write_text(json.dumps({"answer": answer, "steps": seen}))


def _is_open(records) -> bool:
    try:
        found = [records.load(key) for key in records.keys()]
    except PermissionError:     # Windows refuses a read while the record is being replaced: look again
        return True
    return any(rec is not None and rec["phase"] != records.CLOSED for rec in found)


# ---------------------------------------------------------------- the parent

class Hub:
    """Runs one child after the other on the same folders, and reads what they left."""

    def __init__(self, root: Path, case: str):
        self.root, self.case = root, case  # the folders and the save of every child

    def run(self, phase: str, cut: int | str | None = None) -> dict | None:
        """The child's result, or None when it was stopped at its cut (a step's number, or the first one of a name)."""
        paths = [str(Path(__file__).parents[1]), os.environ.get("PYTHONPATH", "")]     # this tree, then the test harness
        (self.root / "result.json").unlink(missing_ok=True)
        done = subprocess.run([sys.executable, __file__, str(self.root), json.dumps({"phase": phase, "case": self.case, "cut": cut})],
                              env=dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in paths if p)), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        assert done.returncode in ((0, STOP) if cut else (0,)), done.stdout + done.stderr
        return None if done.returncode else json.loads((self.root / "result.json").read_text())

    def spools(self) -> list[tuple]:
        """(id, tag) of every spool in the inventory's file."""
        if not (self.root / "native.db").exists():
            return []
        with closing(sqlite3.connect(self.root / "native.db")) as conn:
            rows = [json.loads(raw) | {"id": sid} for sid, raw in conn.execute("SELECT id, payload FROM spool ORDER BY id")]
        return [(r["id"], json.loads((r.get("extra") or {}).get("nfc_id") or '""')) for r in rows]

    def events(self, kind: str) -> list[dict]:
        from spoolwarden import events
        return events.EventStore().read(kinds=kind)["events"]

    def history(self) -> list[str]:
        folder = self.root / "state" / "intake-history"
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def records(self) -> list[str]:
        folder = self.root / "state" / "intake-saves"
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def check_complete(self) -> None:
        """The save is there once: its spools, their events, one history record, one closed record and nothing else."""
        _, uid, count = CASES[self.case]
        spools = self.spools()
        assert len(spools) == count
        added, opened = self.events("spool.added"), self.events("spool.opened")
        assert [e["data"]["spool"] for e in added] == [str(sid) for sid, _ in spools]
        assert len({e["data"]["save"] for e in added}) == count and len({e["data"]["batch"] for e in added}) == 1
        assert len(opened) == (1 if uid else 0) and all(tag for _, tag in spools) is bool(uid)
        assert len([n for n in self.history() if n != "pending"]) == 1 == len(self.records())


@pytest.fixture
def hub(tmp_path, request, monkeypatch):
    for name in ("state", "etc", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    return Hub(tmp_path, request.param)


@pytest.mark.parametrize("hub,cut", [(case, n) for case, steps in STEPS.items() for n in range(1, steps + 1)], indirect=["hub"])
def test_a_stop_at_any_step_leaves_the_save_whole_or_not_at_all(hub, cut):
    if hub.run("save", cut) is not None:
        hub.check_complete()                        # this save has fewer steps
        return
    made = len(hub.spools())
    for _ in range(2):                              # the Hub starts twice, without the client
        hub.run("start")
        if made:
            hub.check_complete()
        else:
            assert hub.spools() == [] and hub.records() == [] and hub.history() == [] and hub.events("spool.added") == []
    before = hub.spools()
    answer = hub.run("save")["answer"]              # the client asks again
    assert answer["ids"] == [sid for sid, _ in hub.spools()] and answer["finishing"] is False
    assert hub.spools() == (before or hub.spools())
    hub.check_complete()


@pytest.mark.parametrize("hub", CASES, indirect=True)
def test_the_sweep_covers_every_step(hub):
    steps = hub.run("save")["steps"]
    assert len(steps) <= STEPS[hub.case], steps
    for name in WANTED[hub.case]:
        assert all(any(s.startswith(f"{side} {name}") for s in steps) for side in ("before", "after")), (name, steps)


@pytest.mark.parametrize("hub,second", [(case, second) for case in CASES for second in range(1, 37)], indirect=["hub"])
def test_a_second_stop_while_the_first_one_is_repaired(hub, second):
    """The first stop is right after the first spool was made; the second is anywhere in the keeper's work."""
    assert hub.run("save", "after POST spool/save") is None and len(hub.spools()) == 1
    hub.run("start", second)
    for _ in range(2):
        hub.run("start")
        hub.check_complete()


if __name__ == "__main__":
    _child(Path(sys.argv[1]), json.loads(sys.argv[2]))
