"""T04-8b review findings: pending save intents are settled by the Hub's keeper, history and `spool.added` come with the
settling, and the connector's sign-ins survive a lost Hub answer."""
from __future__ import annotations

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)

from spoolwarden import event_sink, intake_history, status, tags
from spoolwarden.inventory import mutations, save_intent, save_records, save_replay
from test_w01_t03_4 import pg  # noqa: F401  (fixture)
from test_w01_t04_8b_3 import ITEM, SAVE_ID, UID, _lose, _save, client  # noqa: F401  (fixture)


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


def _recorders(monkeypatch) -> tuple[list, list]:
    """What the history and the activity are asked to write."""
    histories, events = [], []
    monkeypatch.setattr(intake_history, "record_save", lambda saved, **kw: histories.append((saved, kw)))
    monkeypatch.setattr(event_sink, "emit_once", lambda kind, subject, data, **kw: events.append((kind, data)) or True)
    return histories, events


@pytest.mark.parametrize("lost", [("before", "PATCH", "spool/"), ("after", "POST", "spool/save")])
def test_an_interrupted_save_keeps_its_history_and_event(client, monkeypatch, lost):
    histories, events = _recorders(monkeypatch)
    _lose(client, *lost)
    with pytest.raises(save_replay.SavePending):
        _save(client)
    assert not histories and not events
    done, again = _save(client), _save(client)
    assert done.spool_ids == again.spool_ids
    key = save_records.key_of("station:one", SAVE_ID)
    assert [(saved[0]["spool_ids"], kw["save_key"], kw["weight"]) for saved, kw in histories] == [(done.spool_ids, key, 900)]
    assert [(kind, data["save"]) for kind, data in events] == [("spool.added", key)]


def test_the_keeper_writes_history_and_event_from_the_spool(client, monkeypatch):
    histories, events = _recorders(monkeypatch)
    _lose(client, "before", "PATCH", "spool/")
    with pytest.raises(save_replay.SavePending):
        _save(client)
    assert save_replay.recover(client) is False and save_replay.recover(client) is False
    assert len(histories) == 1 and len(events) == 1
    assert histories[0][0][0]["values"]["name"] == ITEM["name"] and histories[0][1]["tag"] == UID
    assert list(histories[0][0][0]["registered"]) == [str(histories[0][0][0]["spool_ids"][0])]      # which spool it was


def test_an_unwritten_history_leaves_the_intent_for_the_keeper(client, monkeypatch):
    def full(saved, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(intake_history, "record_save", full)
    assert _save(client).finishing and _state(client) == "pending"
    _recorders(monkeypatch)
    assert save_replay.recover(client) is False and _state(client) == "linked"


def test_giving_up_writes_history_and_event_first(client, monkeypatch):
    def full(saved, **kw):
        raise OSError("disk full")
    _lose(client, "before", "PATCH", "spool/")
    with pytest.raises(save_replay.SavePending):
        _save(client)
    monkeypatch.setattr(save_intent, "LEFT_OVER_S", 0)
    number = save_records.key_of("station:one", SAVE_ID)[:save_records.SHOWN]
    monkeypatch.setattr(intake_history, "record_save", full)
    with pytest.raises(save_intent.Unwritten):
        save_intent.give_up(number, client)
    assert _state(client) == "pending"
    histories, events = _recorders(monkeypatch)
    assert save_intent.give_up(number, client) and not save_intent.give_up(number, client)
    assert _state(client) == "conflict" and save_records.holder(client, UID) is None
    assert [kw["tag"] for _, kw in histories] == [None] and [kind for kind, _ in events] == ["spool.added"]


def test_a_tag_linked_by_another_process_is_not_marked_as_not_linked(client, monkeypatch):
    _recorders(monkeypatch)
    _lose(client, "before", "PATCH", "spool/")
    with pytest.raises(save_replay.SavePending) as waiting:
        _save(client)
    monkeypatch.setattr(save_intent, "LEFT_OVER_S", 0)
    key = save_records.key_of("station:one", SAVE_ID)

    def keeper(sent, to, body):          # the Hub links the tag between the command's look and its end
        if sent == "POST" and to == "spool/intent":
            client.before = lambda *a: None
            mutations.link_tag(client, waiting.value.spool_ids[0], UID, force=False, dry=False, _save=key)

    client.before = keeper
    assert save_intent.give_up(key[:save_records.SHOWN], client) == save_intent.LINKED
    assert _state(client) == "linked"


def test_a_link_that_arrives_after_the_save_was_given_up_is_recorded(client):
    _lose(client, "before", "PATCH", "spool/")
    with pytest.raises(save_replay.SavePending):
        _save(client)
    for state, then in (("conflict", "conflict"), ("linked", "linked"), ("conflict", "linked")):
        client.post("spool/intent", {"producer": "station:one", "save_id": SAVE_ID, "state": state})
        assert _state(client) == then


def test_checks_does_not_ask_for_a_link_that_is_there(client, monkeypatch):
    def full(saved, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(intake_history, "record_save", full)
    assert _save(client).finishing
    monkeypatch.setattr(save_intent, "LEFT_OVER_S", 0)
    monkeypatch.setattr(save_intent, "_inventory", lambda: client)
    [left] = save_intent.left_over(client)
    [row] = status.station_save_rows()
    assert left["linked"] and "still to be linked" not in row.text and not row.action
