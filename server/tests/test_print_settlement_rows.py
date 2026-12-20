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
from spoolwarden.bridge import settlement, status, usage
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.inventory_database import import_inventory
from test_usage import JOB, NAME, SERIAL, TWO_COLOUR, build_3mf, calibrate, env, put, rig, sd  # noqa: F401 - fixtures

A, B = stops.A, stops.B  # the spools in the two slots of the child process's printer
OTHER = 73  # a spool on the shelf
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
        reply = self.service.request(method, "/api/v1/" + path, json=body)
        assert reply.status_code < 400, reply.text
        return reply.json()

    def change(self, sid, **fields):
        """Another person's change, past the Hub."""
        with closing(sqlite3.connect(self.db)) as conn:
            for key, value in fields.items():
                conn.execute(f"UPDATE spool SET payload=json_set(payload, '$.{key}', ?) WHERE id=?", (value, sid))
            conn.commit()

    def used(self):
        return {s["id"]: round(s["used_weight"], 2) for s in self.service.get("/api/v1/spool").json()}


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
