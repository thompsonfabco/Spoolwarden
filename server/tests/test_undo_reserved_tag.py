"""Undoing a link gives a tag back to a spool, but not while an unfinished save of a new spool has reserved that tag."""
import json

import pytest
from test_save_replay import UID, UID2, item, rig  # noqa: F401

from spoolwarden import event_sink, events, inventory, tags, undo
from spoolwarden.inventory import save_records
from spoolwarden.inventory_identity import observation
from spoolwarden.inventory_port import inventory_provider


@pytest.mark.parametrize("gives", ["its own", "another spool's"])
def test_an_undo_does_not_give_back_a_tag_that_a_save_has_reserved(rig, monkeypatch, gives):  # noqa: F811
    uid, other = tags.normalize_uid(UID), tags.normalize_uid(UID2)
    old, new = inventory.add_spools(rig.client, [item(count=2)], {}, dry=False).spool_ids
    if gives == "its own":
        inventory.link_tag(rig.client, new, uid, force=False, dry=False)
        taken = inventory.link_tag(rig.client, new, other, force=True, dry=False)
    else:
        inventory.link_tag(rig.client, old, uid, force=False, dry=False)
        taken = inventory.link_tag(rig.client, new, uid, force=True, dry=False)
    event = taken.event or rig.events("spool.opened")[-1]
    if gives == "its own":                      # a link of an opened spool has no event of its own: one that holds its facts
        cur = inventory_provider(rig.client).get_spool(new)
        event = events.EventStore().write("spool.opened", {"type": "spool", "id": str(new)}, event_sink.current_actor(), {
            **events_facts(cur), "before_tag": uid, "after_tag": other})
    before = json.dumps(rig.spools(), sort_keys=True)
    with monkeypatch.context() as reserved:
        reserved.setattr(save_records, "holder", lambda sm, asked: "a save" if asked == uid else None)
        with pytest.raises(undo.UndoError) as refused:
            undo.undo_event(event["id"], rig.client)
    assert refused.value.code == "tag_save_pending" and "Nothing was undone" in str(refused.value)
    assert json.dumps(rig.spools(), sort_keys=True) == before
    undo.undo_event(event["id"], rig.client)
    assert tags.stored(rig.client.get(f"spool/{old if gives != 'its own' else new}")) == uid


def events_facts(spool):
    return {"spool": str(spool["id"]), **observation(spool)}


@pytest.mark.parametrize("gives", ["its own", "another spool's"])
def test_an_undo_does_not_give_back_a_tag_that_another_spool_has_now(rig, gives):  # noqa: F811
    uid, other = tags.normalize_uid(UID), tags.normalize_uid(UID2)
    old, new, third = inventory.add_spools(rig.client, [item(count=3)], {}, dry=False).spool_ids
    if gives == "its own":
        inventory.link_tag(rig.client, new, uid, force=False, dry=False)
        inventory.link_tag(rig.client, new, other, force=True, dry=False)
        cur = inventory_provider(rig.client).get_spool(new)
        event = events.EventStore().write("spool.opened", {"type": "spool", "id": str(new)}, event_sink.current_actor(), {
            **events_facts(cur), "before_tag": uid, "after_tag": other})
        inventory.link_tag(rig.client, third, uid, force=False, dry=False)
    else:
        inventory.link_tag(rig.client, old, uid, force=False, dry=False)
        event = inventory.link_tag(rig.client, new, uid, force=True, dry=False).event
        rig.client.patch(f"spool/{third}", {"extra": {"nfc_id": json.dumps(uid)}})      # as another client of the inventory can
    before = json.dumps(rig.spools(), sort_keys=True)
    with pytest.raises(undo.UndoError) as refused:
        undo.undo_event(event["id"], rig.client)
    assert refused.value.code == "tag_taken" and "Nothing was undone" in str(refused.value)
    assert json.dumps(rig.spools(), sort_keys=True) == before
