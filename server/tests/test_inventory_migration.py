from contextlib import closing
import os
from pathlib import Path
import sqlite3

import pytest

from filament_kit import inventory_migration as mig
from filament_kit.helper import _access_floors, access, ops_system
from filament_kit.inventory_database import verify_import

SNAP = {
    "vendors": [{"id": 4, "name": "V"}],
    "filaments": [{"id": 8, "name": "F", "vendor": {"id": 4}}],
    "spools": [{"id": 19, "filament": {"id": 8}, "archived": True, "extra": {"tag": "123"}}],
}


def test_capture_pages_archived_and_keeps_ids(monkeypatch):
    requests = []

    def download(port, path):
        assert port == 7912
        requests.append(path)
        kind = path.split("/")[3].split("?")[0]
        return SNAP[kind + "s"], "1", 200

    monkeypatch.setattr(mig, "_download", download)
    assert mig._capture() == SNAP
    assert "allow_archived=true" in requests[-1]


@pytest.mark.parametrize("page,total", [([{"id": 0}], "1"), ([], "1"), ([{"id": 1}], "0"), ([], None)])
def test_rejects_inconsistent_capture(monkeypatch, page, total):
    monkeypatch.setattr(mig, "_download", lambda *_: (page, total, 20))
    with pytest.raises(mig.MigrationError):
        mig._capture()


def test_stage_verifies_records_and_wont_overwrite(monkeypatch, tmp_path):
    if os.name != "posix":
        pytest.skip("managed inventory deployment uses POSIX ownership")
    monkeypatch.setattr(mig, "_service_ids", lambda: (os.getuid(), os.getgid()))
    target = tmp_path / "inventory" / "inventory.db"
    mig._stage(target, SNAP)
    with closing(sqlite3.connect(target)) as db:
        verify_import(db, **SNAP)
    with pytest.raises(FileExistsError):
        mig._stage(target, {"vendors": [], "filaments": [], "spools": []})
    with closing(sqlite3.connect(target)) as db:
        verify_import(db, **SNAP)


def test_sqlite_gate_blocks_writes_without_blocking_consistent_reads(tmp_path):
    source = tmp_path / "live.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE spool(id)")
        db.execute("INSERT INTO spool VALUES (19)")
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        with closing(sqlite3.connect(source, timeout=0)) as writer:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.execute("INSERT INTO spool VALUES (20)")
        with closing(sqlite3.connect(source)) as reader, closing(sqlite3.connect(":memory:")) as backup:
            reader.backup(backup)
            assert backup.execute("SELECT id FROM spool").fetchall() == [(19,)]


@pytest.fixture
def events(monkeypatch):
    events = []
    monkeypatch.setattr(mig.apply, "execute", lambda actions: events.append("install"))
    monkeypatch.setattr(mig, "_stage", lambda *args: events.append("stage"))
    monkeypatch.setattr(mig, "_wait_native", lambda: events.append("healthy"))
    monkeypatch.setattr(mig, "_systemctl", lambda *args: events.append(args))
    monkeypatch.setattr(mig.config, "load_raw", dict)
    monkeypatch.setattr(mig.config, "save", lambda cfg: events.append(("save", cfg)))
    return events


def _cut():
    mig._cutover({}, {"inventory_backend": "native"}, Path("unused"), {}, [mig.HUB], lambda _: None, lambda: None)


def test_never_switch_before_verified_target_and_source_stop(events):
    _cut()
    assert events == [
        "install", "stage", ("enable", "--now", mig.NATIVE_UNIT), "healthy",
        ("stop", mig.HUB), ("disable", "--now", mig.SOURCE_UNIT),
        ("save", {"inventory_backend": "native"}), ("start", mig.HUB),
    ]


def test_failed_target_check_leaves_spoolman_untouched(events, monkeypatch):
    def unhealthy():
        raise mig.MigrationError("not healthy")
    monkeypatch.setattr(mig, "_wait_native", unhealthy)
    with pytest.raises(mig.MigrationError, match="not healthy"):
        _cut()
    assert events == ["install", "stage", ("enable", "--now", mig.NATIVE_UNIT),
                      ("disable", "--now", mig.NATIVE_UNIT)]


def test_partial_config_write_rolled_back_before_restarting_source(events, monkeypatch):
    def save(cfg):
        events.append(("save", cfg))
        if cfg:
            raise OSError("failure writing second config file")
    monkeypatch.setattr(mig.config, "save", save)
    with pytest.raises(OSError):
        _cut()
    assert events[-4:] == [
        ("save", {}), ("disable", "--now", mig.NATIVE_UNIT),
        ("enable", mig.SOURCE_UNIT), ("start", mig.SOURCE_UNIT, mig.HUB),
    ]


