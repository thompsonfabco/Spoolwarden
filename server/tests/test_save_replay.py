"""A save with an id: asked again, interrupted by answers that get lost, by a full disk, a closed or replaced inventory and
damaged records. The real stops of the process are in test_save_once.py."""
import errno
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from fakes.local_inventory import API, Local, make_inventory
from starlette.testclient import TestClient

from spoolwarden import datastore_mode as dm
from spoolwarden import demo, event_sink, events, intake_history, inventory, inventory_identity, pairing, status, tags, work_admission
from spoolwarden.inventory import save_records as records
from spoolwarden.inventory import save_replay
from spoolwarden.inventory_client import InventoryError
from spoolwarden.native_inventory_service import create_app

RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2, "overflow": "Overflow",
         "sealed_location": "Sealed stock"}  # where spools go
UID, UID2 = "A:B:C:D:E:F:1", "A:B:B:D:E:F:1"  # two tags
SAVE_ID, OTHER_ID = "8efe3008-fde2-4e3b-b9a0-e8e7305f35db", "4b7c2d2c-940b-43ec-8847-67a45acc7b45"  # two saves
SCOPE = "device:one"  # their sender
HISTORY = {"source": "phone", "device": "a phone", "read_id": None, "tag": None}  # what the route knows of a save
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows has no database modes")  # the mark of the POSIX-only cases
NO_ANSWER = InventoryError("no answer", unsure=True)  # the request left, and nothing came back
NOT_THERE = InventoryError("not reachable")  # nobody took the request


def item(**change):
    return {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000, "tare": 213,
            "density": 1.27, "count": 3, **change}


ONE = [item(count=1, sealed=False)]  # one opened spool, which can take a tag


class Rig:
    """The inventory, its client, the events and the history of one Hub."""

    def __init__(self, root, client):
        self.root, self.client = root, client  # the test's folder and the Hub's inventory client

    def save(self, items=None, uid=None, save_id=SAVE_ID, scope=SCOPE, **more):
        return save_replay.save_once(self.client, items or [item()], RULES, uid, save_id=save_id, scope=scope,
                                     **{"history": HISTORY, **more})

    def refused(self, kind, **more):
        with pytest.raises(kind) as refused:
            self.save(**more)
        return refused.value

    def spools(self):
        return self.client.get("spool?allow_archived=true")

    def sql(self, statement, *values):
        """A change of the inventory's file that no client can make."""
        with closing(sqlite3.connect(self.root / "native.db")) as conn:
            conn.execute(statement, values)
            conn.commit()

    def events(self, kind="spool.added"):
        return events.EventStore().read(kinds=kind)["events"]

    def history(self):
        return intake_history.list_records(ai=False)["records"]

    def files(self):
        return sorted(p.name for p in records.folder().iterdir()) if records.folder().is_dir() else []

    def record(self):
        key, = records.keys()
        return records.load(key)

    def check(self, spools=3):
        """Everything of the save is there once, and nothing is left to do."""
        assert len(self.spools()) == spools == len(self.events()) and len(self.history()) == 1
        assert len({e["data"]["save"] for e in self.events()}) == spools
        assert self.record()["phase"] == records.CLOSED and not records.is_kept(self.record()["key"])


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(records, "_kept", {})
    before = event_sink._sink
    event_sink.set_sink(event_sink.StoreSink(events.EventStore()))
    with TestClient(create_app(make_inventory(tmp_path / "native.db")), base_url="http://localhost") as service:
        yield Rig(tmp_path, Local(service))
    event_sink.set_sink(before)


def _mode(mode):
    dm.record_path().write_bytes(dm.render(dm.Record(mode=mode)))
    dm.forget_cache()


def _on_create(number, action):
    """A hook that does `action` at the request for spool `number`."""
    def hook(method, path, body):
        if method == "POST" and path == "spool/save" and body["number"] == number:
            action()
    return hook


def _raise(error):
    def act(*_args, **_kw):
        raise error
    return act


def _quiet(*_):
    """The hook that does nothing."""


def _break_events(monkeypatch, *, stored=False, at=0):
    """The event store fails from its `at`-th write on; `stored`: it fails after the event is written."""
    write, calls = events.EventStore.write, []

    def broken(self, *args, **kw):
        calls.append(args[0])
        if len(calls) <= at or (stored and len(calls) == at + 1):
            ev = write(self, *args, **kw)
            if len(calls) <= at:
                return ev
        raise OSError("the event store is down")
    monkeypatch.setattr(events.EventStore, "write", broken)


def _unfinished(rig, monkeypatch, *args):
    """A save whose spools are there and whose events are not: the file of its record."""
    with monkeypatch.context() as broken:
        _break_events(broken)
        rig.save(*args)
    path, = records.folder().iterdir()
    return path


# ---------------------------------------------------------------- asked again

def test_a_save_is_added_once_and_a_repeat_gets_the_same_answer(rig):
    with event_sink.acting({"type": "user", "id": "u1", "name": "Someone"}, batch="b-one"):
        first = rig.save()
    assert not first.finishing and first.history_id == rig.history()[0]["id"] and len(first.spool_ids) == 3
    again = rig.save()
    assert (again.spool_ids, again.items, again.lines, again.history_id) == (first.spool_ids, first.items, first.lines, first.history_id)
    rig.check()
    assert {(e["actor"]["id"], e["data"]["batch"], e["data"]["after_location"], e["data"]["after_grams"])
            for e in rig.events()} == {("u1", "b-one", rig.spools()[0]["location"], "1000")}
    assert all(e["data"]["inventory_authority"] and e["data"]["spool_registered"] for e in rig.events())


