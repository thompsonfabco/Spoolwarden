"""Every connection that writes a rollback-journal SQLite file runs with synchronous=EXTRA: the directory is synced
after the journal is removed, so an answered write is not rolled back after a power cut."""
from __future__ import annotations

from contextlib import closing
import io
import json
from pathlib import Path
import runpy
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from spoolwarden import inventory_health, inventory_meta, inventory_migration, webhooks
from spoolwarden.enterprise.store import damaged_discard as dd
from spoolwarden.inventory import observations
from spoolwarden.inventory.sqlite_repository import SqliteStoreProvider
from spoolwarden.inventory_database import create_empty
from spoolwarden.setup_console.inventory_preferences_tab import preferences
from spoolwarden.setup_console.overview_layout import _layout
from test_w01_t06_5e import _discard_all, _preferences, source  # noqa: F401 - fixture

EXTRA = 3  # what PRAGMA synchronous answers for EXTRA
TOOL = Path(__file__).resolve().parents[2] / "tools" / "import-inventory.py"  # the standalone import utility


@pytest.fixture
def closed(monkeypatch, tmp_path):
    """(file name, synchronous) of every connection that could write, read as it is closed."""
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    seen, connect = [], sqlite3.connect

    def recording(target, *args, **kwargs):
        class Recorded(sqlite3.Connection):
            def close(self):
                if "mode=ro" not in str(target):
                    seen.append((str(target).split("?")[0].rsplit("/", 1)[-1],
                                 self.execute("PRAGMA synchronous").fetchall()[0][0]))
                super().close()

        return connect(target, *args, factory=Recorded, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", recording)
    return seen


def test_the_inventory_and_meta_file(closed, tmp_path):
    store, meta = tmp_path / "inventory.db", tmp_path / "inventory-meta.db"
    create_empty(store)
    inventory_meta.create(meta)
    closed.clear()      # a new file is made durable by the fsync of the file and its folder
    provider = SqliteStoreProvider(store, meta)
    with provider.open():
        pass
    with provider.open_meta(write=True):
        pass
    assert closed == [("inventory.db", EXTRA), ("inventory-meta.db", EXTRA)]


def test_an_import_builds_with_it(closed, tmp_path):
    snapshot = inventory_migration.Snapshot(
        [], [], [], [], {}, inventory_migration.SourceIdentity("file", None, "1", None, None), None)
    inventory_migration.build(snapshot, tmp_path)
    assert [one for one in closed if not one[0].startswith(".")] == [("inventory.db", EXTRA), ("inventory-meta.db", EXTRA)]


def test_the_import_utility(closed, tmp_path, monkeypatch):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"vendors": [], "filaments": [], "spools": []}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(TOOL), str(snapshot), str(tmp_path / "inventory.db")])
    runpy.run_path(str(TOOL), run_name="__main__")
    assert closed == [("inventory.db", EXTRA)]


def test_observations(closed):
    observations.tare("hub", {"id": 1, "filament": {"vendor": {"id": 1, "name": "Maker"}}},
                      {"confirmed_empty": True, "measured_g": 200, "uncertainty_g": 1, "line": "PLA",
                       "construction": "cardboard", "revision": "1"}, add=True)
    assert closed == [("inventory-observations.sqlite3", EXTRA)]


def test_health_acknowledgements(closed, monkeypatch, tmp_path):
    monkeypatch.setattr(inventory_health, "findings", lambda *args: [])
    inventory_health.dashboard(None, "hub", None, store=tmp_path / "health.sqlite3")
    assert closed == [("health.sqlite3", EXTRA)]


def test_preferences(closed, tmp_path):
    class Catalog:
        def get(self, path):
            return [{"id": 44, "name": "PLA"}]

    preferences(Catalog(), "one", "hub", store=tmp_path / "preferences.sqlite3")
    assert closed and set(closed) == {("preferences.sqlite3", EXTRA)}


def test_overview_layout(closed):
    person = SimpleNamespace(type="user", id="a", session_id="valid")
    _layout(SimpleNamespace(state=SimpleNamespace(principal=person, enterprise_user={"user_id": "a"})))
    assert closed == [("overview-layout.sqlite3", EXTRA)]


def test_webhooks_and_the_child_that_queues_for_root(closed, monkeypatch):
    with closing(webhooks._db()):
        pass
    monkeypatch.setattr(sys, "argv", ["-c", str(webhooks._path())])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(["1", "2026-12-26T00:00:00Z", "backup.finished", "f"])))
    exec(compile(webhooks._ENQUEUE, "enqueue", "exec"), {})
    assert closed == [("webhook-delivery.sqlite3", EXTRA)] * 2


def test_the_removal_of_damaged_records(source, monkeypatch, tmp_path):  # noqa: F811
    _preferences(source, ("who", "inv", '{"favorites": [], "searches": {}}'), ("who", "other", "not json"))
    log = tmp_path / "synchronous"
    log.write_text("")
    log.chmod(0o666)        # as root the removal's process runs as the folder's owner
    record = (f"import sqlite3; real = sqlite3.connect\n"
              f"class Recorded(sqlite3.Connection):\n"
              f"    def close(self):\n"
              f"        if 'mode=rw' in self.target:\n"
              f"            open({str(log)!r}, 'a').write(str(self.execute('PRAGMA synchronous').fetchall()[0][0]))\n"
              f"        super().close()\n"
              f"def connect(target, *args, **kwargs):\n"
              f"    db = real(target, *args, factory=Recorded, **kwargs)\n"
              f"    db.target = str(target)\n"
              f"    return db\n"
              f"sqlite3.connect = connect\n")
    monkeypatch.setattr(dd, "CHILD", f"exec({record!r}); " + dd.CHILD)
    _discard_all(source)
    assert log.read_text() == str(EXTRA)
