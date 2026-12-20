"""The settlement's cases around a print: a damaged print id in a plan, what the list shows while a kept print is stored
and sent, a spool that changed before a kept print's amounts were known, and a print that the printer reports again.
A child process with the real inventory service does the first (`test_print_settlement.Hub`); the others run the real
Manager and Tracker here, with a pretend printer that connects, drops and reports as `test_usage` has it, and the real
inventory service behind an observer that writes down each request that takes something off."""
import json
import sqlite3
import threading
from contextlib import closing

import pytest

import test_print_settlement as stops
from spoolwarden import analytics
from spoolwarden.bridge import last_print, settlement, status, usage
from spoolwarden.inventory_client import InventoryClient, InventoryError
from spoolwarden.inventory_database import import_inventory
from test_usage import IDLE, JOB, NAME, SERIAL, TWO_COLOUR, build_3mf, calibrate, env, put, rig, sd  # noqa: F401 - fixtures

A, B = stops.A, stops.B  # the spools in the two slots of the child process's printer
OTHER = 73  # a spool on the shelf
API = "/api/v1/"  # where the inventory service answers
WHERE = {A: "A2", B: "HT-A"}  # the same two spools in the slots that the pretend printer's print uses
GRAMS = {"A2": 21.92, "HT-A": 9.6}  # what that print uses from each slot


# ---------------------------------------------------------------- the print id inside a plan

@pytest.mark.parametrize("value", [None, 7, ["x"], {"a": 1}, "f" * 32], ids=["missing", "number", "list", "object", "another print's"])
def test_a_plan_whose_entry_names_no_or_another_print_is_set_aside(tmp_path, value):
    def edit(text):
        plan = json.loads(text)
        plan["rows"][0]["entry"]["print_id"] = value
        if value is None:
            del plan["rows"][0]["entry"]["print_id"]
        return json.dumps(plan)

    hub = stops.Hub(tmp_path)
    hub.run("print", cut="lost uncommitted")
    path, = (tmp_path / "state" / "printers" / stops.SERIAL / "usage").glob("settle-*.json")
    path.write_text(edit(path.read_text()))
    for seen in (hub.run("again"), hub.run("restart")):     # the next print goes on, and the list can be read
        assert hub.sent() == [A, B, A, B] and seen["used"] == {str(A): 21.92, str(B): 19.2}
        assert [name[-16:] for name in seen["files"]] == [".json.unreadable"] and seen["plans"] == 0
        assert ["fail", "printers.settlement-damaged"] in seen["rows"]


# ---------------------------------------------------------------- what the list shows

PATH = "/cache/bracket_v3_plate_1.gcode.3mf"  # the print's file on the pretend printer's card


class Inventory(InventoryClient):
    """The Hub's client of the inventory service `service`; `sent` has each (spool, grams) that reached it."""
    inventory_backend_key = "native"  # the spools are known by this inventory's identity

    def __init__(self, service, db):
        super().__init__("http://localhost")
        self.service, self.db, self.sent = service, db, []

    def _request(self, method, path, body=None):
        if path.endswith("/use"):
            self.sent.append((int(path.split("/")[1]), body["use_weight"]))
        reply = self.service.request(method, API + path, json=body)
        assert reply.status_code < 400, reply.text
        return reply.json()

    def change(self, sid, **fields):
        """Another person's change, past the Hub."""
        with closing(sqlite3.connect(self.db)) as conn:
            for key, value in fields.items():
                conn.execute(f"UPDATE spool SET payload=json_set(payload, '$.{key}', ?) WHERE id=?", (value, sid))
            conn.commit()

    def used(self):
        return {s["id"]: round(s["used_weight"], 2) for s in self.service.get(API + "spool").json()}


@pytest.fixture
def sm(tmp_path, env):  # noqa: F811 - the state folder is set first
    from starlette.testclient import TestClient

    from spoolwarden.native_inventory_service import create_app

    db = tmp_path / "native.db"
    with closing(sqlite3.connect(db)) as conn:
        import_inventory(conn, vendors=[], filaments=[{"id": 1, "name": "Synthetic", "material": "PLA", "density": 1.24,
                                                       "diameter": 1.75, "weight": 1000}],
                         spools=[{"id": sid, "filament_id": 1, "registered": "2026-01-01T00:00:00.000000+00:00",
                                  "initial_weight": 1000, "used_weight": 0, "location": place}
                                 for sid, place in ((A, status.location(NAME, "A2")), (B, status.location(NAME, "HT-A")),
                                                    (OTHER, "Shelf"))])
    with TestClient(create_app(db), base_url="http://localhost") as service:
        yield Inventory(service, db)


@pytest.fixture
def printer(rig, sd, sm):  # noqa: F811
    """Starts a Hub with the pretend printer, whose card has the print's file; call it again for a restart."""
    calibrate()
    put(sd, PATH, build_3mf(TWO_COLOUR))
    return rig


