"""NI-5: importing a Spoolman inventory (API, file, archive), the cutover, the cleanup rules and the old-data removal."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import tarfile
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from spoolwarden import backup, config, inventory_migration as mig
from spoolwarden.helper import _access_floors, _jobs as helper_jobs, access, ops_system
from spoolwarden.inventory_backends import NATIVE_URL
from spoolwarden.inventory_database import import_inventory
from test_backup import Runner, kit  # noqa: F401  (that fixture builds a native Hub; Runner records commands)

VENDORS = [{"id": 4, "registered": "2026-01-01T00:00:00Z", "name": "V", "extra": {}}]  # API vendor records
FILAMENTS = [{"id": 8, "registered": "2026-01-01T00:00:00Z", "name": "F", "vendor": VENDORS[0], "weight": 1000.0,
              "extra": {}}]  # API filament records, vendor nested
SPOOLS = [{"id": 19, "registered": "2026-01-02T00:00:00Z", "filament": FILAMENTS[0], "used_weight": 10.0,
           "initial_weight": 1000.0, "archived": True, "extra": {"tag": '"123"'}}]  # API spool records
SETTINGS = {"currency": {"value": '"EUR"', "is_set": True}}  # what GET /setting/ answers (one value set)


def _spoolman_db(path: Path, *, tags: int = 0) -> Path:
    """A Spoolman v0.27.0 database file holding the records above (schema as recorded on the pinned fixture)."""
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL);
            CREATE TABLE vendor (id INTEGER PRIMARY KEY, registered DATETIME, name VARCHAR(64), comment VARCHAR(1024),
                                 empty_spool_weight FLOAT, external_id VARCHAR(256));
            CREATE TABLE filament (id INTEGER PRIMARY KEY, registered DATETIME, name VARCHAR(64), vendor_id INTEGER,
                material VARCHAR(64), price FLOAT, density FLOAT, diameter FLOAT, weight FLOAT, spool_weight FLOAT,
                article_number VARCHAR(64), comment VARCHAR(1024), settings_extruder_temp INTEGER,
                settings_bed_temp INTEGER, color_hex VARCHAR(8), external_id VARCHAR(256),
                multi_color_hexes VARCHAR(256), multi_color_direction VARCHAR(16));
            CREATE TABLE spool (id INTEGER PRIMARY KEY, registered DATETIME, first_used DATETIME, last_used DATETIME,
                filament_id INTEGER NOT NULL, used_weight FLOAT NOT NULL, location VARCHAR(64), lot_nr VARCHAR(64),
                comment VARCHAR(1024), archived BOOLEAN, price FLOAT, initial_weight FLOAT, spool_weight FLOAT);
            CREATE TABLE setting (key VARCHAR(64) PRIMARY KEY, value TEXT NOT NULL, last_updated DATETIME);
            CREATE TABLE vendor_field (vendor_id INTEGER, key VARCHAR(64), value TEXT);
            CREATE TABLE filament_field (filament_id INTEGER, key VARCHAR(64), value TEXT);
            CREATE TABLE spool_field (spool_id INTEGER, key VARCHAR(64), value TEXT);
            CREATE TABLE tag (id INTEGER PRIMARY KEY, uid VARCHAR(64));
        """)
        db.execute("INSERT INTO alembic_version VALUES (?)", (mig.ALEMBIC_REVISION,))
        db.execute("INSERT INTO vendor (id, registered, name) VALUES (4, '2026-01-01 00:00:00.000000', 'V')")
        db.execute("INSERT INTO filament (id, registered, name, vendor_id, weight) "
                   "VALUES (8, '2026-01-01 00:00:00.000000', 'F', 4, 1000.0)")
        db.execute("INSERT INTO spool (id, registered, filament_id, used_weight, archived, initial_weight) "
                   "VALUES (19, '2026-01-02 00:00:00.000000', 8, 10.0, 1, 1000.0)")
        db.execute("INSERT INTO spool_field VALUES (19, 'tag', '\"123\"')")
        db.execute("INSERT INTO setting VALUES ('currency', '\"EUR\"', NULL)")
        for n in range(tags):
            db.execute("INSERT INTO tag (id, uid) VALUES (?, ?)", (n + 1, f"t{n}"))
        db.commit()
    return path


class Api:
    """A fake Spoolman API behind `_Origin.get`; `change` mutates the records after the first full read."""

    def __init__(self, change=None):
        self.change, self.reads, self.calls = change, 0, []
        self.data = {"vendor": copy.deepcopy(VENDORS), "filament": copy.deepcopy(FILAMENTS),
                     "spool": copy.deepcopy(SPOOLS)}

    def __call__(self, origin, path):
        self.calls.append(path)
        if path == "/api/v1/info":
            return {"version": "0.27.0", "name": "Spoolman"}, None, 10
        if path.startswith("/api/v1/field/"):
            return [], None, 2
        if path == "/api/v1/setting/":
            if self.reads == 0 and self.change:
                self.change(self.data)  # the first read is complete: the source changes before the second
            self.reads += 1
            return SETTINGS, None, 50
        kind = path.split("/")[3].split("?")[0]
        rows = self.data[kind]
        return copy.deepcopy(rows), str(len(rows)), 100


