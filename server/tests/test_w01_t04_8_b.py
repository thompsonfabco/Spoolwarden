"""The per-printer stores (M03 to M05, M07, M08, M26, M27) in ENTERPRISE_PG: one round trip and one unreachable case
each, through the modules' own functions."""
from __future__ import annotations

from pathlib import Path

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import moved_store
from spoolwarden.bridge import ams, manual, mapping, registry, snapshot
from spoolwarden.bridge.klipper import detect
from spoolwarden.bridge.klipper import manual as kmanual

SERIAL = "TEST0001"  # a made-up printer id


@pytest.fixture(autouse=True)
def own_folders(monkeypatch, tmp_path):
    """State and settings folders of this test's own, and no registry read for the printer's model."""
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    monkeypatch.setattr(ams, "printer_model", lambda serial: None)


def _detected_file() -> Path:
    return Path("printers") / SERIAL / "detected.xml"


def test_pg_slot_map_keeps_its_order_and_refuses_an_old_stamp(moved_pg):
    assert ams.load_map(SERIAL).slots == {}
    slots = {label: {"ams_id": 0, "tray_id": i, "global_id": i} for i, label in enumerate(("B1", "Ext", "A1"))}
    ams.save_map(SERIAL, ams.SlotMap(slots=slots, calibrated=True))
    first = ams.load_map(SERIAL)
    assert list(first.slots) == ["B1", "Ext", "A1"] and first.calibrated
    stamp = first.updated
    assert ams.save_map_if(SERIAL, first, stamp)
    assert not ams.save_map_if(SERIAL, first, stamp)


def test_pg_share_answer(moved_pg):
    assert not manual._offered(SERIAL)
    manual.ManualMaps(None).answer_offer(SERIAL, False)
    assert manual._offered(SERIAL)


def test_pg_mapping_status(moved_pg):
    assert mapping._load_status(SERIAL) is None
    job = mapping._Job("job1")
    job.problems = ["a\x00 problem"]
    mapping._save_status(SERIAL, job)
    saved = mapping._load_status(SERIAL)
    assert saved["job_id"] == "job1" and saved["problems"] == ["a problem"]
    assert mapping._status_written(SERIAL) > 0


def test_pg_slot_rename_intent(moved_pg):
    plan = {"serial": SERIAL, "old": "a", "new": "b", "authority": None, "moves": [[1, "a A1", "b A1"]]}
    registry._save_rename(plan, b"")
    assert registry._pending_slot_rename() == plan and registry.slot_rename_pending(SERIAL)
    with moved_store.write() as tx:
        registry._rename_tables().RENAME_INTENT.change(tx, {"singleton": True}, {"unreadable": True})
    with pytest.raises(registry.RenameBlocked):
        registry.require_no_slot_rename()


def test_pg_slot_snapshot(moved_pg):
    slots = [{"label": f"A{i + 1}", "ams_id": 0, "tray_id": i, "setting": {"tray_type": "PLA"}} for i in range(2)]
    snapshot.save(SERIAL, "slottest", slots, ["fa0100ff"])
    assert snapshot.pending(SERIAL) and snapshot.pending_serials() == [SERIAL]
    assert snapshot.load(SERIAL) == {"kind": "slottest", "slots": slots, "test_colours": ["FA0100FF"]}
    snapshot.forget(SERIAL, 0, 0)
    assert snapshot.load(SERIAL)["slots"] == slots[1:]
    snapshot.forget(SERIAL, 0, 1)
    assert snapshot.load(SERIAL) is None and not snapshot.pending(SERIAL)


def test_pg_klipper_detection(moved_pg):
    assert detect.read(_detected_file()) is None
    found = detect.Detected("generic", "single", True, "host", ["why"])
    detect.save(found, _detected_file())
    assert detect.read(_detected_file()) == found


def test_pg_klipper_slot_map(moved_pg):
    assert kmanual.load_map(SERIAL) == {}
    kmanual.save_map(SERIAL, {"T0": {"printer": "T1", "by": "user", "at": "now"}, "T1": {"printer": "T0"}})
    assert kmanual.load_map(SERIAL) == {"T0": {"printer": "T1", "by": "user", "at": "now"},
                                        "T1": {"printer": "T0", "by": None, "at": None}}


@pytest.mark.parametrize("call", [
    lambda: ams.load_map(SERIAL),
    lambda: ams.save_map(SERIAL, ams.SlotMap()),
    lambda: manual._offered(SERIAL),
    lambda: mapping._load_status(SERIAL),
    lambda: snapshot.load(SERIAL),
    lambda: snapshot.pending(SERIAL),
    lambda: snapshot.save(SERIAL, "slottest", []),
    lambda: detect.read(_detected_file()),
    lambda: kmanual.load_map(SERIAL),
], ids=["map-read", "map-save", "offer", "status", "snapshot-read", "snapshot-pending", "snapshot-save", "detection",
        "klipper-map"])
def test_an_unreachable_database_is_never_an_empty_store(moved_unreachable, call):
    with pytest.raises(moved_store.Unreachable):
        call()


def test_an_unreachable_database_blocks_a_rename_like_an_unreadable_intent(moved_unreachable):
    with pytest.raises(registry.RenameBlocked):
        registry.require_no_slot_rename()


def test_the_start_up_check_is_tried_again_until_the_database_answers(monkeypatch):
    answers = [moved_store.Unreachable("no database", reason="test"), moved_store.Unreachable("no database", reason="test")]

    def serials():
        if answers:
            raise answers.pop()
        return [SERIAL]

    restored = []
    monkeypatch.setattr(snapshot, "pending_serials", serials)
    monkeypatch.setattr(mapping, "RECOVER_RETRY", 0.01)
    mapper = mapping.Mapper(None)
    monkeypatch.setattr(mapper, "_recover", lambda serial, wait: restored.append(serial))
    mapper.recover_pending()
    mapper._threads[0].join(5)
    for thread in list(mapper._threads):
        thread.join(5)
    assert restored == [SERIAL] and not answers


def test_the_start_up_restore_is_tried_again_after_any_database_error(monkeypatch):
    errors = [moved_store.StoreError("lost to another transaction")]  # raised in turn, then the check goes through
    restored = []

    def once(serial, wait):
        if errors:
            raise errors.pop()
        restored.append(serial)

    def serials():
        if not listed:
            listed.append(True)
            raise moved_store.StoreError("permission denied")
        return [SERIAL]

    listed = []  # set after the first listing failed
    monkeypatch.setattr(snapshot, "pending_serials", serials)
    monkeypatch.setattr(mapping, "RECOVER_RETRY", 0.01)
    mapper = mapping.Mapper(None)
    monkeypatch.setattr(mapper, "_recover_once", once)
    mapper.recover_pending()
    mapper._threads[0].join(5)
    for thread in list(mapper._threads):
        thread.join(5)
    assert restored == [SERIAL] and not errors
