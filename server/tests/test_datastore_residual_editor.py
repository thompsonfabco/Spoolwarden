"""Numbered storage editing distinguishes denied reads from a disconnected inventory."""
import json
from collections import Counter
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import cli, datastore_mode as dm, inventory, locations_cli, output, storage_api
from spoolwarden.cli.config_save import _ConfigSaveMixin
from spoolwarden.inventory_client import InventoryError
from test_datastore_residual_cli import hub  # noqa: F401


def _editor():
    owner = SimpleNamespace(embedded=False, staged={}, ui=Mock())
    editor = locations_cli.StorageEditor(owner, sm_factory=object)
    owner.storage_editor = lambda: editor
    rows = editor.rows_clean()
    rows[0]["name"] = "Shelf"
    owner.staged["storage"] = rows
    return owner, editor


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("during_save", [False, True])
def test_numbered_editor_reports_refusal_and_retries(hub, monkeypatch, native, during_save):
    denied = InventoryError("private diagnostic", 503, dm.refusal_fields(hub)) if native else hub
    read = Mock(return_value=Counter())
    save = Mock(return_value={"saved": True, "text": "Renamed."})
    monkeypatch.setattr(inventory, "_used_locations", read)
    monkeypatch.setattr(storage_api, "save", save)
    owner, editor = _editor()
    if during_save:
        save.side_effect = denied
    else:
        read.side_effect = denied
        note = " ".join(editor.list_screen().after)
        assert hub.reason in note and hub.action in note
        assert "did not answer" not in note and "private" not in note

    assert _ConfigSaveMixin._save_sidecar_stores(owner) == ("", False)
    message = owner.ui.error.call_args.args[0]
    assert hub.reason in message and hub.action in message
    assert "private" not in message and "no answer" not in message and "did not answer" not in message
    assert owner.staged["storage"][0]["name"] == "Shelf"
    if not during_save:
        save.assert_not_called()

    read.side_effect = save.side_effect = None
    assert _ConfigSaveMixin._save_sidecar_stores(owner) == ("Renamed.", True)
    assert "storage" not in owner.staged
    assert editor.counts_refusal is None


def test_numbered_editor_ordinary_outage(hub, monkeypatch):
    monkeypatch.setattr(inventory, "_used_locations", Mock(side_effect=InventoryError("offline", 503, {})))
    owner, editor = _editor()
    note = " ".join(editor.list_screen().after)
    assert "the inventory did not answer" in note and "offline" in note
    assert _ConfigSaveMixin._save_sidecar_stores(owner) == ("", False)
    assert "storage" in owner.staged
    assert "offline" in owner.ui.error.call_args.args[0]


@pytest.mark.parametrize("native", [True, False])
def test_remove_question_keeps_refused_count_distinct_from_zero(hub, monkeypatch, native):
    denied = InventoryError("private diagnostic", 503, dm.refusal_fields(hub)) if native else hub
    monkeypatch.setattr(inventory, "_used_locations", Mock(side_effect=denied))
    owner, editor = _editor()
    owner.staged["storage"].append({**locations_cli._blank_row(), "name": "Extra"})
    monkeypatch.setattr(editor, "pick", lambda question: 2)
    owner.ui.yesno.return_value = False
    editor.remove()
    prompt = owner.ui.yesno.call_args.args[0]
    assert locations_cli.text("storage_remove_body_unknown") in prompt
    assert locations_cli.text("storage_remove_body_none") not in prompt
    assert owner.staged["storage"][2]["name"] == "Extra"
    assert owner.staged["storage"][0]["name"] == "Shelf"


def test_background_rename_refusal_keeps_diagnostic_and_pending_edits(hub, monkeypatch, capsys):
    fields = dm.refusal_fields(hub)
    failure = {"state": "failed", "error": "private diagnostic", **fields}
    monkeypatch.setattr(inventory, "_used_locations", lambda sm: Counter())
    monkeypatch.setattr(storage_api, "save", lambda sm, body: {"saved": False, "job": {"steps": 21}})
    monkeypatch.setattr(storage_api, "job_state", lambda: failure)
    owner, editor = _editor()
    owner.ui.suspended.return_value = nullcontext()
    assert _ConfigSaveMixin._save_sidecar_stores(owner) == ("", False)
    msg = owner.ui.error.call_args.args[0]
    assert hub.reason in msg and hub.action in msg and "retry" in msg
    assert "nothing was saved" not in msg and "private" not in msg
    assert owner.staged["storage"][0]["name"] == "Shelf"

    args = ["locations", "add", "Rack 2"]
    assert cli.main(args, sm_factory=object) == output.FAILED
    got = capsys.readouterr()
    text = " ".join(got.err.split())
    assert hub.reason in text and hub.action in text and "retry" in text
    assert "private" not in text and "nothing was saved" not in text
    assert cli.main([*args, "--json"], sm_factory=object) == output.FAILED
    got = capsys.readouterr()
    doc = json.loads(got.out)
    assert not doc["ok"] and "retry" in doc["fix"]
    assert all(doc[k] == v for k, v in fields.items())
    assert "private" not in got.out + got.err