@pytest.fixture(autouse=True)
def scratch(tmp_path, monkeypatch):
    """The private reading folder of the file import, kept inside the test's own folder."""
    root = tmp_path / "scratch-root"
    root.mkdir()
    monkeypatch.setattr(mig, "_scratch_root", lambda: root)


@pytest.fixture
def api(monkeypatch):
    fake = Api()
    monkeypatch.setattr(mig._Origin, "get", lambda self, path: fake(self, path))
    monkeypatch.setattr(mig, "_sleep", lambda seconds: None)
    return fake


# ---------------------------------------------------------------- the API import: two captures (D4)


def test_api_import_reads_twice_and_keeps_ids(api):
    snap = mig.capture(mig.Source("url", "", "http://192.0.2.7:7912"), mig.Answers())
    assert api.reads == 2 and snap.difference is None
    assert [r["id"] for r in snap.vendors + snap.filaments + snap.spools] == [4, 8, 19]
    assert snap.identity.kind == "url" and snap.identity.version == "0.27.0"
    assert snap.settings == {"currency": '"EUR"'}


def test_a_source_that_changed_between_the_reads_is_refused_until_import_anyway(api):
    api.change = lambda data: data["spool"].append({**SPOOLS[0], "id": 20})
    with pytest.raises(mig.MigrationError, match="changed between two reads"):
        mig.capture(mig.Source("url", "", "http://192.0.2.7:7912"), mig.Answers())
    api.reads = 0
    api.data["spool"] = copy.deepcopy(SPOOLS)
    snap = mig.capture(mig.Source("url", "", "http://192.0.2.7:7912"), mig.Answers(import_anyway=True))
    assert len(snap.spools) == 2 and "spools: 1 then 2" in snap.difference


def test_a_changed_record_with_equal_counts_is_still_a_difference(api):
    api.change = lambda data: data["filament"][0].update(name="renamed")
    with pytest.raises(mig.MigrationError, match="changed between two reads"):
        mig.capture(mig.Source("url", "", "http://192.0.2.7:7912"), mig.Answers())


def test_plain_http_is_for_private_addresses_only(api):
    with pytest.raises(mig.MigrationError, match="private network"):
        mig.capture(mig.Source("url", "", "http://8.8.8.8:7912"), mig.Answers())
    assert not api.calls


def test_a_spoolwarden_inventory_is_not_a_source(monkeypatch):
    monkeypatch.setattr(mig._Origin, "get", lambda self, path: ({"version": "0.27.0", "name": "Spoolwarden inventory"}, None, 5))
    with pytest.raises(mig.MigrationError, match="own inventory"):
        mig.capture(mig.Source("url", "", "http://192.0.2.7:7912"), mig.Answers())


# ---------------------------------------------------------------- the file import


def test_file_import_reads_a_copy_and_derives_the_api_values(tmp_path):
    src = _spoolman_db(tmp_path / "in.db", tags=2)
    before = (src.read_bytes(), src.stat().st_mtime_ns)
    snap = mig.capture(mig.Source("file", "", str(src)), mig.Answers())
    assert (src.read_bytes(), src.stat().st_mtime_ns) == before          # read only
    assert not list(tmp_path.glob("in.db-*"))                              # no sidecar written beside it
    assert snap.spools[0]["remaining_weight"] == 990.0                     # derived as the API shows it
    assert snap.spools[0]["archived"] is True and snap.spools[0]["extra"] == {"tag": '"123"'}
    assert snap.filaments[0]["vendor"]["id"] == 4 and snap.identity.file_sha256
    assert any("2 tag rows" in n for n in snap.notes)


