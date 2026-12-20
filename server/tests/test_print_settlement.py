"""A print's deductions across real process stops: A is 21.92 g on spool 71, B is 9.60 g on spool 72. A child process runs
the real tracker against the real native inventory service and is ended with `os._exit` at the named point; two more
processes then start, and an observer outside the product's own records counts what reached the inventory."""
import errno
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

SERIAL = "0948ZZ0A0000001"  # the printer of every case
JOB = "Synthetic print"  # its print's name
A, B = 71, 72  # the spools in slots A1 and A2
GRAMS = {A: 21.92, B: 9.6}  # what the print uses from each
STOP = 73  # the exit code of a child ended at its cut
UNCERTAIN = "deduction_uncertain"  # the error of an entry nobody can judge
UNSAVED = "settlement_unsaved"  # the error of a print that is only in memory
OTHER = "0948ZZ0A0000002"  # a second printer, which has only files


# ---------------------------------------------------------------- the child process

def _child(root: Path, step: dict) -> None:
    from starlette.testclient import TestClient

    from spoolwarden import config, datastore_mode, event_sink, events, inventory_identity, pairing, safe_fs, work_admission
    from spoolwarden import status as checks
    from spoolwarden.bridge import ams, registry, settlement, status, usage
    from spoolwarden.inventory_client import InventoryClient, InventoryError
    from spoolwarden.inventory_database import NativeInventory, import_inventory
    from spoolwarden.native_inventory_service import create_app

    if os.name == "nt" and step.get("pg"):
        # As in conftest, Windows normally has a fixed HOME state.
        datastore_mode._WINDOWS_STATE = datastore_mode._read_uncached(datastore_mode.record_path())
    cut, db = step.get("cut"), root / "native.db"
    folder = config.paths().state / "printers" / SERIAL / "usage"
    trace = root / "attempts.jsonl"
    logging.basicConfig(level=logging.WARNING)      # to stderr, as the journal has it
    usage.RETRY_S = step.get("retry", usage.RETRY_S)
    settlement.KEPT_ROWS = step.get("kept_rows", 1000)

    def spool(sid, label, **more):
        return {"id": sid, "filament_id": 1, "registered": "2026-01-01T00:00:00.000000+00:00", "initial_weight": 1000,
                "used_weight": 0, "location": status.location("Synthetic", label), **more}

    if step["phase"] == "print":
        registry.upsert(registry.Printer(SERIAL, "Synthetic", "O1D", "127.0.0.1", "13572468", True))
        ams.save_map(SERIAL, ams.SlotMap(slots={"A1": {"ams_id": 0, "tray_id": 0, "global_id": 0},
                                                "A2": {"ams_id": 0, "tray_id": 1, "global_id": 1}},
                                         calibrated=True, observe=False))
        with closing(sqlite3.connect(db)) as conn:
            import_inventory(conn, vendors=[], filaments=[{"id": 1, "name": "Synthetic", "material": "PLA",
                                                           "density": 1.24, "diameter": 1.75, "weight": 1000}],
                             spools=[spool(A, "A1"), spool(B, "A2")])
    change, changed = step.get("change"), step.get("changed", B)
    if change == "weighed":
        with closing(sqlite3.connect(db)) as conn:
            NativeInventory(conn).measure(changed, 995)
    elif change == "replaced":
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("UPDATE spool SET payload=json_set(payload, '$.registered', '2026-12-01T00:00:00+00:00') "
                         "WHERE id=?", (changed,))
            conn.commit()
    elif change == "gone":
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DELETE FROM spool WHERE id=?", (changed,))
            conn.commit()
    elif change == "switched":
        inventory_identity._new_epoch(inventory_identity._epoch_path("native", "http://localhost", False))
    elif change == "mark lost":         # as if the disk had lost the mark that a send was about to start
        path, = folder.glob("settle-*.json")
        path.write_text(path.read_text().replace('"state":"sending"', '"state":"planned"'))
    elif change == "left":              # what a stop in the middle of a write leaves
        (folder / f"settle-{'e' * 32}.json.x1_y.tmp").write_text("{")
    elif change:                        # a damaged plan: the printer's own, or that of another one
        path, = folder.glob("settle-*.json")
        raw = DAMAGE[change](path.read_text())
        if step.get("other"):
            path.unlink()
            path = folder.parent.parent / OTHER / "usage" / path.name
            path.parent.mkdir(parents=True)
        path.write_text(raw)

    class Disk:                         # `room`: how many more writes fit on the full disk
        full, room = False, 0

        def wrap(self, write):
            def inner(path, *args, **kw):
                if self.full and Path(path).is_relative_to(config.paths().state / "printers"):
                    if not self.room:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    self.room -= 1
                return write(path, *args, **kw)
            return inner
    disk = Disk()
    pairing._write_atomic, usage._write_atomic = disk.wrap(pairing._write_atomic), disk.wrap(usage._write_atomic)

    class Store(events.EventStore):
        def _down(self):
            if step.get("events_down"):
                raise OSError("the event store is down")

        def write(self, *args, **kw):
            self._down()
            return super().write(*args, **kw)

        def read(self, *args, **kw):
            self._down()
            return super().read(*args, **kw)

    event_sink.set_sink(event_sink.StoreSink(None if step.get("pg") else Store()))     # None: the settings choose it
    if step.get("drain"):
        from spoolwarden.enterprise.store import audit_spool
        audit_spool.drain_service_spool()

    def stop():
        os._exit(STOP)

    durable = root / "durable"          # what a power loss would leave of the usage folder
    if cut == "power":
        real_sync = safe_fs.fsync_dir

        def sync(path):
            real_sync(path)
            if Path(path) == folder:
                shutil.rmtree(durable, ignore_errors=True)
                shutil.copytree(folder, durable)
        safe_fs.fsync_dir = sync

    class Local(InventoryClient):
        inventory_backend_key = "native"

        def _request(self, method, path, body=None):
            first = method == "PUT" and path == f"spool/{A}/use"
            if method == "PUT":
                with trace.open("a") as stream:
                    print(json.dumps({"spool": int(path.split("/")[1]), "grams": body["use_weight"]}), file=stream)
                    stream.flush()
                    os.fsync(stream.fileno())
            if first and cut == "power":
                shutil.rmtree(folder)
                if durable.exists():
                    shutil.copytree(durable, folder)
                stop()
            if first and cut == "marked":
                stop()
            if first and cut == "lost uncommitted":
                raise InventoryError("no answer")
            if first and cut == "refused":
                raise InventoryError("no such spool", status=404)
            if first and cut == "busy":         # the same words from something else in front of the inventory
                raise InventoryError("Inventory maintenance is in progress", status=503,
                                     body={"message": "Inventory maintenance is in progress"})
            reply = service.request(method, "/api/v1/" + path, json=body)
            if first and cut == "committed":
                stop()
            if first and cut == "lost committed":
                raise InventoryError("no answer")
            if reply.status_code >= 400:
                raise InventoryError(reply.text, status=reply.status_code, body=reply.json())
            return reply.json()

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("Metadata/slice_info.config", '<config><plate><metadata key="index" value="1"/>'
                   '<filament id="1" type="PLA" used_g="21.92"/><filament id="2" type="PLA" used_g="9.60"/>'
                   '</plate></config>')

    def fetch(*args):
        if cut == "fetch":
            stop()
        if cut == "broken":
            raise RuntimeError("a fault in the calculation")
        return archive.getvalue(), "fixture.3mf"
    usage.fetch_3mf = fetch

    write, emit, send = usage._write_line, event_sink.emit, settlement._send

    def send_row(*args):
        if cut == "planned":
            stop()
        send(*args)
    settlement._send = send_row

    def write_line(serial, rec, **kw):
        if (cut == "confirmed" and rec.get("spool_id") == A) or (cut == "closed" and rec.get("error") == "spool_changed"):
            stop()
        write(serial, rec, **kw)
        if cut == "row written" and rec.get("spool_id") == A:
            stop()
    usage._write_line = write_line

    def emit_event(kind, subject, data=None, **kw):
        if kind == "usage.recorded" and cut == "before event":
            stop()
        result = emit(kind, subject, data, **kw)
        if kind == "usage.recorded" and cut == "after event":
            stop()
        return result
    event_sink.emit = emit_event

    class Reports:
        def add_listener(self, fn):
            self.push = fn

    def idle(tracker):
        """Until nothing is queued and no retry is due (with `retry`), or 20 s are over."""
        tracker.flush(30)
        deadline = time.monotonic() + (20 if "retry" in step else 0)
        while time.monotonic() < deadline:
            with tracker._lock:
                if tracker._retry is None and all(f.done() for f in tracker._futures):
                    break
            time.sleep(0.02)
        assert all(f.done() for f in tracker._futures)

    def rows():
        return [[r.state, r.key] for r in getattr(checks, "settlement_rows", list)()]

    def click(answer, entry):
        try:
            return usage.settle_entry(entry["id"], answer, step.get("attempt", entry["attempt"]), client)
        except usage.UsageError as e:
            return e.code
        except OSError:
            return "storage"

    answers, meanwhile = [], None
    with TestClient(create_app(db), base_url="http://localhost") as service:
        reports, client = Reports(), Local("http://localhost")
        tracker = usage.Tracker(reports, client)
        try:
            tracker.recover()
            lease = work_admission.lease(work_admission.inventory_lock(db), exclusive=True) if step.get("maintenance") else None
            if lease:
                lease.__enter__()
            if "full" in step and "answer" not in step:
                tracker.flush(30)
                disk.full, disk.room = True, step["full"]
            if step.get("read_only"):
                folder.mkdir(parents=True, exist_ok=True)
                folder.chmod(0o500)
            for job in step.get("jobs", [JOB] if step["phase"] in ("print", "again") else []):
                event_sink.runs.begin(SERIAL, job)
                reports.push(SERIAL, {"gcode_state": "RUNNING", "subtask_name": job, "plate_idx": 1,
                                      "mapping": step.get("mapping", [0, 1])}, False)
                reports.push(SERIAL, {"gcode_state": "FINISH", "mc_percent": 100}, False)
                tracker.flush(30)
            if disk.full or lease or step.get("read_only"):     # what the owner sees before it is over
                meanwhile = {"entries": usage.entries(SERIAL, 7, evidence=True), "rows": rows(),
                             "sent": len(trace.read_text().splitlines()) if trace.exists() else 0}
                if cut == "kept":
                    stop()
                disk.full = False
                if lease:
                    lease.__exit__(None, None, None)
                if step.get("read_only"):
                    folder.chmod(0o700)
            if "answer" not in step or "full" not in step:
                idle(tracker)
            if "answer" in step:
                tracker.flush(30)
                entry = next(e for e in usage.entries(SERIAL, 7) if e.get("attempt") is not None)
                if "full" in step:
                    disk.full, disk.room = True, step["full"]
                with ThreadPoolExecutor(2) as pages:    # two pages at once, then the first one again
                    answers = [*pages.map(lambda _: click(step["answer"], entry), range(2)), click(step["answer"], entry)]
                disk.full = False
                if step.get("events_down") == "answer":
                    step.pop("events_down")
                idle(tracker)
            spools = {s["id"]: s["used_weight"] for s in service.get("/api/v1/spool").json()}
        finally:
            tracker.stop()
    down = step.pop("events_down", None)
    waiting = 0
    if step.get("pg"):
        from spoolwarden.enterprise.store import audit_spool
        assert isinstance(events.store(), events.PgEventStore)
        waiting = audit_spool.backlog_count()
    recorded = [] if step.get("pg") and down else [
        e["data"] for e in (events.store() if step.get("pg") else events.EventStore()).read(kinds="usage.recorded")["events"]]
    old = folder.parent / usage.FILE
    copies = [json.loads(line)["id"] for line in old.read_text().splitlines()] if old.exists() else []
    (root / "result.json").write_text(json.dumps({
        "entries": usage.entries(SERIAL, 7, evidence=True), "used": spools, "events": recorded, "copies": copies,
        "plans": len(list(folder.glob("settle-*.json"))), "answers": answers, "waiting": waiting, "meanwhile": meanwhile,
        "rows": rows(), "files": sorted(p.name for p in folder.parent.parent.glob("*/usage/settle-*") if p.suffix != ".json")}))


