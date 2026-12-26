"""A spool number that belonged to another spool before: what Recently added and the usage log still name is not taken
for the spool that has the number now."""
import asyncio
import functools
import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest
from fakes.local_inventory import Local, make_inventory
from starlette.testclient import TestClient
from test_labels import FakeSm, kit_client, spool

from spoolwarden import intake_history, inventory, inventory_database, inventory_port, labels, spool_reuse
from spoolwarden.api import routes_bridge, routes_spools
from spoolwarden.bridge import registry
from spoolwarden.bridge.klipper import usage as klipper_usage
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.inventory import save_replay
from spoolwarden.inventory.provider import inventory_provider
from spoolwarden.native_inventory_service import create_app

BEFORE = "2020-01-01T00:00:00Z"     # earlier than the fake spool's `registered`
AFTER = "2027-01-01T00:00:00Z"      # later than it


def remembered(monkeypatch, number, at):
    """Recently added holds one record that saved spool `number` at `at`."""
    record = {"at": at, "saved": [{"spool_ids": [number]}]}
    monkeypatch.setattr(intake_history, "_ids_newest_first", lambda: ["r1"])
    monkeypatch.setattr(intake_history, "_load", lambda rid: record)


def test_a_number_only_label_of_a_reused_number_does_not_open_the_new_spool(monkeypatch):
    remembered(monkeypatch, 214, BEFORE)
    r = kit_client(FakeSm(spool(214)))[0].get("/s/214")
    assert r.status_code == 404 and r.json()["error"] == "number_reused"


def test_a_number_only_label_of_a_number_used_once_opens_its_spool(monkeypatch):
    remembered(monkeypatch, 214, AFTER)
    assert kit_client(FakeSm(spool(214)))[0].get("/s/214").status_code == 302


@pytest.mark.parametrize("entry, named", [
    ({"at": BEFORE}, False),
    ({"ended": 1577836800.0}, False),
    ({"at": AFTER, "spool_registered": BEFORE}, False),
    ({"at": AFTER}, True),
    ({"at": BEFORE, "spool_registered": "2026-11-12T14:05:03Z"}, True),
])
def test_the_usage_log_names_a_spool_only_on_its_own_entries(entry, named):
    got = inventory.with_spools([{"spool_id": 214, **entry}], FakeSm(spool(214)))[0]
    assert got["spool_id"] == 214 and (got["spool"] is not None) is named


@pytest.mark.parametrize("query, status", [({"label": "number"}, 404), ({}, 200)])
def test_the_app_asking_for_a_number_only_label_is_refused_a_reused_number(monkeypatch, query, status):
    remembered(monkeypatch, 214, BEFORE)
    monkeypatch.setattr(inventory_port, "inventory_provider", lambda sm: SimpleNamespace(get_spool=lambda _id: spool(214)))
    monkeypatch.setattr(routes_spools.inventory, "spool_view", lambda s: {"location": None})
    monkeypatch.setattr(labels, "_generation", lambda cfg: "gen")
    monkeypatch.setattr(labels, "reference", lambda *a: "ref")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(sm=None))),
                              path_params={"id": 214}, query_params=query)
    assert asyncio.run(routes_spools.spool_get(request)).status_code == status


# ---------------------------------------------------------------- the spool's own `registered`, not the record's time

@pytest.fixture
def native_hub(tmp_path, monkeypatch):
    """A Hub in files mode with the real inventory service, so that a save with an id runs."""
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    db = tmp_path / "native.db"
    make_inventory(db)
    with TestClient(create_app(db), base_url="http://localhost") as service:
        yield Local(service)


def keyed_save(client, count=2):
    item = {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000, "tare": 213,
            "density": 1.27, "count": count}
    rules = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2, "overflow": "Overflow",
             "sealed_location": "Sealed stock"}
    return save_replay.save_once(client, [item], rules, None, save_id="8efe3008-fde2-4e3b-b9a0-e8e7305f35db",
                                 scope="device:one", history={"source": "phone", "device": "a phone", "read_id": None, "tag": None})


def known(client, ids):
    return [spool_reuse.known_reused(inventory_provider(client).get_spool(n)) for n in ids]


def kept(client, made):
    """The record holds each spool's own `registered`."""
    return intake_history._load(made.history_id)["registered"] == {
        str(n): inventory_provider(client).get_spool(n)["registered"] for n in made.spool_ids}


def test_a_save_that_takes_over_a_second_has_its_own_spools(native_hub):
    native_hub.before = lambda method, path, body: path == "spool/save" and time.sleep(1.1)
    made = keyed_save(native_hub)
    assert known(native_hub, made.spool_ids) == [False, False] and kept(native_hub, made)
    assert len(intake_history.get(made.history_id)["saved"][0]["spool_ids"]) == 2


def test_a_save_finished_after_a_stop_has_its_own_spools(native_hub):
    class Stop(BaseException):
        """The process ends here."""

    def halt(method, path, body):
        if path == "spool/save":
            raise Stop

    native_hub.after = halt
    with pytest.raises(Stop):
        keyed_save(native_hub)
    native_hub.after = lambda *a: None
    time.sleep(1.1)
    made = keyed_save(native_hub)
    assert len(made.spool_ids) == 2 and known(native_hub, made.spool_ids) == [False, False] and kept(native_hub, made)


