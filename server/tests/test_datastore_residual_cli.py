"""A refused count leaves the list and any successful save visible."""
import io
import json
import sys

import pytest

from spoolwarden import cli, datastore_mode as dm, inventory, locations_cli, storage, storage_api
from spoolwarden.inventory_client import InventoryError


@pytest.fixture
def hub(tmp_path, monkeypatch):
    for key in ("ETC", "STATE", "OPT", "BACKUPS"):
        directory = tmp_path / key.lower()
        directory.mkdir()
        monkeypatch.setenv("SPOOLWARDEN_" + key, str(directory))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(cli.context, "_hub_audit", lambda what: None)
    storage.save(storage.Storage([
        storage.Location("Rack 1", sealed=True),
        storage.Location("Overflow", overflow=True, default_overflow=True),
    ]))
    return dm.DatastoreRefused("sealed_source", "/private/store")


@pytest.mark.parametrize("argv", [("locations", "list"), ("config", "show")])
@pytest.mark.parametrize("native", [False, True])
def test_counts_refusal_keeps_locations(hub, monkeypatch, capsys, argv, native):
    def fail(sm):
        if native:
            raise InventoryError("private", 503, dm.refusal_fields(hub))
        raise hub

    monkeypatch.setattr(inventory, "_used_locations", fail)
    assert cli.main(list(argv), sm_factory=object) == 0
    got = capsys.readouterr()
    text = " ".join((got.out + got.err).split())
    assert "Rack 1" in got.out and "Overflow" in got.out
    assert hub.reason in text and hub.action in text and "/private/store" not in text
    assert "Refused" in got.out

    assert cli.main([*argv, "--json"], sm_factory=object) == 0
    doc = json.loads(capsys.readouterr().out)
    if argv[0] == "config":
        doc = next(item for group in doc["groups"] for item in group["items"] if item["label"] == "Locations")
        rows = doc["value"]
    else:
        rows = doc["locations"]
    assert doc["counts_refusal"] == dm.refusal_fields(hub)
    assert rows[0]["name"] == "Rack 1" and rows[0]["used"] is None


@pytest.mark.parametrize("async_job", [False, True])
def test_counts_refusal_after_save_preserves_success(hub, monkeypatch, capsys, async_job):
    def fail(sm):
        raise hub

    def saved(sm, body):
        if async_job:
            return {"saved": False, "job": {"steps": 21}}
        return {"saved": True, **storage_api.display_view(sm)}

    monkeypatch.setattr(inventory, "_used_locations", lambda sm: {})
    monkeypatch.setattr(storage_api, "taken_or_unknown", fail)
    monkeypatch.setattr(storage_api, "save", saved)
    monkeypatch.setattr(locations_cli, "_wait_for_job", lambda sm, steps: {"state": "done"})
    args = ["locations", "add", "Rack 2"]
    assert cli.main(args, sm_factory=object) == 0
    got = capsys.readouterr()
    assert "Added Rack 2." in got.out
    assert hub.reason in got.err and hub.action in " ".join(got.err.split())
    assert cli.main([*args, "--json"], sm_factory=object) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] and doc["counts_refusal"] == dm.refusal_fields(hub)


@pytest.mark.parametrize("async_job", [False, True])
def test_interactive_counts_refusal_keeps_save_and_rename(hub, monkeypatch, capsys, async_job):
    def fail(sm):
        raise hub

    def saved(sm, body):
        if async_job:
            return {"saved": False, "job": {"steps": 21}}
        return {"saved": True, "text": "Rename complete.", **storage_api.display_view(sm)}

    monkeypatch.setattr(inventory, "_used_locations", lambda sm: {})
    monkeypatch.setattr(storage_api, "taken_or_unknown", fail)
    monkeypatch.setattr(storage_api, "save", saved)
    monkeypatch.setattr(locations_cli, "_wait_for_job", lambda sm, steps: {"state": "done", "text": "Rename complete."})
    monkeypatch.setattr(sys, "stdin", io.StringIO("3\n1\n1\nShelf\nq\nq\ns\nq\n"))
    assert cli.main(["config", "--numbered"], sm_factory=object) == 0
    got = capsys.readouterr()
    text = " ".join(got.out.split())
    assert "Saved 1 change: storage locations." in text and "Rename complete." in text
    assert hub.reason in text and hub.action in text
    assert "/private/store" not in text and "nothing was saved" not in got.err
