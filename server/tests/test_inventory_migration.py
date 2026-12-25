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

from spoolwarden import backup, config, inventory_migration as mig, pairing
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


@pytest.fixture(autouse=True)
def root_owner(monkeypatch):
    """The test user stands in for root as the owner a request or a pinned file must have."""
    monkeypatch.setattr(mig, "ROOT_UID", os.getuid() if hasattr(os, "getuid") else 0)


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
        mig.capture(mig.Source("url", "", "http://8.8.8.8:7000"), mig.Answers())
    assert not api.calls


def test_plain_http_is_accepted_on_a_vpn_overlay_address_as_on_a_private_one(api):
    """100.64.0.0/10 (Tailscale and other overlays) is neither private nor loopback to Python's `ipaddress`; the owner
    types the command himself, so the command takes it."""
    snap = mig.capture(mig.Source("url", "", "http://100.101.102.103:7000"), mig.Answers())
    assert snap.spools
    assert mig.plain_http_allowed("http://100.101.102.103:7000") and mig.plain_http_allowed("http://192.168.1.5:7000")
    assert mig.plain_http_allowed("https://8.8.8.8:7000") and not mig.plain_http_allowed("http://8.8.8.8:7000")
    assert not mig.plain_http_allowed("http://100.128.0.1:7000")        # just above the range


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


def _odd_db(path: Path) -> Path:
    """An old-inventory database with the cases the file reader once got wrong: a lower-case colour, a spool with no initial
    weight (its filament has one) and a spool used beyond its initial weight."""
    src = _spoolman_db(path)
    with closing(sqlite3.connect(src)) as db:
        db.execute("UPDATE filament SET color_hex = 'cc0000', multi_color_hexes = '#aa0000,zz,00ff00'")
        db.execute("UPDATE filament SET spool_weight = 140.0")
        db.execute("UPDATE spool SET initial_weight = NULL, used_weight = 10.0")
        db.execute("INSERT INTO spool (id, registered, filament_id, used_weight, archived, initial_weight) "
                   "VALUES (20, '2026-01-03 00:00:00.000000', 8, 1150.0, 0, 1000.0)")
        db.commit()
    return src


def test_file_rows_show_what_the_api_shows(tmp_path):
    snap = mig.capture(mig.Source("file", "", str(_odd_db(tmp_path / "in.db"))), mig.Answers())
    fil = snap.filaments[0]
    assert fil["color_hex"] == "CC0000" and fil["multi_color_hexes"] == "AA0000,00FF00"   # API: models.py _sanitize_*
    nulled, over = snap.spools
    assert "initial_weight" not in nulled and "spool_weight" not in nulled                 # stored NULL stays absent
    assert nulled["remaining_weight"] == 990.0                                              # API: from the filament's 1000
    assert over["remaining_weight"] == 0                                                    # API: max(initial - used, 0)
    assert mig._anomalies(snap.spools).null_initial_weight == (19,)
    assert mig._anomalies(snap.spools).used_over_initial == (20,)


def test_file_and_api_imports_of_the_same_data_are_equal(tmp_path, api):
    """The API source is written the way v0.27.0 answers for `_odd_db`'s rows."""
    vendor = {"id": 4, "registered": "2026-01-01T00:00:00Z", "name": "V", "extra": {}}
    fil = {"id": 8, "registered": "2026-01-01T00:00:00Z", "name": "F", "vendor": vendor, "weight": 1000.0,
           "spool_weight": 140.0, "color_hex": "CC0000", "multi_color_hexes": "AA0000,00FF00", "extra": {}}
    api.data = {"vendor": [vendor], "filament": [fil], "spool": [
        {"id": 19, "registered": "2026-01-02T00:00:00Z", "filament": fil, "used_weight": 10.0,
         "remaining_weight": 990.0, "archived": True, "extra": {"tag": '"123"'}},
        {"id": 20, "registered": "2026-01-03T00:00:00Z", "filament": fil, "used_weight": 1150.0, "initial_weight": 1000.0,
         "remaining_weight": 0, "archived": False, "extra": {}}]}
    from_api = mig.capture(mig.Source("url", "", mig.SOURCE_URL), mig.Answers())
    from_file = mig.capture(mig.Source("file", "", str(_odd_db(tmp_path / "in.db"))), mig.Answers())
    assert (from_file.vendors, from_file.filaments, from_file.spools) == (from_api.vendors, from_api.filaments, from_api.spools)


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_staged_file_import_keeps_a_null_initial_weight_and_a_used_up_spool(native, tmp_path):
    staged = mig.stage(mig.capture(mig.Source("file", "", str(_odd_db(tmp_path / "in.db"))), mig.Answers()))
    assert staged.report.anomalies.null_initial_weight == (19,) and staged.report.anomalies.used_over_initial == (20,)
    assert staged.report.counts == mig.Counts(1, 1, 2)