def test_never_reenable_source_after_new_hub_may_have_written(events, monkeypatch):
    def systemctl(*args):
        events.append(args)
        if args[0] == "start":
            raise mig.MigrationError("start failed")
    monkeypatch.setattr(mig, "_systemctl", systemctl)
    with pytest.raises(mig.MigrationError, match="Keep Spoolman stopped"):
        _cut()
    assert events[-2:] == [("save", {"inventory_backend": "native"}), ("start", mig.HUB)]


def test_helper_requires_confirmation_and_fresh_proof(monkeypatch):
    assert _access_floors._needs_fresh_proof("job", {"name": "inventory_migrate"})
    assert access._enterprise_requires_admin("job", {"name": "inventory_migrate"})
    calls = []
    monkeypatch.setattr(ops_system._jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(ops_system._jobs, "_start_job", lambda name, **kw: calls.append(name))
    with pytest.raises(ops_system.Refused, match="confirm migration"):
        ops_system._job({"name": "inventory_migrate"})
    monkeypatch.setattr(mig, "eligible", lambda cfg: False)
    with pytest.raises(ops_system.Refused, match="Hub-managed local"):
        ops_system._job({"name": "inventory_migrate", "confirm": "migrate"})
    assert not calls
    monkeypatch.setattr(mig, "eligible", lambda cfg: True)
    assert ops_system._job({"name": "inventory_migrate", "confirm": "migrate"}) == {"name": "inventory_migrate"}
    assert calls == ["inventory_migrate"]


def test_eligible_only_managed_spoolman():
    cfg = {"modules": {"server": True, "spoolman": True}, "spoolman_url": mig.SOURCE_URL}
    assert mig.eligible(cfg)
    assert not mig.eligible({**cfg, "spoolman_url": "http://192.0.2.22:7912"})
    assert not mig.eligible({**cfg, "inventory_backend": "native"})
    assert not mig.eligible({**cfg, "modules": {"server": True}})


def test_migrate_keeps_backup_and_archived_records_before_authority_switch(monkeypatch, tmp_path):
    if os.name != "posix":
        pytest.skip("managed inventory deployment uses POSIX ownership and systemd")
    source = tmp_path / "spoolman.db"
    target = tmp_path / "native" / "inventory.db"
    backup = tmp_path / "before.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE spool(id)")
        db.execute("INSERT INTO spool VALUES (19)")
        db.commit()

    original = {"modules": {"server": True, "spoolman": True}, "spoolman_url": mig.SOURCE_URL}
    settings = dict(original)
    calls = []
    monkeypatch.setattr(mig, "SOURCE_MARKER", source)
    monkeypatch.setattr(mig, "native_db", lambda: target)
    monkeypatch.setattr(mig.backup, "spoolman_db", lambda: source)
    monkeypatch.setattr(mig, "_spoolman_pin", lambda path: path.stat())
    monkeypatch.setattr(mig, "_source_pid", lambda: 1)
    monkeypatch.setattr(mig, "_owns_source", lambda *_: None)
    monkeypatch.setattr(mig.config, "load_raw", lambda: dict(settings))
    monkeypatch.setattr(mig.config, "load", lambda: dict(settings))
    monkeypatch.setattr(mig.config, "save", lambda new: settings.update(new))
    monkeypatch.setattr(mig.demo, "is_on", lambda: False)
    monkeypatch.setattr(mig, "_service_ids", lambda: (os.getuid(), os.getgid()))
    monkeypatch.setattr(mig.apply, "execute", lambda actions: calls.append("install"))

    def systemctl(*args):
        calls.append(args)
        return "inactive" if args[0] == "show" else "enabled"

    def download(port, path):
        if path == "/api/v1/info":
            assert port == 7912 or target.exists()
            return {"name": "Spoolwarden inventory"}, None, 30
        kind = path.split("/")[3].split("?")[0]
        assert port == 7912 and settings == original
        return SNAP[kind + "s"], "1", 100

    def make_backup(**_):
        assert settings == original and not target.exists()
        with closing(sqlite3.connect(source)) as db, closing(sqlite3.connect(backup)) as dst:
            db.backup(dst)
        return backup

    monkeypatch.setattr(mig, "_systemctl", systemctl)
    monkeypatch.setattr(mig, "_download", download)
    monkeypatch.setattr(mig.backup, "create", make_backup)
    mig.migrate()
    assert settings["inventory_backend"] == "native"
    assert not settings["modules"]["spoolman"]
    assert backup.exists() and source.exists()
    assert ("disable", "--now", mig.SOURCE_UNIT) in calls
    with closing(sqlite3.connect(target)) as db:
        verify_import(db, **SNAP)
