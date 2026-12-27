"""Every connection that writes a rollback-journal SQLite file runs with synchronous=EXTRA: the directory is synced
after the journal is removed, so an answered write is not rolled back after a power cut."""
from __future__ import annotations

from collections import Counter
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
ROOT = Path(__file__).resolve().parents[2]  # the repository
TOOL = ROOT / "tools" / "import-inventory.py"  # the standalone import utility
# Every `sqlite3.connect(` in the product without EXTRA beside it: (file, line as written) -> why it needs none there.
EXEMPT = {
    ("install/migrate_preflight.py", 'with closing(sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True, timeout=5)) as con:'): "read-only",
    ("server/spoolwarden/backup_io.py", 'return sqlite3.connect(f"file:{path}?mode=ro", uri=True)'): "read-only",
    ("server/spoolwarden/backup_io.py", 'return sqlite3.connect(path)'): "scratch copy",
    ("server/spoolwarden/backup_source.py", 'with closing(sqlite3.connect(copy)) as dest:'): "private copy",
    ("server/spoolwarden/backup_source.py", 'with closing(sqlite3.connect("file:" + quote(path) + "?mode=rw", uri=True)) as source:'): "only read",
    ("server/spoolwarden/enterprise/store/conversion_freeze.py", 'with closing(sqlite3.connect(private)) as db:'): "private copy",
    ("server/spoolwarden/enterprise/store/conversion_freeze.py", 'with closing(sqlite3.connect(private.as_uri() + "?mode=ro&immutable=1", uri=True)) as old, \\'): "read-only",
    ("server/spoolwarden/enterprise/store/conversion_freeze.py", 'closing(sqlite3.connect(target)) as new:'): "new file",
    ("server/spoolwarden/enterprise/store/conversion_recovery.py", 'with closing(sqlite3.connect(f"{path.resolve().as_uri()}?{mode}", uri=True)) as db:'): "check only",
    ("server/spoolwarden/enterprise/store/conversion_replay.py", 'with closing(sqlite3.connect(Path(path).as_uri() + "?" + query, uri=True)) as db:'): "check only",
    ("server/spoolwarden/enterprise/store/conversion_replay.py", 'with closing(sqlite3.connect(path)) as db:'): "private copy",
    ("server/spoolwarden/enterprise/store/damaged_discard.py", 'db = sqlite3.connect(path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True,'): "the removal sets it, tested below",
    ("server/spoolwarden/enterprise/store/damaged_discard.py", 'db = sqlite3.connect(":memory:", isolation_level=None)'): "in memory",
    ("server/spoolwarden/enterprise/store/damaged_discard.py", 'with closing(_sqlite(path, write=False)) as db, closing(sqlite3.connect(":memory:")) as copy:'): "in memory",
    ("server/spoolwarden/enterprise/store/reverse_export_files.py", 'with closing(sqlite3.connect(path)) as db:'): "new file",
    ("server/spoolwarden/import_adapters/delivery.py", 'sqlite3.connect(file.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:'): "read-only",
    ("server/spoolwarden/import_adapters/devices.py", 'sqlite3.connect(file.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:'): "read-only",
    ("server/spoolwarden/import_adapters/events.py", 'sqlite3.connect(file.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:'): "read-only",
    ("server/spoolwarden/inventory/import_look.py", 'with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:'): "read-only",
    ("server/spoolwarden/inventory/import_rows.py", 'db = sqlite3.connect(file.as_uri() + "?mode=ro&immutable=1", uri=True)'): "read-only",
    ("server/spoolwarden/inventory/sqlite_repository.py", 'with closing(sqlite3.connect(self._read_only, uri=True, timeout=2)) as db:'): "read-only",
    ("server/spoolwarden/inventory/sqlite_repository.py", 'with closing(sqlite3.connect(self._read_write, uri=True, timeout=2)) as db:'): "only reads",
    ("server/spoolwarden/inventory_database.py", 'db = sqlite3.connect(tmp)'): "new file",
    ("server/spoolwarden/inventory_meta.py", 'db = sqlite3.connect(tmp)'): "new file",
    ("server/spoolwarden/inventory_migration.py", 'with closing(sqlite3.connect(flat)) as out:'): "scratch copy",
    ("server/spoolwarden/inventory_migration.py", 'with closing(sqlite3.connect(f"file:{copy}?mode=ro", uri=True)) as db:'): "read-only",
    ("server/spoolwarden/inventory_migration.py", 'gate = sqlite3.connect(source.as_uri() + "?mode=rw", uri=True, timeout=5)'): "lock only, writes nothing",
    ("server/spoolwarden/native_inventory_service.py", 'with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:'): "read-only",
    ("server/spoolwarden/plugins/print_management/usage_cutover.py", 'with closing(sqlite3.connect(uri, uri=True)) as db:'): "read-only",
    ("server/spoolwarden/webhooks.py", 'with closing(sqlite3.connect(":memory:")) as expected:'): "in memory",
    ("tools/import-inventory.py", 'with closing(sqlite3.connect(uri, uri=True)) as db:'): "read-only",
    ("tools/inventory-snapshot.py", 'return sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True)'): "restore sets it, tested below",
    ("tools/inventory-snapshot.py", 'with closing(open_existing(source, "ro")) as src, closing(sqlite3.connect(image)) as dst:'): "private copy",
}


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


def test_the_restore_utility(closed, tmp_path):
    source, target = tmp_path / "snapshot.db", tmp_path / "live.db"
    create_empty(source)
    create_empty(target)
    closed.clear()
    runpy.run_path(str(ROOT / "tools" / "inventory-snapshot.py"))["restore"](source, target)
    assert closed == [("live.db", EXTRA)]


def test_every_opener_sets_it_or_is_listed():
    """A new or missed writing connection fails here until it sets EXTRA or its reason is listed."""
    files = [*(ROOT / "server" / "spoolwarden").rglob("*.py"), *(ROOT / "install").rglob("*.py"),
             *(ROOT / "tools").glob("*.py")]
    found = Counter()
    for path in files:
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines):
            if "sqlite3.connect(" in line and "synchronous=EXTRA" not in "".join(lines[number + 1:number + 4]):
                found[path.relative_to(ROOT).as_posix(), line.strip()] += 1
    twice = ("server/spoolwarden/backup_source.py", "with closing(sqlite3.connect(copy)) as dest:")  # two such lines
    assert found == Counter([*EXEMPT, twice])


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