def test_file_import_copies_the_sidecars_too(tmp_path):
    src = _spoolman_db(tmp_path / "in.db")
    with closing(sqlite3.connect(src)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("UPDATE spool SET used_weight = 11.0")
        db.commit()
        wal = tmp_path / "in.db-wal"
        assert wal.exists()
        snap = mig.capture(mig.Source("file", "", str(src)), mig.Answers())   # the change sits in the -wal only
    assert snap.spools[0]["used_weight"] == 11.0


def test_a_file_that_is_not_a_spoolman_is_refused(tmp_path):
    other = tmp_path / "other.db"
    with closing(sqlite3.connect(other)) as db:
        db.execute("CREATE TABLE spool (id integer)")
        db.commit()
    with pytest.raises(mig.MigrationError, match="not a Spoolman v0.27.0"):
        mig.check_file(other)
    with pytest.raises(mig.MigrationError, match="not a Spoolman v0.27.0"):
        mig.capture(mig.Source("file", "", str(other)), mig.Answers())


# ---------------------------------------------------------------- staging and the report


@pytest.fixture
def native(tmp_path, monkeypatch):
    """A native folder in tmp, no systemd, the service user mapped to the test user."""
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    target = tmp_path / "var" / "native" / "inventory.db"
    monkeypatch.setenv("FK_NATIVE_INVENTORY_DB", str(target))
    target.parent.parent.mkdir(parents=True)
    monkeypatch.setattr(mig, "_service_ids", lambda: (os.getuid(), os.getgid()) if hasattr(os, "getuid") else (0, 0))
    monkeypatch.setattr(mig, "release_freeze", lambda: None)
    return target


def _snapshot(tmp_path) -> mig.Snapshot:
    return mig.capture(mig.Source("file", "", str(_spoolman_db(tmp_path / "in.db"))), mig.Answers())


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_stage_builds_beside_the_target_and_links_nothing(native, tmp_path):
    staged = mig.stage(_snapshot(tmp_path))
    assert staged.folder.parent == native.parent.parent and staged.folder.name.startswith(mig.STAGE_PREFIX)
    assert staged.store.is_file() and staged.meta.is_file() and not native.exists()
    assert (staged.store.stat().st_mode & 0o777) == 0o600
    assert staged.report.counts == mig.Counts(1, 1, 1) and staged.report.kind == "file"


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_stage_refuses_a_staging_folder_on_another_filesystem(native, tmp_path, monkeypatch):
    snap = _snapshot(tmp_path)
    real = os.stat

    def stat(path, *a, **k):
        res = real(path, *a, **k)
        if Path(path).name.startswith(mig.STAGE_PREFIX):
            return os.stat_result((*tuple(res)[:2], res.st_dev + 1, *tuple(res)[3:]))
        return res

    monkeypatch.setattr(mig.os, "stat", stat)
    with pytest.raises(mig.MigrationError, match="different file systems"):
        mig.stage(snap)
    assert not list(native.parent.parent.glob(mig.STAGE_PREFIX + "*"))   # the folder is removed again


def test_the_report_round_trips_through_xml_and_the_hash_leaves_out_the_loose_parts(native, tmp_path):
    import dataclasses
    report = mig.build(_snapshot(tmp_path), tmp_path / "var").report if (tmp_path / "var").mkdir(exist_ok=True) is None else None
    again = mig.ImportReport.from_xml(report.to_xml())
    assert again == report and again.sha256() == report.sha256() and again.to_dict() == report.to_dict()
    other = dataclasses.replace(report, finished="2030-01-01T00:00:00Z", notes=("x",), printers_pending=())
    assert other.sha256() == report.sha256()                               # finished, printers_pending, notes
    assert dataclasses.replace(report, counts=mig.Counts(9, 9, 9)).sha256() != report.sha256()
    with pytest.raises(ValueError):
        mig.ImportReport.from_xml(b"<nope/>")


# ---------------------------------------------------------------- cleanup at the start (2.5 rules 1 and 2)


def _store(target: Path, *, records: bool = False) -> None:
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(target)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 1, "name": "A"}] if records else [],
                         spools=[{"id": 1, "filament_id": 1}] if records else [])
    with closing(sqlite3.connect(mig.meta_path())) as db:
        db.execute("CREATE TABLE x (a)")
        db.commit()


def _unit(monkeypatch, enabled="disabled", active="inactive"):
    monkeypatch.setattr(mig, "_unit_says", lambda verb, unit: enabled if verb == "is-enabled" else active)


def test_cleanup_rule_1_deletes_staging_folders(native, monkeypatch):
    _unit(monkeypatch)
    leftover = native.parent.parent / (mig.STAGE_PREFIX + "abc")
    leftover.mkdir(parents=True)
    (leftover / "inventory.db").write_bytes(b"x")
    notes = mig.cleanup_at_start({"inventory_backend": "spoolman"})
    assert not leftover.exists() and any(mig.STAGE_PREFIX + "abc" in n for n in notes)


def test_cleanup_rule_2_sets_an_uncommitted_store_aside(native, monkeypatch):
    _unit(monkeypatch)
    _store(native, records=True)
    notes = mig.cleanup_at_start({"inventory_backend": "spoolman"})
    assert not native.exists() and not mig.meta_path().exists() and len(notes) == 2
    asides = mig.aside_stores()
    assert {a.kind for a in asides} == {"store", "meta"} and all(".aside-" in a.path.name for a in asides)


@pytest.mark.parametrize("cfg,enabled,active", [
    ({"inventory_backend": "native"}, "disabled", "inactive"),       # the config names native: committed
    ({"inventory_backend": "spoolman"}, "enabled", "inactive"),      # the native unit is enabled
    ({"inventory_backend": "spoolman"}, "disabled", "active"),       # the native unit is running
])
def test_cleanup_rule_2_leaves_a_committed_or_running_store(native, monkeypatch, cfg, enabled, active):
    _unit(monkeypatch, enabled, active)
    _store(native, records=True)
    assert mig.cleanup_at_start(cfg) == []
    assert native.exists() and mig.meta_path().exists() and not mig.aside_stores()


# ---------------------------------------------------------------- the cutover (2.5 steps 2-4)


