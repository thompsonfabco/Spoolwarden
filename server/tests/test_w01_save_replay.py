"""A lost intake reply must not create another native spool on retry."""
from contextlib import closing, contextmanager
import json
import sqlite3

import pytest
from starlette.testclient import TestClient

from spoolwarden import inventory, tags
from spoolwarden.inventory_backends import NATIVE_URL, configured_client
from spoolwarden.inventory_database import import_inventory
from spoolwarden.native_inventory_service import create_app
from spoolwarden.spoolman import SpoolmanError
from test_inventory import RULES, UID, UID2, item

SAVE_ID = "8efe3008-fde2-4e3b-b9a0-e8e7305f35db"  # One operator action, including its retries.


@contextmanager
def native_client(path, *, fail_link=False):
    """Reopen the SQLite-backed service with no shared client or server state."""
    sm = configured_client({"inventory_backend": "native", "spoolman_url": NATIVE_URL})
    with TestClient(create_app(path), base_url="http://localhost") as http:
        def request(method, route, body=None):
            if (fail_link and method == "PATCH" and route.startswith("spool/")
                    and (body or {}).get("extra", {}).get("nfc_id")):
                raise SpoolmanError("tag write interrupted", status=500)
            response = http.request(method, "/api/v1/" + route, json=body)
            if response.is_error:
                raise SpoolmanError(response.text, status=response.status_code, body=response.json())
            return response.json()

        sm._request = request
        yield sm


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
    return path


def _save(sm, save_id=SAVE_ID, **changes):
    return inventory.add_and_link(sm, [item(sealed=False, **changes)], RULES, dry=False, uid=UID,
                                  save_id=save_id, save_scope="station:one")


def _interrupted(store):
    with native_client(store, fail_link=True) as sm:
        with pytest.raises(inventory.AddFailed, match="tag write interrupted") as err:
            _save(sm)
        spool_id, = err.value.partial.spool_ids
        assert not tags.stored(sm.get(f"spool/{spool_id}"))
        return spool_id


def test_restart_retries_only_the_missing_tag_link(store):
    spool_id = _interrupted(store)
    with native_client(store) as sm:
        assert _save(sm).spool_ids == [spool_id]
        assert tags.stored(sm.get(f"spool/{spool_id}")) == tags.normalize_uid(UID)
    with native_client(store, fail_link=True) as sm:
        assert _save(sm).spool_ids == [spool_id]
        assert [row["id"] for row in sm.get("spool?allow_archived=true")] == [spool_id]


def test_unkeyed_add_respects_pending_tag_before_creating_a_spool(store):
    from spoolwarden.inventory.save_replay import SaveConflict

    spool_id = _interrupted(store)
    with native_client(store) as sm:
        with pytest.raises(SaveConflict, match="^tag_save_pending$"):
            inventory.add_and_link(sm, [item(sealed=False)], RULES, dry=False, uid=tags.normalize_uid(UID))
        assert [row["id"] for row in sm.get("spool?allow_archived=true")] == [spool_id]
        assert not tags.stored(sm.get(f"spool/{spool_id}"))
        assert _save(sm).spool_ids == [spool_id]


@pytest.mark.parametrize("action", ["link", "open"])
def test_pending_tag_rejects_competing_explicit_write(store, action):
    from spoolwarden.inventory.save_replay import SaveConflict

    spool_id = _interrupted(store)
    with native_client(store) as sm:
        other_id, = inventory.add_and_link(sm, [item(sealed=False)], RULES, dry=False, uid=None).spool_ids
        before = sm.get(f"spool/{other_id}")
        with pytest.raises(SaveConflict, match="^tag_save_pending$"):
            if action == "link":
                inventory.link_tag(sm, other_id, UID, force=True, dry=False)
            else:
                inventory.open_spool(sm, other_id, UID, RULES, dry=False)
        assert sm.get(f"spool/{other_id}") == before
        assert _save(sm).spool_ids == [spool_id]


def test_pending_tag_allows_explicit_station_continuation(store):
    from spoolwarden import station_flow
    from spoolwarden.inventory.save_replay import lookup

    spool_id = _interrupted(store)
    with native_client(store) as sm:
        body = {"uid": UID, "spool_id": spool_id, "gross_g": 700}
        result = station_flow.save(sm, RULES, body, save_scope="station:one")
        assert result["spool_id"] == spool_id
        assert tags.stored(sm.get(f"spool/{spool_id}")) == tags.normalize_uid(UID)
        assert not lookup(sm, "station:two", None, UID)
        assert [row["id"] for row in sm.get("spool")] == [spool_id]


def test_restart_never_takes_a_tag_assigned_in_the_meantime(store):
    from spoolwarden.inventory.save_replay import SaveConflict, lookup

    spool_id = _interrupted(store)
    with native_client(store, fail_link=True) as sm:
        with pytest.raises(inventory.AddFailed, match="tag write interrupted") as err:
            inventory.add_and_link(sm, [item(sealed=False)], RULES, dry=False, uid=UID2,
                                   save_id="4b7c2d2c-940b-43ec-8847-67a45acc7b45", save_scope="station:two")
        pending_id, = err.value.partial.spool_ids
    with native_client(store) as sm:
        other_id, = inventory.add_and_link(sm, [item(sealed=False)], RULES, dry=False, uid=None).spool_ids
        # Simulate a tag assigned outside intake while the original link was interrupted.
        sm.patch(f"spool/{other_id}", {"extra": {"nfc_id": json.dumps(tags.normalize_uid(UID))}})
    with native_client(store) as sm:
        with pytest.raises(inventory.TagConflict):
            _save(sm)
    with native_client(store) as sm:
        assert not lookup(sm, "station:two", None, UID)
        assert not lookup(sm, "station:one", None, UID, spool_id=other_id)
        with pytest.raises(SaveConflict, match="^tag_save_pending$"):
            lookup(sm, "station:one", None, UID2)
        assert tags.stored(sm.get(f"spool/{other_id}")) == tags.normalize_uid(UID)
        assert not tags.stored(sm.get(f"spool/{spool_id}"))
        assert {row["id"] for row in sm.get("spool?allow_archived=true")} == {spool_id, pending_id, other_id}
        sm.patch(f"spool/{other_id}", {"extra": {"nfc_id": json.dumps("")}})
    with native_client(store) as sm:
        with pytest.raises(inventory.TagConflict):
            _save(sm)
        assert not tags.stored(sm.get(f"spool/{spool_id}"))
        assert not lookup(sm, "station:two", None, UID)
        assert len(sm.get("spool?allow_archived=true")) == 3


