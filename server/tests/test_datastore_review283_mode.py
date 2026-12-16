"""File store seals and path-free database mode diagnostics at root command boundaries."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.cli import cmd_datastore, context


@pytest.mark.skipif(os.name == "nt", reason="the Windows Hub does not use migration seals")
@pytest.mark.parametrize("sealed_name", ["alias", "target"])
def test_store_guard_checks_both_sides_of_a_symlink(tmp_path, sealed_name):
    target = tmp_path / "store.db"
    target.write_bytes(b"original")
    alias = tmp_path / "alias.db"
    alias.symlink_to(target)
    assert dm.guard_store("O21", alias, backend="sqlite").mode == dm.HOME
    dm.seal_path(alias if sealed_name == "alias" else target).write_text("cutover-7", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as refused:
        dm.guard_store("O21", alias, backend="sqlite")
    assert refused.value.reason == "sealed_source"
    assert "cutover-7" in refused.value.detail


@pytest.mark.parametrize("operation,handler", [
    ("establish", cmd_datastore._handle_establish),
    ("revalidate", cmd_datastore._handle_revalidate),
    ("clear_leftover", cmd_datastore._handle_clear),
])
def test_root_command_prints_reason_and_action_without_record_paths(monkeypatch, capsys, operation, handler):
    exc = dm.DatastoreRefused("sealed_source", "/private/record.xml", action="check the target")

    def refuse():
        raise exc

    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(context, "_confirm", lambda *args, **kwargs: None)
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.ENTERPRISE_PG, record=dm.Record(
        mode=dm.ENTERPRISE_PG, generation=2)))
    monkeypatch.setattr(dm, "is_leftover_record", lambda record: True)
    monkeypatch.setattr(dm, operation, refuse)
    assert handler(SimpleNamespace(yes=True)) == 1
    captured = capsys.readouterr()
    text = " ".join((captured.err + captured.out).split())
    assert dm.REASONS[exc.reason] in text and exc.reason in text
    assert exc.action in text and exc.detail not in text