def test_a_file_that_is_not_a_spoolman_is_refused(native, tmp_path):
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
    (tmp_path / "backups").mkdir(mode=0o700, exist_ok=True)       # the installer makes root's backups folder (where a pinned file and a request wait)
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
def test_stage_gives_both_files_to_the_service_user(native, tmp_path, monkeypatch):
    """U-A1: the console import renames what `stage` built into the store's folder with no chown of its own."""
    given: dict[str, tuple[int, int]] = {}  # file name -> the owner it was handed
    monkeypatch.setattr(mig, "_service_ids", lambda: (4242, 4343))
    monkeypatch.setattr(mig.os, "chown", lambda path, uid, gid: given.__setitem__(Path(path).name, (uid, gid)))
    mig.stage(_snapshot(tmp_path))
    assert given == {"inventory.db": (4242, 4343), mig.META_NAME: (4242, 4343)}


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_the_console_import_leaves_the_store_and_meta_to_the_service_user(jobs, native, tmp_path, into, api, monkeypatch):
    given: dict[str, tuple[int, int]] = {}  # file name -> the owner it was handed
    monkeypatch.setattr(mig, "_service_ids", lambda: (4242, 4343))
    monkeypatch.setattr(mig.os, "chown", lambda path, uid, gid: given.__setitem__(Path(path).name, (uid, gid)))
    mig.write_request("inventory_import_url", url=OTHER_URL)
    assert mig.run_pending() == 0
    assert given.get("inventory.db") == (4242, 4343) and given.get(mig.META_NAME) == (4242, 4343)


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_the_service_user_is_made_before_its_ids_are_read(native, tmp_path, monkeypatch):
    """F-03: a Hub on the old inventory has no such user until the migration makes it."""
    made: list = []  # the actions the migration asked for

    def ids():
        if not made:
            raise KeyError("getpwnam(): name not found: 'the service user'")
        return os.getuid(), os.getgid()

    monkeypatch.setattr(mig, "_service_ids", ids)
    monkeypatch.setattr(mig.apply, "execute", lambda actions: made.extend((a.kind, a.arg) for a in actions))
    mig.prepare_native_folder()
    assert made == [("user", mig.USER)] and native.parent.is_dir()
    mig.stage(_snapshot(tmp_path))  # staging reads the ids only now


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
def test_a_cut_between_the_save_and_the_report_is_finished_by_write_missing_report(cut, native, monkeypatch):
    """F-07-2: the process dies right after `config.save`; the staging folder keeps the pending report and the next
    `modules apply` / `update-migrate finish` writes the report the cutover would have written, then removes the folder."""
    staged, state, events = cut
    raw = dict(state["cfg"])
    done = {**raw, "inventory_backend": "native"}
    real_write = mig._write_report

    def cut_here(report):
        raise SystemExit("cut")

    monkeypatch.setattr(mig, "_write_report", cut_here)
    with pytest.raises(SystemExit):
        mig.cutover(staged, raw, done, units=["hub.service"], policy=None, step=lambda s: None)
    assert events[-1] == ("save", "native") and mig.read_report() is None and staged.folder.exists()
    monkeypatch.setattr(mig, "_write_report", real_write)   # the cut is over: a new process, the real report writer
    monkeypatch.setattr(mig.config, "load", lambda: dict(state["cfg"]))
    assert mig.write_missing_report() is True
    report = mig.read_report()
    assert report is not None and report.counts == staged.report.counts == mig.Counts(1, 1, 1)
    assert report.finished and not staged.folder.exists()
    assert mig.write_missing_report() is False            # nothing left to do


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_pending_report_newer_than_the_existing_report_replaces_it(cut, native, monkeypatch):
    """R-A3: a Hub that migrated, went back and migrated again keeps the counts of the latest run."""
    staged, state, events = cut
    old = mig.ImportReport.from_xml(staged.report.to_xml())
    mig._write_report(old)
    os.utime(mig.report_path(), (1, 1))                                            # the first migration's report, long ago
    mig.bio.write_file(staged.folder / mig.PENDING_REPORT, staged.report.to_xml(), 0o600, owner_root=True)
    state["cfg"] = {"inventory_backend": "native", "modules": {"server": True}}
    monkeypatch.setattr(mig.config, "load", lambda: dict(state["cfg"]))
    assert mig.write_missing_report() is True and mig.report_path().stat().st_mtime > 1000
    assert not staged.folder.exists()


def test_write_missing_report_does_nothing_while_the_settings_name_the_old_inventory_or_a_report_exists(cut, native, monkeypatch):
    staged, state, events = cut
    (staged.folder / mig.PENDING_REPORT).write_bytes(staged.report.to_xml())
    monkeypatch.setattr(mig.config, "load", lambda: dict(state["cfg"]))
    assert mig.write_missing_report() is False and staged.folder.exists()      # the settings still name the old one
    state["cfg"] = {"inventory_backend": "native", "modules": {"server": True}}
    mig._write_report(staged.report)                                           # a report is already there
    assert mig.write_missing_report() is False and not staged.folder.exists()  # its folder is only removed


@pytest.fixture
def owners(native, monkeypatch):
    """Who owns what, modelled: every chown is recorded, a path nobody chowned is root's, and an admission lock made
    as root is handed to its folder's modelled owner (what the real code reads with fstat)."""
    from spoolwarden import work_admission

    seen: dict[str, tuple[int, int]] = {}  # path -> the (uid, gid) it was last given; absent = root's
    monkeypatch.setattr(mig, "_service_ids", lambda: (4242, 4343))
    monkeypatch.setattr(mig.apply, "execute", lambda actions: None)
    monkeypatch.setattr(mig.os, "chown", lambda path, uid, gid: seen.__setitem__(str(path), (uid, gid)))
    monkeypatch.setattr(work_admission.os, "geteuid", lambda: 0)
    monkeypatch.setattr(work_admission.os, "fchown", lambda fd, uid, gid: seen.__setitem__(
        os.readlink(f"/proc/self/fd/{fd}"), seen.get(str(native.parent), (0, 0))))
    return seen


@pytest.mark.skipif(os.name != "posix" or not os.path.isdir("/proc/self/fd"), reason="POSIX ownership")
def test_the_lock_is_taken_in_a_folder_the_service_user_already_owns(native, owners):
    """F-06: with the folder absent the lock took root's ownership from the folder root made."""
    from spoolwarden import update_migration as um

    assert not native.parent.exists()
    with um.leases():
        lock = native.with_name(native.name + ".admission-lock")
        assert owners[str(native.parent)] == (4242, 4343) and lock.exists()
        assert owners[str(lock)] == (4242, 4343)


def test_unfinished_printer_rename_preserves_updater_rollback_pointer(native, monkeypatch):
    from spoolwarden import update_migration as um, updates, work_admission

    raw = {"modules": {"server": True}}  # Installed before the backend selector existed.
    monkeypatch.setattr(config, "load_raw", lambda: raw)
    monkeypatch.setattr(config, "load", lambda: raw)
    updates.store().mkdir(exist_ok=True)
    updates._write_state(previous=um.FROM_VERSION)
    rename_path = mig.registry._rename_path()
    rename_path.write_text('{"serial":"P1","moves":[[19,"Old","New"]]}', encoding="utf-8")

    monkeypatch.setattr(um, "leases", lambda: work_admission.lease(work_admission.printer_lock(), exclusive=True))
    monkeypatch.setattr(mig, "cleanup_at_start", lambda cfg: [])
    monkeypatch.setattr(um, "pick_source", lambda cfg: object())
    monkeypatch.setattr(mig, "capture", lambda source, answers: object())
    monkeypatch.setattr(mig, "stage", lambda snapshot: object())
    monkeypatch.setattr(um, "listener_policy", lambda *args: None)
    monkeypatch.setattr(um, "candidate", lambda *args: {})
    monkeypatch.setattr(mig, "cutover", lambda *args, **kwargs: mig._require_no_slot_rename())

    with pytest.raises(um.UpdateMigrationError, match="unfinished printer rename"):
        um.run(um.Flags(), out=lambda text: None)
    assert updates._read_state()["previous"] == um.FROM_VERSION
    assert rename_path.is_file()
    assert not native.exists()


