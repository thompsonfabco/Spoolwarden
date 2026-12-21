"""What T04-6 and T04-8 left for their merge: the push key at the Hub's start, the rename intent cleared with the
registry, and a 503 for the Setup page's reader routes when the database does not answer."""
from __future__ import annotations

import json

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from spoolwarden import __main__ as hub_main, datastore_mode, moved_store
from spoolwarden.bridge import registry
from spoolwarden.web import push

PLAN = {"serial": "P1", "old": "a", "new": "b", "moves": [], "authority": "x"}  # a rename intent left by a stop


def test_the_hub_makes_the_push_key_only_with_the_database(monkeypatch):
    made = []  # one entry for each key asked for
    monkeypatch.setattr(push, "vapid", lambda: made.append(1))
    monkeypatch.setattr(moved_store, "in_database", lambda code: False)
    hub_main._make_push_key()
    assert made == []
    monkeypatch.setattr(moved_store, "in_database", lambda code: code == "O17")
    hub_main._make_push_key()
    assert made == [1]


def test_a_push_key_failure_does_not_stop_the_start(monkeypatch):
    def fail():
        raise OSError("away")

    monkeypatch.setattr(moved_store, "in_database", lambda code: True)
    monkeypatch.setattr(push, "vapid", fail)
    hub_main._make_push_key()


def test_the_rename_intent_is_cleared_with_the_registry_or_not_at_all(moved_pg):
    registry._save_rename(PLAN, json.dumps(PLAN).encode("utf-8"))
    with pytest.raises(RuntimeError):
        with registry._locked():
            registry._write_after_slot_rename({}, True)
            raise RuntimeError("refused after the write")
    assert registry._pending_slot_rename() == PLAN    # rolled back with the registry
    with registry._locked():
        registry._write_after_slot_rename({}, True)
    assert registry._pending_slot_rename() is None


def test_an_unreachable_database_is_a_503_with_a_reason_on_the_setup_page():
    from spoolwarden.setup_page.auth_gate import _store_error_json

    answer = _store_error_json(moved_store.Unreachable("away"))
    assert answer.status_code == 503
