"""An already assigned name can still have a slot move to finish."""
import json
from unittest.mock import Mock

import pytest

from spoolwarden import config, event_sink, inventory_identity, inventory_port
from spoolwarden.bridge import registry


@pytest.fixture
def inventory(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    config.save({"modules": {"enterprise": False}})
    client = Mock()
    client.list_spools.return_value = []
    monkeypatch.setattr(inventory_port, "inventory_provider", lambda sm: sm)
    monkeypatch.setattr(inventory_identity, "client_authority", lambda sm: None)
    monkeypatch.setattr(event_sink, "emit", Mock())
    return client


@pytest.mark.parametrize("outcome", ["finish", "occupied", "authority"])
def test_rename_target_already_stored_still_checks_the_intent(inventory, outcome):
    registry.upsert(registry.Printer("B1", name="After", configured=True))
    old = registry._slot_prefix("Before") + "A1"
    new = registry._slot_prefix("After") + "A1"
    plan = {"serial": "B1", "old": "Before", "new": "After", "moves": [[8, old, new]],
            "authority": "other" if outcome == "authority" else None}
    intent = registry._rename_path()
    intent.write_text(json.dumps(plan))
    before = intent.read_bytes()
    inventory.list_spools.return_value = [{"id": 8, "location": new}]
    if outcome == "occupied":
        inventory.list_spools.return_value.append({"id": 9, "location": new})
    if outcome == "finish":
        assert registry.rename("B1", "After", actor="cli", inventory_client=inventory) is True
        assert not intent.exists()
        event_sink.emit.assert_called_once()
    else:
        reason = "destination slot" if outcome == "occupied" else "inventory changed"
        with pytest.raises(registry.RenameBlocked, match=reason):
            registry.rename("B1", "After", actor="cli", inventory_client=inventory)
        assert intent.read_bytes() == before
        event_sink.emit.assert_not_called()
    inventory.update_spool.assert_not_called()
    assert registry.load()["B1"].name == "After"


@pytest.mark.parametrize("old, new", [("Before", "After"), ("", "B1")])
def test_stored_name_change_without_a_move_still_emits(inventory, old, new):
    registry.upsert(registry.Printer("B1", name=old, configured=True))
    assert registry.rename("B1", new, actor="cli", inventory_client=inventory) is True
    assert registry.load()["B1"].name == new
    inventory.update_spool.assert_not_called()
    event_sink.emit.assert_called_once_with("printer.changed", {"type": "printer", "id": "B1", "name": new},
                                           {"family": "bambu", "names": "name"}, actor="cli")


def test_collision_resolves_before_repeat_is_skipped(inventory, monkeypatch):
    registry.upsert(registry.Printer("B1", name="Before", configured=True))
    registry.upsert(registry.Printer("B2", name="After", configured=True))
    assert registry.rename("B1", "After", actor="cli", inventory_client=inventory) is True
    assert registry.load()["B1"].name == "After 2"
    write = Mock(wraps=registry._write)
    monkeypatch.setattr(registry, "_write", write)
    assert registry.rename("B1", "After", actor="cli", inventory_client=inventory) is True
    write.assert_not_called()
    event_sink.emit.assert_called_once()
    assert registry.load()["B2"].name == "After"


def test_missing_printer_does_not_succeed(inventory):
    assert registry.rename("missing", "After", actor="cli", inventory_client=inventory) is False
    inventory.list_spools.assert_not_called()
    event_sink.emit.assert_not_called()