@pytest.mark.skipif(os.name != "posix" or not os.path.isdir("/proc/self/fd"), reason="POSIX ownership")
def test_no_file_in_the_native_folder_is_root_s_after_the_migration_steps(cut, native, owners, tmp_path):
    from spoolwarden import update_migration as um

    _, state, events = cut
    raw = dict(state["cfg"])
    with um.leases():
        (tmp_path / "again").mkdir()
        staged = mig.stage(_snapshot(tmp_path / "again"))
        mig.cutover(staged, raw, {**raw, "inventory_backend": "native"}, units=["hub.service"], policy=None, step=lambda s: None)
    names = sorted(p.name for p in native.parent.iterdir())
    assert names == sorted([native.name, mig.META_NAME, native.name + ".admission-lock"])
    lock = native.with_name(native.name + ".admission-lock")
    # the renamed files were given away at their staged paths, before the rename
    given = {native.parent.name: owners.get(str(native.parent)), lock.name: owners.get(str(lock)),
             native.name: owners.get(str(staged.store)), mig.META_NAME: owners.get(str(staged.meta))}
    assert given == {n: (4242, 4343) for n in (native.parent.name, *names)}


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_managed_source_is_off_before_the_listener_starts_on_its_port(cut, native, monkeypatch):
    """The same-port order of a managed migration: the cutover disables the old unit before the commit, and only
    `finish` (after native answers) starts the listener on the port the old unit held."""
    import dataclasses

    staged, state, events = cut
    staged = dataclasses.replace(staged, report=dataclasses.replace(staged.report, kind="managed"))
    raw = dict(state["cfg"])
    policy = mig.takeover.Policy.parse({"bind": "0.0.0.0", "clients": ["192.168.50.18"]})
    mig.cutover(staged, raw, {**raw, "inventory_backend": "native"}, units=["hub.service"], policy=policy,
                step=lambda s: None)
    source_off = events.index(("disable", "--now", mig.SOURCE_UNIT))
    assert source_off < events.index(("save", "native"))
    assert ("start", mig.takeover.UNIT) not in events and ("restart", mig.takeover.UNIT) not in events      # the cutover never starts the listener
    monkeypatch.setattr(mig, "_wait_native", lambda: events.append("native answered"))
    monkeypatch.setattr(mig, "_wait_takeover", lambda: events.append("listener answered"))
    monkeypatch.setattr(mig.takeover, "require_port_owner", lambda *, serving=False: events.append(("port checked", serving)))
    mig.finish(raw, ["hub.service"], policy, lambda s: None, reenable_source=True)
    listener_on = events.index(("restart", mig.takeover.UNIT))      # restarted: one that ran from before an update has no secret of this start
    assert ("start", mig.takeover.UNIT) not in events
    assert source_off < events.index("native answered") < events.index(("port checked", False)) < listener_on
    assert listener_on < events.index("listener answered") < events.index(("port checked", True)) < events.index(("enable", mig.takeover.UNIT))
    assert not [e for e in events[source_off + 1:] if isinstance(e, tuple) and mig.SOURCE_UNIT in e]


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
    monkeypatch.setattr(mig.takeover, "require_port_owner", lambda *, serving=False: None)
    monkeypatch.setattr(mig.takeover, "port_taken", lambda: "")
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
    mig.write_request("inventory_import_url", url=OTHER_URL)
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
    mig.write_request("inventory_import_url", url=OTHER_URL)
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


def test_convert_spoolman_archive_is_a_pure_function_of_the_file(spoolman_zip, tmp_path, monkeypatch):
    """Two conversions an hour apart give the same report and bytes: no member, the manifest included, takes the clock."""
    import time as time_mod
    from spoolwarden.backup import restore_flow
    real_time = time_mod.time  # the unpatched clock, shifted for the second conversion
    outs = []
    for n in range(2):
        monkeypatch.setattr(time_mod, "time", lambda n=n: real_time() + 3600 * n)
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


REAL_UNIT_SAYS = mig._unit_says  # the unfaked systemctl question, for the test that breaks systemctl itself


@pytest.fixture
def unit_states(monkeypatch):
    """What the faked `systemctl is-active` / `is-enabled` answer, by (verb, unit): a finished cutover."""
    states = {("is-active", mig.SOURCE_UNIT): "inactive", ("is-enabled", mig.SOURCE_UNIT): "disabled",
              ("is-active", mig.NATIVE_UNIT): "active"}
    monkeypatch.setattr(mig, "_unit_says", lambda verb, unit: states[(verb, unit)])
    return states


@pytest.fixture
def old(native, tmp_path, monkeypatch, unit_states):
    """Old Spoolman data and a set-aside store beside a Hub that finished its cutover (settings, store, units)."""
    data = tmp_path / "spoolman-data"
    data.mkdir()
    (data / "spoolman.db").write_bytes(b"old inventory")
    monkeypatch.setattr(mig, "SPOOLMAN_DATA", data)
    _store(native)
    mig._set_aside(native)
    _store(native)   # the live store of the finished cutover
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL)
    config.save(cfg)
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


def test_remove_old_data_with_nothing_to_remove(native, tmp_path, monkeypatch, capsys, unit_states):
    monkeypatch.setattr(mig, "SPOOLMAN_DATA", tmp_path / "none")
    _store(native)
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL)
    config.save(cfg)
    assert mig.remove_old_data() == 0 and "no old Spoolman data" in capsys.readouterr().out


OTHER_URL = "http://192.0.2.7:7912"  # an inventory address that is not this Hub's own
REFUSALS = ["old_backend", "other_url", "no_store", "store_is_a_link", "old_unit_active", "old_unit_enabled",
            "old_unit_odd_answer", "native_inactive", "systemctl_error"]  # each one condition failing alone


def _break(what, native, unit_states, monkeypatch, tmp_path):
    """Make exactly one condition of `old_data_removable` fail."""
    cfg = config.load()
    if what == "old_backend":
        cfg["inventory_backend"] = "spoolman"
        config.save(cfg)
    elif what == "other_url":
        cfg["spoolman_url"] = OTHER_URL
        config.save(cfg)
    elif what == "no_store":
        native.unlink()
    elif what == "store_is_a_link":
        real = tmp_path / "real.db"
        native.rename(real)
        native.symlink_to(real)
    elif what == "old_unit_active":
        unit_states[("is-active", mig.SOURCE_UNIT)] = "active"
    elif what == "old_unit_enabled":
        unit_states[("is-enabled", mig.SOURCE_UNIT)] = "enabled"
    elif what == "old_unit_odd_answer":
        unit_states[("is-active", mig.SOURCE_UNIT)] = "activating"
    elif what == "native_inactive":
        unit_states[("is-active", mig.NATIVE_UNIT)] = "inactive"
    elif what == "systemctl_error":
        monkeypatch.setattr(mig, "_unit_says", REAL_UNIT_SAYS)
        monkeypatch.setattr(mig.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("systemctl")))


def _untouched(old, aside):
    folder = backup.backups_dir() / mig.OLD_DATA_FOLDER
    return ((old / "spoolman.db").read_bytes() == b"old inventory" and all(p.exists() for p in aside)
            and not (folder.exists() and list(folder.iterdir())))   # and no archive was written


@pytest.mark.skipif(os.name != "posix", reason="POSIX links")
def test_a_finished_cutover_may_remove_the_old_data(old):
    assert mig.old_data_removable() is None


@pytest.mark.parametrize("answer", [
    "disabled", "masked", "not-found",
    "Failed to get unit file state for old.service: No such file or directory",   # systemd 252 (Debian 12), stderr form
])
def test_a_retired_old_unit_does_not_block_the_removal(old, unit_states, answer):
    unit_states[("is-enabled", mig.SOURCE_UNIT)] = answer
    assert mig.old_data_removable() is None