@pytest.fixture
def cut(native, tmp_path, monkeypatch):
    """A staged store and a recorder for everything the cutover does outside the files."""
    events: list = []
    state = {"cfg": {"inventory_backend": "spoolman", "modules": {"server": True}}, "fail_save": False}
    monkeypatch.setattr(mig.apply, "execute", lambda actions: events.append("install"))
    monkeypatch.setattr(mig, "_systemctl", lambda *a: events.append(a) or "inactive")
    monkeypatch.setattr(mig, "release_freeze", lambda: events.append("release"))
    monkeypatch.setattr(mig.config, "load_raw", lambda: dict(state["cfg"]))
    monkeypatch.setattr(mig.registry, "load", lambda: {})

    def save(new):
        if new.get("inventory_backend") == "native" and state["fail_save"]:
            raise OSError("disk full")
        events.append(("save", new.get("inventory_backend")))
        state["cfg"] = dict(new)

    monkeypatch.setattr(mig.config, "save", save)
    real_rename = os.rename
    monkeypatch.setattr(mig.os, "rename", lambda a, b: (events.append(("rename", Path(b).name)), real_rename(a, b))[1])
    folder = native.parent.parent / (mig.STAGE_PREFIX + "t")
    folder.mkdir(parents=True)
    staged = mig.build(_snapshot(tmp_path), folder)
    return staged, state, events


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_cutover_order_ends_with_the_config_save(cut, native):
    staged, state, events = cut
    raw = dict(state["cfg"])
    mig.cutover(staged, raw, {**raw, "inventory_backend": "native"}, units=["hub.service"], policy=None, step=lambda s: None)
    kinds = [e if isinstance(e, str) else e[0] for e in events]
    assert kinds[0] == "install"
    assert ("stop", "hub.service") in events and kinds.index("release") > events.index(("stop", "hub.service"))
    renames = [e for e in events if isinstance(e, tuple) and e[0] == "rename"]
    assert [n for _, n in renames] == [mig.META_NAME, native.name]        # meta first, then the store
    assert events[-1] == ("save", "native")                                # the commit is last
    assert native.exists() and mig.meta_path().exists() and not staged.folder.exists()
    assert mig.read_report() is not None and mig.read_report().counts == mig.Counts(1, 1, 1)   # written after the save
    assert not any(isinstance(e, tuple) and e[:1] == ("start",) for e in events)   # `finish` starts the units


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_failed_save_reverts_everything_before_the_commit(cut, native):
    staged, state, events = cut
    raw = dict(state["cfg"])
    state["fail_save"] = True
    with pytest.raises(mig.MigrationError, match="nothing was changed"):
        mig.cutover(staged, raw, {**raw, "inventory_backend": "native"}, units=["hub.service"], policy=None,
                    step=lambda s: None)
    assert state["cfg"] == raw and not native.exists()                      # old config, no store at the target
    assert len(mig.aside_stores()) == 2                                      # the moved files are set aside
    assert events[-1] == ("start", "hub.service")                            # the Hub is brought back
    assert ("save", "spoolman") in events


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_changed_settings_stop_the_cutover_before_anything_moves(cut, native):
    staged, state, events = cut
    with pytest.raises(mig.MigrationError, match="settings changed"):
        mig.cutover(staged, {"other": 1}, {"other": 1, "inventory_backend": "native"}, units=["hub.service"],
                    policy=None, step=lambda s: None)
    assert not native.exists() and not [e for e in events if isinstance(e, tuple) and e[0] == "rename"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_failed_health_check_reverts_but_a_failed_activation_after_it_does_not(cut, native, monkeypatch):
    staged, state, events = cut
    raw = dict(state["cfg"])
    mig.cutover(staged, raw, {**raw, "inventory_backend": "native"}, units=["hub.service"], policy=None, step=lambda s: None)
    monkeypatch.setattr(mig, "_wait_native", lambda: (_ for _ in ()).throw(mig.MigrationError("no answer")))
    with pytest.raises(mig.MigrationError, match="health check; the change was reverted"):
        mig.finish(raw, ["hub.service"], None, lambda s: None)
    assert state["cfg"] == raw and not native.exists()

    # after native answered nothing is reverted any more
    class Policy:
        def policy_action(self, armed):
            raise RuntimeError("boom")
    events.clear()
    state["cfg"] = {**raw, "inventory_backend": "native"}
    monkeypatch.setattr(mig, "_wait_native", lambda: None)
    monkeypatch.setattr(mig, "_wait_takeover", lambda: None)
    monkeypatch.setattr(mig.takeover, "UNIT", "listener.service")
    with pytest.raises(mig.MigrationError, match="modules apply"):
        mig.finish(raw, ["hub.service"], Policy(), lambda s: None)
    assert state["cfg"]["inventory_backend"] == "native" and ("start", "hub.service") in events
    assert not [e for e in events if isinstance(e, tuple) and e[0] == "save"]


# ---------------------------------------------------------------- import into an empty native store


@pytest.fixture
def into(native, tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(mig, "_systemctl", lambda *a: calls.append(a) or "inactive")
    return calls


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_import_into_an_empty_store_replaces_meta_first_and_keeps_the_old_ones_aside(native, tmp_path, into, monkeypatch):
    _store(native)
    folder = native.parent.parent / (mig.STAGE_PREFIX + "i")
    folder.mkdir()
    staged = mig.build(_snapshot(tmp_path), folder)
    order = []
    real = os.replace
    monkeypatch.setattr(mig.os, "replace", lambda a, b: (order.append(Path(b).name), real(a, b))[1])
    mig.import_into_empty(staged, units=["hub.service"], step=lambda s: None)
    assert order == [mig.META_NAME, native.name]
    with closing(sqlite3.connect(native)) as db:
        assert db.execute("SELECT count(*) FROM spool").fetchone()[0] == 1
    assert {a.kind for a in mig.aside_stores()} == {"store", "meta"}       # the empty store and old meta kept
    assert not folder.exists() and into[0] == ("stop", "hub.service") and into[-1] == ("start", "hub.service")


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_import_into_a_store_with_records_is_refused(native, tmp_path, into):
    _store(native, records=True)
    folder = native.parent.parent / (mig.STAGE_PREFIX + "j")
    folder.mkdir()
    staged = mig.build(_snapshot(tmp_path), folder)
    with pytest.raises(mig.MigrationError, match="already holds records"):
        mig.import_into_empty(staged, units=["hub.service"], step=lambda s: None)
    with closing(sqlite3.connect(native)) as db:
        assert db.execute("SELECT count(*) FROM spool").fetchone()[0] == 1   # untouched
    assert not mig.aside_stores() and not folder.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_run_pending_imports_a_url_into_the_empty_store_and_writes_the_report(native, tmp_path, into, api, monkeypatch, capsys):
    _store(native)
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL)
    config.save(cfg)
    mig.write_request("inventory_import_url", url="http://192.0.2.7:7912")
    assert mig.run_pending() == 0
    report = mig.read_report()
    assert report is not None and report.counts == mig.Counts(1, 1, 1) and report.kind == "url"
    assert "Imported 1 vendors, 1 filaments and 1 spools." in capsys.readouterr().out


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_run_pending_refuses_a_store_with_records_and_says_so(native, tmp_path, into, api, capsys):
    _store(native, records=True)
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL)
    config.save(cfg)
    mig.write_request("inventory_import_url", url="http://192.0.2.7:7912")
    assert mig.run_pending() == 1
    assert "already holds records" in capsys.readouterr().out


