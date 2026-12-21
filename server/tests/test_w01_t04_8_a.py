"""The intake stores in ENTERPRISE_PG: read stamps (S10), imported orders (S12), failed reads (S13), reads not saved
yet (S14) and the intake history (S15)."""
from __future__ import annotations

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import intake, intake_history, moved_store, orders_import, reader_corrections, share_queue

JPEG = b"\xff\xd8\xff synthetic"  # a made-up photo
SAVED = [{"values": {"vendor": "Acme", "name": "Red", "material": "PLA"}, "spool_ids": [7], "filament_id": 3}]  # one add


@pytest.fixture(autouse=True)
def _own_state(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.delenv("SPOOLWARDEN_FAILED_DIR", raising=False)
    monkeypatch.setattr(share_queue, "schedule", lambda rid: None)  # nothing is queued on a reader


def test_pg_the_read_cap_counts_and_refunds(moved_pg, tmp_path):
    path = tmp_path / "reads.json"
    cap = intake.ReadCap(path, 2)
    ticket = cap.take("phone")
    cap.take("phone")
    with pytest.raises(intake.CapReached):
        cap.take("phone")
    with pytest.raises(intake.RefundRefused):
        cap.refund(ticket, "other")
    cap.refund(ticket, "phone")
    with pytest.raises(intake.RefundRefused):
        cap.refund(ticket, "phone")
    assert intake.reads_today(path) == 1
    assert not path.exists()


def test_the_read_cap_is_not_empty_without_a_database(moved_unreachable, tmp_path):
    with pytest.raises(moved_store.Unreachable):
        intake.reads_today(tmp_path / "reads.json")
    with pytest.raises(moved_store.Unreachable):
        intake.ReadCap(tmp_path / "reads.json", 2).take()


def test_pg_orders_are_merged_in_order_and_replaced(moved_pg):
    first = orders_import.import_orders('[{"id": "b", "seller": "Acme", "price": 20, "qty": 2}]')
    second = orders_import.import_orders('[{"id": "b", "seller": "Acme"}, {"id": "a", "seller": "Other"}]')
    assert (second["imported"], second["skipped"]) == (1, 1)
    assert orders_import.load_orders() == second["orders"]
    assert [o["id"] for o in orders_import.load_orders()] == ["b", "a"]
    assert orders_import.load_orders()[0] == first["orders"][0]
    orders_import.import_orders('[{"id": "c", "seller": "Acme"}]', replace=True)
    assert [o["id"] for o in orders_import.load_orders()] == ["c"]
    assert not orders_import.orders_path().exists()


def test_orders_are_not_empty_without_a_database(moved_unreachable):
    with pytest.raises(moved_store.Unreachable):
        orders_import.load_orders()


def test_pg_a_failed_read_is_kept_and_forgotten(moved_pg):
    intake._keep("abc123", [JPEG, JPEG + b"2"], "a hint", None)
    assert intake.is_kept("abc123")
    assert intake._kept_in_database("abc123") == ({"hint": "a hint", "tag_uid": None}, [JPEG, JPEG + b"2"])
    intake._forget("abc123")
    assert not intake.is_kept("abc123")


def test_a_failed_read_is_not_absent_without_a_database(moved_unreachable):
    with pytest.raises(moved_store.Unreachable):
        intake.is_kept("abc123")


def test_pg_a_read_set_aside_becomes_a_record_with_its_photos(moved_pg):
    intake_history.stash_read("read1", [JPEG], {"items": [{"vendor": "Acme"}]}, "a hint")
    rid = intake_history.record_save(SAVED, source="cli", read_id="read1", save_key="save-1")
    assert intake_history.record_save(SAVED, source="cli", read_id="read1", save_key="save-1") == rid
    got = intake_history.get(rid)
    assert (got["photos"], got["read"]["hint"], got["saved"][0]["spool_ids"]) == (1, "a hint", [7])
    assert intake_history.photo(rid, 1) == JPEG
    assert intake_history.list_records(False)["photo_bytes"] == len(JPEG)
    with moved_store.read() as tx:
        assert intake_history._repo().pending(tx, "read1") is None
    assert not intake_history._root().exists()


def test_pg_pruning_keeps_the_newest_records(moved_pg):
    old = intake_history.record_save(SAVED, source="cli")
    new = intake_history.record_save(SAVED, source="cli")
    assert intake_history.prune({"intake": {"history_keep": 1}}) == [old]
    assert [r["id"] for r in intake_history.list_records(False)["records"]] == [new]


def test_the_history_is_not_empty_without_a_database(moved_unreachable):
    with pytest.raises(moved_store.Unreachable):
        intake_history.list_records(False)
    with pytest.raises(moved_store.Unreachable):
        intake_history.record_save(SAVED, source="cli", save_key="save-1")


def test_pg_a_record_in_the_database_is_kept_for_the_waiting_list(moved_pg):
    rid = intake_history.record_save(SAVED, source="cli")
    assert reader_corrections._kept(intake_history._dir(rid))
    assert not reader_corrections._kept(intake_history._dir("0123456789ab"))


def test_pg_a_save_keeps_its_id_when_the_database_goes_away_after_it(moved_pg, monkeypatch):
    def away(*_args, **_kwargs):
        raise moved_store.Unreachable("no database", reason="test")

    monkeypatch.setattr(intake_history, "prune", away)
    rid = intake_history.record_save(SAVED, source="cli")
    assert rid and intake_history.get(rid)["saved"][0]["spool_ids"] == [7]


def test_pg_control_characters_are_dropped_as_the_files_drop_them(moved_pg):
    intake._keep("abc123", [JPEG], "a\x00 hint", None)
    assert intake._kept_in_database("abc123")[0]["hint"] == "a hint"
    intake_history.stash_read("read1", [JPEG], {"items": [{"vendor": "Ac\x00me"}]}, "a\x00 hint")
    rid = intake_history.record_save(SAVED, source="cli", read_id="read1")
    read = intake_history.get(rid)["read"]
    assert (read["hint"], read["items"][0]["vendor"]) == ("a hint", "Acme")


def test_pg_no_share_state_is_written_for_a_record_that_is_gone(moved_pg):
    share_queue._write("0123456789ab", {"entries": {"0123456789ab": "e1"}, "failed": None})
    assert share_queue._read("0123456789ab") == {"entries": {}, "failed": None}
