"""A restore of a backup that holds a recorded write and a paused Weigh Station save (T08-3, AT08-5): the write is
answered again without being done twice, and the save is finished once."""
from __future__ import annotations

import contextlib

import pytest

from spoolwarden import intake_history, safe_fs
from spoolwarden.inventory import save_intent, save_records, save_replay, save_request
from test_w01_t03_4 import PostgresStoreProvider
from fakes.local_inventory import API
from test_w01_t04_8b_3 import ITEM, OTHER_ID, RULES, Local, TestClient, _lose, _save, datastore_mode, inventory_identity, nis
from test_w01_t08_3_pg import hub  # noqa: F401  (fixture)

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]

_KEY = {"idempotency-key": "weighed-once"}    # the key of the recorded use
_PAUSED_UID = "4:11:22:33:44"    # the tag of the save that pauses


def _save_paused(client):
    """The second station save, of its own tag."""
    return save_request.save(client, [dict(ITEM)], RULES, _PAUSED_UID, save=("station:one", OTHER_ID),
                             history={"source": "station", "weight": 900})


class _Keyed(Local):
    """The client of the test, sending a write's idempotency headers as the Hub's own does."""

    def keyed(self, method: str, path: str, body, headers: dict):
        reply = self.service.request(method, API + path, json=body, headers=headers)
        assert reply.status_code < 400, reply.text
        return reply.json()


@contextlib.contextmanager
def _service(monkeypatch, tmp_path):
    """The Hub's inventory service on the database database.xml names, as the running Hub serves it."""
    provider = PostgresStoreProvider()
    with monkeypatch.context() as patch:
        patch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
        bound = datastore_mode.ModeState(datastore_mode.ENTERPRISE_PG)
        split = datastore_mode.ModeState(datastore_mode.LEGACY_SPLIT)     # passes the binding check
        patch.setattr(datastore_mode, "read_mode", lambda path=None: bound)
        patch.setattr(datastore_mode, "guard_store", lambda *a, **k: split)
        patch.setattr(nis, "_installation", lambda: "cutover-test")
        patch.setattr(inventory_identity, "dataset_id", lambda *a: "d" * 32)
        patch.setattr(intake_history, "record_save", lambda saved, **history: None)
        patch.setattr(save_intent, "_record_lines", lambda items: None)
        try:
            with TestClient(nis.create_app(tmp_path / "inventory.db", provider=provider),
                            base_url="http://localhost") as service:
                yield _Keyed(service)
        finally:
            provider.close()


def _link(client, save_id: str) -> str:
    return client.get(f"spool/intent?producer=station:one&save_id={save_id}")["intent"]["link_state"]


def test_a_recorded_use_is_answered_again_and_a_paused_save_is_finished_once(hub, tmp_path, monkeypatch):
    with _service(monkeypatch, tmp_path) as client:
        spool = _save(client).spool_ids[0]
        path = f"spool/{spool}/use"
        answer = client.keyed("PUT", path, {"use_weight": 50}, _KEY)
        _lose(client, "before", "PATCH", "spool/")     # the spool is made, its tag not linked
        with pytest.raises(save_replay.SavePending) as waiting:
            _save_paused(client)
        paused = waiting.value.spool_ids
    hub.run("DELETE FROM ops.inventory_outbox")
    made = hub.make()
    # since the backup the Hub finished the save, so nothing is waiting when the restore is asked for
    with _service(monkeypatch, tmp_path) as client:
        assert save_replay.recover(client) is False and _link(client, OTHER_ID) == "linked"
    hub.change_since()
    rc, said = hub.restore(made)
    assert rc == 0, said
    assert hub.read("SELECT link_state FROM inventory.save_intent WHERE link_state = 'pending'") == [("pending",)]
    spools = hub.read("SELECT count(*) FROM inventory.spool")
    receipts = hub.read("SELECT operation_id, response FROM inventory.receipt ORDER BY 1")
    with _service(monkeypatch, tmp_path) as client:
        assert client.keyed("PUT", path, {"use_weight": 50}, _KEY) == answer
        assert hub.read("SELECT operation_id, response FROM inventory.receipt ORDER BY 1") == receipts
        assert save_replay.recover(client) is False and _link(client, OTHER_ID) == "linked"
        assert _save_paused(client).spool_ids == paused and _save(client).spool_ids == [spool]
        assert save_records.holder(client, _PAUSED_UID) is None
    assert hub.read("SELECT count(*) FROM inventory.spool") == spools