def test_temporary_replay_failure_keeps_the_original_reservation(store, monkeypatch):
    from spoolwarden.inventory.save_replay import SaveConflict, SaveUnavailable, lookup

    spool_id = _interrupted(store)
    with native_client(store) as sm:
        def offline(route):
            raise SpoolmanError("offline", status=None)

        with monkeypatch.context() as patch:
            patch.setattr(sm, "get", offline)
            with pytest.raises(SaveUnavailable):
                _save(sm)
        with pytest.raises(SaveConflict, match="^tag_save_pending$"):
            lookup(sm, "station:two", None, UID)
        assert _save(sm).spool_ids == [spool_id]


def test_changed_intent_refused_without_changing_original(store):
    from spoolwarden.inventory.save_replay import SaveConflict
    with native_client(store) as sm:
        original = _save(sm)
        with pytest.raises(SaveConflict):
            _save(sm, net=950)
        assert _save(sm).spool_ids == original.spool_ids
        assert len(sm.get("spool?allow_archived=true")) == 1


def test_concurrent_retries_serialize_and_distinct_saves_still_work(store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    gate = Barrier(2, timeout=20)

    def save(sm, key):
        return inventory.add_and_link(sm, [item(sealed=False)], RULES, dry=False, uid=None,
                                      save_id=key, save_scope="station:one")

    def submit(_):
        with native_client(store) as sm:
            gate.wait()
            return save(sm, SAVE_ID)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(submit, range(2))
    assert a.spool_ids == b.spool_ids and a.replayed != b.replayed
    with native_client(store) as sm:
        assert save(sm, "e35ed06d-379f-4e54-a1b8-614154b63cbb").spool_ids != a.spool_ids
        assert len(sm.get("spool?allow_archived=true")) == 2


def test_mid_batch_lost_create_reply_resumes_at_original_placement(store):
    def save(sm):
        return inventory.add_and_link(sm, [item(sealed=False, count=3)], RULES, dry=False, uid=None,
                                      save_id=SAVE_ID, save_scope="station:one")

    with native_client(store) as sm:
        post = sm.post
        written = []

        def drop_response(route, body):
            response = post(route, body)
            if route == "spool/save":
                written.append(response["id"])
                if len(written) == 2:
                    raise SpoolmanError("lost create reply", status=None)
            return response

        sm.post = drop_response
        with pytest.raises(inventory.AddFailed):
            save(sm)
        assert len(written) == 2
    with native_client(store) as sm:
        result = save(sm)
        assert result.spool_ids[:2] == written
        assert len(set(result.spool_ids)) == 3
        assert len(sm.get("spool?allow_archived=true")) == 3
        assert all("_sw_save" not in row for row in sm.get("spool"))


def test_pending_tag_blocks_a_second_producer_without_revealing_the_save(store):
    from spoolwarden.inventory.save_replay import SaveConflict, lookup

    spool_id = _interrupted(store)
    with native_client(store) as sm:
        for key in (SAVE_ID, "028be070-6d4a-4f60-b99a-819821d51158"):
            with pytest.raises(SaveConflict, match="^tag_save_pending$"):
                lookup(sm, "station:two", key, UID)
            with pytest.raises(SaveConflict, match="^tag_save_pending$"):
                inventory.add_and_link(sm, [item(sealed=False)], RULES, dry=False, uid=UID,
                                       save_id=key, save_scope="station:two")
        assert [row["id"] for row in sm.get("spool")] == [spool_id]
        assert _save(sm).spool_ids == [spool_id]


def test_preview_and_commit_recheck_listener_and_backend(store, monkeypatch):
    from spoolwarden import demo
    from spoolwarden.inventory.save_replay import SaveUnavailable, supported

    with native_client(store) as sm:
        assert supported(sm)
        with monkeypatch.context() as patch:
            patch.setattr(sm, "get", lambda path: {"version": "0.27.0"})
            assert not supported(sm)
            with pytest.raises(SaveUnavailable):
                _save(sm)
        with monkeypatch.context() as patch:
            patch.setattr(sm, "inventory_backend_key", "spoolman")
            assert not supported(sm)
            with pytest.raises(SaveUnavailable):
                _save(sm)
        with monkeypatch.context() as patch:
            patch.setattr(demo, "is_on", lambda: True)
            assert not supported(sm)
            with pytest.raises(SaveUnavailable):
                _save(sm)
        assert sm.get("spool?allow_archived=true") == []


def test_completed_receipt_does_not_survive_a_binding_change(store):
    from spoolwarden import inventory_identity
    from spoolwarden.inventory.save_replay import SaveUnavailable

    with native_client(store) as sm:
        original = _save(sm)
        inventory_identity.rotate({"inventory_backend": "native", "spoolman_url": NATIVE_URL})
        with pytest.raises(SaveUnavailable):
            _save(sm)
        assert [row["id"] for row in sm.get("spool")] == original.spool_ids