@pytest.mark.parametrize("answer", ["enabled-runtime", "static", "unknown", "indirect"])
def test_any_other_enabled_answer_still_refuses(old, unit_states, answer):
    unit_states[("is-enabled", mig.SOURCE_UNIT)] = answer
    assert mig.old_data_removable() is not None


@pytest.mark.skipif(os.name != "posix", reason="POSIX links")
@pytest.mark.parametrize("what", REFUSALS)
def test_remove_old_data_refuses_unless_the_hub_finished_the_cutover(old, native, unit_states, monkeypatch, tmp_path,
                                                                     capsys, what):
    aside = [a.path for a in mig.aside_stores()]
    _break(what, native, unit_states, monkeypatch, tmp_path)
    assert mig.old_data_removable() is not None
    assert mig.remove_old_data() == 1
    out = capsys.readouterr().out
    assert out.startswith("error: the old data was not removed") and "Final archive" not in out
    assert _untouched(old, aside)


@pytest.mark.skipif(os.name != "posix", reason="POSIX links")
@pytest.mark.parametrize("what", REFUSALS)
def test_the_old_data_job_refuses_with_409_unless_the_hub_finished_the_cutover(old, native, unit_states, monkeypatch,
                                                                              tmp_path, what):
    aside = [a.path for a in mig.aside_stores()]
    _break(what, native, unit_states, monkeypatch, tmp_path)
    with pytest.raises(ops_system.Refused) as bad:
        ops_system._inventory_job("inventory_old_data_remove", {"confirm": "remove"})
    assert bad.value.status == 409 and str(bad.value) == mig.old_data_removable()
    assert _untouched(old, aside)


@pytest.mark.skipif(os.name != "posix", reason="POSIX links")
def test_the_old_data_job_passes_a_finished_cutover(old):
    ops_system._inventory_job("inventory_old_data_remove", {"confirm": "remove"})   # no exception: the job may start


@pytest.mark.skipif(os.name != "posix", reason="POSIX links")
def test_the_deletion_asks_again_after_the_archive_is_written(old, monkeypatch, capsys):
    aside = [a.path for a in mig.aside_stores()]
    answers = iter([None, "the old unit is enabled again"])
    monkeypatch.setattr(mig, "old_data_removable", lambda: next(answers))
    assert mig.remove_old_data() == 1
    assert "the old unit is enabled again" in capsys.readouterr().out
    assert (old / "spoolman.db").exists() and all(p.exists() for p in aside)      # the archive exists, nothing was deleted


def test_the_archive_and_its_folder_are_flushed_before_anything_is_deleted(old, monkeypatch):
    flushed, deleted = [], []
    real_fsync, real_rmtree = os.fsync, mig.shutil.rmtree
    monkeypatch.setattr(mig.os, "fsync", lambda fd: (flushed.append(fd), real_fsync(fd))[1])
    monkeypatch.setattr(mig.shutil, "rmtree", lambda p, *a, **k: (deleted.append(len(flushed)), real_rmtree(p, *a, **k))[1])
    assert mig.remove_old_data() == 0
    want = 2 if os.name == "posix" else 1     # the file and its folder; Windows has no folder handle to flush
    assert len(flushed) >= want and deleted and deleted[0] >= want     # then the first deletion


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


def _wal_header_only(path: Path) -> Path:
    """`_odd_db` as a closed WAL-mode file: its header says WAL, no -wal or -shm lies beside it."""
    src = _odd_db(path)
    with closing(sqlite3.connect(src)) as db:
        db.execute("PRAGMA journal_mode=WAL")
    assert src.read_bytes()[18:20] == b"\x02\x02" and not list(path.parent.glob(path.name + "-*"))
    return src


def test_a_wal_mode_file_without_its_sidecars_is_imported_with_a_warning(tmp_path):
    alone = mig.capture(mig.Source("file", "", str(_wal_header_only(tmp_path / "alone.db"))), mig.Answers())
    assert len(alone.spools) == 2 and mig.WAL_ALONE_NOTE in alone.notes                   # imported, not refused
    assert mig.WAL_ALONE_NOTE not in mig.capture(mig.Source("file", "", str(_odd_db(tmp_path / "plain.db"))), mig.Answers()).notes
    live = tmp_path / "live.db"
    with closing(sqlite3.connect(_odd_db(live))) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("UPDATE spool SET used_weight = 11.0")
        db.commit()
        assert (tmp_path / "live.db-wal").exists()                                          # sidecars came with it
        assert mig.WAL_ALONE_NOTE not in mig.capture(mig.Source("file", "", str(live)), mig.Answers()).notes


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_the_warning_is_in_the_import_report(native, tmp_path):
    snap = mig.capture(mig.Source("file", "", str(_wal_header_only(tmp_path / "alone.db"))), mig.Answers())
    report = mig.stage(snap).report
    assert mig.WAL_ALONE_NOTE in report.notes and mig.WAL_ALONE_NOTE in mig.report_lines(report)
    assert mig.WAL_ALONE_NOTE in mig.ImportReport.from_xml(report.to_xml()).notes


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_cli_import_of_a_lone_wal_mode_file_warns_in_the_report(native, tmp_path, monkeypatch, capsys):
    _cli_env(native, monkeypatch)
    assert mig.run_cli_import(path=str(_wal_header_only(tmp_path / "alone.db")), yes=True) == 0, capsys.readouterr().out
    assert mig.WAL_ALONE_NOTE in mig.read_report().notes and mig.read_report().counts == mig.Counts(1, 1, 2)


def _imported_used_weights() -> set:
    """The used weights of the spools now in the native inventory."""
    with closing(sqlite3.connect(mig.native_db())) as db:
        return {json.loads(r[0])["used_weight"] for r in db.execute("SELECT payload FROM spool")}