# ---------------------------------------------------------------- restore with import (D18)


@pytest.fixture
def spoolman_zip(kit, monkeypatch):
    """A whole-Hub backup of a Hub that still used Spoolman, with a real v0.27.0 database."""
    db = _spoolman_db(kit / "spoolman.db")
    monkeypatch.setenv("FK_SPOOLMAN_DB", str(db))
    cfg = config.load()
    cfg.update(inventory_backend="spoolman", spoolman_url=mig.SOURCE_URL)
    config.save(cfg)
    return backup.create()


def test_convert_spoolman_archive_is_a_pure_function_of_the_file(spoolman_zip, tmp_path):
    from spoolwarden.backup import restore_flow
    outs = []
    for n in range(2):
        scratch = tmp_path / f"s{n}"
        scratch.mkdir()
        outs.append(restore_flow.convert_spoolman_archive(spoolman_zip, scratch))
    (zip_a, rep_a), (zip_b, rep_b) = outs
    assert rep_a.sha256() == rep_b.sha256() and rep_a.kind == "archive" and rep_a.counts == mig.Counts(1, 1, 1)
    assert zip_a.read_bytes() == zip_b.read_bytes()                                  # the same bytes, twice
    m = backup.verify(zip_a)
    assert m.native_inventory is not None and m.meta_inventory is not None and m.spoolman is None


def test_a_restore_refuses_a_report_that_is_not_the_one_shown(spoolman_zip, kit, capsys):
    from spoolwarden.backup import restore_flow
    scratch = kit / "scratch"
    scratch.mkdir()
    _, report = restore_flow.convert_spoolman_archive(spoolman_zip, scratch)
    import dataclasses
    wrong = dataclasses.replace(report, counts=mig.Counts(7, 7, 7))
    upload = config.paths().backups / ".restore-1.zip"
    spoolman_zip.replace(upload)
    (upload.parent / (upload.name + ".import.xml")).write_bytes(wrong.to_xml())
    assert backup.restore(upload, yes=True, import_ok=True, run=Runner()) == 1
    assert "not the one that was shown" in capsys.readouterr().out


def test_a_spoolman_backup_restores_only_with_the_import_flag(spoolman_zip, capsys):
    assert backup.restore(spoolman_zip, yes=True, import_ok=False, run=Runner()) == 1
    assert "--import" in capsys.readouterr().out
    assert backup.restore(spoolman_zip, yes=True, import_ok=True, run=Runner()) == 0
    assert config.load()["inventory_backend"] == "native"