def test_the_same_content_under_a_new_id_or_another_sender_is_a_new_save(rig):
    assert len({*rig.save().spool_ids, *rig.save(save_id=OTHER_ID).spool_ids, *rig.save(scope="device:two").spool_ids}) == 9
    assert len(rig.spools()) == len(rig.events()) == 9 and len(rig.history()) == 3


def test_the_same_save_sent_many_times_at_once_is_one_save(rig):
    with ThreadPoolExecutor(6) as pool:
        answers = list(pool.map(lambda _: rig.save().spool_ids, range(6)))
    assert all(a == answers[0] for a in answers)
    rig.check()


def test_other_values_under_the_same_id_are_refused(rig):
    rig.save()
    for change in ({"items": [item(count=2)]}, {"items": [item(note="x")]}, {"uid": UID},
                   {"history": {**HISTORY, "weight": 5}}):
        assert rig.refused(save_replay.SaveConflict, **change).code == "save_conflict"
    rig.check()


@pytest.mark.parametrize("wrong", ["", "x", None, 7])
def test_a_wrong_id_writes_nothing(rig, wrong):
    rig.refused(ValueError, save_id=wrong)
    assert rig.spools() == [] and rig.files() == []


def test_items_that_cannot_be_added_leave_no_record(rig):
    rig.refused(inventory.ItemsInvalid, items=[item(net=0)])
    rig.refused(inventory.ItemsInvalid, items=[item(count=1, gross=100)])
    assert rig.spools() == [] and rig.files() == []


def test_a_spool_that_was_changed_since_stays_as_it_is(rig):
    ids = rig.save().spool_ids
    rig.client.patch(f"spool/{ids[0]}", {"location": "Drawer", "remaining_weight": 100, "comment": "mine"})
    rig.client.patch(f"spool/{ids[1]}", {"archived": True})
    before = rig.spools()
    assert rig.save().spool_ids == ids and rig.spools() == before
    rig.check()


def test_a_change_before_the_event_was_written_does_not_change_the_event(rig, monkeypatch):
    _unfinished(rig, monkeypatch)
    first = rig.spools()[0]
    rig.client.patch(f"spool/{first['id']}", {"location": "Drawer", "remaining_weight": 100, "archived": True})
    assert save_replay.recover(rig.client) is False
    rig.check()
    assert {(e["data"]["after_location"], e["data"]["after_grams"]) for e in rig.events()} == {(first["location"], "1000")}


# ---------------------------------------------------------------- what is finished later

@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("at", [0, 1, 2])
def test_an_event_that_failed_follows_once_whether_it_was_written_or_not(rig, monkeypatch, at, stored):
    with monkeypatch.context() as broken:
        _break_events(broken, at=at, stored=stored)
        assert rig.save().finishing is True
        with monkeypatch.context() as unreadable:
            unreadable.setattr(events.EventStore, "read", _raise(OSError("the event store is down")))
            assert rig.save().finishing is True
    assert len(rig.events()) == at + stored and rig.record()["phase"] == records.MADE
    assert save_replay.recover(rig.client) is False
    rig.check()
    assert rig.save().finishing is False


def test_a_retry_and_the_keeper_at_the_same_moment_write_each_event_once(rig, monkeypatch):
    _unfinished(rig, monkeypatch)
    start = threading.Barrier(6)

    def work(n):
        start.wait()
        return save_replay.recover(rig.client) if n % 2 else rig.save().spool_ids
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(work, range(6)))
    rig.check()


def test_events_that_are_not_recorded_stay_unrecorded_after_recording_is_on_again(rig, monkeypatch):
    with monkeypatch.context() as off:
        off.setattr(event_sink, "_should_audit", lambda kind: False)
        assert rig.save().finishing is False
    assert rig.save().finishing is False and save_replay.recover(rig.client) is False
    assert rig.events() == [] and len(rig.spools()) == 3 and len(rig.history()) == 1


