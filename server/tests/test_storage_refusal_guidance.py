"""Verify save guidance against what actually reached the storage list and spools."""
import pytest

from spoolwarden import csv_io, event_sink, events, storage, storage_api as api
from test_storage_authority import BIRTH, CSV, Client, Interrupted, client, reopen, request_body
from test_storage_feedback import wait_job


def refusal(sm, request, caller):
    with event_sink.acting({"type": "user", "id": "operator"}):
        if caller == "csv":
            with pytest.raises(csv_io.CsvError) as failure:
                csv_io.import_locations(CSV, sm=sm, dry_run=False)
            assert failure.value.code == "storage_changed"
        elif caller == "job":
            assert api.save(sm, request)["saved"] is False
            report = wait_job()
            assert report["state"] == "failed" and report["text"] == ""
            return report["error"]
        else:
            with pytest.raises(api.StorageRefused) as failure:
                api.save(sm, request)
        assert failure.value.status == 409
        return str(failure.value)


def check_message(message, outcome):
    print(outcome, message)
    assert api.say("storage_error_inventory_identity") in message
    assert api.say("storage_fix_review_inventory" if outcome == "pending" else "guide_inventory") in message
    assert (api.say("storage_nothing_saved") in message) == (outcome == "first")
    assert (api.say("storage_nothing_more_saved") in message) == (outcome == "completed")
    assert (api.say("storage_error_rename_unfinished") in message) == (outcome == "pending")
    assert api.say("storage_fix_rename_unfinished") not in message


@pytest.mark.parametrize("caller", ["foreground", "job", "csv"])
@pytest.mark.parametrize("outcome", ["first", "unknown", "concurrent"])
def test_missing_registration(client, tmp_path, monkeypatch, caller, outcome):
    n = 21 if caller == "job" else 1
    sm = Client(tmp_path / "missing.db", ["Box 01"] * n, {i: None for i in range(1, n + 1)})
    request = request_body(sm)
    request["locations"][1]["name"] = "Case"
    original = storage._file().read_bytes()
    before = sm.get("spool")
    if outcome in ("unknown", "concurrent"):
        check = storage.check_rename_identity

        def after_check(plan):
            try:
                check(plan)
            except storage.InventoryChanged:
                if outcome == "unknown":
                    def unreadable():
                        raise storage.Unreadable([storage.Problem(None, "locations", "unreadable", "inspect")], "fixture")
                    monkeypatch.setattr(storage, "peek", unreadable)
                else:
                    peer = storage.load()
                    peer.by_name("Peer").limit = 17
                    storage.save(peer)
                raise
        monkeypatch.setattr(storage, "check_rename_identity", after_check)
    message = refusal(sm, request, caller)
    assert not reopen().rename_pending
    if outcome == "concurrent":
        assert reopen().by_name("Peer").limit == 17
    else:
        assert storage._file().read_bytes() == original
    assert sm.get("spool") == before and not sm.moves and not events.EventStore().last_id()
    check_message(message, outcome)


@pytest.mark.parametrize("caller", ["foreground", "job"])
@pytest.mark.parametrize("outcome", ["pending", "completed"])
def test_prior_plan(client, tmp_path, caller, outcome):
    n = 22 if caller == "job" else 2
    sm = Client(tmp_path / "prior.db", ["Box 01"] * n + ["Peer"],
                {**{i: BIRTH[1] for i in range(1,n+1)}, n+1: None})
    sm.stop = 1
    with pytest.raises(Interrupted):
        csv_io.import_locations(CSV, sm=sm, dry_run=False)
    sm.stop = None
    original = storage._file().read_bytes()
    assert reopen().rename_pending
    request = request_body(sm)
    if outcome == "pending":
        # Simulate a missing registration on a yet-to-be-moved spool, without changing inventory.
        get = sm.get
        def unavailable(key):
            rows = get(key)
            if key == "spool":
                rows[-2]["registered"] = None
            return rows
        sm.get = unavailable
    else:
        request["locations"][0]["name"] = "Side"
    message = refusal(sm, request, caller)
    if outcome == "pending":
        assert storage._file().read_bytes() == original and sm.moves == [1]
        assert sm.positions() == ("Annex  01",) + ("Box 01",)*(n-1) + ("Peer",)
        assert not events.EventStore().last_id()
    else:
        assert not reopen().rename_pending and reopen().by_name("Peer").id == "loc-1"
        assert sm.moves == list(range(1,n+1)) and sm.positions() == ("Annex  01",)*n + ("Peer",)
        assert events.EventStore().last_id() == 1
    check_message(message, outcome)


def test_csv_preserves_bound_plan_without_promising_automatic_recovery(client):
    from test_storage_authority import interrupt

    interrupt(client)
    original = storage._file().read_bytes()
    before = client.get("spool")
    with pytest.raises(csv_io.CsvError) as refusal:
        csv_io.import_locations(CSV, sm=client, dry_run=False)
    assert refusal.value.status == 409 and refusal.value.code == "rename_unfinished"
    message = str(refusal.value)
    assert api.say("storage_error_rename_unfinished") in message
    assert api.say("storage_fix_review_inventory") in message
    assert api.say("storage_error_inventory_identity") not in message
    assert api.say("storage_fix_rename_unfinished") not in message
    assert storage._file().read_bytes() == original and client.get("spool") == before
    assert client.moves == [1] and not events.EventStore().last_id()


@pytest.mark.parametrize("caller", ["foreground", "job", "csv"])
def test_retained_after_rotation(client, tmp_path, caller):
    from spoolwarden import backup_io

    n = 22 if caller == "job" else 2
    sm = Client(tmp_path / "rotation.db", ["Box 01"] * n, {i: BIRTH[1] for i in range(1, n+1)})
    sm.stop = 1
    with pytest.raises(Interrupted):
        csv_io.import_locations(CSV, sm=sm, dry_run=False)
    sm.stop = None
    backup_io.rotate_restored_inventory()
    original = storage._file().read_bytes()
    rows = sm.get("spool")
    if caller == "csv":
        with pytest.raises(csv_io.CsvError) as failure:
            csv_io.import_locations(CSV, sm=sm, dry_run=False)
        assert failure.value.status == 409 and failure.value.code == "rename_unfinished"
        message = str(failure.value)
    else:
        message = refusal(sm, request_body(sm), caller)
    assert storage._file().read_bytes() == original and reopen().rename_pending
    assert sm.get("spool") == rows and sm.moves == [1] and not events.EventStore().last_id()
    assert api.say("storage_error_rename_unfinished") in message
    assert api.say("guide_inventory") not in message
    assert api.say("storage_fix_rename_unfinished") not in message
    assert ("no longer matches" in message) == (caller != "csv")
    assert "administrator" in message and "before saving" in message