def test_a_save_without_an_id_keeps_each_spools_registered(native_hub):
    result = inventory.add_and_link(native_hub, [{"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA",
                                                  "color_hex": "8A8C8E", "net": 1000, "tare": 213, "density": 1.27,
                                                  "count": 1}], {"sealed_location": "Sealed stock"}, False, None)
    sid = result.spool_ids[0]
    rid = intake_history.record_save(result.saved, source="phone")
    spool_now = inventory_provider(native_hub).get_spool(sid)
    assert intake_history._load(rid)["registered"] == {str(sid): spool_now["registered"]}


@pytest.mark.parametrize("record, reused", [
    ({"at": "2026-05-01T10:00:00Z"}, False),                        # no `registered`: within the margin of the save
    ({"at": "2026-05-01T09:00:00Z"}, True),
    ({"at": "2026-05-01T10:00:00Z", "registered": {"214": "2026-05-01T09:59:59Z"}}, True),
    ({"at": BEFORE, "registered": {"214": "2026-05-01T10:05:00Z"}}, False),
])
def test_a_record_means_the_spool_it_says(record, reused):
    assert spool_reuse.other_than_saved(record, {"id": 214, "registered": "2026-05-01T10:05:00Z"}) is reused


# ---------------------------------------------------------------- the callers of the usage log

def slow_clock_entry(spool_number, registered):
    """A print's entry from a printer whose clock is an hour behind the Hub's."""
    ended = spool_reuse._seconds(registered) - 3600
    return {"id": "k-1", "job": "1", "file": "a.gcode", "status": "completed", "source": "moonraker", "ended": float(ended),
            "started": float(ended) - 60, "spool_id": spool_number, "grams": 5.0, "spool_registered": registered}


@pytest.mark.parametrize("family", ["klipper", "bambu"])
def test_a_print_keeps_its_spools_name_when_the_printers_clock_is_behind(monkeypatch, family):
    new = spool(214)
    entry = slow_clock_entry(214, new["registered"])
    klipper = SimpleNamespace(usage=functools.partial(KlipperFamily.usage, None))
    klipper_usage._write("kl1", [entry])
    monkeypatch.setattr(routes_bridge.usage, "entries", lambda serial, days, *, by=None, evidence=False: [
        entry if evidence else {k: v for k, v in entry.items() if k != "spool_registered"}])
    monkeypatch.setattr(routes_bridge, "_extension_method", lambda *a: None)
    monkeypatch.setattr(routes_bridge, "_klipper_of", lambda *a: klipper if family == "klipper" else None)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(sm=FakeSm(new), printers=None))),
                              query_params={"days": "366"}, path_params={"id": "kl1"})
    got = json.loads(asyncio.run(routes_bridge.usage_list(request)).body)["entries"][0]
    assert got["spool"]["id"] == 214 and "spool_registered" not in got


# ---------------------------------------------------------------- what only a usage log or a printer still names

def klipper_log(number, ended):
    """A registered Klipper printer whose usage log names spool `number` for a print that ended then."""
    pid = registry.add_klipper("Voron", "voron.example.com", 7125).serial
    klipper_usage._write(pid, [{"id": "k-1", "job": "1", "file": "a.gcode", "status": "completed", "source": "moonraker",
                                "ended": ended, "spool_id": number}])


def test_a_number_that_only_a_usage_log_names_is_known_as_reused(monkeypatch):
    klipper_log(214, float(spool_reuse._seconds(BEFORE)))
    monkeypatch.setattr(intake_history, "_ids_newest_first", lambda: [])
    r = kit_client(FakeSm(spool(214)))[0].get("/s/214")
    assert r.status_code == 404 and r.json()["error"] == "number_reused"


@pytest.mark.parametrize("behind, named", [(599, True), (601, False)])
def test_a_printers_clock_may_be_ten_minutes_behind(behind, named):
    new = spool(214)
    entry = {"spool_id": 214, "ended": float(spool_reuse._seconds(new["registered"]) - behind)}
    assert (inventory.with_spools([entry], FakeSm(new))[0]["spool"] is not None) is named


def test_the_highest_number_counts_usage_logs_and_printers(monkeypatch, moonraker):
    monkeypatch.setattr(intake_history, "_ids_newest_first", lambda: [])
    pid = registry.add_klipper("Voron", moonraker.host, moonraker.port).serial
    klipper_usage._write(pid, [{"id": "k-1", "job": "1", "file": "a.gcode", "status": "completed", "source": "moonraker",
                                "spool_id": 70}])
    assert spool_reuse.highest_number() == 70
    moonraker.set_spool(90)
    assert spool_reuse.highest_number() == 90


@pytest.mark.parametrize("given, number, next_free", [([], 57, 58), ([80], 57, 81), ([3], 57, 58)])
def test_numbering_starts_above_a_number_and_never_goes_back(tmp_path, given, number, next_free):
    """`given`: the numbers the inventory gave out before; with none it has no counter yet."""
    with closing(sqlite3.connect(tmp_path / "n.db")) as db:
        db.execute("CREATE TABLE spool (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)")
        for n in given:
            db.execute("INSERT INTO spool (id) VALUES (?)", (n,))
        db.execute("DELETE FROM spool")                      # the counter alone remembers them
        inventory_database.start_above(db, number)
        assert db.execute("INSERT INTO spool (name) VALUES ('x')").lastrowid == next_free
