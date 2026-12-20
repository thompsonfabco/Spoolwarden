"""tools/inventory-snapshot.py `restore`: the target's version is checked under the lock that the copy is written under."""
import importlib.util
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from spoolwarden.inventory_database import import_inventory

NEWER = 2147483647  # a version no release uses, standing for a newer inventory format
TOOL = Path(__file__).resolve().parents[2] / "tools" / "inventory-snapshot.py"  # the program under test


def _tool():
    spec = importlib.util.spec_from_file_location("inventory_snapshot_tool", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _store(path, first, journal="DELETE"):
    """A v1 store with a chain of ids from `first`; its highest spool is deleted again, so its id stays used up."""
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA journal_mode={journal}")
        import_inventory(db, vendors=[{"id": first, "name": "Demo"}], filaments=[{"id": first + 1, "vendor_id": first}],
                         spools=[{"id": first + 2, "filament_id": first + 1}, {"id": first + 50, "filament_id": first + 1}])
        db.execute("DELETE FROM spool WHERE id=?", (first + 50,))
        db.commit()


def _contents(path):
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return (db.execute("PRAGMA user_version").fetchone()[0],
                [db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                 for table in ("vendor", "filament", "spool", "sqlite_sequence")])


@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
def test_a_version_change_during_a_restore_is_never_overwritten(tmp_path, monkeypatch, journal):
    source, target = tmp_path / "snapshot.db", tmp_path / "live.db"
    _store(source, 101)
    _store(target, 701, journal)
    tool = _tool()
    check, checked, changed = tool.verify, [], []

    def check_then_change(db):
        check(db)
        checked.append(db)
        if len(checked) == 2:       # the target was just accepted: another program now changes its format
            with closing(sqlite3.connect(target, timeout=0, isolation_level=None)) as peer:
                try:
                    peer.execute(f"PRAGMA user_version={NEWER}")
                    changed.append(True)
                except sqlite3.OperationalError as exc:
                    assert "locked" in str(exc)

    monkeypatch.setattr(tool, "verify", check_then_change)
    tool.restore(source, target)
    assert len(checked) == 2
    assert not changed, f"a committed version change was overwritten, version now {_contents(target)[0]}"
    assert _contents(target) == _contents(source)


@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
def test_a_target_of_another_version_is_left_as_it_was(tmp_path, journal):
    source, target = tmp_path / "snapshot.db", tmp_path / "live.db"
    _store(source, 101)
    _store(target, 701, journal)
    with closing(sqlite3.connect(target)) as db:
        db.execute("PRAGMA user_version=2")
    before = _contents(target)
    with pytest.raises(ValueError, match="version"):
        _tool().restore(source, target)
    assert _contents(target) == before
