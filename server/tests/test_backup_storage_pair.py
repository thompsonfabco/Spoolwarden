"""A native inventory copy and its storage list must describe the same point in a rename."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
from zipfile import ZipFile

import pytest

from spoolwarden import backup, csv_io, storage
from spoolwarden.backup import archive
from spoolwarden.inventory_database import NativeInventory, import_inventory
from test_backup import kit  # noqa: F401

OLD, NEW = "Box ", "Annex  "  # the box prefix before and after the rename (the two spaces are meant)
# [spool id, old place, new place] of each spool the rename moves
MOVES = [[i, OLD + s, NEW + s] for i, s in enumerate(("01", "07", "101"), 1)]
XML = "var/lib/filament-kit/storage.xml"  # the storage list's name inside an archive
CSV = ('name,type,limit,count,prefix,fill,materials,overflow,default_overflow,sealed\n'  # the import that renames the box's prefix
       'Box,containers,,110,"Annex  ",any,,no,no,no\n')


def _positions(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return {r["id"]: r["location"] for r in NativeInventory(conn).list_spools()}


def _expected(n):
    return {**{i: new if i <= n else old for i, old, new in MOVES}, 4: "Peer"}


def _change(db, cutoff=0):
    class Interrupted(BaseException):
        pass

    class Inventory(NativeInventory):
        def update_spool(self, sid, body):
            result = super().update_spool(sid, body)
            if sid == cutoff:
                raise Interrupted()
            return result

    with closing(sqlite3.connect(db)) as conn:
        try:
            result = csv_io.import_locations(CSV, sm=Inventory(conn), dry_run=False)
        except Interrupted:
            assert cutoff
        else:
            assert not cutoff and result["change"] == 1


def _create_list():
    loc = storage.Location
    storage.save(storage.Storage([loc("Peer", limit=10, fill=storage.ANY),
                                  loc("Box", storage.CONTAINERS, count=110, fill=storage.ANY),
                                  loc("Overflow", overflow=True, default_overflow=True),
                                  loc("Sealed", sealed=True)]))


@pytest.fixture
def native(kit, monkeypatch):
    db = kit / "native" / "paired.db"
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(db))
    assert archive.native_db() == db
    with closing(sqlite3.connect(db)) as conn:
        import_inventory(conn, vendors=[], filaments=[dict(id=1, name="PLA", weight=1000)],
                         spools=[dict(id=i, filament_id=1, location=loc, initial_weight=1000, used_weight=0)
                                 for i, loc in _expected(0).items()])
    return db


def _capture(kit, nightly, step=None):
    if not nightly:
        return backup.create(step=step)
    tmp = kit / ".nightly.tmp"
    tmp.touch()
    target = kit / "today.tar.gz"
    backup.nightly_tar(tmp, kit, target)
    return tmp.replace(target)


@pytest.mark.parametrize("nightly", [False, True])
@pytest.mark.parametrize("stage", ["absent", "clean", "partial", "moved"])
def test_stable_pair(kit, native, nightly, stage):
    n = {"absent": 0, "clean": 3, "partial": 1, "moved": 3}[stage]
    if stage != "absent":
        _create_list()
        _change(native, 0 if stage == "clean" else n)
    xml = storage._file()
    before = xml.read_bytes() if xml.exists() else None
    out = _capture(kit, nightly)
    if nightly:
        with tarfile.open(out) as tf:
            packed = tf.extractfile(XML).read() if XML in tf.getnames() else None
            payload = tf.extractfile("inventory/native.db").read()
    else:
        with ZipFile(out) as zf:
            packed = zf.read("files/" + XML) if "files/" + XML in zf.namelist() else None
            payload = zf.read("inventory/native.db")
    db = kit / "copy.db"
    db.write_bytes(payload)
    assert _positions(db) == _positions(native) == _expected(n)
    assert packed == before == (xml.read_bytes() if xml.exists() else None)
    if packed:
        saved = storage.from_xml(packed.decode())
        row = saved.locations[1]
        assert (row.id, row.name, row.container_prefix()) == ("loc-2", "Box", NEW if stage == "clean" else OLD)
        assert saved.rename_plan == (None if stage == "clean" else {
            "renames": [[OLD, NEW, True]], "spools": MOVES, "containers": {OLD: ["loc-2", "Box"]}})


@pytest.mark.parametrize("nightly", [False, True])
@pytest.mark.parametrize("when", ["csv", "partial", "created", "removed", "skipped", "during_read"])
def test_intervening_storage_change(kit, native, monkeypatch, nightly, when):
    if when != "created":
        _create_list()
    prior = backup.create()
    old = prior.read_bytes()
    xml = storage._file()
    events = []
    monkeypatch.setattr(archive, "_emit_event", lambda kind, *args: events.append(kind))
    calls = []

    def intervene():
        calls.append(when)
        if when in ("csv", "partial"):
            # A different process exercises the writer without inheriting the capture locks.
            subprocess.run([sys.executable, "-c",
                            "import runpy,sys;sys.path.insert(0,sys.argv[4]);"
                            "runpy.run_path(sys.argv[1])['_change'](sys.argv[2],int(sys.argv[3]))",
                            str(Path(__file__).resolve()), str(native), str(int(when == "partial")),
                            str(Path(__file__).resolve().parent)],   # not the folder pytest started in
                           check=True, timeout=20)
        elif when == "created":
            _create_list()
        elif when == "removed":
            xml.unlink()

    def step(label):
        if label == "Collecting the settings and pairings" and when not in ("during_read", "skipped"):
            intervene()

    if nightly:
        walk = archive._walk

        def before_walk(w):
            step("Collecting the settings and pairings")
            walk(w)

        monkeypatch.setattr(archive, "_walk", before_walk)
    if when == "skipped":
        exclude = archive._excluded

        def skip(root, rel):
            if f"{root}/{rel}" == XML:
                calls.append(when)
                return True
            return exclude(root, rel)

        monkeypatch.setattr(archive, "_excluded", skip)
    if when == "during_read":
        writer = archive._TarWriter if nightly else archive._Writer
        write = writer.file

        def replace(self, root, rel, *args, **kwargs):
            if f"{root}/{rel}" == XML:
                calls.append(when)
                updated = storage.load()
                updated.locations[0].limit = 20
                storage.save(updated)
            return write(self, root, rel, *args, **kwargs)

        monkeypatch.setattr(writer, "file", replace)
    with pytest.raises(backup.BackupError, match="storage.xml"):
        _capture(kit, nightly, step)
    assert calls == [when]
    assert prior.read_bytes() == old and list(prior.parent.iterdir()) == [prior]
    assert not (kit / "today.tar.gz").exists()
    assert events == ([] if nightly else ["backup.failed"])
    assert _positions(native) == _expected({"csv": 3, "partial": 1}.get(when, 0))
    if when == "removed":
        assert not xml.exists()
    else:
        saved = storage.from_xml(xml.read_text())
        assert saved.locations[1].container_prefix() == (NEW if when == "csv" else OLD)
        assert saved.rename_pending == (when == "partial")
        assert saved.locations[0].limit == (20 if when == "during_read" else 10)



@pytest.mark.parametrize("nightly", [False, True])
@pytest.mark.parametrize("replace", [False, True])
def test_equal_size_storage_generation(kit, native, monkeypatch, nightly, replace):
    import os

    _create_list()
    path = storage._file()
    stamp = 1700000000123456700
    os.utime(path, ns=(stamp, stamp))
    original = path.read_bytes()
    edited = original.replace(b"Peer", b"Next")
    assert edited != original and len(edited) == len(original)
    prior = backup.create()
    keep = prior.read_bytes()
    backup.verify(prior)
    writer = archive._TarWriter if nightly else archive._Writer
    write = writer.file
    calls = []

    def change(self, root, rel, src, *args, **kwargs):
        if f"{root}/{rel}" == XML:
            old = path.lstat()
            if os.name == "nt":
                assert src.read() == original
                src.seek(0)
            else:
                assert os.path.samestat(old, os.fstat(src.fileno()))
            if replace:
                other = path.with_suffix(".new")
                other.write_bytes(edited)
                os.utime(other, ns=(stamp, stamp))
                other.replace(path)
                assert not os.path.samestat(old, path.lstat())
            else:
                path.write_bytes(edited)
                os.utime(path, ns=(stamp, stamp + 2000000000))
                assert os.path.samestat(old, path.lstat())
            assert path.stat().st_size == old.st_size
            assert (path.stat().st_mtime_ns == old.st_mtime_ns) == replace
            calls.append(rel)
        return write(self, root, rel, src, *args, **kwargs)

    monkeypatch.setattr(writer, "file", change)
    with pytest.raises(backup.BackupError, match="storage.xml"):
        _capture(kit, nightly)
    assert calls == ["storage.xml"] and path.read_bytes() == edited
    assert prior.read_bytes() == keep and list(prior.parent.iterdir()) == [prior]
    assert not (kit / "today.tar.gz").exists()