def _donor_wal(pin: Path, tmp_path: Path) -> Path:
    """A valid -wal for a copy of `pin` whose spools all read used_weight 77: it is made by a donor copy that is kept
    open (so SQLite does not fold it back) and copied away."""
    donor = tmp_path / "donor.db"
    donor.write_bytes(pin.read_bytes())
    with closing(sqlite3.connect(donor)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("UPDATE spool SET used_weight = 77.0")
        db.commit()
        wal = tmp_path / "planted.wal"
        wal.write_bytes((tmp_path / "donor.db-wal").read_bytes())
    return wal


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_wal_planted_beside_the_pin_is_not_read_and_does_not_hide_the_warning(native, tmp_path, monkeypatch, capsys):
    """The Hub user can write the state folder: a -wal or -shm it puts beside the pinned upload must change nothing."""
    _cli_env(native, monkeypatch)
    given = _wal_header_only(tmp_path / "given.db")
    wal = _donor_wal(given, tmp_path)
    control = tmp_path / "control.db"                                   # the same bytes with the donor's -wal: it does change them
    control.write_bytes(given.read_bytes())
    (tmp_path / "control.db-wal").write_bytes(wal.read_bytes())
    assert {s["used_weight"] for s in mig.capture(mig.Source("file", "", str(control)), mig.Answers()).spools} == {77.0}
    # the console's pin is the uploaded file as it came (a lone WAL-mode file); the check wrote nothing beside it
    pin = mig.inventory_file_path()
    pin.write_bytes(given.read_bytes())
    pin.chmod(0o600)
    for suffix in ("-wal", "-shm"):
        (pin.parent / (pin.name + suffix)).write_bytes(wal.read_bytes() if suffix == "-wal" else b"\0" * 32768)
    mig.write_request("inventory_import_file")
    assert mig.run_pending() == 0, capsys.readouterr().out
    report = mig.read_report()
    assert report.counts == mig.Counts(1, 1, 2) and mig.WAL_ALONE_NOTE in report.notes   # warning shown, nothing read from the -wal
    assert 77.0 not in _imported_used_weights()                          # the planted -wal changed nothing


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_cli_import_pins_a_lone_wal_mode_file_flattened_and_ignores_a_planted_wal(native, tmp_path, monkeypatch, capsys):
    _cli_env(native, monkeypatch)
    given = _wal_header_only(tmp_path / "given.db")
    wal = _donor_wal(given, tmp_path)
    pin = mig.inventory_file_path()
    real_run = mig.run_pending

    def plant_then_run():
        assert pin.read_bytes()[18:20] == b"\x01\x01"                      # rollback mode: it holds no WAL header
        (pin.parent / (pin.name + "-wal")).write_bytes(wal.read_bytes())
        return real_run()

    monkeypatch.setattr(mig, "run_pending", plant_then_run)
    assert mig.run_cli_import(path=str(given), yes=True) == 0, capsys.readouterr().out
    assert mig.WAL_ALONE_NOTE in mig.read_report().notes                   # decided from the given file, carried in the request
    assert 77.0 not in _imported_used_weights()                          # the planted -wal changed nothing


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_the_import_command_prints_the_report_notes(native, tmp_path, monkeypatch, capsys):
    """`inventory import --from-file` (and so the console's job output) ends with the report's notes, the warning included."""
    _cli_env(native, monkeypatch)
    assert mig.run_cli_import(path=str(_wal_header_only(tmp_path / "alone.db")), yes=True) == 0
    assert mig.WAL_ALONE_NOTE in capsys.readouterr().out.splitlines()
    assert not mig.inventory_file_path().exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_the_header_check_neither_hangs_on_a_fifo_nor_follows_a_link(tmp_path):
    """The pin lies where the Hub user can write: a FIFO or a link put in its place is not opened for a wait or followed."""
    import threading
    real = _wal_header_only(tmp_path / "real.db")
    assert mig._wal_alone(real, beside=False)
    link = tmp_path / "link.db"
    link.symlink_to(real)
    assert not mig._wal_alone(link, beside=False)                            # the link is not followed
    fifo = tmp_path / "fifo.db"
    os.mkfifo(fifo)
    seen = []
    worker = threading.Thread(target=lambda: seen.append(mig._wal_alone(fifo, beside=False)), daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive() and seen == [False]                         # no wait for a writer


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_cli_import_from_a_wal_mode_file_reads_what_it_checked(native, tmp_path, monkeypatch, capsys):
    """An old inventory in WAL mode keeps its records in the -wal: the pinned copy has to hold them (no sidecar is pinned)."""
    _cli_env(native, monkeypatch)
    plain = _odd_db(tmp_path / "plain.db")
    src = tmp_path / "given.db"
    with closing(sqlite3.connect(plain)) as old, closing(sqlite3.connect(src)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        old.backup(db)
        db.commit()
        assert (tmp_path / "given.db-wal").stat().st_size > 0
        with closing(sqlite3.connect(f"file:{src}?mode=ro&immutable=1", uri=True)) as main_only:
            assert main_only.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0   # all of it is in the -wal
        assert mig.run_cli_import(path=str(src), yes=True) == 0, capsys.readouterr().out
    assert mig.read_report().counts == mig.Counts(1, 1, 2)
    assert mig.read_report().anomalies.null_initial_weight == (19,)
    assert mig.WAL_ALONE_NOTE not in mig.read_report().notes                # its -wal came with it: nothing may be missing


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


@pytest.mark.skipif(os.name != "posix", reason="the job reads a request root wrote: root owner and mode checks are POSIX")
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


@pytest.mark.skipif(os.name != "posix", reason="the job reads a request root wrote: root owner and mode checks are POSIX")
def test_a_self_signed_source_needs_the_confirmed_fingerprint_in_the_job_not_in_the_helper(jobs, monkeypatch, capsys):
    seen = "ab" * 32
    job = {"name": "inventory_import_url", "confirm": "import", "url": "https://192.0.2.7:7912"}

    def no_network(url, **kw):
        raise AssertionError("the page helper has no network: it must not probe the source")

    monkeypatch.setattr(mig, "probe_source", no_network)
    ops_system._job(job)                                  # the helper only checks the address and writes the request
    assert jobs == ["inventory_import_url"] and mig.read_request()["url"] == "https://192.0.2.7:7912"
    with pytest.raises(ops_system.Refused, match="hexadecimal"):
        ops_system._job({**job, "trust_cert": "zz"})
    with pytest.raises(ops_system.Refused) as bad:
        ops_system._job({**job, "url": "ftp://192.0.2.7"})
    assert bad.value.status == 400
    monkeypatch.setattr(mig, "probe_source", lambda url, **kw: mig.SourceProbe(url, True, seen, False, None, None, "0.27.0"))
    mig.write_request("inventory_import_url", url=job["url"], trust_cert="")          # the job (which has a network) refuses
    assert mig.run_pending() == 1 and f"(SHA-256): {seen}" in capsys.readouterr().out
    mig.write_request("inventory_import_url", url=job["url"], trust_cert="cd" * 32)
    assert mig.run_pending() == 1 and "changed since you confirmed it" in capsys.readouterr().out


def test_a_trusted_certificate_is_still_compared_when_a_fingerprint_is_given(monkeypatch):
    monkeypatch.setattr(mig, "probe_source", lambda url, **kw: mig.SourceProbe(url, True, "ab" * 32, True, None, None, None))
    mig.check_trust("https://x.example:443", None)
    mig.check_trust("https://x.example:443", "ab" * 32)
    with pytest.raises(mig.MigrationError, match="changed since you confirmed it"):
        mig.check_trust("https://x.example:443", "cd" * 32)


def test_the_probe_op_only_checks_the_address_because_the_helper_has_no_network(native, monkeypatch):
    def no_network(url, **kw):
        raise AssertionError("the page helper has no network: it must not probe the source")

    monkeypatch.setattr(mig, "probe_source", no_network)
    assert ops_system._inventory_source_probe({"url": " https://s:7912/ "}) == {"url": "https://s:7912"}
    with pytest.raises(ops_system.Refused) as bad:
        ops_system._inventory_source_probe({"url": "ftp://s"})
    assert bad.value.status == 400


@pytest.mark.skipif(os.name != "posix", reason="the job reads a request root wrote: root owner and mode checks are POSIX")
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


def test_the_upload_op_pins_the_staged_file_in_the_backups_folder(staged):
    import hashlib
    folder, good = staged
    (folder / "import.bin").write_bytes(good)
    assert ops_system._inventory_file_upload({}) == {"sha256": hashlib.sha256(good).hexdigest(), "size": len(good)}
    dest = mig.inventory_file_path()
    assert dest.read_bytes() == good and dest.stat().st_mode & 0o777 == 0o600
    assert dest.parent == config.paths().backups and not dest.with_name(dest.name + ".tmp").exists()
    assert (folder / "import.bin").exists()     # the staged copy is the Hub user's, in a folder the helper cannot write: the console removes it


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


@pytest.mark.skipif(os.name != "posix", reason="the job reads a request root wrote: root owner and mode checks are POSIX")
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


def test_the_managed_migration_job_and_command_are_gone(capsys):
    from spoolwarden import cli
    assert "inventory_migrate" not in helper_jobs.JOBS and "inventory_migrate" not in helper_jobs.BUSY
    assert not hasattr(mig, "migrate")
    with pytest.raises(ops_system.Refused, match="job must be one of"):
        ops_system._job({"name": "inventory_migrate", "confirm": "migrate"})
    assert cli.main(["inventory-migrate", "--yes"]) != 0
    err = capsys.readouterr().err
    assert "no longer exists" in err and "spoolwarden inventory import --from-url URL --yes" in err


def test_eligible_only_managed_spoolman():
    cfg = {"modules": {"server": True, "spoolman": True}, "spoolman_url": mig.SOURCE_URL}
    assert mig.eligible(cfg)
    assert not mig.eligible({**cfg, "spoolman_url": "http://192.0.2.22:7912"})
    assert not mig.eligible({**cfg, "inventory_backend": "native", "modules": {"server": True}})   # no old feature left on a native Hub
    assert mig.eligible({"modules": {"server": True}, "spoolman_url": mig.SOURCE_URL})        # the rule: no backend, the Hub on
    assert mig.eligible({"spoolman_url": mig.SOURCE_URL, "port": 9000})                       # a file from before modules


# ---------------------------------------------------------------- rework: failures half-way through a swap


def _staged_import(native, tmp_path, tag):
    """A staged import beside an empty native store, and its staging folder."""
    folder = native.parent.parent / (mig.STAGE_PREFIX + tag)
    folder.mkdir()
    return mig.build(_snapshot(tmp_path), folder)


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_native_start_that_fails_does_not_keep_the_hub_units_down_or_hide_the_real_error(native, tmp_path, monkeypatch):
    _store(native, records=True)
    staged = _staged_import(native, tmp_path, "m1")
    calls = []

    def systemctl(*args):
        calls.append(args)
        if args[0] == "start" and args[1] == mig.NATIVE_UNIT:
            raise mig.MigrationError("native start failed")
        return ""

    monkeypatch.setattr(mig, "_systemctl", systemctl)
    with pytest.raises(mig.MigrationError, match="already holds records"):
        mig.import_into_empty(staged, units=["hub.service"], step=lambda s: None)
    assert ("start", "hub.service") in calls and not staged.folder.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_stop_that_fails_half_way_still_starts_everything_again(native, tmp_path, monkeypatch):
    _store(native)
    staged = _staged_import(native, tmp_path, "m1b")
    calls = []

    def systemctl(*args):
        calls.append(args)
        if args[0] == "stop":
            raise mig.MigrationError("stop failed half-way")
        return ""

    monkeypatch.setattr(mig, "_systemctl", systemctl)
    with pytest.raises(mig.MigrationError, match="stop failed"):
        mig.import_into_empty(staged, units=["hub.service"], step=lambda s: None)
    assert (("start", mig.NATIVE_UNIT) in calls) and (("start", "hub.service") in calls)


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_start_that_fails_after_a_good_import_is_said_not_raised(native, tmp_path, monkeypatch):
    _store(native)
    staged = _staged_import(native, tmp_path, "m1c")
    monkeypatch.setattr(mig, "_systemctl", lambda *a: (_ for _ in ()).throw(mig.MigrationError("no start"))
                        if a[0] == "start" else "")
    said = mig.import_into_empty(staged, units=["hub.service"], step=lambda s: None)     # RTA-X0034: the import is in
    assert "no start" in said and "features apply" in said and not staged.folder.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_store_replace_that_fails_puts_the_previous_meta_file_back(native, tmp_path, into, monkeypatch):
    _store(native)
    with closing(sqlite3.connect(mig.meta_path())) as db:
        db.execute("CREATE TABLE previous_marker (a)")
        db.commit()
    staged = _staged_import(native, tmp_path, "m2")
    real = os.replace

    def replace(a, b):
        if Path(b).name == native.name:
            raise OSError("disk full")
        return real(a, b)

    monkeypatch.setattr(mig.os, "replace", replace)
    with pytest.raises(OSError, match="disk full"):
        mig.import_into_empty(staged, units=["hub.service"], step=lambda s: None)
    with closing(sqlite3.connect(mig.meta_path())) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name = 'previous_marker'").fetchone()
    assert not mig.aside_stores() and not staged.folder.exists()
    assert into[-1] == ("start", "hub.service")


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_store_rename_that_fails_after_the_meta_rename_still_sets_the_meta_aside(cut, native, monkeypatch):
    staged, state, events = cut
    raw = dict(state["cfg"])
    wrapped = os.rename

    def rename(a, b):
        if Path(b).name == native.name:
            raise OSError("boom")
        return wrapped(a, b)

    monkeypatch.setattr(mig.os, "rename", rename)
    with pytest.raises(mig.MigrationError, match="nothing was changed"):
        mig.cutover(staged, raw, {**raw, "inventory_backend": "native"}, units=["hub.service"], policy=None,
                    step=lambda s: None)
    assert not mig.meta_path().exists() and not native.exists()
    assert [a.kind for a in mig.aside_stores()] == ["meta"] and state["cfg"] == raw


# ---------------------------------------------------------------- rework: root's files in the Hub user's folder


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_request_the_hub_user_wrote_is_refused_and_removed(native, monkeypatch):
    mig.write_request("inventory_import_url", url=OTHER_URL)
    monkeypatch.setattr(mig, "ROOT_UID", os.getuid() + 1)      # the file's owner is no longer root
    with pytest.raises(mig.MigrationError, match="not owned by root"):
        mig.read_request()
    assert not mig.request_path().exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
@pytest.mark.parametrize("mode", [0o620, 0o602])
def test_a_request_others_can_write_is_refused(native, mode):
    mig.write_request("inventory_import_url", url=OTHER_URL)
    mig.request_path().chmod(mode)
    with pytest.raises(mig.MigrationError, match="not owned by root"):
        mig.read_request()


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_request_that_is_a_link_is_refused(native, tmp_path):
    outside = tmp_path / "outside.xml"
    outside.write_text("<request job='klipper_compat' action='disable'/>")
    mig.request_path().symlink_to(outside)
    with pytest.raises(mig.MigrationError, match="link or not a plain file"):
        mig.read_request()
    assert outside.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
@pytest.mark.parametrize("how", ["owner", "mode"])
def test_a_pinned_file_the_hub_user_put_there_is_refused_and_kept(jobs, tmp_path, monkeypatch, how):
    pinned = mig.inventory_file_path()
    pinned.write_bytes(_spoolman_db(tmp_path / "good.db").read_bytes())
    if how == "owner":
        monkeypatch.setattr(mig, "ROOT_UID", os.getuid() + 1)
    else:
        pinned.chmod(0o666)
    with pytest.raises(mig.MigrationError, match="not owned by root"):
        mig._run_import({"job": "inventory_import_file"})
    assert pinned.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_pinned_file_that_is_a_link_is_refused(jobs, tmp_path):
    outside = _spoolman_db(tmp_path / "outside.db")
    mig.inventory_file_path().symlink_to(outside)
    with pytest.raises(mig.MigrationError, match="link or not a plain file"):
        mig._run_import({"job": "inventory_import_file"})
    assert outside.exists()


# ---------------------------------------------------------------- rework: this Hub's own address


def test_the_probe_refuses_this_hubs_own_address_on_the_inventory_port(native, monkeypatch):
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL)
    config.save(cfg)
    monkeypatch.setattr(pairing, "_candidate_ips", lambda: ["192.0.2.55"])
    for host in ("127.0.0.1", "localhost", "192.0.2.55"):
        with pytest.raises(mig.MigrationError, match="own inventory listener"):
            mig.probe_source(f"http://{host}:7912")


# ---------------------------------------------------------------- the managed capture with the watcher stopped


class _FakeMoonraker:
    """A local Moonraker answering the print_stats query with one fixed job state (like the Klipper test fakes)."""

    def __init__(self, state):
        import http.server
        import threading
        self.calls = []  # request paths this fake received
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                outer.calls.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.dumps({"result": {"status": {"print_stats": {"state": state}}}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]  # the port the fake listens on
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def managed(tmp_path, monkeypatch):
    """`_capture_managed` on a managed source with a configured Klipper printer and no watcher running."""
    from types import SimpleNamespace
    from spoolwarden import work_admission
    marker = tmp_path / "marker"
    marker.write_text("x")
    source = _spoolman_db(tmp_path / "in.db")
    fake = Api()
    monkeypatch.setattr(mig, "SOURCE_MARKER", marker)
    monkeypatch.setattr(mig, "eligible", lambda cfg: True)
    monkeypatch.setattr(mig, "_systemctl", lambda *a: "enabled")
    monkeypatch.setattr(mig.backup, "spoolman_db", lambda: source)
    monkeypatch.setattr(mig, "_spoolman_pin", lambda path: os.stat(path))
    monkeypatch.setattr(mig, "_download", lambda port, path: fake(None, path))
    monkeypatch.setattr(mig, "_source_pid", lambda: 1)
    monkeypatch.setattr(mig, "_owns_source", lambda pid, stat: None)
    monkeypatch.setattr(work_admission, "WATCHER_GRACE", 0.2, raising=False)
    made = []  # fake printers started by the test

    def printer(state, port=None):
        mr = _FakeMoonraker(state) if state else None
        if mr:
            made.append(mr)
        monkeypatch.setattr(mig.registry, "load", lambda: {"k1": SimpleNamespace(
            family="klipper", configured=True, host="127.0.0.1", port=port or mr.port, api_key="")})
        return mr

    yield printer
    mig.release_freeze()
    for mr in made:
        mr.close()


def test_managed_capture_proceeds_for_an_idle_klipper_printer_without_the_watcher(managed):
    mr = managed("standby")
    snap = mig._capture_managed()
    assert [s["id"] for s in snap.spools] == [19]
    assert mr.calls == ["/printer/objects/query"]


@pytest.mark.parametrize("state", ["printing", "paused"])
def test_managed_capture_is_refused_while_a_klipper_printer_is_mid_job(managed, state):
    managed(state)
    with pytest.raises(mig.work_admission.WorkBusy, match="active or has unknown job status"):
        mig._capture_managed()
    assert not mig._FREEZE


def test_managed_capture_is_refused_for_a_klipper_printer_that_does_not_answer(managed):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]  # a port nothing listens on
    managed(None, port=dead)
    with pytest.raises(mig.work_admission.WorkBusy, match="active or has unknown job status"):
        mig._capture_managed()
    assert not mig._FREEZE


# ---------------------------------------------------------------- scratch, leftovers, reach, run time (review C-A1..C-A7)


def _aged(path: Path, seconds: float) -> Path:
    """`path` with its modification time `seconds` in the past."""
    import time
    then = time.time() - seconds
    os.utime(path, (then, then))
    return path


def test_the_sweep_removes_only_the_imports_own_old_scratch_from_the_backups_folder(native):
    folder = config.paths().backups
    old_read, new_read = folder / ".import-read-aa", folder / ".import-read-bb"
    for d in (old_read, new_read, folder / ".preview-x", folder / ".pin-dec-x"):
        d.mkdir()
        (d / "inside").write_bytes(b"x")
    keep = [folder / "2026-12-01.tar.gz", folder / "inventory-file.db", folder / "inventory-import-request.xml",
            folder / "backup-pending.zip"]
    scratch = [folder / "inventory-file.db.tmp", folder / "inventory-file.db.part", folder / "inventory-import-request.xml.tmp"]
    for f in [*keep, *scratch]:
        f.write_bytes(b"x")
    for p in [old_read, *keep, *scratch, folder / ".preview-x", folder / ".pin-dec-x"]:
        _aged(p, 3600)
    assert mig.sweep_import_scratch() == 4          # the old read folder and the three old temp files
    assert not old_read.exists() and new_read.exists()      # a fresh one may belong to a check that is running
    assert all(not f.exists() for f in scratch) and all(f.exists() for f in keep)
    assert (folder / ".preview-x" / "inside").exists() and (folder / ".pin-dec-x" / "inside").exists()


def test_the_sweep_also_removes_an_old_read_folder_a_stopped_cli_check_left_beside_the_hubs_data(native):
    """the root CLI's file check reads a full copy of the source in `.import-read-<hex>` beside the Hub's data."""
    root = mig._scratch_root()
    old, new, other = root / ".import-read-cc", root / ".import-read-dd", root / "not-ours"
    for d in (old, new, other):
        d.mkdir(exist_ok=True)
        (d / "copy.db").write_bytes(b"x")
    for d in (old, other):
        _aged(d, 3600)
    assert mig.sweep_import_scratch() >= 1
    assert not old.exists() and new.exists() and (other / "copy.db").exists()       # fresh and foreign folders stay


def test_the_helper_sweeps_at_each_upload_and_import_start(jobs, tmp_path, monkeypatch):
    for name in ("inventory-file.db.tmp", "inventory-import-request.xml.tmp"):
        f = config.paths().backups / name
        f.write_bytes(b"left by a killed helper")
        _aged(f, 3600)
    ops_system._job({"name": "inventory_import_url", "confirm": "import", "url": "http://192.0.2.7:7000"})
    assert not (config.paths().backups / "inventory-file.db.tmp").exists()
    assert not (config.paths().backups / "inventory-import-request.xml.tmp").exists()
    folder = config.paths().backups / ".import-read-zz"
    folder.mkdir()
    _aged(folder, 3600)
    monkeypatch.setattr(config, "uid_of", lambda user: os.getuid())
    with pytest.raises(ops_system.Refused):            # nothing staged: refused, but the sweep ran first
        ops_system._inventory_file_upload({})
    assert not folder.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_an_import_removes_the_pin_and_request_an_earlier_build_left_in_the_state_folder(native, tmp_path, monkeypatch):
    _cli_env(native, monkeypatch)
    old = [config.paths().state / "inventory-file.db", config.paths().state / "inventory-import-request.xml"]
    for f in old:
        f.write_bytes(b"left by 0.8.0 before the sandbox fix")
    assert mig.run_cli_import(path=str(_spoolman_db(tmp_path / "given.db")), yes=True) == 0
    assert not any(f.exists() for f in old)


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_an_address_the_ip_filter_refuses_is_named_outside_the_network_not_unreachable(native, monkeypatch, scheme):
    import socket

    def refused(*a, **kw):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(socket, "create_connection", refused)
    with pytest.raises(mig.OutsideNetwork):
        mig.probe_source(f"{scheme}://100.64.0.9:7000")
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: (_ for _ in ()).throw(ConnectionRefusedError()))
    with pytest.raises(mig.MigrationError) as e:
        mig.probe_source(f"{scheme}://192.0.2.9:7000")
    assert not isinstance(e.value, mig.OutsideNetwork)          # an ordinary refusal keeps its own message


def test_the_import_jobs_run_in_the_job_unit_which_has_no_run_time_limit_of_the_helper():
    """The page helper is killed after RuntimeMaxSec=120; the import runs in a job unit started over the bus."""
    units = Path(__file__).resolve().parents[2] / "install" / "systemd"
    helper = next(units.glob("*-setup@.service")).read_text(encoding="utf-8")
    job = next(units.glob("*-setup-job@.service")).read_text(encoding="utf-8")
    assert "RuntimeMaxSec=120" in helper and "RuntimeMaxSec" not in job
    assert "TimeoutStartSec=60min" in job
    for name in ("inventory_import_file", "inventory_import_url"):
        assert name in helper_jobs.JOBS             # started as a job unit, never run inside the helper's own process
    helper_text = (Path(ops_system.__file__)).read_text(encoding="utf-8")
    assert "run_pending" not in helper_text and "_run_import" not in helper_text


REPO_ROOT = Path(__file__).resolve().parents[2]  # the checkout the docs and the unit file are read from


def test_the_api_doc_says_info_answers_with_the_api_version_it_implements_not_the_hubs():
    """`GET /info` returns COMPAT_INFO: a fixed name and the API version the Hub implements (X0308 documents the fixed
    name, so the line names COMPAT_INFO's name instead of the Hub's)."""
    service = pytest.importorskip("spoolwarden.native_inventory_service", reason="the server dependencies are not installed here")
    doc = (REPO_ROOT / "docs" / "compatible-inventory-api.md").read_text(encoding="utf-8")
    line = next(ln for ln in doc.splitlines() if ln.startswith("- `GET /info`"))
    assert service.COMPAT_INFO["version"] in line and service.COMPAT_INFO["name"] in line
    assert "own name and version" not in line


def test_the_networks_the_console_classifies_by_are_the_ones_the_unit_allows():
    """one list: the unit's `IPAddressAllow` entries, and `console_can_reach` decides by them."""
    units = [p.read_text(encoding="utf-8") for p in (REPO_ROOT / "install" / "systemd").glob("*.service")]
    unit = next(text for text in units if "IPAddressAllow=localhost 10.0.0.0/8" in text)
    allowed = next(ln for ln in unit.splitlines() if ln.startswith("IPAddressAllow=")).split("=", 1)[1].split()
    assert list(mig.CONSOLE_REACH) == allowed
    for inside in ("http://127.0.0.1:1", "http://10.1.2.3:1", "http://172.20.0.1:1", "http://192.168.0.7:1", "http://[fe80::1]:1",
                   "http://[fd00::5]:1", "http://160.79.104.9:1", "http://[::1]:1"):
        assert mig.console_can_reach(inside), inside
    for outside in ("http://8.8.8.8:1", "http://169.254.1.2:1", "http://100.64.0.9:1", "http://172.32.0.1:1", "http://[2001:db8::1]:1"):
        assert not mig.console_can_reach(outside), outside


def test_the_import_docs_name_the_networks_the_unit_really_allows():
    """the page's filter is the unit's `IPAddressAllow` line; the doc and the OutsideNetwork docstring list those entries."""
    units = [p.read_text(encoding="utf-8") for p in (REPO_ROOT / "install" / "systemd").glob("*.service")]
    unit = next(text for text in units if "IPAddressAllow=localhost 10.0.0.0/8" in text)
    allowed = next(ln for ln in unit.splitlines() if ln.startswith("IPAddressAllow=")).split("=", 1)[1].split()
    doc = (REPO_ROOT / "docs" / "architecture" / "EXTENSIBILITY_FRAMEWORKS.md").read_text(encoding="utf-8")
    page = doc[doc.index("The page reads the source's certificate"):].split("Who may reach it", 1)[0]
    page = " ".join(page.split())
    for entry in allowed + ["169.254.0.0/16"]:
        assert entry in page, entry
        assert entry in " ".join((mig.OutsideNetwork.__doc__ or "").split()), entry
    assert "link-local and localhost addresses" not in page and "is not allowed" in page


def test_a_move_starts_numbering_above_every_number_the_hub_still_names(native, tmp_path, monkeypatch):
    """A deleted highest number is still in Recently added: the new inventory does not give it out again."""
    from spoolwarden import intake_history
    record = {"at": "2020-01-01T00:00:00Z", "saved": [{"spool_ids": [57]}]}
    monkeypatch.setattr(intake_history, "_ids_newest_first", lambda: ["r1"])
    monkeypatch.setattr(intake_history, "_load", lambda rid: record)
    (tmp_path / "numbered").mkdir()
    staged = mig.build(_snapshot(tmp_path), tmp_path / "numbered")
    with closing(sqlite3.connect(staged.store)) as db:
        assert db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'spool'").fetchone()[0] == 57