def test_the_restore_command_imports_a_spoolman_backup_only_with_the_import_flag(spoolman_zip, monkeypatch, capsys):
    from spoolwarden import cli
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    for mod in (backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "default_run", Runner())
    assert cli.main(["restore", "--yes", str(spoolman_zip)]) == 1
    assert "--import to import it" in " ".join(capsys.readouterr().err.split())
    assert cli.main(["restore", "--yes", "--import", str(spoolman_zip)]) == 0
    assert config.load()["inventory_backend"] == "native"


# ---------------------------------------------------------------- old data (D16)


@pytest.fixture
def old(native, tmp_path, monkeypatch):
    data = tmp_path / "spoolman-data"
    data.mkdir()
    (data / "spoolman.db").write_bytes(b"old inventory")
    monkeypatch.setattr(mig, "SPOOLMAN_DATA", data)
    _store(native)
    mig._set_aside(native)
    return data


def test_remove_old_data_archives_verifies_then_deletes(old, native, capsys):
    aside = [a.path for a in mig.aside_stores()]
    assert aside and mig.remove_old_data() == 0
    archives = list((backup.backups_dir() / mig.OLD_DATA_FOLDER).glob("spoolman-old-data-*.tar.gz"))
    assert len(archives) == 1
    with tarfile.open(archives[0]) as tar:
        names = tar.getnames()
    assert "spoolman/spoolman.db" in names and any(".aside-" in n for n in names)
    assert not old.exists() and not any(p.exists() for p in aside)


def test_nothing_is_deleted_when_the_archive_cannot_be_verified(old, native, monkeypatch, capsys):
    aside = [a.path for a in mig.aside_stores()]
    monkeypatch.setattr(mig, "_verify_archive", lambda *a: (_ for _ in ()).throw(mig.MigrationError("bad")))
    assert mig.remove_old_data() == 1
    assert "Nothing was deleted" in capsys.readouterr().out
    assert old.exists() and all(p.exists() for p in aside)