def test_the_history_is_tried_again_and_written_once(rig, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(intake_history, "_write_record", _raise(OSError(errno.EIO, "a fault of the disk")))
        assert rig.save().finishing is True and rig.history() == []
    assert len(rig.events()) == 3                       # the activity does not wait for the history
    assert save_replay.recover(rig.client) is False
    rig.check()


def test_no_history_is_kept_when_the_owner_keeps_none(rig, monkeypatch):
    with monkeypatch.context() as none:
        none.setattr(intake_history, "keep", lambda cfg=None: 0)
        assert rig.save().history_id is None
    assert rig.save().finishing is False and rig.history() == [] and rig.record()["phase"] == records.CLOSED


def test_the_keeper_finishes_by_itself(rig, monkeypatch):
    monkeypatch.setattr(save_replay, "RETRY_S", 0.05)
    keeper = save_replay.Keeper(rig.client)
    keeper.start()
    try:
        with monkeypatch.context() as broken:
            _break_events(broken)
            rig.save()
            assert rig.record()["phase"] == records.MADE
        end = time.monotonic() + 20
        while rig.record()["phase"] != records.CLOSED:
            assert time.monotonic() < end, "not finished in time"
            time.sleep(0.02)
    finally:
        keeper.stop()
    rig.check()
    keeper.later()
    assert save_replay._keeper is None and (keeper._timer is None or keeper._timer.finished.is_set())


# ---------------------------------------------------------------- answers that get lost and refusals

@pytest.mark.parametrize("number", [0, 1, 2])
@pytest.mark.parametrize("hook", ["before", "after"])
def test_a_lost_answer_makes_no_second_spool(rig, hook, number):
    lost = []

    def once():
        if not lost:
            lost.append(1)
            raise NO_ANSWER
    setattr(rig.client, hook, _on_create(number, once))
    assert len(rig.save().spool_ids) == 3 and lost
    rig.check()


@pytest.mark.parametrize("number", [0, 1, 2])
@pytest.mark.parametrize("hook", ["before", "after"])
@pytest.mark.parametrize("by", ["keeper", "client"])
def test_an_inventory_that_stops_answering_is_finished_later(rig, hook, number, by):
    setattr(rig.client, hook, _on_create(number, _raise(NO_ANSWER)))
    pending = rig.refused(save_replay.SavePending)
    made = number + (hook == "after")
    assert len(pending.spool_ids) == made == len(rig.spools()) and pending.total == 3
    assert pending.code == ("save_pending" if made else "save_unknown") and rig.events() == []
    setattr(rig.client, hook, _quiet)
    if by == "keeper":
        assert save_replay.recover(rig.client) is False
        if not made:
            assert rig.files() == [] and rig.spools() == []
    assert len(rig.save().spool_ids) == 3
    rig.check()


def test_a_save_that_made_nothing_is_off_and_its_id_is_free(rig):
    rig.client.before = _on_create(0, _raise(NOT_THERE))
    rig.refused(save_replay.SaveUnavailable)
    assert rig.files() == [] and rig.spools() == []
    rig.client.before = _quiet
    rig.save()
    rig.check()


@pytest.mark.parametrize("number", [1, 2])
def test_a_refusal_part_way_ends_the_save_with_what_was_made(rig, number):
    said = {"message": "The shelf is gone."}
    rig.client.before = _on_create(number, _raise(InventoryError("no", status=422, body=said)))
    partly = rig.refused(save_replay.SavePartly)
    assert len(partly.spool_ids) == number and partly.total == 3 and said["message"] in str(partly)
    rig.client.before = _quiet
    assert rig.refused(save_replay.SavePartly).spool_ids == partly.spool_ids
    assert save_replay.recover(rig.client) is False
    rig.check(spools=number)
    saved, = intake_history._load(rig.history()[0]["id"])["saved"]
    assert saved["spool_ids"] == partly.spool_ids


def test_a_refusal_of_the_first_spool_adds_nothing(rig):
    rig.client.before = _on_create(0, _raise(InventoryError("no", status=422)))
    rig.refused(inventory.AddFailed)
    assert rig.spools() == rig.events() == rig.files() == []


# ---------------------------------------------------------------- the tag

def test_the_tag_is_linked_and_opening_is_told_once(rig, monkeypatch):
    _unfinished(rig, monkeypatch, ONE, UID)
    save_replay.recover(rig.client)
    sid, = rig.save(ONE, UID).spool_ids
    assert tags.stored(rig.client.get(f"spool/{sid}")) == tags.normalize_uid(UID)
    rig.check(spools=1)
    opened, = rig.events("spool.opened")
    assert opened["data"]["after_tag"] == tags.normalize_uid(UID) and opened["data"]["spool"] == str(sid)


def test_the_events_are_those_of_an_add_without_an_id(rig):
    items = [item(count=1, sealed=False, gross=700, note="n", spool_note="mine")]
    rig.save(items, UID)
    inventory.add_and_link(rig.client, items, RULES, False, UID2)
    for kind in ("spool.added", "spool.opened"):
        mine, plain = (e["data"] for e in rig.events(kind))
        differ = {k for k in {*plain, *mine} if plain.get(k) != mine.get(k)}
        assert differ <= {"save", "spool", "spool_registered", "batch", "after_tag", "after_location", "before_location"}, differ


def test_a_sealed_spool_keeps_its_seal_when_asked(rig):
    sid, = rig.save([item(count=1, sealed=True)], UID, keep_sealed=True).spool_ids
    row = rig.client.get(f"spool/{sid}")
    assert tags.stored(row) == tags.normalize_uid(UID) and not row.get("first_used") and rig.events("spool.opened") == []


def test_a_tag_is_not_linked_to_more_than_one_spool(rig):
    answer = rig.save([item(count=2, sealed=False)], UID)
    assert any("tag not linked" in line for line in answer.lines) and not any(tags.stored(s) for s in rig.spools())


def test_a_tag_that_was_taken_before_the_link_is_left_where_it_is(rig):
    def taken():
        body = {"filament_id": 1, "extra": {"nfc_id": json.dumps(tags.normalize_uid(UID))}}
        assert rig.client.service.post(API + "spool", json=body).status_code < 300
    rig.client.after = _on_create(0, taken)
    answer = rig.save(ONE, UID)
    rig.client.after = _quiet
    sid, = answer.spool_ids
    assert answer.tag_refused and not tags.stored(rig.client.get(f"spool/{sid}"))
    assert rig.save(ONE, UID).tag_refused == answer.tag_refused
    assert len(rig.events()) == 1 and rig.events("spool.opened") == []


@pytest.mark.parametrize("hook", ["before", "after"])
@pytest.mark.parametrize("by", ["keeper", "client"])
def test_a_link_without_an_answer_is_finished_later(rig, hook, by):
    def lost(method, path, body):
        if method == "PATCH" and (body or {}).get("extra", {}).get("nfc_id"):
            raise NO_ANSWER
    setattr(rig.client, hook, lost)
    sid, = rig.refused(save_replay.SavePending, items=ONE, uid=UID).spool_ids
    setattr(rig.client, hook, _quiet)
    if by == "keeper":
        assert save_replay.recover(rig.client) is False
    assert rig.save(ONE, UID).spool_ids == [sid] and tags.stored(rig.client.get(f"spool/{sid}")) == tags.normalize_uid(UID)
    rig.check(spools=1)
    assert len(rig.events("spool.opened")) == 1


def test_the_tag_of_an_unfinished_save_is_for_nobody_else(rig):
    other, = inventory.add_spools(rig.client, [item(count=1, name="Another")], RULES, dry=False).spool_ids

    def lost(method, path, body):
        if method == "PATCH" and (body or {}).get("extra", {}).get("nfc_id"):
            raise NO_ANSWER
    rig.client.before = lost
    sid, = rig.refused(save_replay.SavePending, items=ONE, uid=UID).spool_ids
    rig.client.before = _quiet
    before = rig.spools()
    for take in (lambda: inventory.link_tag(rig.client, other, UID, force=True, dry=False),
                 lambda: inventory.add_and_link(rig.client, ONE, RULES, False, UID),
                 lambda: rig.save(ONE, UID, save_id=OTHER_ID)):
        with pytest.raises(inventory.TagReserved):
            take()
    assert rig.spools() == before
    assert save_replay.recover(rig.client) is False
    assert tags.stored(rig.client.get(f"spool/{sid}")) == tags.normalize_uid(UID)
    with pytest.raises(inventory.TagConflict) as taken:       # now it is the first save's spool that has it
        inventory.link_tag(rig.client, other, UID, force=False, dry=False)
    assert taken.value.reason == "tag_on_other_spool"


# ---------------------------------------------------------------- another inventory, a closed one, an old one

def test_a_snapshot_from_before_the_save_is_not_filled_again(rig):
    rig.save()
    rig.sql("DELETE FROM spool")                        # as a copy of the file from before the save has it
    assert rig.refused(save_replay.SaveLost).code == "save_lost"
    assert save_replay.recover(rig.client) is False and rig.spools() == []


def test_a_number_that_another_spool_took_is_not_the_saves_spool(rig):
    rig.save(ONE)
    rig.sql("UPDATE spool SET payload=json_set(json_remove(payload, '$._sw_save'), '$.registered', '2026-12-01T00:00:00+00:00')")
    rig.refused(save_replay.SaveLost, items=ONE)


def test_an_event_is_told_only_of_a_spool_that_is_still_the_saves(rig, monkeypatch):
    _unfinished(rig, monkeypatch)
    first, *others = [s["id"] for s in rig.spools()]
    rig.sql("DELETE FROM spool WHERE id=?", first)
    assert save_replay.recover(rig.client) is False
    assert [e["data"]["spool"] for e in rig.events()] == [str(i) for i in others] and rig.record()["phase"] == records.CLOSED
    rig.refused(save_replay.SaveLost)


@pytest.mark.parametrize("by", ["keeper", "client"])
def test_a_replaced_inventory_gets_nothing_of_an_unfinished_save(rig, by):
    rig.client.before = _on_create(1, _raise(NOT_THERE))
    rig.refused(save_replay.SavePending)
    rig.client.before = _quiet
    inventory_identity._new_epoch(inventory_identity._epoch_path("native", "http://localhost", False))
    if by == "keeper":
        assert save_replay.recover(rig.client) is False and rig.record()["outcome"] == "replaced"
    assert rig.refused(save_replay.SaveReplaced).code == "save_replaced"
    assert save_replay.recover(rig.client) is False
    assert len(rig.spools()) == 1 and rig.events() == [] and rig.history() == []


def test_an_inventory_in_maintenance_takes_nothing_and_the_save_works_after_it(rig):
    with work_admission.lease(work_admission.inventory_lock(rig.root / "native.db"), exclusive=True):
        assert "maintenance" in str(rig.refused(save_replay.SaveUnavailable))
        assert rig.files() == []
    assert rig.spools() == []
    rig.save()
    rig.check()


@posix_only
@pytest.mark.datastore_record
@pytest.mark.parametrize("mode", [dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_a_database_that_is_moved_or_repaired_gets_nothing_until_it_is_back(rig, monkeypatch, mode):
    monkeypatch.setattr(dm, "record_path", lambda: rig.root / dm.RECORD_NAME)
    _mode(dm.HOME)
    _unfinished(rig, monkeypatch)
    before = rig.files(), rig.record()
    _mode(mode)
    with pytest.raises(dm.DatastoreRefused):
        rig.save(save_id=OTHER_ID)
    assert save_replay.recover(rig.client) is True and "hub.saves" in {r.key for r in status.save_rows()}
    _mode(dm.HOME)
    assert (rig.files(), rig.record()) == before and len(rig.spools()) == 3
    assert save_replay.recover(rig.client) is False
    rig.check()
    dm.forget_cache()


@posix_only
@pytest.mark.datastore_record
def test_the_enterprise_database_does_not_read_the_record_files(rig, monkeypatch):
    from spoolwarden.inventory import save_intent
    monkeypatch.setattr(dm, "record_path", lambda: rig.root / dm.RECORD_NAME)
    _mode(dm.HOME)
    path = _unfinished(rig, monkeypatch, ONE, UID)
    path.write_text("damaged")
    _mode(dm.ENTERPRISE_PG)
    # In ENTERPRISE_PG, recover() and holder() ask the PG inventory (save_intent) and the database's records, which are
    # none here; the file of before stays as it is.
    asked = []                                              # what reached the delegates, in order
    intent = {"producer": "web", "save_id": "a" * 32}       # the unfinished save the PG inventory answers with

    class Provider:
        def save_intent(self, uid=None):
            asked.append(uid)
            return intent

    monkeypatch.setattr(save_intent, "recover", lambda sm: asked.append(sm) or True)
    monkeypatch.setattr(records, "inventory_provider", lambda sm: Provider())
    monkeypatch.setattr(records, "_in_db", lambda name, *a, **k: [])
    assert save_replay.recover(rig.client) is True
    assert records.holder(rig.client, tags.normalize_uid(UID)) == records.key_of("web", "a" * 32)
    assert asked == [rig.client, tags.normalize_uid(UID)] and path.read_text() == "damaged"
    dm.forget_cache()


@posix_only
@pytest.mark.datastore_record
@pytest.mark.parametrize("act", [lambda rec: records.store(rec), lambda rec: records.load(rec["key"]), lambda rec: records.tidy(),
                                 lambda rec: records.remove(rec["key"]), lambda rec: records.set_aside(rec["key"])])
def test_a_sealed_record_is_neither_read_nor_changed(rig, monkeypatch, act):
    monkeypatch.setattr(dm, "record_path", lambda: rig.root / dm.RECORD_NAME)
    _mode(dm.HOME)
    path = _unfinished(rig, monkeypatch)
    rec, before = rig.record(), path.read_bytes()
    seal = dm.seal_path(path)
    seal.parent.mkdir(parents=True, exist_ok=True)
    seal.write_text("c1", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as refused:
        act(rec)
    assert "I30" in refused.value.detail and path.read_bytes() == before
    dm.forget_cache()


def test_maintenance_in_the_middle_of_a_save_is_waited_for(rig):
    busy = InventoryError("busy", status=503, body={"code": "inventory_maintenance", "message": "busy"})
    rig.client.before = _on_create(1, _raise(busy))
    assert len(rig.refused(save_replay.SavePending).spool_ids) == 1
    assert save_replay.recover(rig.client) is True and len(rig.spools()) == 1
    rig.client.before = _quiet
    assert save_replay.recover(rig.client) is False
    rig.check()


@pytest.mark.parametrize("old", ["another inventory", "an older service"])
def test_an_inventory_that_cannot_mark_spools_refuses_the_id_and_takes_a_plain_add(rig, old):
    if old == "another inventory":
        rig.client.inventory_backend_key = "contributed"
    else:
        ask = rig.client._request
        rig.client._request = lambda method, path, body=None: ask(method, path.split("?save_replay")[0], body)
    assert rig.refused(save_replay.SaveUnsupported).code == "save_unsupported"
    assert rig.spools() == [] and rig.files() == []
    assert len(inventory.add_and_link(rig.client, [item()], RULES, False, None).spool_ids) == 3


def test_the_demo_takes_no_save_and_leaves_the_records_alone(rig, monkeypatch):
    path = _unfinished(rig, monkeypatch)
    before = path.read_bytes()
    with monkeypatch.context() as on:
        on.setattr(demo, "is_on", lambda: True)
        rig.refused(save_replay.SaveUnsupported)
        assert save_replay.recover(rig.client) is True
    assert path.read_bytes() == before and save_replay.recover(rig.client) is False
    rig.check()


# ---------------------------------------------------------------- the records

class Disk:
    """The state folder's disk: full from the `at`-th record write on."""

    def __init__(self, monkeypatch, at):
        self.at, self.writes = at, 0  # `at` None: not full
        write = pairing._write_atomic

        def guarded(path, *args, **kw):
            if Path(path).parent == records.folder():
                self.writes += 1
                if self.at is not None and self.writes >= self.at:
                    raise OSError(errno.ENOSPC, "No space left on device")
            return write(path, *args, **kw)
        monkeypatch.setattr(pairing, "_write_atomic", guarded)


def test_a_full_disk_before_the_save_writes_nothing(rig, monkeypatch):
    disk = Disk(monkeypatch, at=1)
    assert rig.refused(save_replay.SaveNoSpace).code == "save_no_space"
    assert rig.spools() == [] and rig.client.get("vendor") == [] and rig.files() == []
    disk.at = None
    rig.save()
    rig.check()


@pytest.mark.parametrize("by", ["keeper", "client", "restart"])
@pytest.mark.parametrize("at", [2, 3])
def test_a_disk_that_fills_up_during_the_save_delays_only_the_record(rig, monkeypatch, at, by):
    disk = Disk(monkeypatch, at=at)
    answer = rig.save()
    assert answer.finishing and len(answer.spool_ids) == 3
    row, = [r for r in status.save_rows() if r.key == "hub.saves-unsaved"]
    assert row.state == status.FAIL and "1" in row.text
    assert save_replay.recover(rig.client) is True
    disk.at = None
    if by == "restart":                                 # the memory is gone; the marks and the first record are not
        records._kept.clear()
    assert (rig.save().finishing if by == "client" else save_replay.recover(rig.client)) is False
    rig.check()
    assert list(status.save_rows()) == []


DAMAGE = {  # the name of a damage -> the record's text with it
    "cut": lambda text: text[:len(text) // 2], "empty": lambda text: "",
    "another root": lambda text: text.replace("intake-save", "x"),
    "unknown phase": lambda text: text.replace("made", "elsewhere"), "no phase": lambda text: text.replace("phase", "phrase"),
    "another save's": lambda text: text.replace(records.key_of(SCOPE, SAVE_ID), "0" * 64)}


@pytest.mark.parametrize("by", ["keeper", "client"])
@pytest.mark.parametrize("damage", DAMAGE)
def test_a_damaged_record_is_shown_and_makes_no_second_spool(rig, monkeypatch, damage, by):
    path = _unfinished(rig, monkeypatch)
    whole = path.read_text(encoding="utf-8")
    path.write_text(DAMAGE[damage](whole), encoding="utf-8")
    assert path.read_text(encoding="utf-8") != whole
    if by == "keeper":
        save_replay.recover(rig.client)
    assert len(rig.save().spool_ids) == 3 and len(rig.spools()) == 3
    assert rig.files() == [path.name + ".unreadable"] and rig.events() == []
    rows = {r.key: r for r in status.save_rows()}
    assert rows["hub.saves-damaged"].state == status.FAIL and path.name in rows["hub.saves-file.0"].text


def test_the_record_of_a_newer_release_is_left_alone(rig, monkeypatch):
    path = _unfinished(rig, monkeypatch)
    newer = path.read_text(encoding="utf-8").replace('intake-save version="1"', 'intake-save version="2"').replace("made", "elsewhere")
    path.write_text(newer, encoding="utf-8")
    assert save_replay.recover(rig.client) is False
    rig.refused(save_replay.SaveUnavailable)
    assert path.read_text(encoding="utf-8") == newer and len(rig.spools()) == 3 and rig.events() == []
    assert "hub.saves-newer" in {r.key for r in status.save_rows()}


def test_a_lost_record_of_a_part_of_the_spools_creates_nothing(rig):
    rig.client.before = _on_create(2, _raise(NOT_THERE))
    rig.refused(save_replay.SavePending)
    rig.client.before = _quiet
    path, = records.folder().iterdir()
    path.unlink()
    assert len(rig.refused(save_replay.SavePartly).spool_ids) == 2 and len(rig.spools()) == 2


# ---------------------------------------------------------------- what a person did while the save waited

def _stopped_at(rig, number, **more):
    """A save that the inventory stopped answering at spool `number`."""
    rig.client.before = _on_create(number, _raise(NOT_THERE))
    rig.refused(save_replay.SavePending, **more)
    rig.client.before = _quiet


def _go_on(rig, by, **more):
    if by == "keeper":
        assert save_replay.recover(rig.client) is False
    return rig.save(**more)


def _filaments(rig):
    return [s["filament"]["id"] for s in rig.spools()]


@pytest.mark.parametrize("by", ["keeper", "client"])
def test_the_missing_spools_get_the_filament_the_save_began_with(rig, by):
    _stopped_at(rig, 1)
    first, = rig.spools()
    used = first["filament"]["id"]
    black = rig.client.post("filament", {"name": "PETG Black", "material": "PETG", "density": 1.27, "diameter": 1.75, "weight": 1000,
                                         "vendor_id": first["filament"]["vendor"]["id"]})["id"]
    rig.client.patch(f"spool/{first['id']}", {"filament_id": black})
    ids = _go_on(rig, by).spool_ids
    rig.check()
    assert _filaments(rig) == [black, used, used] and len(ids) == 3
    saved, = intake_history._load(rig.history()[0]["id"])["saved"]
    assert saved["filament_id"] == used and saved["spool_ids"] == ids
    assert {e["subject"]["name"] for e in rig.events()} == {event_sink.spool_event("spool.added", {**first, "filament": {
        **first["filament"]}}, first["id"])[0]["name"]}


@pytest.mark.parametrize("by", ["keeper", "client"])
@pytest.mark.parametrize("stop", [1, 2])
def test_a_filament_that_was_renamed_is_still_the_one_of_the_save(rig, stop, by):
    two = [item(count=2), item(count=1, note="second line")]
    _stopped_at(rig, stop, items=two)
    used = rig.spools()[0]["filament"]["id"]
    rig.client.patch(f"filament/{used}", {"name": "PLA+ Gray"})
    _go_on(rig, by, items=two)
    rig.check()
    assert _filaments(rig) == [used] * 3 and "PLA+ Grey" not in {f["name"] for f in rig.client.get("filament")}


@pytest.mark.parametrize("by", ["keeper", "client"])
def test_the_rest_is_not_made_when_the_filament_was_deleted(rig, by):
    _stopped_at(rig, 1)
    first, = rig.spools()
    other = rig.client.post("filament", {**{k: first["filament"][k] for k in ("material", "density", "diameter", "weight")}, "name": "Other"})["id"]
    rig.client.patch(f"spool/{first['id']}", {"filament_id": other})
    rig.sql("DELETE FROM filament WHERE id=?", first["filament"]["id"])
    if by == "keeper":
        assert save_replay.recover(rig.client) is False
    partly = rig.refused(save_replay.SavePartly)
    assert partly.spool_ids == [first["id"]] and "its filament was deleted" in str(partly)
    assert rig.refused(save_replay.SavePartly).spool_ids == [first["id"]]
    rig.check(spools=1)


def test_a_filament_only_a_stopped_hub_knew_is_taken_from_the_spool_while_that_still_fits(rig):
    for change, made in (({}, 3), ({"name": "Something else"}, 1)):
        _stopped_at(rig, 1, save_id=SAVE_ID if made == 3 else OTHER_ID)
        rec = next(r for r in map(records.load, records.keys()) if r["phase"] == records.PLANNED)
        records.store({**rec, "filaments": {}})
        if change:
            rig.client.patch(f"filament/{rec['filaments']['0']}", change)
        assert save_replay.recover(rig.client) is False
        assert len(records.load(rec["key"])["rows"]) == made


@pytest.mark.parametrize("left", [0, 1, 2])
@pytest.mark.parametrize("by", ["keeper", "client"])
def test_a_spool_the_record_knows_is_not_made_again_when_it_is_gone(rig, by, left):
    _stopped_at(rig, 2)
    for spool in rig.spools()[left:]:
        rig.sql("DELETE FROM spool WHERE id=?", spool["id"])
    if left == 2:
        _go_on(rig, by)
        return rig.check()
    if by == "keeper":
        assert save_replay.recover(rig.client) is False and rig.record()["outcome"] == "lost"
    for _ in range(2):
        rig.refused(save_replay.SaveLost)
    assert len(rig.spools()) == left and rig.record()["phase"] == records.CLOSED


def test_an_old_id_whose_spools_are_gone_makes_nothing(rig):
    rig.save()
    records.tidy(time.time() + records.KEEP_S + 60)
    assert records.keys() == [] and len(rig.save().spool_ids) == 3
    rig.sql("DELETE FROM spool")
    rig.refused(save_replay.SaveLost)
    assert rig.spools() == []


# ---------------------------------------------------------------- a save that cannot go on

def _waiting():
    return [r for r in status.save_rows() if r.key.startswith("hub.saves-waiting")]


def _no_link(method, path, body):
    if method == "PATCH" and (body or {}).get("extra", {}).get("nfc_id"):
        raise InventoryError("internal error", status=500)


@pytest.mark.parametrize("error", [InventoryError("internal error", status=500), KeyError("nothing natural")])
def test_a_save_that_cannot_go_on_is_shown_with_its_reason_and_can_be_given_up(rig, monkeypatch, error):
    def fails(method, path, body):
        if method == "PATCH" and (body or {}).get("extra", {}).get("nfc_id"):
            raise error
    looks = []
    monkeypatch.setattr(save_replay, "look_again", lambda: looks.append(1))
    rig.client.before = fails
    sid, = rig.refused(save_replay.SavePending, items=ONE, uid=UID).spool_ids
    assert looks
    for _ in range(records.LOOKS):
        assert _waiting() == []
        assert save_replay.recover(rig.client) is True
    row, tag = _waiting()
    assert row.state == status.FAIL and "1 of 1" in row.text and (str(error) in row.text or "nothing natural" in row.text)
    assert tags.normalize_uid(UID) in tag.text
    before = rig.record()
    assert save_replay.recover(rig.client) is True and rig.record() == before      # shown once: no more writes
    rig.client.before = _quiet
    number = row.action.partition(":")[2]
    with pytest.raises(inventory.TagReserved):
        inventory.add_and_link(rig.client, ONE, RULES, False, UID)
    assert not save_replay.give_up("") and not save_replay.give_up("f" * records.SHOWN)
    assert save_replay.give_up(number) and not save_replay.give_up(number)
    assert _waiting() == [] and save_replay.recover(rig.client) is False
    given_up = rig.refused(save_replay.SaveGivenUp, items=ONE, uid=UID)
    assert given_up.spool_ids == [sid] and len(rig.spools()) == 1
    assert len(inventory.add_and_link(rig.client, ONE, RULES, False, UID).spool_ids) == 1       # the tag is free


@pytest.mark.parametrize("trouble", [None, "for a moment"])
def test_giving_up_a_save_that_just_got_through_keeps_its_history(rig, monkeypatch, trouble):
    """The person sees it in Checks and presses Give up after the keeper linked the tag and before it wrote the rest."""
    rig.client.before = _no_link
    rig.refused(save_replay.SavePending, items=ONE, uid=UID)
    for _ in range(records.LOOKS):
        save_replay.recover(rig.client)
    row, _tag = _waiting()
    rig.client.before = _quiet
    finish, said = save_replay.finish, []

    def pressed(key, **kw):                 # the person is faster than what follows the save
        monkeypatch.setattr(save_replay, "finish", finish)
        with monkeypatch.context() as broken:
            if trouble:
                _break_events(broken)
            said.append(save_replay.give_up(row.action.partition(":")[2]))
        return finish(key, **kw)
    monkeypatch.setattr(save_replay, "finish", pressed)
    save_replay.recover(rig.client)
    assert said == [False]
    assert save_replay.recover(rig.client) is False and _waiting() == []
    rig.check(spools=1)
    assert len(rig.events("spool.opened")) == 1


def test_a_save_that_gets_through_is_no_longer_shown(rig):
    rig.client.before = _no_link
    rig.refused(save_replay.SavePending, items=ONE, uid=UID)
    for _ in range(records.LOOKS):
        save_replay.recover(rig.client)
    assert _waiting()
    rig.client.before = _quiet
    assert save_replay.recover(rig.client) is False and _waiting() == []
    rig.check(spools=1)


def test_events_that_never_get_through_are_shown_and_can_be_given_up(rig, monkeypatch):
    with monkeypatch.context() as broken:
        _break_events(broken)
        ids = rig.save().spool_ids
        for _ in range(records.LOOKS):
            assert save_replay.recover(rig.client) is True
        row, = _waiting()
        assert "3 of 3" in row.text and "activity" in row.text
        assert save_replay.give_up(row.action.partition(":")[2])
    assert save_replay.recover(rig.client) is False and rig.events() == []
    assert rig.save().spool_ids == ids                  # its spools are all there: the repeat is answered with them


@pytest.mark.parametrize("where", ["filaments", "spools", "tag"])
def test_an_error_nobody_thought_of_leaves_no_reservation_behind(rig, monkeypatch, where):
    module, name = {"filaments": (save_replay.mutations, "_new_filament"), "spools": (save_replay.mutations, "_item_result"),
                    "tag": (inventory, "link_tag")}[where]
    with monkeypatch.context() as broken:
        broken.setattr(module, name, _raise(KeyError("nothing natural")))
        refused = rig.refused(save_replay.SaveError, items=ONE, uid=UID)
    assert refused.code == ("save_unavailable" if where == "filaments" else "save_pending")
    assert (records.holder(rig.client, tags.normalize_uid(UID)) is None) is (where == "filaments")
    assert save_replay.recover(rig.client) is False
    assert records.holder(rig.client, tags.normalize_uid(UID)) is None
    sid, = rig.save(ONE, UID).spool_ids
    assert tags.stored(rig.client.get(f"spool/{sid}")) == tags.normalize_uid(UID)
    rig.check(spools=1)


@pytest.mark.parametrize("phase", ["planned", "made"])
def test_one_wrong_character_in_a_record_reaches_nobody_as_an_error(rig, monkeypatch, phase):
    if phase == "made":
        path = _unfinished(rig, monkeypatch, ONE, UID)
    else:
        rig.client.before = _no_link
        rig.refused(save_replay.SavePending, items=ONE, uid=UID)
        rig.client.before = _quiet
        path = records._path(records.keys()[0])
    whole, spools = path.read_bytes(), rig.spools()
    for n, at in enumerate(range(0, len(whole), 97)):
        path.write_bytes(whole[:at] + (b"#" if whole[at:at + 1] != b"#" else b"+") + whole[at + 1:])
        if n % 2:
            assert save_replay.recover(rig.client) is False
        answer = rig.save(ONE, UID)
        assert answer.spool_ids == [spools[0]["id"]] and rig.spools() == spools
        aside, = records.folder().glob("*.unreadable")
        assert "hub.saves-damaged" in {r.key for r in status.save_rows()}
        aside.unlink()


def test_old_records_go_while_the_hub_runs_well(rig, monkeypatch):
    monkeypatch.setattr(save_replay, "TIDY_S", 0.05)
    keeper = save_replay.Keeper(rig.client)
    keeper.start()
    try:
        rig.save()
        records.store({**rig.record(), "stamp": 1})
        end = time.monotonic() + 20
        while records.keys():
            assert time.monotonic() < end, "the old record stays"
            time.sleep(0.02)
    finally:
        keeper.stop()
    assert len(rig.save().spool_ids) == 3 and len(rig.spools()) == 3


def test_finished_records_go_after_30_days_and_unfinished_ones_stay(rig, monkeypatch):
    rig.save()
    now, other = time.time(), records.key_of(SCOPE, OTHER_ID)
    records.tidy(now + records.KEEP_S - 60)
    assert len(records.keys()) == 1
    with monkeypatch.context() as broken:
        _break_events(broken)
        rig.save(save_id=OTHER_ID)
    (records.folder() / f"{other}.xml.x1_y.tmp").write_text("<")
    records.tidy(now + records.KEEP_S + 60)
    assert rig.files() == sorted([f"{other}.xml", records.FINISHED])
    assert len(rig.save().spool_ids) == 3 and len(rig.spools()) == 6            # the marks still answer the first one
