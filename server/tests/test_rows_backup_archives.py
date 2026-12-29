"""A location rename during a backup: no saved archive may hold an inventory and a storage list that disagree."""
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

from spoolwarden import backup, config, csv_io, storage
from spoolwarden.inventory_backends import NATIVE_URL
from spoolwarden.inventory_database import NativeInventory, import_inventory
from test_backup import kit  # noqa: F401

OLD, NEW = "Box ", "Annex  "                            # the set's container prefix before and after the rename
CSV = ("name,type,limit,count,prefix,fill,materials,overflow,default_overflow,sealed\n"
       'Box,containers,,110,"Annex  ",any,,no,no,no\n')  # the locations file that changes only the prefix

RENAME = ("import runpy,sys;sys.path.insert(0,sys.argv[3]);"   # argv[3]: the tests' folder, wherever pytest started
          "runpy.run_path(sys.argv[1])['rename'](sys.argv[2])")       # the rename, done by another process


def rename(db):
    with closing(sqlite3.connect(db)) as conn:
        assert csv_io.import_locations(CSV, sm=NativeInventory(conn), dry_run=False)["change"] == 1


def positions(db):
    with closing(sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True)) as conn:
        return {r["id"]: r["location"] for r in NativeInventory(conn).list_spools()}


def expect(prefix):
    return {1: prefix + "01", 2: prefix + "07", 3: prefix + "101", 4: "Peer"}


def bind(root, monkeypatch):
    """A Hub of its own with the built-in inventory, all in the test's folder."""
    for key in ("state", "etc", "opt"):
        (root / key).mkdir(exist_ok=True, parents=True)
        for env in ("FK_", "SPOOLWARDEN_"):
            monkeypatch.setenv(env + key.upper(), str(root / key))
    db = root / "inventory.db"
    for env in ("FK_", "SPOOLWARDEN_"):
        monkeypatch.setenv(env + "NATIVE_INVENTORY_DB", str(db))
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL, modules={"server": True, "printers": True})
    config.save(cfg)
    storage._cache = None
    assert storage._file() == root / "state" / "storage.xml" and backup.policy.native_db() == db
    return db


def test_no_saved_archive_is_split(kit, monkeypatch):  # noqa: F811
    db = bind(kit, monkeypatch)
    with closing(sqlite3.connect(db)) as conn:
        import_inventory(conn, vendors=[], filaments=[dict(id=1, name="PLA", weight=1000)],
                         spools=[dict(id=i, filament_id=1, location=loc, initial_weight=1000, used_weight=0)
                                 for i, loc in expect(OLD).items()])
    row = storage.Location
    storage.save(storage.Storage([row("Peer", limit=10, fill=storage.ANY),
                                  row("Box", storage.CONTAINERS, count=110, fill=storage.ANY),
                                  row("Overflow", overflow=True, default_overflow=True), row("Sealed", sealed=True)]))
    renamed = []

    def step(label):
        if label == "Collecting the settings and pairings" and not renamed:
            renamed.append(label)
            subprocess.run([sys.executable, "-c", RENAME, str(Path(__file__)), str(db),
                            str(Path(__file__).resolve().parent)], check=True, timeout=20)

    said = None
    try:
        backup.create(step=step)
    except backup.BackupError as e:
        said = str(e)
    assert renamed and positions(db) == expect(NEW), "the rename did not happen during the backup"
    pairs = []
    for archive in config.paths().backups.glob("*.zip"):
        with ZipFile(archive) as z:
            copy = kit / "copy.db"
            copy.write_bytes(z.read("inventory/native.db"))
            listed = storage.from_xml(z.read("files/var/lib/filament-kit/storage.xml").decode())
        pairs.append((listed.locations[1].container_prefix(), positions(copy)))
    print("ARCHIVES", pairs, "refused", said)
    assert all(pair in ((OLD, expect(OLD)), (NEW, expect(NEW))) for pair in pairs), "a saved archive is split"
    assert pairs or "storage" in said                       # a refusal names what changed
    backup.create()                                         # and the next backup works
    newest = max(config.paths().backups.glob("*.zip"), key=lambda f: f.stat().st_mtime_ns)
    with ZipFile(newest) as z:
        (kit / "copy.db").write_bytes(z.read("inventory/native.db"))
        listed = storage.from_xml(z.read("files/var/lib/filament-kit/storage.xml").decode())
    assert (listed.locations[1].container_prefix(), positions(kit / "copy.db")) == (NEW, expect(NEW))
