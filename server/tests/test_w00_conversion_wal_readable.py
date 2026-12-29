"""W00 conversion_recovery WAL sidecar handling."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from spoolwarden import safe_fs
from spoolwarden.enterprise.store import conversion_recovery as recovery
from spoolwarden.import_adapters import core


def _make_source(root: Path) -> core.Source:
    etc = root / "etc"
    state = root / "state"
    web = root / "web"
    inventory = root / "inventory"
    for folder in (etc, state, web, inventory):
        folder.mkdir(parents=True, exist_ok=True)
    return core.Source(etc=etc, state=state, web=web, inventory=inventory)


def _create_uncheckpointed_wal_db(db_path: Path) -> sqlite3.Connection:
    """Create a WAL-mode database with a committed row left uncheckpointed in `-wal`.

    Returns the open writer connection so SQLite keeps the `-wal` and `-shm` sidecars alive.
    """
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT NOT NULL)")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("INSERT INTO items (id, label) VALUES (1, 'uncheckpointed')")
    conn.commit()
    return conn


@pytest.fixture
def ordinary_user(monkeypatch) -> None:
    """These tests are of what a process that is not root does, so run as root they stand in for one. The root side
    is test_w00_conversion_replay's."""
    monkeypatch.setattr(safe_fs, "really_root", lambda: False)


@pytest.mark.usefixtures("ordinary_user")
def test_readable_reads_uncheckpointed_wal_frames(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "inventory.db"
    wal_path = db_path.with_name(f"{db_path.name}-wal")
    seen_uris: list[str] = []
    seen_rows: list[tuple[int, str]] = []
    real_connect = sqlite3.connect

    def spy_connect(database: str, *args, **kwargs):
        seen_uris.append(database)
        conn = real_connect(database, *args, **kwargs)
        seen_rows.extend(conn.execute("SELECT id, label FROM items").fetchall())
        return conn

    with closing(_create_uncheckpointed_wal_db(db_path)):
        assert wal_path.exists() and wal_path.stat().st_size > 0
        monkeypatch.setattr(recovery.sqlite3, "connect", spy_connect)
        assert recovery._readable(db_path, True) is True

    assert seen_uris
    assert "immutable=1" not in seen_uris[0]
    assert "mode=ro" in seen_uris[0]
    assert seen_rows == [(1, "uncheckpointed")]


@pytest.mark.usefixtures("ordinary_user")
def test_source_readable_copies_wal_and_shm_sidecars(tmp_path: Path, monkeypatch) -> None:
    live = _make_source(tmp_path / "live")
    run_folder = tmp_path / "run"
    run_folder.mkdir()
    db_path = live.inventory / "inventory.db"
    wal_path = db_path.with_name(f"{db_path.name}-wal")
    shm_path = db_path.with_name(f"{db_path.name}-shm")
    observed: list[tuple[str, bool, bool, list[tuple[int, str]]]] = []
    real_readable = recovery._readable

    def spy_readable(path: Path, database: bool) -> bool:
        has_wal = path.with_name(f"{path.name}-wal").exists()
        has_shm = path.with_name(f"{path.name}-shm").exists()
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT id, label FROM items").fetchall()
        observed.append((str(path), has_wal, has_shm, rows))
        return real_readable(path, database)

    with closing(_create_uncheckpointed_wal_db(db_path)):
        assert wal_path.exists() and wal_path.stat().st_size > 0
        had_shm = shm_path.exists()
        monkeypatch.setattr(recovery, "_readable", spy_readable)
        assert recovery._source_readable(run_folder, live, db_path, True) is True

    assert len(observed) == 1
    copied_path, copied_wal, copied_shm, rows = observed[0]
    assert Path(copied_path).parent != live.inventory
    assert copied_wal is True
    assert copied_shm is had_shm
    assert rows == [(1, "uncheckpointed")]


def test_readable_keeps_immutable_without_wal(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "plain.db"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT NOT NULL)")
        conn.execute("INSERT INTO items (id, label) VALUES (1, 'plain')")
        conn.commit()

    seen_uris: list[str] = []
    real_connect = sqlite3.connect

    def spy_connect(database: str, *args, **kwargs):
        seen_uris.append(database)
        return real_connect(database, *args, **kwargs)

    assert not db_path.with_name(f"{db_path.name}-wal").exists()
    monkeypatch.setattr(recovery.sqlite3, "connect", spy_connect)
    assert recovery._readable(db_path, True) is True
    assert seen_uris
    assert "mode=ro&immutable=1" in seen_uris[0]


@pytest.mark.parametrize("kind", ["folder", "symlink", "fifo"])
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_source_readable_refuses_a_sidecar_that_is_not_a_regular_file(tmp_path: Path, suffix: str, kind: str) -> None:
    if kind != "folder" and os.name != "posix":
        pytest.skip("needs symlinks and fifos")
    live = _make_source(tmp_path / "live")
    run_folder = tmp_path / "run"
    run_folder.mkdir()
    db_path = live.inventory / "inventory.db"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
        conn.commit()
    sidecar = db_path.with_name(f"{db_path.name}{suffix}")
    if kind == "folder":
        sidecar.mkdir()
    elif kind == "symlink":
        sidecar.symlink_to(tmp_path / "elsewhere")
    else:
        os.mkfifo(sidecar)

    with pytest.raises(safe_fs.Refused, match=sidecar.name):
        recovery._source_readable(run_folder, live, db_path, True)
    assert not list(run_folder.iterdir())


def _state(folder: Path) -> dict[str, tuple[bytes, int]]:
    """Content and modification time of every file in `folder`."""
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}


@pytest.mark.usefixtures("ordinary_user")
def test_source_readable_rolls_back_an_unfinished_journal_on_the_copy(tmp_path: Path) -> None:
    live = _make_source(tmp_path / "live")
    run_folder = tmp_path / "run"
    run_folder.mkdir()
    db_path = live.inventory / "inventory.db"
    with closing(sqlite3.connect(str(db_path), isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT NOT NULL)")
        conn.execute("CREATE INDEX by_label ON items (label)")
        conn.executemany("INSERT INTO items (label) VALUES (?)", [(f"{i:05d}" * 20,) for i in range(2000)])
        conn.execute("PRAGMA cache_size=1")     # the open transaction spills into the database file
        conn.execute("BEGIN")
        conn.execute("UPDATE items SET label = label || label")
        journal = db_path.with_name(f"{db_path.name}-journal")
        assert journal.stat().st_size > 0
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro&immutable=1", uri=True)) as torn:
            try:
                alone = torn.execute("PRAGMA quick_check").fetchone()[0]
            except sqlite3.DatabaseError as exc:
                alone = str(exc)
        assert alone != "ok"        # without its journal the file reads as damaged
        before = _state(live.inventory)

        assert recovery._source_readable(run_folder, live, db_path, True) is True

        assert _state(live.inventory) == before
    assert not list(run_folder.iterdir())
