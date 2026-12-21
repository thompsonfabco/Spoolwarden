"""T04-8b review findings: pending save intents are settled by the Hub's keeper, history and `spool.added` come with the
settling, and the connector's sign-ins survive a lost Hub answer."""
from __future__ import annotations

import pytest

from spoolwarden import tags
from spoolwarden.inventory import mutations, save_intent, save_records, save_replay
from test_w01_t03_4 import pg  # noqa: F401  (fixture)
from test_w01_t04_8b_3 import SAVE_ID, UID, _lose, _save, client  # noqa: F401  (fixture)


def _state(client) -> str:
    return client.get(f"spool/intent?producer=station:one&save_id={SAVE_ID}")["intent"]["link_state"]


def _other_spool(client) -> int:
    first = client.get("spool")[0]
    return client.post("spool", {"filament_id": first["filament"]["id"]})["id"]


def _moves_to_another_spool(client):
    other = _other_spool(client)
    mutations.link_tag(client, other, UID, force=True, dry=False)
    assert tags.stored(client.get(f"spool/{other}")) == UID


def test_the_keeper_settles_a_tag_that_is_on_the_spool(client):
    _lose(client, "before", "POST", "spool/intent")     # linked, the settling is lost
    with pytest.raises(save_replay.SavePending):
        _save(client)
    assert _state(client) == "pending"
    assert save_replay.recover(client) is False
    assert _state(client) == "linked"
    _moves_to_another_spool(client)


def test_the_keeper_finishes_a_link_the_station_gave_up(client):
    _lose(client, "before", "PATCH", "spool/")          # the spool is made, the link is not
    with pytest.raises(save_replay.SavePending) as waiting:
        _save(client)
    assert save_replay.recover(client) is False
    assert _state(client) == "linked"
    assert tags.stored(client.get(f"spool/{waiting.value.spool_ids[0]}")) == UID
    _moves_to_another_spool(client)


def test_a_lost_save_frees_its_tag(client, monkeypatch):
    _lose(client, "before", "PATCH", "spool/")
    with pytest.raises(save_replay.SavePending):
        _save(client)
    find = save_intent._find

    def replaced(*args):
        intent = find(*args)
        return intent and {**intent, "spool_registered": "2000-01-01T00:00:00+00:00"}
    monkeypatch.setattr(save_intent, "_find", replaced)
    with pytest.raises(save_replay.SaveLost):
        _save(client)
    assert _state(client) == "conflict" and save_records.holder(client, UID) is None
    _moves_to_another_spool(client)


def test_the_keeper_keeps_trying_while_the_inventory_does_not_answer(client):
    _lose(client, "before", "GET", "spool/intent?pending")
    assert save_replay.recover(client) is True
