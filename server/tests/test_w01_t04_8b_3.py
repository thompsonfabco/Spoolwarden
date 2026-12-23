"""T04-8b part 3: the station's save in ENTERPRISE_PG (`inventory.save_intent`, 409 tag_save_pending) through the real
inventory service, and `orders.file` as a client's input file."""
from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from fakes.local_inventory import Local
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import datastore_mode, intake, intake_history, inventory_identity, native_inventory_service as nis
from spoolwarden.inventory import TagReserved, save_intent, save_records, save_replay, save_request
from spoolwarden.inventory_client import InventoryError
from test_w01_t03_4 import pg  # noqa: F401  (fixture)

SAVE_ID = "8efe3008-fde2-4e3b-b9a0-e8e7305f35db"  # the station's save
OTHER_ID = "5b0c9a52-52a4-4a53-9d0e-2f4f3c1a7b10"  # another save
UID = "4:aa:bb:cc:dd"  # the tag saved with it, in the stored form
ITEM = {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000, "tare": 213,
        "density": 1.27, "count": 1, "sealed": False, "gross": 900}  # the recognised spool
RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2, "overflow": "Overflow",
         "sealed_location": "Sealed stock"}  # where spools go


@pytest.fixture
def client(moved_pg, pg, tmp_path, monkeypatch):  # noqa: F811
    """The Hub's client on the service over PostgreSQL."""
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode.ModeState(datastore_mode.ENTERPRISE_PG))
    split = datastore_mode.ModeState(datastore_mode.LEGACY_SPLIT)     # passes the binding check
    monkeypatch.setattr(datastore_mode, "guard_store", lambda *a, **k: split)  # the service's I01 guard waits for T03-5
    monkeypatch.setattr(nis, "_installation", lambda: "cutover-test")
    monkeypatch.setattr(inventory_identity, "dataset_id", lambda *a: "d" * 32)
    monkeypatch.setattr(intake_history, "record_save", lambda saved, **history: None)
    monkeypatch.setattr(save_intent, "_record_lines", lambda items: None)
    with TestClient(nis.create_app(tmp_path / "inventory.db", provider=pg), base_url="http://localhost") as service:
        yield Local(service)


def _save(client, scope="station:one", save_id=SAVE_ID, item=None):
    return save_request.save(client, [dict(item or ITEM)], RULES, UID, save=(scope, save_id),
                             history={"source": "station", "weight": 900})


def _lose(client, hook: str, method: str, path: str):
    """Lose one request (`before`) or its reply (`after`)."""
    def cut(sent, to, body):
        if sent == method and to.startswith(path):
            setattr(client, hook, lambda *a: None)
            raise InventoryError("lost", unsure=True)
    setattr(client, hook, cut)


def test_a_station_save_makes_one_spool_and_settles_its_intent(client):
    first, again = _save(client), _save(client)
    assert first.spool_ids == again.spool_ids and not first.tag_refused
    assert len(client.get("spool")) == 1
    assert client.get(f"spool/intent?producer=station:one&save_id={SAVE_ID}")["intent"]["link_state"] == "linked"
    assert client.get(f"spool/intent?uid={UID}")["intent"] is None


def test_a_pending_tag_is_refused_to_others_and_finished_by_its_own_save(client):
    _lose(client, "before", "PATCH", "spool/")
    with pytest.raises(save_replay.SavePending) as waiting:
        _save(client)
    for scope, save_id in (("station:two", SAVE_ID), ("station:one", OTHER_ID)):
        with pytest.raises(TagReserved) as refused:
            _save(client, scope, save_id)
        assert refused.value.reason == "tag_save_pending"
    assert save_records.holder(client, UID) == save_records.key_of("station:one", SAVE_ID)
    done = _save(client)
    assert done.spool_ids == waiting.value.spool_ids and not done.tag_refused
    assert len(client.get("spool")) == 1 and save_records.holder(client, UID) is None


def test_a_lost_reply_of_the_new_spool_makes_no_second_one(client):
    _lose(client, "after", "POST", "spool/save")
    with pytest.raises(save_replay.SaveUnknown):
        _save(client)
    assert len(_save(client).spool_ids) == 1 and len(client.get("spool")) == 1
    with pytest.raises(save_replay.SaveConflict):
        _save(client, item={**ITEM, "gross": 800})


def test_an_inventory_that_does_not_answer_is_not_no_pending_tag(client):
    _lose(client, "before", "GET", "spool/intent")
    with pytest.raises(InventoryError):
        save_records.holder(client, UID)


def test_a_station_is_offered_a_save_id_and_saves_only_one_spool_with_it(client):
    assert save_request.offer(client, "station:one")["save_replay_v1"] is True
    with pytest.raises(save_replay.SaveUnsupported):
        _save(client, item={**ITEM, "count": 2})


def test_the_order_file_is_read_without_a_datastore_guard(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("orders.file is a client's input file")
    monkeypatch.setattr(datastore_mode, "guard_store", refuse)
    path = tmp_path / "orders.json"
    path.write_text(json.dumps({"items": [{"order": "1"}]}), encoding="utf-8")
    cfg = {"modules": {"orders": True}, "orders": {"file": str(path)}}
    assert intake.available_orders(cfg) == [{"order": "1"}]
