"""A lost reply must not make a new intake save or silently turn one into a weigh."""
from uuid import uuid4

import pytest
from test_station_flow import ITEM, UID, client, fk_env, no_lines  # noqa: F401
from test_w01_save_replay import native_client, store  # noqa: F401

from spoolwarden import intake_history, pairing, tags


def _request(station):
    if station:
        token = pairing.redeem_code(pairing.issue("station", scope="station").code)
        return "/api/station/save", {"Authorization": f"Bearer {token}"}, {"uid": UID, "gross_g": 900, "filament": ITEM, "save_id": str(uuid4())}
    token = pairing.redeem_code(pairing.issue().code)
    return "/api/intake/add", {"Authorization": f"Bearer {token}"}, {
        "tag": UID, "items": [ITEM], "dry_run": False, "save_id": str(uuid4()),
    }


@pytest.mark.parametrize("station", [False, True], ids=["phone", "station"])
def test_replay_after_lost_partial_save_uses_original_spool(store, station):
    path, headers, body = _request(station)

    with native_client(store, fail_link=True) as sm:
        first = client(sm).post(path, headers=headers, json=body)
        assert first.status_code == 502, first.text
        original, = sm.get("spool?allow_archived=true")
        assert not tags.stored(original)

    # Reconstruct both services and retransmit the original request without a server-generated ID.
    with native_client(store) as sm:
        hub = client(sm)
        for _ in range(2):
            reply = hub.post(path, headers=headers, json=body)
            assert reply.status_code == 200, reply.text
            data = reply.json()
            ids = [data["spool_id"]] if station else data["spool_ids"]
            assert ids == [original["id"]]
            stored, = sm.get("spool?allow_archived=true")
            assert tags.stored(stored) == tags.normalize_uid(UID)
        assert intake_history.list_records(False)["count"] == 1


@pytest.mark.parametrize("station", [False, True], ids=["phone", "station"])
def test_reusing_save_id_with_different_intent_is_a_conflict(store, station):
    path, headers, body = _request(station)
    with native_client(store) as sm:
        hub = client(sm)
        first = hub.post(path, headers=headers, json=body)
        assert first.status_code == 200, first.text
        before = sm.get("spool?allow_archived=true")
        changes = {"gross_g": 800} if station else {"items": [{**ITEM, "name": "Blue"}], "tag": None}
        changed = hub.post(path, headers=headers, json={**body, **changes})
        assert changed.status_code == 409, changed.text
        assert sm.get("spool?allow_archived=true") == before


@pytest.mark.parametrize("station", [False, True], ids=["phone", "station"])
def test_invalid_save_id_cannot_write(store, station):
    path, headers, body = _request(station)
    with native_client(store) as sm:
        invalid = client(sm).post(path, headers=headers, json={**body, "save_id": "not-a-uuid"})
        assert invalid.status_code == 400
        assert sm.get("spool?allow_archived=true") == []


@pytest.mark.parametrize("station", [False, True], ids=["phone", "station"])
def test_history_refusal_preserves_spool_for_same_request(store, station, monkeypatch):
    path, headers, body = _request(station)

    def unavailable(record):
        raise OSError("fixture unavailable")

    with native_client(store) as sm, monkeypatch.context() as patch:
        patch.setattr(intake_history, "_save", unavailable)
        refusal = client(sm).post(path, headers=headers, json=body)
        assert refusal.status_code == 503
        stored, = sm.get("spool?allow_archived=true")
        assert refusal.json()["partial_spool_ids"] == [stored["id"]]
        assert refusal.json()["reason"] and refusal.json()["action"]

    with native_client(store) as sm:
        retried = client(sm).post(path, headers=headers, json=body)
        assert retried.status_code == 200
        assert [row["id"] for row in sm.get("spool?allow_archived=true")] == [stored["id"]]
        assert intake_history.list_records(False)["count"] == 1


def test_second_pairing_cannot_discover_or_take_over_pending_tag(store):
    path, headers, body = _request(True)
    _, other, _ = _request(True)
    with native_client(store, fail_link=True) as sm:
        assert client(sm).post(path, headers=headers, json=body).status_code == 502
    with native_client(store) as sm:
        hub = client(sm)
        before = sm.get("spool?allow_archived=true")
        for response in (hub.get(f"/api/station/tag/{UID}", headers=other),
                         hub.post(path, headers=other, json=body)):
            assert response.status_code == 409
            assert response.json()["error"] == "tag_save_pending"
            assert not {"spool_id", "spool_ids", "partial_spool_ids", "save_id"}.intersection(response.json())
        assert sm.get("spool?allow_archived=true") == before
        assert hub.post(path, headers=headers, json=body).status_code == 200


@pytest.mark.parametrize("station", [False, True], ids=["phone", "station"])
def test_versioned_save_requires_capability_and_cannot_downgrade(store, station, monkeypatch):
    path, headers, body = _request(station)
    envelope = {"save_replay_v1": body}
    with native_client(store) as sm:
        hub = client(sm)

        def preview():
            if station:
                return hub.get(f"/api/station/tag/{UID}?save_replay_v1=1", headers=headers)
            return hub.post(path, headers=headers, json={"items": [ITEM], "dry_run": True})

        assert preview().json()["save_replay_v1"] is True
        assert sm.get("spool?allow_archived=true") == []
        mixed = hub.post(path, headers=headers, json={**envelope, **body})
        assert mixed.status_code == 400
        with monkeypatch.context() as patch:
            patch.setattr(sm, "inventory_backend_key", "spoolman")
            assert preview().json()["save_replay_v1"] is False
            denied = hub.post(path, headers=headers, json=envelope)
            assert denied.status_code == 503 and denied.json()["error"] == "save_unavailable"
        assert sm.get("spool?allow_archived=true") == []
        for _ in range(2):
            saved = hub.post(path, headers=headers, json=envelope)
            assert saved.status_code == 200, saved.text
        assert len(sm.get("spool?allow_archived=true")) == 1


@pytest.mark.parametrize("action", ["unkeyed", "link", "force"])
def test_pending_station_tag_blocks_phone_writes(store, action):
    path, headers, body = _request(True)
    phone_path, phone_headers, phone = _request(False)
    with native_client(store, fail_link=True) as sm:
        assert client(sm).post(path, headers=headers, json=body).status_code == 502
    with native_client(store) as sm:
        hub = client(sm)
        before = sm.get("spool?allow_archived=true")
        if action == "unkeyed":
            phone.pop("save_id")
            response = hub.post(phone_path, headers=phone_headers, json=phone)
        else:
            response = hub.post(f"/api/spools/{before[0]['id']}/link", headers=phone_headers,
                                json={"tag": UID, "force": action == "force", "dry_run": False})
        assert response.status_code == 409, response.text
        assert response.json()["error"] == "tag_save_pending"
        assert not {"spool_id", "spool_ids", "partial_spool_ids", "save_id"}.intersection(response.json())
        assert sm.get("spool?allow_archived=true") == before
        assert hub.post(path, headers=headers, json=body).status_code == 200
