import sqlite3

import pytest

from filament_kit.inventory_database import import_inventory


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