def test_nothing_is_deleted_when_the_archive_cannot_be_written(old, native, monkeypatch):
    aside = [a.path for a in mig.aside_stores()]
    monkeypatch.setattr(mig, "_write_archive", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    assert mig.remove_old_data() == 1
    assert old.exists() and all(p.exists() for p in aside)


def test_remove_old_data_with_nothing_to_remove(native, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mig, "SPOOLMAN_DATA", tmp_path / "none")
    assert mig.remove_old_data() == 0 and "no old Spoolman data" in capsys.readouterr().out


# ---------------------------------------------------------------- the command line cells


def _cli_env(native, monkeypatch):
    monkeypatch.setattr(mig, "_systemctl", lambda *a: "inactive")
    _store(native)
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL)
    config.save(cfg)


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_cli_import_from_a_url_refuses_without_yes_and_runs_with_it(native, api, monkeypatch, capsys):
    _cli_env(native, monkeypatch)
    monkeypatch.setattr(mig, "probe_source", lambda url, **kw: mig.SourceProbe(url, False, None, True, None, None, "0.27.0"))
    assert mig.run_cli_import(url="http://192.0.2.7:7912") == 1
    assert "--yes" in capsys.readouterr().out
    assert mig.run_cli_import(url="http://192.0.2.7:7912", path="x", yes=True) == 1
    assert mig.run_cli_import(url="http://192.0.2.7:7912", yes=True) == 0
    assert mig.read_report().counts == mig.Counts(1, 1, 1)


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_cli_import_prints_the_fingerprint_for_a_self_signed_source_and_a_changed_source_exits_1(native, api, monkeypatch, capsys):
    _cli_env(native, monkeypatch)
    seen = "ab" * 32
    monkeypatch.setattr(mig, "probe_source", lambda url, **kw: mig.SourceProbe(url, True, seen, False, None, None, "0.27.0"))
    assert mig.run_cli_import(url="https://192.0.2.7:7912", yes=True) == 1
    assert seen in capsys.readouterr().out
    api.change = lambda data: data["spool"].append({**SPOOLS[0], "id": 20})
    monkeypatch.setattr(mig, "probe_source", lambda url, **kw: mig.SourceProbe(url, False, None, True, None, None, "0.27.0"))
    assert mig.run_cli_import(url="http://192.0.2.7:7912", yes=True) == 1
    assert "changed between two reads" in capsys.readouterr().out
    api.reads = 0
    api.data["spool"] = copy.deepcopy(SPOOLS)
    assert mig.run_cli_import(url="http://192.0.2.7:7912", import_anyway=True, yes=True) == 0
    assert "spools: 1 then 2" in mig.read_report().to_dict()["difference"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_cli_import_from_a_file_copies_it_and_leaves_the_given_file_alone(native, tmp_path, monkeypatch, capsys):
    _cli_env(native, monkeypatch)
    src = _spoolman_db(tmp_path / "given.db")
    before = src.read_bytes()
    assert mig.run_cli_import(path=str(tmp_path / "missing.db"), yes=True) == 1
    assert mig.run_cli_import(path=str(src), yes=True) == 0
    assert src.read_bytes() == before and not mig.inventory_file_path().exists()   # the copy is deleted at the end
    assert mig.read_report().kind == "file"


def test_restore_import_check_prints_the_report_and_changes_nothing(spoolman_zip, monkeypatch, capsys):
    from spoolwarden import cli
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    config_before = config.load()
    assert cli.main(["restore", "--import", "--check", str(spoolman_zip)]) == 0
    assert "Would import 1 vendors, 1 filaments and 1 spools." in capsys.readouterr().out
    assert config.load() == config_before
    assert cli.main(["restore", "--import", "--check", str(spoolman_zip) + ".missing"]) == 1


# ---------------------------------------------------------------- the helper jobs


@pytest.mark.parametrize("job", ["inventory_import_url", "inventory_import_file", "klipper_compat",
                                 "inventory_old_data_remove"])
def test_the_new_jobs_are_registered_and_need_a_fresh_proof_and_an_admin(job):
    assert job in helper_jobs.JOBS
    assert _access_floors._needs_fresh_proof("job", {"name": job})
    assert access._enterprise_requires_admin("job", {"name": job})


@pytest.fixture
def jobs(native, monkeypatch):
    """The helper's job entry with the job start recorded and the Hub on the native backend."""
    started = []
    monkeypatch.setattr(ops_system._jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(ops_system._jobs, "_start_job", lambda name, **kw: started.append(name))
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL)
    config.save(cfg)
    _store(native)
    monkeypatch.setattr(mig, "probe_source", lambda url, **kw: mig.SourceProbe(url, False, None, True, None, None, "0.27.0"))
    return started


def test_the_import_url_job_refuses_without_confirmation_address_or_a_proper_fingerprint(jobs):
    with pytest.raises(ops_system.Refused, match="confirm the import"):
        ops_system._job({"name": "inventory_import_url", "url": "http://192.0.2.7:7912"})
    with pytest.raises(ops_system.Refused, match="address of the old inventory"):
        ops_system._job({"name": "inventory_import_url", "confirm": "import"})
    with pytest.raises(ops_system.Refused, match="64 hexadecimal"):
        ops_system._job({"name": "inventory_import_url", "confirm": "import", "url": "https://x", "trust_cert": "zz"})
    assert not jobs
    ops_system._job({"name": "inventory_import_url", "confirm": "import", "url": " http://192.0.2.7:7912 ",
                     "import_anyway": True})
    req = mig.read_request()
    assert jobs == ["inventory_import_url"] and req["url"] == "http://192.0.2.7:7912" and req["import_anyway"] == "true"


def test_the_import_jobs_refuse_a_store_with_records(jobs, native):
    with closing(sqlite3.connect(native)) as db:
        db.execute("INSERT INTO vendor(payload) VALUES ('{}')")
        db.commit()
    with pytest.raises(ops_system.Refused, match="already holds records"):
        ops_system._job({"name": "inventory_import_url", "confirm": "import", "url": "http://192.0.2.7:7912"})
    with pytest.raises(ops_system.Refused, match="already holds records"):
        ops_system._job({"name": "inventory_import_file", "confirm": "import"})
    assert not jobs


def test_a_self_signed_source_needs_the_confirmed_fingerprint_and_a_mismatch_stops_everything(jobs, monkeypatch):
    seen = "ab" * 32
    monkeypatch.setattr(mig, "probe_source", lambda url, **kw: mig.SourceProbe(url, True, seen, False, None, None, "0.27.0"))
    job = {"name": "inventory_import_url", "confirm": "import", "url": "https://192.0.2.7:7912"}
    with pytest.raises(ops_system.Refused, match="not trusted; confirm its fingerprint first") as e:
        ops_system._job(job)
    assert e.value.status == 409 and seen in e.value.message
    with pytest.raises(ops_system.Refused, match="changed since you confirmed it"):
        ops_system._job({**job, "trust_cert": "cd" * 32})
    assert not jobs
    ops_system._job({**job, "trust_cert": seen.upper()})
    assert jobs == ["inventory_import_url"] and mig.read_request()["trust_cert"] == seen


def test_a_trusted_certificate_is_still_compared_when_a_fingerprint_is_given(monkeypatch):
    monkeypatch.setattr(mig, "probe_source", lambda url, **kw: mig.SourceProbe(url, True, "ab" * 32, True, None, None, None))
    mig.check_trust("https://x.example:443", None)
    mig.check_trust("https://x.example:443", "ab" * 32)
    with pytest.raises(mig.MigrationError, match="changed since you confirmed it"):
        mig.check_trust("https://x.example:443", "cd" * 32)


def test_the_probe_op_reports_what_the_source_shows_and_refuses_what_it_cannot_read(native, monkeypatch):
    ok = mig.SourceProbe("https://s:7912", True, "ab" * 32, False, "CN=s", "2030-01-01T00:00:00Z", "0.27.0")
    monkeypatch.setattr(mig, "probe_source", lambda url, **kw: ok)
    assert ops_system._inventory_source_probe({"url": "https://s:7912"}) == {
        "url": "https://s:7912", "tls": True, "cert_sha256": "ab" * 32, "trusted": False, "subject": "CN=s",
        "not_after": "2030-01-01T00:00:00Z", "version": "0.27.0"}
    monkeypatch.undo()
    with pytest.raises(ops_system.Refused) as bad:
        ops_system._inventory_source_probe({"url": "ftp://s"})
    assert bad.value.status == 400
    with pytest.raises(ops_system.Refused) as down:
        ops_system._inventory_source_probe({"url": "http://127.0.0.1:9"})
    assert down.value.status == 502


def test_the_import_file_job_needs_the_pinned_upload_to_be_a_spoolman_file(jobs, tmp_path):
    with pytest.raises(ops_system.Refused, match="upload the old inventory file first"):
        ops_system._job({"name": "inventory_import_file", "confirm": "import"})
    mig.inventory_file_path().write_bytes(b"not a database")
    with pytest.raises(ops_system.Refused, match="Spoolman"):
        ops_system._job({"name": "inventory_import_file", "confirm": "import"})
    _spoolman_db(tmp_path / "good.db")
    mig.inventory_file_path().write_bytes((tmp_path / "good.db").read_bytes())
    ops_system._job({"name": "inventory_import_file", "confirm": "import"})
    assert jobs == ["inventory_import_file"] and mig.read_request()["job"] == "inventory_import_file"


@pytest.fixture
def staged(native, monkeypatch, tmp_path):
    """The folder the console stages the upload in, a good file ready to stage, and the Hub user as this process's user."""
    if os.name != "posix":
        pytest.skip("the pin step needs a POSIX file system")
    folder = config.paths().state / "inventory-upload"
    folder.mkdir(parents=True, exist_ok=True)
    _spoolman_db(tmp_path / "good.db")
    monkeypatch.setattr(config, "uid_of", lambda user: os.getuid())
    return folder, (tmp_path / "good.db").read_bytes()


def test_the_upload_op_pins_the_staged_file_and_removes_the_staged_copy(staged):
    import hashlib
    folder, good = staged
    (folder / "import.bin").write_bytes(good)
    assert ops_system._inventory_file_upload({}) == {"sha256": hashlib.sha256(good).hexdigest(), "size": len(good)}
    dest = mig.inventory_file_path()
    assert dest.read_bytes() == good and dest.stat().st_mode & 0o777 == 0o600
    assert not (folder / "import.bin").exists() and not dest.with_name(dest.name + ".tmp").exists()


@pytest.mark.parametrize("what", ["missing", "link", "folder_link", "other_owner", "fifo", "too_large", "not_spoolman"])
def test_the_upload_op_refuses_with_one_sentence_and_pins_nothing(staged, tmp_path, monkeypatch, what):
    folder, good = staged
    staged_file = folder / "import.bin"
    outside = tmp_path / "outside.db"
    outside.write_bytes(good)
    if what == "link":
        staged_file.symlink_to(outside)
    elif what == "folder_link":
        folder.rename(tmp_path / "real-upload")
        folder.symlink_to(tmp_path / "real-upload")
        (tmp_path / "real-upload" / "import.bin").write_bytes(good)
    elif what == "other_owner":
        staged_file.write_bytes(good)
        monkeypatch.setattr(config, "uid_of", lambda user: os.getuid() + 1)
    elif what == "fifo":
        os.mkfifo(staged_file)
    elif what == "too_large":
        staged_file.write_bytes(good)
        monkeypatch.setattr(mig, "MAX_IMPORT_FILE_BYTES", len(good) - 1)
    elif what == "not_spoolman":
        staged_file.write_bytes(b"not a database")
    with pytest.raises(ops_system.Refused) as bad:
        ops_system._inventory_file_upload({})
    assert bad.value.status == 409 and str(bad.value).count(". ") == 0
    assert not mig.inventory_file_path().exists()
    assert outside.read_bytes() == good   # nothing was done through a link


def test_the_klipper_and_old_data_jobs_refuse_what_they_cannot_do(jobs, old):
    with pytest.raises(ops_system.Refused, match="enable or disable"):
        ops_system._job({"name": "klipper_compat", "action": "maybe"})
    with pytest.raises(ops_system.Refused, match="at least one printer"):
        ops_system._job({"name": "klipper_compat", "action": "enable", "printers": []})
    with pytest.raises(ops_system.Refused, match="confirm the removal"):
        ops_system._job({"name": "inventory_old_data_remove"})
    ops_system._job({"name": "klipper_compat", "action": "disable"})
    assert mig.read_request()["action"] == "disable"
    ops_system._job({"name": "inventory_old_data_remove", "confirm": "remove"})
    assert jobs == ["klipper_compat", "inventory_old_data_remove"]


def test_helper_requires_confirmation_and_fresh_proof_for_the_managed_migration(monkeypatch):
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
