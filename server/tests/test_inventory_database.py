import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from filament_kit.inventory_database import import_inventory
from filament_kit.inventory_database import NativeInventory
from filament_kit.inventory_port import inventory_provider


def test_operator_snapshot_roundtrip_with_open_wal(tmp_path):
    from contextlib import closing

    script = Path(__file__).resolve().parents[2] / "tools" / "inventory-snapshot.py"
    live = tmp_path / "live.db"
    snapshot = tmp_path / "snapshot.db"
    def run(*args):
        return subprocess.run([sys.executable, script, *args], capture_output=True, timeout=20)
    with closing(sqlite3.connect(live)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        import_inventory(db, vendors=[], filaments=[{"id": 12}], spools=[])
        inv = NativeInventory(db)
        inv.create_spool({"filament_id": 12, "initial_weight": 80})
        assert run("backup", live, snapshot).returncode == 0
        inv.record_usage(1, 6)
        assert run("backup", live, snapshot).returncode != 0
        assert run("restore", snapshot, live).returncode == 0
        assert inv.get_spool(1)["remaining_weight"] == 80
        assert run("restore", live, live).returncode != 0
        invalid = tmp_path / "invalid.db"
        with closing(sqlite3.connect(invalid)) as bad:
            bad.execute("CREATE TABLE not_inventory(x)")
        assert run("restore", invalid, live).returncode != 0
        assert inv.get_spool(1)["remaining_weight"] == 80


def test_native_inventory_import_preserves_archived_spools_ids_and_metadata(tmp_path):
    path = tmp_path / "inventory.db"
    db = sqlite3.connect(path)
    records = dict(vendors=[{"id": 9, "name": "Vendor"}],
                   filaments=[{"id": 21, "vendor": {"id": 9}, "extra": {"batch": "x"}}],
                   spools=[{"id": 73, "filament": {"id": 21}, "archived": True, "used_weight": 39.2}])
    import_inventory(db, **records)
    db.close()
    with sqlite3.connect(path) as reopened:
        assert reopened.execute("SELECT s.id, f.id, v.id, json_extract(s.payload, '$.archived'), "
                                "json_extract(s.payload, '$.used_weight'), json_extract(f.payload, '$.extra.batch') "
                                "FROM spool s JOIN filament f ON f.id=s.filament_id "
                                "JOIN vendor v ON v.id=f.vendor_id").fetchone() == (73, 21, 9, 1, 39.2, "x")
        with pytest.raises(ValueError, match="empty"):
            import_inventory(reopened, **records)


@pytest.mark.parametrize("spools", [
    [{"id": 11, "filament_id": 99}],
    [{"id": 11, "filament_id": 1}, {"id": 11, "filament_id": 1}],
    [{"id": 11, "filament_id": 1, "filament": {"id": 2}}],
])
def test_native_inventory_import_rolls_back_and_can_retry(spools):
    with sqlite3.connect(":memory:") as db:
        with pytest.raises((sqlite3.IntegrityError, ValueError)):
            import_inventory(db, vendors=[], filaments=[{"id": 1}], spools=spools)
        assert db.execute("SELECT name FROM sqlite_schema").fetchall() == []
        import_inventory(db, vendors=[], filaments=[{"id": 1}], spools=[{"id": 2, "filament_id": 1}])


def test_native_semantic_operations_and_concurrent_usage(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        native = NativeInventory(db)
        assert inventory_provider(native) is native
        vendor = native.create_vendor({"name": "Workshop"})
        filament = native.create_filament({"vendor_id": vendor["id"], "weight": 100})
        spool = native.create_spool({"filament_id": filament["id"]})
        sid = spool["id"]
        assert spool["filament"]["vendor"] == vendor
        assert native.update_filament(filament["id"], {"name": "PLA"})["vendor"] == vendor
        native.update_spool(sid, {"archived": True})
        assert native.list_spools() == []
        assert native.list_spools(archived=True)[0]["filament"]["name"] == "PLA"

    def use(_):
        with closing(sqlite3.connect(path)) as db:
            NativeInventory(db).record_usage(sid, 1)
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(use, range(20)))
    with closing(sqlite3.connect(path)) as db:
        native = NativeInventory(db)
        assert native.get_spool(sid)["remaining_weight"] == 80
        restored = native.record_usage(sid, -3)
        assert (restored["remaining_weight"], restored["used_weight"]) == (83, 17)


def test_migrated_spool_lengths_follow_usage_and_filament_geometry():
    from contextlib import closing
    from math import pi

    with closing(sqlite3.connect(":memory:")) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 2, "density": 1, "diameter": 2}],
                         spools=[{"id": 9, "filament_id": 2, "initial_weight": 100, "used_weight": 20,
                                  "remaining_weight": 80, "used_length": 1, "remaining_length": 2}])
        inventory = NativeInventory(db)
        changed = inventory.record_usage(9, 10)
        assert changed["used_length"] == pytest.approx(30000 / pi)
        assert changed["remaining_length"] == pytest.approx(70000 / pi)
        inventory.update_filament(2, {"density": 2})
        for doc in (inventory.get_spool(9), inventory.list_spools()[0], next(inventory.export_rows("spools"))):
            assert doc["used_length"] == pytest.approx(15000 / pi)
            assert doc["remaining_length"] == pytest.approx(35000 / pi)
        inventory.update_filament(2, {"density": 0})
        assert "used_length" not in inventory.get_spool(9)


def test_verify_staged_inventory_through_cli(tmp_path):
    script = Path(__file__).resolve().parents[2] / "tools" / "import-inventory.py"
    source, db = tmp_path / "source.json", tmp_path / "staged #1.db"
    records = {"vendors": [{"id": 3}], "filaments": [{"id": 4, "vendor": {"id": 3}}, {"id": 5}],
               "spools": [{"id": 12, "filament_id": 4, "archived": True, "extra": {"label": "lot"}}]}

    def run(*flags):
        source.write_text(json.dumps(records), encoding="utf-8")
        return subprocess.run([sys.executable, str(script), *flags, str(source), str(db)], capture_output=True)

    assert run("--verify").returncode != 0
    assert not db.exists()
    assert run().returncode == 0
    original = db.read_bytes()
    records["filaments"].reverse()
    records["spools"][0] = {"extra": {"label": "lot"}, "archived": True, "id": 12, "filament_id": 4}
    assert run("--verify").returncode == 0
    records["spools"][0]["archived"] = 1
    assert b"spool 12 fields differ" in run("--verify").stderr
    records["spools"][0]["archived"] = True
    records["spools"][0]["filament_id"] = 5
    assert b"relationships differ" in run("--verify").stderr
    records["spools"].clear()
    assert run("--verify").returncode != 0
    assert db.read_bytes() == original