def _full_disk(monkeypatch, name="_save"):
    """No plan can be stored until the returned function is called."""
    real = getattr(settlement, name)

    def full(*args, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(settlement, name, full)
    return lambda: monkeypatch.setattr(settlement, name, real)


def _seen():
    return {e["slot"]: (e["grams"], e.get("error"), "attempt" in e) for e in usage.entries(SERIAL, 7)}


def test_the_rows_of_a_kept_print_stay_in_the_list_while_it_is_stored_and_sent(printer, sm, monkeypatch):
    r = printer()
    free = _full_disk(monkeypatch)
    r.print_job()
    before = {e["id"] for e in usage.entries(SERIAL, 7)}
    assert {slot: error for slot, (_, error, _) in _seen().items()} == {"A2": usage.UNSAVED, "HT-A": usage.UNSAVED}
    free()
    sending, go, real = threading.Semaphore(0), threading.Semaphore(0), settlement._send

    def slow(*args):                # a page reads the list before and after each send
        sending.release()
        assert go.acquire(timeout=20)
        real(*args)
    monkeypatch.setattr(settlement, "_send", slow)
    r.tracker.recover()
    for sent in ({}, {"A2"}):
        assert sending.acquire(timeout=20)
        assert {e["id"] for e in usage.entries(SERIAL, 7)} == before
        assert _seen() == {slot: (grams, None if slot in sent else usage.UNCERTAIN, False)
                           for slot, grams in GRAMS.items()}
        go.release()
    r.settled()
    assert _seen() == {"A2": (21.92, None, False), "HT-A": (9.6, None, False)}
    assert {e["id"] for e in usage.entries(SERIAL, 7)} == before and not settlement._storing
    assert sm.sent == [(A, 21.92), (B, 9.6)]


# ---------------------------------------------------------------- a print that waited before its amounts were known

def _errors():
    return {e["slot"]: (e["spool_id"], e.get("error"), e.get("why")) for e in usage.entries(SERIAL, 7)}


def _refused_print(printer, monkeypatch):
    """A Hub whose print ended while nothing could be stored, so its amounts are not known; and what ends that state."""
    r, real = printer(), usage._guard_record

    def full(*args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(usage, "_guard_record", full)
    r.print_job()
    entry, = usage.entries(SERIAL, 7)
    assert entry["error"] == usage.UNSAVED and entry["grams"] is None
    return r, lambda: monkeypatch.setattr(usage, "_guard_record", real)


def _again(r):
    r.tracker.recover()
    r.settled()


def _swap(sm):
    sm.change(A, location="Shelf")
    sm.change(OTHER, location=status.location(NAME, "A2"))


CHANGES = {  # what another person does to the spool of slot A2 before the retry
    "another spool in the slot": _swap,
    "the spool on the shelf": lambda sm: sm.change(A, location="Shelf"),
    "a second spool in the slot": lambda sm: sm.change(OTHER, location=status.location(NAME, "A2")),
    "weighed": lambda sm: sm.change(A, used_weight=100.0),
}


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("taken", [True, False])
def test_a_print_that_waited_asks_when_its_spool_is_not_as_it_was_at_the_end(printer, sm, monkeypatch, change, taken):
    r, free = _refused_print(printer, monkeypatch)
    CHANGES[change](sm)
    before = sm.used()
    free()
    _again(r)
    for _ in range(2):              # after a restart too
        assert _errors() == {"A2": (A, usage.UNCERTAIN, "other_spool"), "HT-A": (B, None, None)}
        assert sm.sent == [(B, 9.6)] and sm.used() == {**before, B: 9.6}
        r.close()
        r = printer()
        _again(r)
    entry = next(e for e in usage.entries(SERIAL, 7) if e["slot"] == "A2")
    assert usage.settle_entry(entry["id"], taken, entry["attempt"], sm).get("error") is None
    with pytest.raises(usage.AlreadySettled):
        usage.settle_entry(entry["id"], taken, entry["attempt"], sm)
    assert sm.sent == [(B, 9.6)] + ([] if taken else [(A, 21.92)])
    assert sm.used() == {**before, B: 9.6, A: before[A] + (0 if taken else 21.92)}


def test_a_print_that_waited_is_settled_without_a_question_when_nothing_changed(printer, sm, monkeypatch):
    r, free = _refused_print(printer, monkeypatch)
    r.print_job(job=dict(JOB, task_id="771235"))        # a second one waits for the same spools
    free()
    _again(r)
    assert sm.sent == [(A, 21.92), (B, 9.6)] * 2 and sm.used() == {A: 43.84, B: 19.2, OTHER: 0}
    assert [e.get("error") for e in usage.entries(SERIAL, 7)] == [None] * 4


def test_a_print_that_waited_asks_when_nobody_knows_which_spools_it_had(printer, sm, monkeypatch):
    with monkeypatch.context() as away:
        def down(*args, **kw):
            raise OSError("cannot be read")
        away.setattr(sm, "_request", down)
        r, free = _refused_print(printer, away)
        free()
    _swap(sm)
    _again(r)
    assert _errors() == {"A2": (OTHER, usage.UNCERTAIN, "other_spool"), "HT-A": (B, usage.UNCERTAIN, "other_spool")}
    assert sm.sent == []


def test_a_print_that_waited_for_a_spool_that_was_replaced_comes_off_no_spool(printer, sm, monkeypatch):
    r, free = _refused_print(printer, monkeypatch)
    _swap(sm)
    sm.change(A, registered="2026-12-01T00:00:00+00:00")
    free()
    _again(r)
    assert _errors() == {"A2": (None, "spool_changed", None), "HT-A": (B, None, None)} and sm.sent == [(B, 9.6)]


def test_a_print_that_waited_and_had_no_spool_in_its_slot_charges_none_put_there_later(printer, sm, monkeypatch):
    sm.change(A, location="Shelf")
    r, free = _refused_print(printer, monkeypatch)
    sm.change(OTHER, location=status.location(NAME, "A2"))
    free()
    _again(r)
    assert _errors() == {"A2": (None, None, None), "HT-A": (B, None, None)} and sm.sent == [(B, 9.6)]


def test_an_open_question_about_a_spool_holds_no_other_print_up(printer, sm, monkeypatch):
    r, free = _refused_print(printer, monkeypatch)
    _swap(sm)
    free()
    _again(r)
    sm.change(OTHER, location="Shelf")
    sm.change(A, location=status.location(NAME, "A2"))
    stop = _full_disk(monkeypatch)
    r.print_job(job=dict(JOB, task_id="771235"))
    stop()
    _again(r)
    assert sm.sent == [(B, 9.6), (A, 21.92), (B, 9.6)]
    assert sorted(str(e.get("error")) for e in usage.entries(SERIAL, 7)) == ["None"] * 3 + [usage.UNCERTAIN]


# ---------------------------------------------------------------- a print that the printer reports again

NO_ID = dict(JOB, task_id="0", subtask_id="0")  # a print from the LAN, the card or the touchscreen
CLOUD = dict(JOB, task_id="771234", subtask_id="991")  # a cloud print has ids of its own
ONCE = [(A, 21.92), (B, 9.6)]  # one print's deductions
# errors that say that nothing was written for a print
TROUBLE = ["no_mapping", "file_not_found", "printer_unreachable", "settlement_failed", "spoolman_unreachable"]


def _last(tmp_path):
    return tmp_path / "state" / "printers" / SERIAL / "usage" / last_print.FILE


def _connect(r, printer, how, report):
    """The next report of the printer is `report`: after a lost connection, or after a restart of the Hub."""
    if how == "restart":
        r.close()
        return printer(report)
    arrived = threading.Event()
    r.manager.add_listener(lambda serial, seen, first: arrived.set() if first else None)
    r.client.dropped()
    with r.printer.lock:
        r.printer.report.clear()
        r.printer.report.update(report)
    r.client.connected(0)
    assert arrived.wait(10)
    return r


def _end(r):
    r.push({"gcode_state": "FINISH", "mc_percent": 100})
    r.settled()


def _found():
    return sorted(str(e.get("error")) for e in usage.entries(SERIAL, 7))


@pytest.mark.parametrize("how", ["reconnect", "restart"])
def test_a_print_with_an_id_that_is_reported_again_is_settled_once(printer, sm, how):
    r = printer()
    r.print_job(job=CLOUD)
    r = _connect(r, printer, how, CLOUD)
    _end(r)
    assert sm.sent == ONCE and _found() == ["None", "None", "print_repeated"]
    assert usage.entries(SERIAL, 7, by="month")["months"][0]["prints"] == 1


def _totals():
    """(prints, grams) in the printer's months and in the analytics."""
    month, = usage.entries(SERIAL, 7, by="month")["months"]
    seen = analytics.view(1)["months"][-1]
    assert (seen["prints"], seen["grams"]) == (month["prints"], month["grams"])
    return month["prints"], month["grams"]


def test_a_question_about_a_repeated_print_counts_nowhere_until_it_is_answered(printer, sm):
    r = printer()
    r.print_job(job=NO_ID)
    for _ in range(3):
        r = _connect(r, printer, "reconnect", NO_ID)
        _end(r)
    asked = [e for e in usage.entries(SERIAL, 7) if "attempt" in e]
    assert len(asked) == 6 and _totals() == (1, 31.52)
    usage.settle_entry(asked[0]["id"], False, 0, sm)        # one spool of a second print: that print is real
    assert _totals() == (2, round(31.52 + asked[0]["grams"], 2))
    for e in asked[1:]:
        usage.settle_entry(e["id"], True, 0, sm)
    assert _totals() == (2, round(31.52 + asked[0]["grams"], 2))


def test_a_repeated_print_with_a_spool_in_one_slot_only_counts_nowhere_until_it_is_answered(printer, sm):
    sm.change(B, location="Shelf")
    r = printer()
    r.print_job(job=NO_ID)
    r = _connect(r, printer, "reconnect", NO_ID)
    _end(r)
    asked, = [e for e in usage.entries(SERIAL, 7) if "attempt" in e]
    assert _totals() == (1, 31.52)
    usage.settle_entry(asked["id"], True, 0, sm)
    assert _totals() == (1, 31.52)


@pytest.mark.parametrize("how", ["reconnect", "restart"])
@pytest.mark.parametrize("printed_again", [False, True])
def test_a_print_without_an_id_that_is_reported_again_asks(printer, sm, how, printed_again):
    r = printer()
    r.print_job(job=NO_ID)
    r = _connect(r, printer, how, NO_ID)
    _end(r)
    assert sm.sent == ONCE
    asked = [e for e in usage.entries(SERIAL, 7) if e.get("error")]
    assert [(e["error"], e["why"], e["attempt"]) for e in asked] == [(usage.UNCERTAIN, "print_repeated", 0)] * 2
    for e in asked:
        usage.settle_entry(e["id"], not printed_again, 0, sm)
        with pytest.raises(usage.AlreadySettled):
            usage.settle_entry(e["id"], not printed_again, 0, sm)
    assert sorted(sm.sent) == sorted(ONCE * (2 if printed_again else 1))
    assert _found() == ["None"] * 4 if printed_again else ["None", "None", "print_repeated", "print_repeated"]
    r.close()
    printer(IDLE)                                       # the answer is over after a restart too
    month, = usage.entries(SERIAL, 7, by="month")["months"]
    assert (month["prints"], month["grams"]) == ((2, 63.04) if printed_again else (1, 31.52))
    assert not settlement._plans(SERIAL)


def test_a_print_that_is_reported_again_on_a_live_connection_is_not_taken_off_again(printer, sm):
    r = printer()
    for job in (CLOUD, CLOUD):
        r.print_job(job=job)
    assert sm.sent == ONCE and _found() == ["None", "None", "print_repeated"]


@pytest.mark.parametrize("job", [NO_ID, CLOUD], ids=["no id", "the same id"])
@pytest.mark.parametrize("start", [["IDLE", "RUNNING"], ["PREPARE", "RUNNING"], ["SLICING", "PREPARE", "RUNNING"],
                                   ["IDLE", "PREPARE", "RUNNING"], ["PREPARE", "IDLE", "RUNNING"]], ids="-".join)
def test_a_second_print_of_the_same_file_is_settled_when_its_start_was_seen(printer, sm, job, start):
    r = printer()
    r.print_job(job=job)
    for state in start:
        r.push(dict(job, gcode_state=state))
    _end(r)
    if job is CLOUD and start == ["IDLE", "RUNNING"]:   # only an idle printer is no proof when the id is the same
        assert sm.sent == ONCE and _found() == ["None", "None", usage.UNCERTAIN, usage.UNCERTAIN]
        _answer(False, sm)
    assert sorted(sm.sent) == sorted(ONCE * 2) and _found() == ["None"] * 4


@pytest.mark.parametrize("how", ["reconnect", "restart"])
def test_a_second_print_whose_start_was_seen_is_settled_after_a_reconnect_or_restart_in_it(printer, sm, how):
    r = printer()
    r.print_job(job=NO_ID)
    r.push({"gcode_state": "IDLE"})
    r.push(NO_ID)
    for _ in range(2):
        r = _connect(r, printer, how, NO_ID)
    _end(r)
    assert sm.sent == ONCE * 2 and _found() == ["None"] * 4


LIFE = ["RUNNING", "FINISH", "IDLE", "PREPARE", "RUNNING", "PAUSE", "RUNNING", "FINISH"]  # two prints of one file
AWAY = [(gone, back) for gone in range(len(LIFE)) for back in range(gone, len(LIFE))]  # last heard, first heard again


@pytest.mark.parametrize("job", [NO_ID, CLOUD], ids=["no id", "id"])
@pytest.mark.parametrize("how", ["reconnect", "restart"])
@pytest.mark.parametrize("gone,back", AWAY)
def test_a_hub_that_is_away_between_any_two_moments_of_two_prints(printer, sm, how, job, gone, back):
    """What it heard ends, and only a second print whose start nobody can know of is asked about."""
    def says(state):
        return dict(job, gcode_state=state, mc_percent=100 if state == "FINISH" else 30)
    r = printer()
    for state in LIFE[:gone + 1]:
        r.push(says(state))
    r.settled()
    r = _connect(r, printer, how, says(LIFE[back]))
    for state in LIFE[back + 1:]:
        r.push(says(state))
    r.settled()
    prints = (gone >= 1 or back == 0) + (gone == 7 or back <= 6)    # whose end was heard
    unknown = gone in ((1, 2) if job is CLOUD else (1,)) and back in (4, 5, 6)   # from the first one's end into the second one
    assert sm.sent == ONCE * (prints - unknown)
    doubt = [] if not unknown else ["print_repeated"] if job is CLOUD and gone == 1 else [usage.UNCERTAIN] * 2
    assert _found() == sorted(["None"] * 2 * (prints - unknown) + doubt)


@pytest.mark.parametrize("job,other", [(CLOUD, {"task_id": "771235"}), (NO_ID, {"subtask_name": "another"}), (NO_ID, {"plate_idx": 2})],
                         ids=["id", "file", "plate"])
def test_another_print_that_started_while_nobody_listened_is_settled(printer, sd, sm, job, other):  # noqa: F811
    put(sd, "/cache/another_plate_1.gcode.3mf", build_3mf(TWO_COLOUR))
    put(sd, "/cache/bracket_v3_plate_2.gcode.3mf", build_3mf({2: TWO_COLOUR[1]}))
    r = printer()
    r.print_job(job=job)
    r = _connect(r, printer, "restart", {**job, **other})
    _end(r)
    assert sm.sent == ONCE * 2 and _found() == ["None"] * 4


@pytest.mark.parametrize("job", [NO_ID, CLOUD], ids=["no id", "id"])
@pytest.mark.parametrize("named_first", [True, False])
def test_a_print_whose_plate_is_named_in_one_report_only_is_not_settled_again(printer, sd, sm, job, named_first):  # noqa: F811
    put(sd, "/cache/bracket_v3.gcode.3mf", build_3mf(TWO_COLOUR))
    bare = {k: v for k, v in job.items() if k not in ("plate_idx", "gcode_file")}
    one, two = (job, bare) if named_first else (bare, job)
    r = printer()
    r.print_job(job=one)
    r = _connect(r, printer, "restart", two)
    _end(r)
    doubt = ["print_repeated"] if job is CLOUD else [usage.UNCERTAIN] * 2
    assert sm.sent == ONCE and _found() == ["None", "None", *doubt]


# what a report of another print says
OTHERS = {"file": {"subtask_name": "another", "gcode_file": "/cache/another_plate_1.gcode.3mf"}, "plate": {"plate_idx": 2}}


@pytest.mark.parametrize("other", OTHERS)
@pytest.mark.parametrize("how", ["reconnect", "restart"])
@pytest.mark.parametrize("ids", [("771234", "991"), ("-1", "-1")], ids=["id", "minus one"])
@pytest.mark.parametrize("why", [None, *TROUBLE, "settlement_interrupted"])
def test_an_equal_id_with_another_file_or_plate_asks(printer, sd, sm, monkeypatch, other, how, ids, why):  # noqa: F811
    """The report may still have the id of the print before. `why`: what goes wrong with that report; the next one asks."""
    put(sd, "/cache/another_plate_1.gcode.3mf", build_3mf(TWO_COLOUR))
    put(sd, "/cache/bracket_v3_plate_2.gcode.3mf", build_3mf({2: TWO_COLOUR[1]}))
    job = dict(CLOUD, task_id=ids[0], subtask_id=ids[1])
    r = printer()
    r.print_job(job=job)
    for trouble in [None] if why is None else [why, None]:
        r = _reported(r, printer, sm, monkeypatch, how, {**job, **OTHERS[other]}, trouble)
        assert sm.sent == ONCE and _totals() == (1, 31.52)
    assert [e["why"] for e in usage.entries(SERIAL, 7) if "attempt" in e] == ["print_repeated"] * 2
    _answer(False, sm)
    assert sorted(sm.sent) == sorted(ONCE * 2) and _totals() == (2, 63.04)


def test_a_print_whose_report_keeps_the_id_of_the_cloud_print_before_it_asks(printer, sd, sm):  # noqa: F811
    """A LAN print straight after the cloud print, on one connection, whose reports do not mention the ids."""
    put(sd, "/cache/another_plate_1.gcode.3mf", build_3mf(TWO_COLOUR))
    r = printer()
    r.print_job(job=CLOUD)
    r.print_job(job={k: v for k, v in {**CLOUD, **OTHERS["file"]}.items() if not k.endswith("task_id")})
    assert sm.sent == ONCE and [e["why"] for e in usage.entries(SERIAL, 7) if "attempt" in e] == ["print_repeated"] * 2


def test_nothing_is_sent_before_the_note_of_the_last_print_is_written(printer, sm, monkeypatch):
    real = last_print.operational_state.write

    def full(path, data):
        if path.name == last_print.FILE and data["settled"]:
            raise OSError(28, "No space left on device")
        real(path, data)
    r = printer()
    monkeypatch.setattr(last_print.operational_state, "write", full)
    r.print_job(job=CLOUD)
    assert sm.sent == [] and _found() == [usage.UNSAVED] * 2    # a stop now would make the print new again
    monkeypatch.setattr(last_print.operational_state, "write", real)
    r.tracker.recover()                           # the Hub's next try, without a report in between
    r.settled()
    assert sm.sent == ONCE
    r = _connect(r, printer, "restart", CLOUD)
    _end(r)
    assert sm.sent == ONCE and _found() == ["None", "None", "print_repeated"]


@pytest.mark.parametrize("text", ["{", "[]", '{"settled":1,"job":"bracket_v3"}'])
def test_a_damaged_note_of_the_last_print_asks_once_and_is_replaced(printer, sm, tmp_path, text):
    r = printer()
    r.print_job(job=CLOUD)
    r.close()
    _last(tmp_path).write_text(text)
    (_last(tmp_path).parent / (last_print.FILE + ".x1_y.tmp")).write_text("{")      # what a stop in a write leaves
    r = printer(CLOUD)
    _end(r)
    assert sm.sent == ONCE and _found() == ["None", "None", usage.UNCERTAIN, usage.UNCERTAIN]
    note = json.loads(_last(tmp_path).read_text())
    assert usage.ENTRY_ID.fullmatch(note.pop("print_id"))
    assert note == {"job": "bracket_v3", "plate": "1", "task_id": "771234", "subtask_id": "991", "settled": True,
                    "earlier": [""], "unsure": True, "idle": False}     # one that nobody knows
    r.push({"gcode_state": "PREPARE"})
    r.print_job(job=CLOUD)
    assert sm.sent == ONCE * 2
    r.close()
    printer(IDLE).close()
    assert [p.name for p in _last(tmp_path).parent.glob("last-print*")] == [last_print.FILE]


@pytest.mark.parametrize("job", [NO_ID, CLOUD], ids=["no id", "id"])
def test_a_print_the_hub_lost_before_its_amounts_were_stored_asks_when_it_is_reported_again(printer, sm, monkeypatch, job):
    """The note says `settled`, but the Hub stopped before it knew the amounts: nothing was taken off, so this report counts.
    Another spool may be in the slot by then, so the owner is asked."""
    class Stop(BaseException):
        pass

    def stop(*args):
        raise Stop
    r = printer()
    with monkeypatch.context() as cut:
        cut.setattr(usage, "_settle_kept", stop)
        r.print_job(job=job)
    r = _connect(r, printer, "restart", job)
    r.tracker.recover()                                         # the Hub does this at its start
    r.settled()
    assert _found() == ["settlement_interrupted"]
    _end(r)
    asked = [e.get("why") for e in usage.entries(SERIAL, 7) if "attempt" in e]
    assert sm.sent == [] and asked == ["other_spool"] * 2       # nobody noted which spools it had
    _answer(False, sm)
    assert sm.sent == ONCE[::-1] and _found() == ["None", "None", "settlement_interrupted"]


def _nothing_written(why, monkeypatch, sm):
    """Let the next print end with an entry that says nothing was written for it."""
    def fail(error):
        def stop(*args):
            raise error
        return stop
    if why == "file_not_found":
        monkeypatch.setattr(usage, "fetch_3mf", lambda *args: (None, None))
    elif why == "printer_unreachable":
        monkeypatch.setattr(usage, "fetch_3mf", fail(OSError("no route")))
    elif why == "settlement_failed":
        monkeypatch.setattr(usage, "parse_filaments", fail(RuntimeError("a defect")))
    elif why == "spoolman_unreachable":
        monkeypatch.setattr(sm, "_request", fail(InventoryError("away")))
    elif why == "settlement_interrupted":       # the Hub stops after it stored the print's end
        monkeypatch.setattr(usage, "_settle_kept", fail(HubStop()))


class HubStop(BaseException):
    """The process ends here."""



def _reported(r, printer, sm, monkeypatch, how, job, why=None):
    """The printer reports `job` once more, running and ended; `why`: what goes wrong then."""
    said = {k: v for k, v in job.items() if k != "mapping" or why != "no_mapping"}
    r = _connect(r, printer, how, said)
    r.tracker.recover()                         # the Hub does this at its start
    r.settled()
    with monkeypatch.context() as trouble:
        _nothing_written(why, trouble, sm)
        _end(r)
    return r


def _answer(taken, sm):
    for e in usage.entries(SERIAL, 7):
        if "attempt" in e:
            usage.settle_entry(e["id"], taken, e["attempt"], sm)


@pytest.mark.parametrize("job", [NO_ID, CLOUD], ids=["no id", "id"])
@pytest.mark.parametrize("second", ["reconnect", "restart"])
@pytest.mark.parametrize("third", ["reconnect", "restart"])
@pytest.mark.parametrize("why", [*TROUBLE, "settlement_interrupted"])
def test_a_print_whose_second_report_ends_in_an_error_is_not_taken_off_again(printer, sm, monkeypatch, job, second, third, why):
    """Nothing was written for the second report, but the first one was taken off."""
    r = printer()
    r.print_job(job=job)
    r = _reported(r, printer, sm, monkeypatch, second, job, why)
    assert sm.sent == ONCE and _totals() == (1, 31.52)
    r = _reported(r, printer, sm, monkeypatch, third, job)
    assert sm.sent == ONCE and _totals() == (1, 31.52)
    asked = [e["why"] for e in usage.entries(SERIAL, 7) if "attempt" in e]
    assert asked == ([] if job is CLOUD else ["print_repeated"] * 2)
    r = _reported(r, printer, sm, monkeypatch, third, job)
    assert sm.sent == ONCE and _totals() == (1, 31.52)
    _answer(True, sm)
    assert sm.sent == ONCE and _totals() == (1, 31.52)


GAPS = ["end", "idle", "idle later"]  # the Hub is away after the end; after it heard IDLE; it hears IDLE when it is back


def _after(gap, r, printer, sm, monkeypatch, how, job, why=None):
    """The next report of `job`, after this gap."""
    if gap == "idle":
        r.push({"gcode_state": "IDLE"})
    if gap == "idle later":
        r = _connect(r, printer, how, dict(job, gcode_state="IDLE"))
    return _reported(r, printer, sm, monkeypatch, how, job, why)


@pytest.mark.parametrize("job", [NO_ID, CLOUD], ids=["no id", "id"])
@pytest.mark.parametrize("how", ["reconnect", "restart"])
@pytest.mark.parametrize("one", GAPS)
@pytest.mark.parametrize("two", GAPS)
@pytest.mark.parametrize("why", [None, *TROUBLE, "settlement_interrupted"])
def test_three_reports_of_one_print_are_never_taken_off_twice_without_an_answer(printer, sm, monkeypatch, job, how, one, two, why):
    """The orders above with a third report, and each error in the middle one. Without an id, a report after an idle
    printer is a print of its own: then the last settled report is the one that must not come off twice."""
    r = printer()
    r.print_job(job=job)
    r = _after(one, r, printer, sm, monkeypatch, how, job, why)
    new = job is NO_ID and one != "end"         # the second report is a print of its own
    sent = 1 + (new and why is None)
    assert sm.sent == ONCE * sent
    r = _after(two, r, printer, sm, monkeypatch, how, job)
    asked = [e["why"] for e in usage.entries(SERIAL, 7) if "attempt" in e]
    if job is NO_ID and two != "end":           # so is the third one
        assert sm.sent == ONCE * (sent + 1)
    elif new and why is not None:               # it is the second one, for which nothing was taken off
        known = why not in ("spoolman_unreachable", "settlement_interrupted")   # which spools it had
        assert sm.sent == ONCE * (sent + known) and asked == ([] if known else ["other_spool"] * 2)
    else:
        assert sm.sent == ONCE * sent
        is_same = job is CLOUD and one == two == "end"
        assert asked[:2] == ([] if is_same else ["print_repeated"] * 2)
    before = list(sm.sent)
    _answer(True, sm)
    assert sm.sent == before


def test_a_print_with_an_id_after_a_damaged_note_and_an_idle_printer_asks(printer, sm, tmp_path):
    r = printer()
    r.print_job(job=CLOUD)
    r.close()
    _last(tmp_path).write_text("{")
    r = _connect(printer(IDLE), printer, "restart", CLOUD)
    _end(r)
    assert sm.sent == ONCE and _found() == ["None", "None", usage.UNCERTAIN, usage.UNCERTAIN]


@pytest.mark.parametrize("why", ["printer_unreachable", "settlement_interrupted"])
def test_a_print_is_not_taken_off_again_after_any_number_of_reports_in_trouble(printer, sm, monkeypatch, why):
    r = printer()
    r.print_job(job=NO_ID)
    for _ in range(3):
        r = _reported(r, printer, sm, monkeypatch, "restart", NO_ID, why)
    r = _reported(r, printer, sm, monkeypatch, "restart", NO_ID)
    assert sm.sent == ONCE and _found() == sorted(["None"] * 2 + [why] * 3 + [usage.UNCERTAIN] * 2)
    _answer(False, sm)                          # it was printed again
    assert sorted(sm.sent) == sorted(ONCE * 2) and _totals() == (2, 63.04)


def test_a_print_behind_a_damaged_note_is_not_taken_off_after_a_report_in_trouble(printer, sm, monkeypatch, tmp_path):
    """Nobody knows what the note named, so the report in trouble does not make the next one new."""
    r = printer()
    r.print_job(job=NO_ID)
    r.close()
    _last(tmp_path).write_text("{")
    for why in ("printer_unreachable", None):
        r = _reported(r, printer, sm, monkeypatch, "restart", NO_ID, why)
    assert sm.sent == ONCE and _found() == ["None", "None", *[usage.UNCERTAIN] * 2, "printer_unreachable"]


@pytest.mark.parametrize("job", [NO_ID, CLOUD], ids=["no id", "id"])
@pytest.mark.parametrize("why", TROUBLE)
def test_a_print_for_which_nothing_was_written_is_settled_when_it_is_reported_again(printer, sm, monkeypatch, job, why):
    r = printer()
    with monkeypatch.context() as trouble:
        _nothing_written(why, trouble, sm)
        r.print_job(job={k: v for k, v in job.items() if k != "mapping" or why != "no_mapping"})
    first = _found()
    assert set(first) == {why} and sm.sent == []
    r = _connect(r, printer, "reconnect", job)
    _end(r)
    if why == "spoolman_unreachable":           # nobody could see which spools it had
        assert sm.sent == [] and _found() == sorted([usage.UNCERTAIN] * 2 + first)
        _answer(False, sm)
    assert sorted(sm.sent) == sorted(ONCE) and _found() == sorted(["None", "None", *first])


AWAY = "spoolman_unreachable"  # the inventory did not answer: the entries have their grams, nothing was written


def _failed(printer, sm, monkeypatch, job, why):
    """A Hub whose first report of `job` ended with `why`."""
    r = printer()
    with monkeypatch.context() as trouble:
        _nothing_written(why, trouble, sm)
        r.print_job(job={k: v for k, v in job.items() if k != "mapping" or why != "no_mapping"})
    _again(r)                                   # what the Hub does after a stop
    return r


@pytest.mark.parametrize("job", [NO_ID, CLOUD], ids=["no id", "id"])
@pytest.mark.parametrize("how", ["reconnect", "restart"])
@pytest.mark.parametrize("why", [*TROUBLE, "settlement_interrupted"])
@pytest.mark.parametrize("taken", [True, False])
def test_the_totals_count_one_print_when_nothing_was_written_for_its_first_report(printer, sm, monkeypatch, job, how, why, taken):
    r = _failed(printer, sm, monkeypatch, job, why)
    assert _totals() == (1, 31.52 if why == AWAY else 0.0)
    for _ in range(2):                          # the second time it is a repeat of a settled print
        r = _reported(r, printer, sm, monkeypatch, how, job)
        assert _totals() == (1, 31.52)
    if why in (AWAY, "settlement_interrupted"):
        _answer(taken, sm)
        assert _totals() == ((1, 31.52) if taken or job is CLOUD else (2, 63.04))
    r.close()
    printer(IDLE)                               # the same from the files
    first = [e for e in usage.entries(SERIAL, 7) if e.get("error") == why]
    assert first and {e["why"] for e in first} == {"print_repeated"}


@pytest.mark.parametrize("second", TROUBLE)
def test_the_totals_keep_the_grams_of_the_report_that_knows_them(printer, sm, monkeypatch, second):
    """Three reports of one print, the second one in trouble as well."""
    r = _failed(printer, sm, monkeypatch, NO_ID, AWAY)
    r = _reported(r, printer, sm, monkeypatch, "reconnect", NO_ID, second)
    assert sm.sent == [] and _totals() == (1, 31.52)
    r = _reported(r, printer, sm, monkeypatch, "restart", NO_ID)
    assert _totals() == (1, 31.52)
    _answer(False, sm)
    assert sorted(sm.sent) == sorted(ONCE) and _totals() == (1, 31.52)


def test_a_print_that_was_settled_at_its_second_report_and_undone_is_in_no_total(printer, sm, monkeypatch):
    r = _failed(printer, sm, monkeypatch, CLOUD, AWAY)
    r = _reported(r, printer, sm, monkeypatch, "reconnect", CLOUD)
    _answer(False, sm)
    undone = usage._now()
    for e in usage.entries(SERIAL, 7):
        if not e.get("error"):
            usage._write_line(SERIAL, {"undo": e["id"], "at": usage._iso(undone)})
    assert usage.entries(SERIAL, 7, by="month")["months"] == []


@pytest.mark.parametrize("why", TROUBLE)
def test_two_prints_that_both_ended_in_an_error_stay_two_in_the_totals(printer, sm, monkeypatch, why):
    """The printer said that it prepared the second one, so it is a print of its own."""
    r = _failed(printer, sm, monkeypatch, NO_ID, why)
    r.push(dict(NO_ID, gcode_state="PREPARE"))
    r = _reported(r, printer, sm, monkeypatch, "reconnect", NO_ID, why)
    assert _totals()[0] == 2 and not any("why" in e for e in usage.entries(SERIAL, 7))


@pytest.mark.parametrize("why", ["printer_unreachable", "settlement_interrupted"])
def test_a_second_print_whose_start_was_not_heard_says_why_it_is_in_no_total(printer, sm, monkeypatch, why):
    r = printer()
    r.print_job(job=NO_ID)
    r = _reported(r, printer, sm, monkeypatch, "restart", NO_ID, why)
    r.tracker.recover()
    r.settled()
    failed = [e for e in usage.entries(SERIAL, 7) if e.get("error") == why]
    assert failed and all(e["why"] == "print_repeated" for e in failed) and _totals() == (1, 31.52)


@pytest.mark.parametrize("taken", [True, False])
def test_an_entry_in_trouble_of_a_repeat_says_it_is_in_no_total_only_while_it_is_in_none(printer, sm, taken):
    sm.change(OTHER, location=sm.service.get(API + f"spool/{B}").json()["location"])    # two spools claim slot HT-A
    r = printer()
    r.print_job(job=NO_ID)
    r = _connect(r, printer, "reconnect", NO_ID)
    _end(r)
    def trouble():                              # the newest entry of slot HT-A, the repeat's
        return next(e for e in usage.entries(SERIAL, 7) if e.get("error") == "ambiguous_spool").get("why")
    assert trouble() == "print_repeated" and _totals() == (1, 31.52)
    _answer(taken, sm)
    assert trouble() == ("print_repeated" if taken else None)
    assert _totals() == ((1, 31.52) if taken else (2, 63.04))


REPLACED = {**CHANGES,  # those, and a spool whose place in the inventory another one took
            "another spool with the same number": lambda sm: sm.change(A, registered="2026-12-01T00:00:00+00:00")}


@pytest.mark.parametrize("job", [NO_ID, CLOUD], ids=["no id", "id"])
@pytest.mark.parametrize("how", ["reconnect", "restart"])
@pytest.mark.parametrize("why", ["no_mapping", "printer_unreachable", "settlement_failed"])
@pytest.mark.parametrize("change", REPLACED)
def test_a_print_reported_again_asks_when_its_spool_is_not_as_it_was_at_the_first_report(printer, sm, monkeypatch, job, how, why, change):
    r = printer()
    r = _reported(r, printer, sm, monkeypatch, "reconnect", job, why)
    REPLACED[change](sm)
    r = _reported(r, printer, sm, monkeypatch, how, job)
    assert sm.sent == [(B, 9.6)] and _errors()["A2"] == (A, usage.UNCERTAIN, "other_spool")
    r = _reported(r, printer, sm, monkeypatch, how, job)        # and the next report takes nothing off either
    assert sm.sent == [(B, 9.6)]


@pytest.mark.parametrize("how", ["reconnect", "restart"])
def test_a_spool_put_into_the_empty_slot_after_the_first_report_is_not_charged_unasked(printer, sm, monkeypatch, how):
    sm.change(A, location="Shelf")
    r = _reported(printer(), printer, sm, monkeypatch, "reconnect", CLOUD, "printer_unreachable")
    sm.change(OTHER, location=status.location(NAME, "A2"))
    r = _reported(r, printer, sm, monkeypatch, how, CLOUD)
    assert sm.sent == [(B, 9.6)] and _errors()["A2"] == (OTHER, usage.UNCERTAIN, "other_spool")


@pytest.mark.parametrize("job", [NO_ID, CLOUD], ids=["no id", "id"])
@pytest.mark.parametrize("how", ["reconnect", "restart"])
def test_a_print_whose_spool_was_replaced_before_the_answer_asks_when_it_is_reported_again(printer, sm, monkeypatch, job, how):
    def lost(method, path, body=None, real=sm._request):
        if path.endswith("/use"):
            raise InventoryError("timeout", unsure=True)
        return real(method, path, body)
    r = printer()
    with monkeypatch.context() as away:
        away.setattr(sm, "_request", lost)
        r.print_job(job=job)
    for sid in (A, B):
        sm.change(sid, registered="2026-12-01T00:00:00+00:00")
    _answer(False, sm)
    assert _found() == ["spool_changed"] * 2
    for _ in range(2):
        r = _reported(r, printer, sm, monkeypatch, how, job)
        assert sm.sent == [] and {e["why"] for e in usage.entries(SERIAL, 7) if "attempt" in e} == {"print_repeated"}


def test_a_print_of_which_one_spool_was_taken_off_is_not_settled_again(printer, sm):
    """Only when none of its entries was written is nothing at stake."""
    r = printer()
    sm.change(OTHER, location=sm.service.get(API + f"spool/{B}").json()["location"])    # two spools claim slot HT-A
    r.print_job(job=CLOUD)
    assert sm.sent == ONCE[:1] and _found() == ["None", "ambiguous_spool"]
    r = _connect(r, printer, "reconnect", CLOUD)
    _end(r)
    assert sm.sent == ONCE[:1] and _found() == ["None", "ambiguous_spool", "print_repeated"]


def test_a_print_with_an_id_whose_earlier_entries_are_gone_asks(printer, sm, tmp_path):
    """The same id says the same print, but without its entries nobody can say whether its grams came off."""
    r = printer()
    r.print_job(job=CLOUD)
    for month in _last(tmp_path).parent.glob("2*.xml"):
        month.unlink()
    r = _connect(r, printer, "restart", CLOUD)
    _end(r)
    assert sm.sent == ONCE and [e.get("why") for e in usage.entries(SERIAL, 7)] == ["print_repeated"] * 2


def test_a_stop_before_the_plan_is_stored_leaves_the_print_to_be_settled(printer, sm, monkeypatch):
    """The note says `settled` only after the plan is on disk, so the printer's next report of it is settled."""
    class Stop(BaseException):
        pass

    def stop(*args):
        raise Stop
    r = printer()
    r.push(CLOUD)
    with monkeypatch.context() as cut:
        cut.setattr(settlement, "begin", stop)
        with pytest.raises(Stop):
            r.push({"gcode_state": "FINISH", "mc_percent": 100})
    r.close()
    r = printer(CLOUD)
    _end(r)
    assert sm.sent == ONCE and _found() == ["None", "None"]