class Hub:
    """Runs one child after the other on the same folders."""

    def __init__(self, root: Path, **always):
        self.root, self.always = root, always       # `always`: part of every step
        self.log = ""                   # what the last child wrote to its log

    def run(self, phase: str, **step) -> dict | None:
        env = dict(os.environ, SPOOLWARDEN_STATE=str(self.root / "state"),
                   SPOOLWARDEN_ETC=str(self.root / "etc"))
        (self.root / "result.json").unlink(missing_ok=True)
        done = subprocess.run([sys.executable, __file__, str(self.root), json.dumps({"phase": phase, **self.always, **step})], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.log = done.stderr
        stops = step.get("cut") in STOPS
        assert done.returncode == (STOP if stops else 0), done.stdout + done.stderr
        return None if stops else json.loads((self.root / "result.json").read_text())

    def sent(self) -> list[int]:
        path = self.root / "attempts.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        assert all(r["grams"] in GRAMS.values() for r in rows)
        return [r["spool"] for r in rows]


STOPS = ("fetch", "marked", "committed", "confirmed", "row written", "before event", "after event",
         "power", "closed", "planned", "kept")  # the cuts that end the process; the others are answers it lives through


def _edit(**change):
    """A damaged plan: these fields of its first row changed, or left out when None."""
    def edit(text):
        plan = json.loads(text)
        row = plan["rows"][0]
        row.update(change)
        plan["rows"][0] = {k: v for k, v in row.items() if v is not None}
        return json.dumps(plan)
    return edit


DAMAGE = {  # the name of a damage -> the plan's text with it
    "no state": _edit(state=None), "unknown state": _edit(state="receipt"), "no entry": _edit(entry=None),
    "no grams": lambda text: text.replace('"grams":21.92', '"grams":"much"'), "attempt in words": _edit(attempt="one"),
    "a row that is a number": lambda text: json.dumps({**json.loads(text), "rows": [7]}),
    "no time": lambda text: json.dumps({**json.loads(text), "at": None}), "version 0": lambda text: text.replace('"v":1', '"v":0'),
    "cut": lambda text: text[:len(text) // 2], "empty": lambda text: "", "too deep": lambda text: "[" * 200000,
    "version 2": lambda text: text.replace('"v":1', '"v":2')}


@pytest.fixture
def hub(tmp_path):
    return Hub(tmp_path)


def _errors(result: dict) -> dict:
    return {e["spool_id"]: e.get("error") for e in result["entries"]}


def _check_records(result: dict) -> None:
    """Each entry once in the history and in its rollback copy, one event for each deduction, one print id."""
    ids = [e["id"] for e in result["entries"]]
    assert len(ids) == len(set(ids)) and len(result["copies"]) == len(set(result["copies"]))
    assert sorted(result["copies"]) == sorted(e["id"] for e in result["entries"] if e.get("error") != UNCERTAIN)
    assert sorted(e["entry"] for e in result["events"]) == sorted(e["id"] for e in result["entries"] if not e.get("error"))
    assert len({e["print_id"] for e in result["entries"]}) == 1


# ---------------------------------------------------------------- stops and lost answers

@pytest.mark.parametrize("cut,used_a,error_a", [
    ("confirmed", 21.92, None),
    ("row written", 21.92, None),
    ("before event", 21.92, None),
    ("after event", 21.92, None),
    ("lost committed", 21.92, UNCERTAIN),
    ("committed", 21.92, UNCERTAIN),
    ("lost uncommitted", 0, UNCERTAIN),
    ("marked", 0, UNCERTAIN),
    pytest.param("power", 0, UNCERTAIN, marks=pytest.mark.skipif(os.name == "nt", reason="Windows has no folder fsync")),
    ("refused", 0, "spoolman_failed"),
])
def test_each_deduction_is_sent_once_over_two_restarts(hub, cut, used_a, error_a):
    hub.run("print", cut=cut)
    for _ in range(2):
        result = hub.run("restart")
        assert hub.sent() == [A, B]
        assert result["used"] == {str(A): used_a, str(B): 9.6}
        assert _errors(result) == {A: error_a, B: None}
        _check_records(result)
        assert result["plans"] == (1 if error_a == UNCERTAIN else 0)
        assert {e["run"] for e in result["events"]} and all(e["run"].startswith("r-") for e in result["events"])


def test_a_stop_before_the_plan_is_complete_deducts_nothing_and_says_so(hub):
    hub.run("print", cut="fetch")
    for _ in range(2):
        result = hub.run("restart")
        assert hub.sent() == [] and result["used"] == {str(A): 0, str(B): 0}
        entry, = result["entries"]
        assert entry["error"] == "settlement_interrupted" and entry["job"] == JOB and entry["grams"] is None
        assert result["events"] == [] and result["plans"] == 0


@pytest.mark.parametrize("change,used_b", [("weighed", 5), ("replaced", 0), ("switched", 0)])
def test_a_spool_that_changed_meanwhile_is_not_touched(hub, change, used_b):
    hub.run("print", cut="confirmed")
    for step in ({"change": change}, {}):
        result = hub.run("restart", **step)
        assert hub.sent() == [A]
        assert result["used"] == {str(A): 21.92, str(B): used_b}
        assert _errors(result) == {A: None, B: UNCERTAIN}
        _check_records(result)


def test_a_lost_mark_is_caught_by_the_spools_own_weight(hub):
    hub.run("print", cut="committed")
    for step in ({"change": "mark lost"}, {}):
        result = hub.run("restart", **step)
        assert hub.sent() == [A, B]
        assert result["used"] == {str(A): 21.92, str(B): 9.6} and _errors(result) == {A: UNCERTAIN, B: None}


@pytest.mark.parametrize("cut", ["lost committed", "committed", "lost uncommitted"])
def test_a_second_deduction_from_an_uncertain_spool_is_held(hub, cut):
    hub.run("print", cut=cut, mapping=[0, 0])
    for _ in range(2):
        result = hub.run("restart")
        assert hub.sent() == [A]
        assert [(e["spool_id"], e["error"]) for e in result["entries"]] == [(A, UNCERTAIN)] * 2


@pytest.mark.datastore_legacy_split
@pytest.mark.parametrize("cut", [None, "before event"])
def test_an_event_store_that_is_down_delays_the_event_only(hub, cut):
    hub.run("print", cut=cut, events_down=True)
    down = hub.run("restart", events_down=True)
    assert hub.sent() == [A, B] and down["events"] == [] and _errors(down) == {A: None, B: None}
    for _ in range(2):
        result = hub.run("restart")
        assert hub.sent() == [A, B] and result["used"] == {str(A): 21.92, str(B): 9.6}
        _check_records(result)
        assert result["plans"] == 0


# ---------------------------------------------------------------- the owner's answer

def _one_answer(result: dict) -> dict:
    """Of two pages and a second click exactly one was taken."""
    taken = [a for a in result["answers"] if isinstance(a, dict)]
    assert len(taken) == 1 and [a for a in result["answers"] if a != taken[0]] == ["already_settled"] * 2
    return taken[0]


@pytest.mark.parametrize("cut,used_a", [("committed", 21.92), ("lost committed", 21.92), ("marked", 0)])
def test_taken_off_confirms_without_a_send(hub, cut, used_a):
    hub.run("print", cut=cut)
    before = hub.run("restart")
    result = hub.run("restart", answer=True)
    for seen in (result, hub.run("restart"), hub.run("restart")):
        assert hub.sent() == [A, B] and seen["used"] == {str(A): used_a, str(B): 9.6}
        assert _errors(seen) == {A: None, B: None} and seen["plans"] == 0
        _check_records(seen)
    assert _one_answer(result)["id"] == next(e["id"] for e in before["entries"] if e["spool_id"] == A)


@pytest.mark.parametrize("cut", ["marked", "lost uncommitted"])
def test_not_taken_off_sends_once_more_under_the_same_id(hub, cut):
    hub.run("print", cut=cut)
    before = hub.run("restart")
    result = hub.run("restart", answer=False)
    for seen in (result, hub.run("restart"), hub.run("restart")):
        assert hub.sent() == [A, B, A] and seen["used"] == {str(A): 21.92, str(B): 9.6}
        assert _errors(seen) == {A: None, B: None} and seen["plans"] == 0
        _check_records(seen)
    assert _one_answer(result)["id"] == next(e["id"] for e in before["entries"] if e["spool_id"] == A)


def test_a_stop_in_the_second_send_is_uncertain_again_and_the_old_answer_is_over(hub):
    hub.run("print", cut="marked")
    hub.run("restart", answer=False, cut="committed")
    for step in ({}, {"answer": False, "attempt": 1}):
        result = hub.run("restart", **step)
        assert hub.sent() == [A, B, A] and result["used"][str(A)] == 21.92
        assert [e["attempt"] for e in result["entries"] if e.get("error")] == [2]
    assert result["answers"] == ["already_settled"] * 3
    _one_answer(hub.run("restart", answer=True))
    assert hub.sent() == [A, B, A]


@pytest.mark.parametrize("change", ["replaced", "gone", "switched"])
def test_not_taken_off_closes_the_entry_of_a_spool_that_is_gone(hub, change):
    hub.run("print", cut="confirmed")
    result = hub.run("restart", change=change, answer=False)
    assert _one_answer(result)["error"] == "spool_changed"
    for seen in (result, hub.run("restart"), hub.run("restart")):
        assert hub.sent() == [A] and _errors(seen) == {A: None, B: "spool_changed"}
        assert seen["used"] == {str(A): 21.92, **({} if change == "gone" else {str(B): 0})} and seen["plans"] == 0
        _check_records(seen)


def test_a_stop_while_the_entry_closes_leaves_one_row(hub):
    hub.run("print", cut="confirmed")
    hub.run("restart", change="gone", answer=False, cut="closed")
    for _ in range(2):
        result = hub.run("restart")
        assert hub.sent() == [A] and _errors(result) == {A: None, B: "spool_changed"} and result["plans"] == 0
        _check_records(result)


def test_the_held_deduction_of_a_spool_that_is_gone_is_closed_by_its_own_answer(hub):
    hub.run("print", cut="marked", mapping=[0, 0])
    for step in ({"change": "gone", "changed": A}, {}):
        result = hub.run("restart", answer=False, **step)
        assert _one_answer(result)["error"] == "spool_changed"
    assert hub.sent() == [A] and [e["error"] for e in result["entries"]] == ["spool_changed"] * 2 and result["plans"] == 0


@pytest.mark.parametrize("answer,cut,sent,used", [(True, "committed", [A, A], 31.52), (False, "marked", [A, A, A], 31.52),
                                                   (True, "marked", [A], 0)])
def test_the_held_deduction_follows_the_answer_only_when_the_weight_agrees(hub, answer, cut, sent, used):
    hub.run("print", cut=cut, mapping=[0, 0])
    held = hub.run("restart")
    assert sorted("attempt" in e for e in held["entries"]) == [False, True]     # only the sent one can be answered
    hub.run("restart", answer=answer)
    for _ in range(2):
        result = hub.run("restart")
        assert hub.sent() == sent and result["used"][str(A)] == pytest.approx(used)
        _check_records(result)


# ---------------------------------------------------------------- nothing waits for ever

def _by_spool(result: dict) -> list:
    return sorted((e["spool_id"], e.get("error")) for e in result["entries"])


def test_another_print_of_the_spool_goes_on_by_itself_after_the_answer(hub):
    hub.run("print", cut="lost uncommitted")
    hub.run("again", cut="planned")
    result = hub.run("restart", answer=True, retry=0.2)
    assert hub.sent() == [A, B, B, A] and result["used"] == {str(A): 21.92, str(B): 19.2}
    assert _by_spool(result) == [(A, None)] * 2 + [(B, None)] * 2 and result["plans"] == 0
    assert hub.run("restart")["used"] == result["used"] and hub.sent() == [A, B, B, A]


def test_an_event_that_the_store_missed_at_the_answer_follows_by_itself(hub):
    hub.run("print", cut="lost committed")
    result = hub.run("restart", answer=True, events_down="answer", retry=0.2)
    _check_records(result)
    assert _errors(result) == {A: None, B: None} and result["plans"] == 0 and hub.sent() == [A, B]


@pytest.mark.parametrize("room,answer,sent,used", [(1, True, [A, B], 0), (3, False, [A, B, A], 21.92)])
def test_an_answer_that_was_stored_on_a_full_disk_is_finished_by_itself(hub, room, answer, sent, used):
    """The disk takes the answer, and for "Not taken off" the mark and the result of the send, and nothing after it."""
    hub.run("print", cut="lost uncommitted")
    result = hub.run("restart", answer=answer, full=room, retry=0.2)
    assert result["answers"].count("storage") == 1 and result["answers"].count("already_settled") == 2
    assert hub.sent() == sent and result["used"][str(A)] == used
    assert _errors(result) == {A: None, B: None} and result["plans"] == 0
    _check_records(result)


# ---------------------------------------------------------------- a print that cannot be stored

NO_RIGHT = pytest.param({"read_only": True}, id="read-only", marks=pytest.mark.skipif(  # the folder itself refuses
    getattr(os, "geteuid", lambda: 0)() == 0, reason="root writes to every folder, and Windows has no such right"))


@pytest.mark.parametrize("trouble", [{"full": 0}, {"full": 1}, NO_RIGHT])
def test_a_print_that_cannot_be_stored_is_shown_and_settled_later(hub, trouble):
    result = hub.run("print", retry=0.2, **trouble)
    seen = result["meanwhile"]
    assert sorted((e["spool_id"], e["grams"], e["error"]) for e in seen["entries"]) == [(A, 21.92, UNSAVED), (B, 9.6, UNSAVED)]
    assert seen["sent"] == 0 and ["fail", "printers.settlement-unsaved"] in seen["rows"] and result["rows"] == []
    for later in (result, hub.run("restart"), hub.run("restart")):
        assert hub.sent() == [A, B] and later["used"] == {str(A): 21.92, str(B): 9.6}
        assert _errors(later) == {A: None, B: None} and later["plans"] == 0
        _check_records(later)
    assert {e["id"] for e in result["entries"]} == {e["id"] for e in seen["entries"]}


@pytest.mark.parametrize("room,left", [(0, []), (1, ["settlement_interrupted"])])
def test_a_stop_loses_a_print_in_memory_but_the_log_has_its_amounts(hub, room, left):
    hub.run("print", full=room, cut="kept")
    for amount in ("21.92 g of spool 71", "9.6 g of spool 72"):
        assert hub.log.count(amount) == 1
    for _ in range(2):
        result = hub.run("restart")
        assert hub.sent() == [] and result["used"] == {str(A): 0, str(B): 0}
        assert [e["error"] for e in result["entries"]] == left


def test_two_prints_of_one_spool_in_memory_need_no_question(hub):
    result = hub.run("print", full=0, retry=0.2, jobs=["First", "Second"], mapping=[0, 0])
    assert len(result["meanwhile"]["entries"]) == 4 and result["meanwhile"]["sent"] == 0
    assert hub.sent() == [A] * 4 and result["used"][str(A)] == pytest.approx(63.04)
    assert _by_spool(result) == [(A, None)] * 4 and result["plans"] == 0


def test_the_memory_for_prints_is_bounded_and_the_rest_is_in_the_log(hub):
    result = hub.run("print", full=0, retry=0.2, jobs=["First", "Second"], kept_rows=3)
    assert {e["job"] for e in result["meanwhile"]["entries"]} == {"First"}
    assert hub.sent() == [A, B] and {e["job"] for e in result["entries"]} == {"First"}
    assert [line for line in hub.log.splitlines() if "'Second'" in line and "21.92 g of spool 71" in line and "given up" in line]


# ---------------------------------------------------------------- a damaged plan

@pytest.mark.parametrize("other", [False, True], ids=["same printer", "another printer"])
@pytest.mark.parametrize("damage", [name for name in DAMAGE if name != "version 2"])
def test_a_damaged_plan_stops_only_itself(hub, damage, other):
    hub.run("print", cut="lost uncommitted")
    result = hub.run("again", change=damage, other=other)
    for seen in (result, hub.run("restart")):
        assert hub.sent() == [A, B, A, B] and seen["used"] == {str(A): 21.92, str(B): 19.2}
        assert _by_spool(seen) == [(A, None), (B, None), (B, None)]
        assert seen["plans"] == 0 and [name[-16:] for name in seen["files"]] == [".json.unreadable"]
        assert ["fail", "printers.settlement-damaged"] in seen["rows"]


def test_a_plan_of_a_newer_release_stays_where_it_is(hub):
    hub.run("print", cut="lost uncommitted")
    result = hub.run("again", change="version 2")
    assert hub.sent() == [A, B, A, B] and result["plans"] == 1 and result["files"] == []


# ---------------------------------------------------------------- maintenance, and true reasons

@pytest.mark.parametrize("jobs,used", [([JOB], {str(A): 21.92, str(B): 9.6}), (["First", "Second"], {str(A): 43.84, str(B): 19.2})])
def test_a_deduction_waits_for_the_end_of_maintenance_without_a_question(hub, jobs, used):
    result = hub.run("print", maintenance=True, retry=0.5, jobs=jobs)
    seen = result["meanwhile"]["entries"]
    assert len(seen) == 2 * len(jobs) and all(e["error"] == UNCERTAIN and "attempt" not in e for e in seen)
    for later in (result, hub.run("restart")):
        assert later["used"] == used and later["plans"] == 0
        assert _by_spool(later) == sorted([(A, None), (B, None)] * len(jobs))


def test_the_words_of_maintenance_without_its_code_are_uncertain(hub):
    assert _errors(hub.run("print", cut="busy")) == {A: UNCERTAIN, B: None}
    assert _errors(hub.run("restart")) == {A: UNCERTAIN, B: None} and hub.sent() == [A, B]


def test_a_fault_before_the_amounts_are_known_is_not_called_a_stop(hub):
    for result in (hub.run("print", cut="broken", retry=0.2), hub.run("restart")):
        assert [e["error"] for e in result["entries"]] == ["settlement_failed"]
        assert hub.sent() == [] and result["plans"] == 0


def test_the_start_removes_what_a_stop_left_of_a_write(hub):
    hub.run("print")
    assert hub.run("restart", change="left")["files"] == []


if __name__ == "__main__":
    _child(Path(sys.argv[1]), json.loads(sys.argv[2]))
