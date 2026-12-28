"""The whole-kit backup zip and its restore (spoolwarden/backup.py), the CLI around them and the scripts' parts."""
from __future__ import annotations

import hashlib
from contextlib import closing
import io
import json
import os
import re
import sqlite3
import stat
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path

import pytest

from spoolwarden.inventory_backends import NATIVE_URL
from spoolwarden.inventory_database import import_inventory
from spoolwarden import __version__, backup, cli, config, hostlayout, release, helper as setup_helper
from spoolwarden.helper import _jobs as helper_jobs, ops_backup, ops_system
from step_lines import sentences

ROOT = Path(__file__).resolve().parents[2]


def native_inventory(root: Path, monkeypatch, *, filament: str = "E2E PLA") -> None:
    """A native store (one filament, one spool) and its meta file in `root/native`, the environment pointing at
    them, and the settings naming the native backend."""
    monkeypatch.setenv("FK_NATIVE_INVENTORY_DB", str(root / "native" / "inventory.db"))
    (root / "native").mkdir(exist_ok=True)
    if not (root / "native" / "inventory.db").exists():
        db = sqlite3.connect(root / "native" / "inventory.db")
        import_inventory(db, vendors=[], filaments=[{"id": 1, "name": filament, "weight": 1000}],
                         spools=[{"id": 1, "filament_id": 1, "initial_weight": 1000, "used_weight": 0}])
        db.close()
        meta = sqlite3.connect(root / "native" / "inventory-meta.db")
        meta.execute("create table setting (key text primary key, value text)")
        meta.commit()
        meta.close()
    cfg = config.load()
    cfg.update(spoolman_url=NATIVE_URL, inventory_backend="native")
    config.save(cfg)


@pytest.fixture
def kit(tmp_path, monkeypatch):
    """A kit's folders with a little of everything, the Spoolman database, and the backups folder."""
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "kitbox")
    cfg = config.load()
    cfg["modules"] = {"server": True, "printers": True}
    config.save(cfg)
    etc, state = tmp_path / "etc", tmp_path / "state"
    (etc / "cert.pem").write_text("CERT\n")
    (etc / "key.pem").write_text("KEY\n")
    (state / "devices.json").write_text('[{"id": "d1"}]\n')
    (state / "profiles" / "live" / "system").mkdir(parents=True)
    (state / "profiles" / "live" / "system" / "huge.json").write_text("left out\n")
    (state / "profiles" / "builds").mkdir(parents=True)
    (state / "profiles" / "builds" / "b1.tmp").write_text("half\n")
    (state / "profiles" / "builds" / "b2.json").write_text("kept\n")
    (state / "library" / "versions").mkdir(parents=True)
    (state / "library" / "versions" / "v3.tar.gz").write_text("old\n")
    web = tmp_path / "state-web"
    web.mkdir()
    (web / "oauth.json").write_text("{}\n")
    station = tmp_path / "etc-station"
    station.mkdir()
    (station / "server.json").write_text('{"ips": ["192.0.2.5"]}\n')
    native_inventory(tmp_path, monkeypatch)
    return tmp_path


class Runner:
    def __init__(self, rc=0):
        self.cmds, self.rc = [], rc

    def __call__(self, cmd):
        self.cmds.append(cmd)
        return self.rc if cmd[:3] == [backup.WRAPPER, "modules", "apply"] else 0


def _spools(kit) -> list:
    db = sqlite3.connect(kit / "native" / "inventory.db")
    try:
        return [(r[0], r[1]) for r in db.execute(
            "select s.id, json_extract(f.payload, '$.name') from spool s join filament f on f.id = s.filament_id "
            "order by s.id")]
    finally:
        db.close()


def _rewrite(src: Path, dst: Path, change) -> None:
    """A copy of the zip with `change(name, data) -> data or None (drop)` applied to each entry."""
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for i in zin.infolist():
            data = change(i.filename, zin.read(i))
            if data is not None:
                zout.writestr(i.filename, data)


# ---------------------------------------------------------------- the zip

def test_the_zip_is_named_and_holds_what_a_restore_needs(kit):
    z = backup.create(now=1762700000.0)
    assert backup.NAME.fullmatch(z.name) and z.name.startswith("filament-kit-backup-kitbox-") and z.name.endswith(
        f"-v{__version__}.zip")
    assert z.parent == kit / "backups" and not list(z.parent.glob("*.part"))
    with zipfile.ZipFile(z) as zf:
        names = set(zf.namelist())
        assert zf.testzip() is None
    assert {"manifest.xml", "inventory/native.db", "inventory/meta.db", "files/etc/filament-kit/config.json",
            "files/etc/filament-kit/key.pem", "files/var/lib/filament-kit/devices.json",
            "files/var/lib/filament-kit/profiles/builds/b2.json", "files/var/lib/filament-kit-web/oauth.json",
            "files/etc/filament-kit-station/server.json"} <= names
    for left_out in ("profiles/live/system/huge.json", "profiles/builds/b1.tmp", "library/versions/v3.tar.gz"):
        assert f"files/var/lib/filament-kit/{left_out}" not in names
    m = backup.verify(z)
    assert m.kit == __version__ and m.host == "kitbox" and m.modules == ["printers", "server"]
    assert m.inventory is not None and m.summary()["files"] == len(m.files)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_stored_backups_are_root_only(kit):
    """A backup holds the setup code and the TLS key, which the kit server's user must never read."""
    z = backup.create()
    assert (os.stat(z).st_mode & 0o777) == 0o600 and (os.stat(z.parent).st_mode & 0o777) == 0o700


def test_damaged_compressed_data_is_a_plain_refusal(kit, tmp_path):
    z = backup.create()
    data = bytearray(z.read_bytes())
    with zipfile.ZipFile(z) as zf:
        info = zf.getinfo("inventory/native.db")
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    for i in range(start + 2, start + 40):
        data[i] ^= 0xFF
    bad = tmp_path / "bad.zip"
    bad.write_bytes(bytes(data))
    with pytest.raises(backup.BackupError, match="damaged or changed"):
        backup.verify(bad)


def test_open_for_download_gives_the_zip_or_the_nightly_as_one(kit, tmp_path):
    z = backup.create()
    fd, name = backup.open_for_download(z.name)
    with os.fdopen(fd, "rb") as fh:
        assert fh.read() == z.read_bytes() and name == z.name
    tgz = kit / "backups" / "2026-11-08.tar.gz"
    with tarfile.open(tgz, "w:gz") as tf:
        tf.add(kit / "etc", arcname="etc/filament-kit")
    fd, name = backup.open_for_download(tgz.name)
    out = tmp_path / "got.zip"
    with os.fdopen(fd, "rb") as fh:
        out.write_bytes(fh.read())
    assert name.endswith(".zip") and backup.verify(out).source == "daily 2026-11-08.tar.gz"
    with pytest.raises(backup.BackupError):
        backup.open_for_download("../etc/passwd")


def test_a_second_backup_in_the_same_minute_gets_its_own_name(kit):
    assert backup.create(now=1762700000.0) != backup.create(now=1762700000.0)


def test_the_page_upload_is_left_out(kit):
    backup.uploaded().parent.mkdir(parents=True)
    backup.uploaded().write_bytes(b"PK")
    with zipfile.ZipFile(backup.create()) as zf:
        assert not [n for n in zf.namelist() if backup.UPLOAD in n]


@pytest.mark.parametrize("change,why", [
    (lambda n, d: d + b"x" if n.endswith("devices.json") else d, "damaged or changed"),
    (lambda n, d: None if n.endswith("devices.json") else d, "missing"),
    (lambda n, d: d.replace(b'path="devices.json"', b'path="../devices.json"') if n == "manifest.xml" else d,
     "outside its folder"),
    (lambda n, d: d.replace(b'root="var/lib/filament-kit"', b'root="etc/shadow"', 1) if n == "manifest.xml" else d,
     "outside Spoolwarden's folders"),
    (lambda n, d: None if n == "manifest.xml" else d, "no manifest.xml"),
    (lambda n, d: d.replace(b'storage="spoolwarden-sqlite-v1"', b'storage="other-db"')
     if n == "manifest.xml" else d, "inventory database format"),
    (lambda n, d: d.replace(b"<inventory ", b"<inventory/><inventory ")
     if n == "manifest.xml" else d, "more than once"),
    (lambda n, d: None if n == "manifest.xml" else d, "not a Spoolwarden backup"),
    (lambda n, d: d.replace(b'format="1"', b'format="9"') if n == "manifest.xml" else d, "format"),
    (lambda n, d: d.replace(b'format="1"', b'format="9"') if n == "manifest.xml" else d,
     "a format this version of Spoolwarden does not know"),
])
def test_a_changed_zip_is_refused(kit, tmp_path, change, why):
    bad = tmp_path / "bad.zip"
    _rewrite(backup.create(), bad, change)
    with pytest.raises(backup.BackupError, match=why):
        backup.verify(bad)


def test_an_entry_the_manifest_does_not_list_is_refused(kit, tmp_path):
    bad = tmp_path / "bad.zip"
    _rewrite(backup.create(), bad, lambda n, d: d)
    with zipfile.ZipFile(bad, "a") as zf:
        zf.writestr("files/etc/filament-kit/extra", b"x")
    with pytest.raises(backup.BackupError, match="not listed"):
        backup.verify(bad)


def test_inventory_manifest_without_a_storage_format_is_refused(kit, tmp_path):
    archive = backup.create()
    legacy = tmp_path / "legacy-storage.zip"
    with zipfile.ZipFile(archive) as zf:
        assert b'storage="spoolwarden-sqlite-v1"' in zf.read("manifest.xml")
    _rewrite(archive, legacy, lambda n, d: d.replace(b' storage="spoolwarden-sqlite-v1"', b"")
             if n == "manifest.xml" else d)
    with pytest.raises(backup.BackupError, match="inventory database format"):
        backup.verify(legacy)


def test_a_backup_under_the_new_name_is_read_and_listed(kit, tmp_path):
    z = backup.create(now=1762700000.0)
    new = tmp_path / z.name.replace("filament-kit-backup", "spoolwarden-backup")
    _rewrite(z, new, lambda n, d: re.sub(rb"<(/?)filament-kit-backup", rb"<\1spoolwarden-backup", d)
             if n == "manifest.xml" else d)
    assert backup.verify(z).kit == backup.verify(new).kit == __version__     # old root tag and new root tag
    assert backup.NAME.fullmatch(z.name) and backup.NAME.fullmatch(new.name)
    assert not backup.NAME.fullmatch(new.name.replace("spoolwarden", "other"))
    assert b"<filament-kit-backup" in zipfile.ZipFile(z).read("manifest.xml")      # what the kit writes is unchanged
    assert b"<spoolwarden-backup" in zipfile.ZipFile(new).read("manifest.xml")


def test_not_a_zip(kit, tmp_path):
    (tmp_path / "x.zip").write_bytes(b"nope")
    with pytest.raises(backup.BackupError, match="not a zip"):
        backup.verify(tmp_path / "x.zip")


def test_a_setuid_bit_never_comes_back(kit, tmp_path):
    bad = tmp_path / "bad.zip"
    seen = []

    def setuid(name, data):
        if name != "manifest.xml":
            return data
        text = data.decode("utf-8")
        seen.append(len(re.findall(r'mode="\d{4}"', text)))
        return re.sub(r'mode="\d{4}"', 'mode="6755"', text).encode("utf-8")
    _rewrite(backup.create(), bad, setuid)
    assert seen[0] > 2                                       # files and folders both had a mode to rewrite
    m = backup.verify(bad)
    assert m.items and all(i.mode & 0o4000 == 0 for i in m.items)
    assert {i.mode for i in m.items if i.kind == "file"} == {0o755}            # setuid and setgid both gone
    assert {i.mode for i in m.items if i.kind != "file"} == {0o2755}           # a folder keeps setgid only
    assert backup._mode("4755", "file") == 0o755 and backup._mode("2750", "dir") == 0o2750


# ---------------------------------------------------------------- restore

def _wipe_and_change(kit) -> None:
    """What a different, newer state looks like: a fresh install's few files."""
    import shutil
    shutil.rmtree(kit / "state")
    (kit / "state").mkdir()
    (kit / "state" / "devices.json").write_text("[]\n")
    shutil.rmtree(kit / "state-web")
    (kit / "etc" / "config.json").write_text('{"modules": {"server": true}}\n')
    db = sqlite3.connect(kit / "native" / "inventory.db")
    db.execute("delete from spool")
    db.commit()
    db.close()


def test_restore_brings_every_file_and_the_database_back(kit, capsys):
    z = backup.create()
    _wipe_and_change(kit)
    run = Runner()
    assert backup.restore(z, yes=True, run=run) == 0
    assert (kit / "state" / "devices.json").read_text() == '[{"id": "d1"}]\n'
    assert (kit / "state" / "profiles" / "builds" / "b2.json").read_text() == "kept\n"
    assert (kit / "state-web" / "oauth.json").exists() and (kit / "etc-station" / "server.json").exists()
    assert json.loads((kit / "etc" / "config.json").read_text())["modules"]["printers"] is True
    assert _spools(kit) == [(1, "E2E PLA")]
    assert run.cmds == [[backup.WRAPPER, "modules", "apply", "--no-pair"], backup.restore_flow.HUB_READY,
                        [backup.WRAPPER, "status"]]
    assert not list(kit.glob("*" + backup.OLD)) and not list(kit.glob("*" + backup.NEW))
    out = capsys.readouterr().out
    assert "Restored. The Hub is back." in out and "certificate" not in out
    assert "files and the native inventory database. Features: " in out         # the summary of the design, command line, the Hub page's words
    assert " by Spoolwarden " in out and " by filament-kit" not in out and "a kit" not in out
    assert "This replaces the spools, settings, printers and pairings on this Hub." in out
    assert "The Hub restarts, and afterwards the setup code is the one from the backup." in out
    # what was here first is kept, as a zip a restore takes too
    kept = [p for p in (kit / "backups").iterdir() if p.name.startswith(backup.PRE_RESTORE)]
    assert len(kept) == 1 and backup.verify(kept[0])


def test_the_backup_holds_storage_xml_and_a_restore_puts_it_back(kit):
    from spoolwarden import storage
    storage.migrate_at_start()
    assert (kit / "state" / "storage.xml").exists() and not (kit / "etc" / "storage.xml").exists()
    saved = (kit / "state" / "storage.xml").read_bytes()
    z = backup.create()
    with zipfile.ZipFile(z) as zf:
        assert "files/var/lib/filament-kit/storage.xml" in zf.namelist()
    _wipe_and_change(kit)
    assert backup.restore(z, yes=True, run=Runner()) == 0
    assert (kit / "state" / "storage.xml").read_bytes() == saved


def test_a_restore_of_a_backup_without_storage_xml_migrates_from_the_restored_config_at_the_first_start(kit):
    from spoolwarden import storage
    cfg = config.load()
    cfg["placement"] = {"box_count": 5}
    config.save(cfg)
    z = backup.create()                                    # an older kit's backup: no storage.xml in it
    with zipfile.ZipFile(z) as zf:
        assert "files/var/lib/filament-kit/storage.xml" not in zf.namelist()
    storage.migrate_at_start()                             # a later state has the file ...
    assert (kit / "state" / "storage.xml").exists()
    assert backup.restore(z, yes=True, run=Runner()) == 0
    assert not (kit / "state" / "storage.xml").exists()    # ... the restore puts back what the backup had
    storage.migrate_at_start()
    assert [x.count for x in storage.current().locations if x.type == "containers"] == [5]
    assert (kit / "state" / "storage.xml").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_restore_puts_the_modes_back(kit):
    os.chmod(kit / "etc" / "key.pem", 0o640)
    os.chmod(kit / "state", 0o2750)
    z = backup.create()
    os.chmod(kit / "etc" / "key.pem", 0o666)
    assert backup.restore(z, yes=True, run=Runner()) == 0
    assert (os.stat(kit / "etc" / "key.pem").st_mode & 0o7777) == 0o640
    assert (os.stat(kit / "state").st_mode & 0o7777) == 0o2750


def test_a_backup_from_another_host_makes_a_new_certificate(kit, monkeypatch, capsys):
    z = backup.create()
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "newbox")
    assert backup.restore(z, yes=True, run=Runner()) == 0
    assert not (kit / "etc" / "cert.pem").exists() and not (kit / "etc" / "key.pem").exists()
    out = capsys.readouterr().out
    assert "the Hub gets a new certificate. Pair the phones and Slicer Sync again (Devices on the Hub page)" in out


def _verify_mod():
    import importlib
    try:
        return importlib.import_module("spoolwarden.backup.verifier")
    except ModuleNotFoundError:
        return importlib.import_module("spoolwarden.backup.verify")


def test_a_newer_kits_backup_is_refused_with_what_to_install(kit, monkeypatch, capsys):
    z = backup.create()
    for mod in (backup.archive, _verify_mod()):
        monkeypatch.setattr(mod, "__version__", "0.0.1")
    run = Runner()
    assert backup.restore(z, yes=True, run=run) == 1
    out = capsys.readouterr().out
    assert "this backup was made by Spoolwarden " in out and "made by filament-kit" not in out
    how = "it was never published" if release.unpublished(__version__) else f"--version {__version__}"
    assert f"install {__version__} first" in out and how in out and "Nothing was changed" in out
    assert run.cmds == []


def test_an_older_kits_backup_is_restored(kit, tmp_path):
    older = tmp_path / "older.zip"
    _rewrite(backup.create(), older, lambda n, d: d.replace(f'kit="{__version__}"'.encode(), b'kit="0.1.0"')
             if n == "manifest.xml" else d)
    assert backup.verify(older).kit == "0.1.0"
    assert backup.restore(older, yes=True, run=Runner()) == 0


def test_at_a_terminal_it_takes_the_typed_word(kit, capsys):
    z = backup.create()
    _wipe_and_change(kit)
    run = Runner()
    assert backup.restore(z, ask=lambda q: "yes", run=run) == 5          # only the word goes on
    assert run.cmds == [] and (kit / "state" / "devices.json").read_text() == "[]\n"
    assert "Nothing changed." in capsys.readouterr().out
    assert backup.restore(z, ask=lambda q: " RESTORE ", run=run) == 0    # without case and surrounding spaces


def test_no_terminal_and_no_yes_changes_nothing(kit):
    z = backup.create()

    def eof(q):
        raise EOFError
    run = Runner()
    assert backup.restore(z, ask=eof, run=run) == 5 and run.cmds == []        # the end of input is a no


def test_a_damaged_zip_changes_nothing(kit, tmp_path, capsys):
    bad = tmp_path / "bad.zip"
    _rewrite(backup.create(), bad, lambda n, d: d + b"x" if n.endswith("config.json") else d)
    _wipe_and_change(kit)
    run = Runner()
    assert backup.restore(bad, yes=True, run=run) == 1
    assert run.cmds == [] and (kit / "state" / "devices.json").read_text() == "[]\n"
    assert not (kit / "backups").exists() or not [p for p in (kit / "backups").iterdir() if p.name.startswith("pre")]


@pytest.mark.parametrize("error", [OSError(28, "No space left on device"), zlib.error("bad data"), EOFError("cut")])
def test_a_failure_halfway_puts_everything_back(kit, monkeypatch, capsys, error):
    z = backup.create()
    _wipe_and_change(kit)
    real = backup._extract

    def extract(zf, items, target, folder=None):
        if items and items[0].root == "var/lib/filament-kit-web":
            raise error
        return real(zf, items, target, folder)
    monkeypatch.setattr(backup.restore_flow, "_extract", extract)
    assert backup.restore(z, yes=True, run=Runner()) == 1
    assert (kit / "state" / "devices.json").read_text() == "[]\n"                  # swapped back
    assert "running again" in capsys.readouterr().out                               # and the kit started again
    assert json.loads((kit / "etc" / "config.json").read_text())["modules"] == {"server": True}
    assert _spools(kit) == []
    assert not list(kit.glob("*" + backup.OLD))


# ---------------------------------------------------------------- the test-only fault `restore_after_swap`

def _fault_file(kit, text="restore_after_swap\n", mode=0o600):
    path = kit / "etc" / backup.restore_flow.FAULT_FILE
    path.write_text(text)
    path.chmod(mode)
    return path


@pytest.fixture
def fault_owner(monkeypatch):
    """The test user stands in for root as the owner the arming file must have."""
    monkeypatch.setattr(backup.restore_flow, "_FAULT_OWNER", os.getuid() if hasattr(os, "getuid") else 0)


def test_the_fault_is_off_without_the_variable_or_the_file(kit, monkeypatch):
    monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT", raising=False)
    assert backup.restore_flow.test_fault() is None


def test_the_fault_is_armed_by_the_environment(kit, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_TEST_FAULT", "restore_after_swap")
    assert backup.restore_flow.test_fault() == "restore_after_swap"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and owners")
def test_the_fault_is_armed_by_a_root_owned_file(kit, monkeypatch, fault_owner):
    monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT", raising=False)
    _fault_file(kit)
    assert backup.restore_flow.test_fault() == "restore_after_swap"
    _fault_file(kit, mode=0o644)                       # readable by others is fine, writable is not
    assert backup.restore_flow.test_fault() == "restore_after_swap"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and owners")
@pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
def test_a_fault_file_that_others_can_write_is_ignored(kit, monkeypatch, fault_owner, caplog, mode):
    monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT", raising=False)
    _fault_file(kit, mode=mode)
    assert backup.restore_flow.test_fault() is None
    assert "ignored" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and owners")
def test_a_fault_file_with_another_owner_is_ignored(kit, monkeypatch, caplog):
    monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT", raising=False)
    monkeypatch.setattr(backup.restore_flow, "_FAULT_OWNER", os.getuid() + 1)      # not the file's owner
    _fault_file(kit)
    assert backup.restore_flow.test_fault() is None
    assert "ignored" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and owners")
def test_any_other_fault_value_is_ignored(kit, monkeypatch, fault_owner):
    for value in ("restore_before_swap", "1", "", "restore_after_swap_and_more"):
        monkeypatch.setenv("SPOOLWARDEN_TEST_FAULT", value)
        assert backup.restore_flow.test_fault() is None
    monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT")
    _fault_file(kit, text="something else\n")
    assert backup.restore_flow.test_fault() is None


@pytest.mark.parametrize("how", ["env", "file"])
def test_an_armed_fault_fails_the_restore_after_the_swap_and_the_swap_back_keeps_the_old_data(
        kit, monkeypatch, capsys, how, fault_owner):
    if how == "file" and sys.platform == "win32":
        pytest.skip("POSIX modes and owners")
    z = backup.create()
    _wipe_and_change(kit)
    if how == "env":
        monkeypatch.setenv("SPOOLWARDEN_TEST_FAULT", "restore_after_swap")
    else:
        monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT", raising=False)
        _fault_file(kit)
    assert backup.restore(z, yes=True, run=Runner()) == 1
    out = capsys.readouterr().out
    assert out.count("restore_after_swap is armed") == 1 and "injected test fault: restore_after_swap" in out
    assert out.index("is armed") < out.index("injected test fault")                  # the warning comes first
    assert (kit / "state" / "devices.json").read_text() == "[]\n"                    # swapped back: the old data stays
    assert _spools(kit) == []
    assert not list(kit.glob("*" + backup.OLD)) and "running again" in out


def _leftovers(place) -> list:
    """The restore's own siblings still lying in `place`."""
    return [*place.glob("*" + backup.OLD), *place.glob("*" + backup.NEW)]


def _new_place(kit, monkeypatch, present) -> dict:
    """The folders pointed at a place where only the folders named in `present` exist: name -> folder."""
    place = kit / "new-machine"
    place.mkdir(mode=0o755)
    (place / "native").mkdir(mode=0o755)        # the service's StateDirectory, not a folder the restore puts in place
    for env, leaf in (("ETC", "etc"), ("STATE", "state"), ("OPT", "opt"), ("WEB_STATE", "state-web"),
                      ("NATIVE_INVENTORY_DB", "native/inventory.db")):
        monkeypatch.setenv("SPOOLWARDEN_" + env, str(place / leaf))
    for name in present:
        (place / name).mkdir(mode=0o755)
    return {name: place / name for name in ("etc", "state", "state-web", "etc-station")}


@pytest.mark.parametrize("present", [(), ("etc",), ("state", "state-web")], ids=["none", "settings", "states"])
def test_a_restore_makes_the_folders_that_are_not_there(kit, monkeypatch, capsys, present):
    monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT", raising=False)
    z = backup.create()
    folders = _new_place(kit, monkeypatch, present)
    assert backup.restore(z, yes=True, run=Runner()) == 0, capsys.readouterr().out
    assert (folders["etc"] / "cert.pem").read_text() == "CERT\n"
    assert (folders["state"] / "devices.json").read_text() == '[{"id": "d1"}]\n'
    assert not _leftovers(folders["etc"].parent)


@pytest.mark.parametrize("present", [(), ("etc",), ("state", "state-web")], ids=["none", "settings", "states"])
def test_a_failed_restore_takes_away_the_folders_it_made(kit, monkeypatch, capsys, present):
    z = backup.create()
    folders = _new_place(kit, monkeypatch, present)
    monkeypatch.setenv("SPOOLWARDEN_TEST_FAULT", "restore_after_swap")
    assert backup.restore(z, yes=True, run=Runner()) == 1
    out = capsys.readouterr().out
    assert "injected test fault" in out and "what was here is back in place" in out and "incomplete" not in out
    assert {name for name, folder in folders.items() if folder.exists()} == set(present)
    assert not _leftovers(folders["etc"].parent)


KIT = hostlayout.HUB_USER      # the name of the Hub's own folders and group


def _empty_root(kit, monkeypatch):
    """A machine whose root has /etc and /var/lib and no folder of the program in them."""
    root = kit / "empty-root"    # stands in for /
    (root / "etc").mkdir(parents=True)
    (root / "var" / "lib").mkdir(parents=True)
    for env, leaf in (("ETC", f"etc/{KIT}"), ("STATE", f"var/lib/{KIT}"),
                      ("WEB_STATE", f"var/lib/{KIT}-web"),
                      ("NATIVE_INVENTORY_DB", "var/lib/spoolwarden-inventory/inventory.db")):
        monkeypatch.setenv("SPOOLWARDEN_" + env, str(root / leaf))
    return root


class UserRunner(Runner):
    """A Runner whose machine has the inventory user only after `useradd` ran; `lookup` stands in for the name lookup."""

    def lookup(self, owner, group):
        assert (owner, group) == ("spoolwarden-inventory", "spoolwarden-inventory")
        return (os.getuid(), os.getgid()) if any(c[0] == "useradd" for c in self.cmds) else None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and owners")
def test_a_restore_from_an_empty_root_makes_every_folder_it_writes_into(kit, monkeypatch, capsys):
    monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT", raising=False)
    z = backup.create()
    root, run = _empty_root(kit, monkeypatch), UserRunner()
    monkeypatch.setattr(backup.restore_flow, "_ids", run.lookup, raising=False)
    assert backup.restore(z, yes=True, run=run) == 0, capsys.readouterr().out
    made = root / "var" / "lib" / "spoolwarden-inventory"    # the folder no archive root holds
    assert (made / "inventory.db").is_file() and stat.S_IMODE(made.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "etc" / KIT).stat().st_mode) == 0o2750
    assert [c[-1] for c in run.cmds if c[0] == "useradd"] == ["spoolwarden-inventory"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and owners")
def test_a_failed_restore_takes_away_the_inventory_folder_it_made(kit, monkeypatch, capsys):
    monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT", raising=False)
    z = backup.create()
    root, run = _empty_root(kit, monkeypatch), UserRunner()
    monkeypatch.setattr(backup.restore_flow, "_ids", run.lookup, raising=False)

    def refuse():
        raise ValueError("no generation")

    monkeypatch.setattr(backup.restore_flow.bio, "rotate_restored_inventory", refuse)
    assert backup.restore(z, yes=True, run=run) == 1
    out = capsys.readouterr().out
    assert "could not rotate" in out and "incomplete" not in out
    assert not (root / "var" / "lib" / "spoolwarden-inventory").exists()
    assert not (root / "etc" / KIT).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and owners")
def test_a_file_of_the_owners_own_comes_back_readable_by_the_service(kit, monkeypatch, capsys):
    monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT", raising=False)
    orders = kit / "etc" / "orders.csv"    # the order history the service reads
    orders.write_text("date,item\n")
    orders.chmod(0o640)
    z = backup.create()
    orders.unlink()
    assert backup.restore(z, yes=True, run=Runner()) == 0, capsys.readouterr().out
    assert stat.S_IMODE(orders.stat().st_mode) == 0o640


@pytest.mark.parametrize("path, group, mode, expect", [
    ("orders.csv", "root", 0o600, ("root", KIT, 0o640)),    # whatever the zip says
    ("notes.txt", KIT, 0o4777, ("root", "root", 0o600)),    # a zip opens no other file to the Hub
    ("inventory-api-clients.xml", "root", 0o600, ("root", "root", 0o644)),    # the program's own: the table says
])
def test_what_a_home_restore_gives_a_file_of_the_settings_folder(path, group, mode, expect):
    item = backup.verifier.Item(f"etc/{KIT}", path, "file", mode, "root", group)
    assert backup.policy._policy(item) == expect


def test_an_unarmed_restore_is_not_touched_by_the_fault_code(kit, monkeypatch, capsys):
    monkeypatch.delenv("SPOOLWARDEN_TEST_FAULT", raising=False)
    z = backup.create()
    _wipe_and_change(kit)
    assert backup.restore(z, yes=True, run=Runner()) == 0
    assert "test fault" not in capsys.readouterr().out


def test_a_native_archive_without_a_meta_file_sets_this_hubs_meta_aside(kit, tmp_path, capsys):
    z = backup.create()
    old_style = tmp_path / "old-style.zip"
    _rewrite(z, old_style, lambda name, data: None if name == "inventory/meta.db" else (
        re.sub(rb"<inventory-meta[^>]*/>", b"", data) if name == "manifest.xml" else data))
    meta = kit / "native" / "inventory-meta.db"
    with closing(sqlite3.connect(meta)) as db:
        db.execute("create table current_marker (a)")
        db.commit()
    assert backup.restore(old_style, yes=True, run=Runner()) == 0
    assert not meta.exists()                                       # a fresh one is made when the store starts
    assert not list(meta.parent.glob(meta.name + "*" + backup.OLD)) and _spools(kit) == [(1, "E2E PLA")]


def test_the_test_fault_file_is_in_no_backup_and_no_restore(kit, monkeypatch):
    path = kit / "etc" / backup.restore_flow.FAULT_FILE
    path.write_text("restore_after_swap\n")
    names = zipfile.ZipFile(backup.create()).namelist()
    assert not [n for n in names if n.endswith("test-fault")]
    assert backup.policy._excluded("etc/filament-kit", "test-fault")      # the restore leaves excluded names out too


def test_a_failed_apply_keeps_the_data_and_says_how_to_finish(kit, capsys):
    z = backup.create()
    _wipe_and_change(kit)
    assert backup.restore(z, yes=True, run=Runner(rc=1)) == 1
    assert (kit / "state" / "devices.json").read_text() == '[{"id": "d1"}]\n'
    out = capsys.readouterr().out
    assert "sudo spoolwarden features apply" in out and "the earlier" in out
    assert "setting up the features failed" in out and "modules" not in out      # the person's word is features (E1)


def test_a_restore_that_works_says_features_not_modules(kit, capsys):
    z = backup.create()
    _wipe_and_change(kit)
    assert backup.restore(z, yes=True, run=Runner()) == 0
    out = capsys.readouterr().out
    assert "The data is back. Setting up the features it names" in out and "modules" not in out


# ---------------------------------------------------------------- the nightly tar.gz as the same zip

@pytest.mark.parametrize("nightly", [False, True])
def test_native_inventory_round_trip(kit, monkeypatch, nightly):
    from contextlib import closing
    from spoolwarden.inventory_backends import NATIVE_URL
    from spoolwarden.inventory_database import import_inventory

    db_path = kit / "inventory" / "inventory.db"
    db_path.parent.mkdir()
    monkeypatch.setenv("FK_NATIVE_INVENTORY_DB", str(db_path))
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL)
    config.save(cfg)
    with pytest.raises(backup.BackupError, match="native inventory database"):
        backup.create()
    with closing(sqlite3.connect(db_path)) as db:
        import_inventory(db, vendors=[{"id": 1, "name": "PLA vendor"}], filaments=[], spools=[])
    if nightly:
        scratch = kit / "scratch"
        scratch.mkdir()
        tar = kit / "2026-11-09.tar.gz"
        tar.touch(mode=0o600)
        backup.archive.nightly_tar(tar, scratch)
        z = kit / "from-nightly.zip"
        with z.open("wb") as out:
            backup.from_daily(tar, out)
    else:
        z = backup.create()
    summary = backup.verify(z).summary()
    assert summary["native_inventory"] and not summary["spoolman"]
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("DELETE FROM vendor")
        db.commit()
    if not nightly:
        journal = db_path.with_suffix(".db-journal")
        journal.touch()
        installed = kit / "etc" / "cert.pem"
        installed.write_text("current certificate")
        assert backup.restore(z, yes=True, run=Runner()) == 1
        assert installed.read_text() == "current certificate"
        assert journal.exists()
        journal.unlink()
    assert backup.restore(z, yes=True, run=Runner()) == 0
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT payload FROM vendor").fetchone() == ('{"name":"PLA vendor"}',)
    assert _spools(kit) == [(1, "E2E PLA")]


def test_restore_rolls_back_legacy_archive_missing_selected_native_database(kit, monkeypatch):
    original = config.load()
    config.save({**original, "inventory_backend": "native"})
    with monkeypatch.context() as saved:
        saved.setattr(backup.archive, "_spoolman_copy", lambda writer, path: None)
        archive = backup.create()
    config.save(original)
    assert backup.restore(archive, yes=True, run=Runner()) == 1
    assert config.load().get("inventory_backend") == original.get("inventory_backend")
    assert _spools(kit) == [(1, "E2E PLA")]


@pytest.mark.parametrize("existing", [True, False])
def test_restore_with_failed_inventory_generation_rolls_back(kit, monkeypatch, existing):
    from spoolwarden import inventory_identity
    archive = backup.create()
    db = kit / "native" / "inventory.db"
    if existing:
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE filament SET payload=json_set(payload, '$.name', 'Current material')")
        conn.close()
    else:
        db.unlink()
    before = inventory_identity.authority_id(config.load())

    def fail(_cfg):
        raise ValueError("invalid generation")
    monkeypatch.setattr(inventory_identity, "rotate", fail)
    assert backup.restore(archive, yes=True, run=Runner()) == 1
    assert inventory_identity.authority_id(config.load()) == before
    assert db.exists() is existing
    if existing:
        assert _spools(kit) == [(1, "Current material")]


def test_restore_keeps_old_rule_receipts_in_archive_and_starts_at_current_head(kit):
    from spoolwarden.rule_journal import FILE, RuleJournal

    journal = kit / "state" / FILE
    journal.write_text(json.dumps({"version": 1, "cursor": 1, "pending": [
        {"status": "pending", "rule": "old", "event_id": 1, "action": "print.notify", "arguments": []}
    ]}))
    z = backup.create()
    with zipfile.ZipFile(z) as archive:
        assert archive.read("files/var/lib/filament-kit/" + FILE) == journal.read_bytes()
    assert backup.restore(z, yes=True, run=Runner()) == 0
    assert not journal.exists()
    from spoolwarden import events
    assert RuleJournal().overview() == {"available": True, "cursor": events.last_id(), "pending": []}


def test_a_nightly_backup_becomes_the_same_zip(kit, tmp_path):
    tgz = tmp_path / "2026-11-09.tar.gz"
    old = tmp_path / "old-inventory.db"
    with closing(sqlite3.connect(old)) as db:
        db.execute("create table spool (id integer, name text)")
        db.commit()
    with tarfile.open(tgz, "w:gz") as tf:
        tf.add(old, arcname="./spoolman.db")
        tf.add(kit / "etc", arcname="etc/filament-kit")
        tf.add(kit / "state", arcname="var/lib/filament-kit")
    out = tmp_path / "out.zip"
    with open(out, "wb") as fh:
        backup.from_daily(tgz, fh)
    m = backup.verify(out)
    assert m.spoolman is not None and m.modules == ["printers", "server"] and "daily" in m.source
    with zipfile.ZipFile(out) as zf:
        assert "files/var/lib/filament-kit/profiles/live/system/huge.json" not in zf.namelist()


def _daily(tmp_path, members, name="2026-11-09.tar.gz"):
    tgz = tmp_path / name
    with tarfile.open(tgz, "w:gz") as tf:
        for n, data in members:
            if isinstance(data, tarfile.TarInfo):
                data.name, data.mtime = n, 1762700000
                tf.addfile(data)
            else:
                ti = tarfile.TarInfo(n)
                ti.size, ti.mtime = len(data), 1762700000
                tf.addfile(ti, io.BytesIO(data))
    return tgz


def test_a_hostile_nightly_tar_adds_only_what_belongs(kit, tmp_path):
    link = tarfile.TarInfo("x")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    dev = tarfile.TarInfo("x")
    dev.type = tarfile.CHRTYPE
    root = "var/lib/filament-kit"
    tgz = _daily(tmp_path, [
        (f"{root}/devices.json", b"[]"),
        (f"{root}/../escape.txt", b"no"),
        (f"{root}/a/../../escape2.txt", b"no"),
        (f"{root}//double.txt", b"no"),
        (f"{root}/link", link),
        (f"{root}/node", dev),
        (f"{root}/profiles/live/system/huge.json", b"excluded"),
        ("elsewhere/other.txt", b"no"),
        ("etc/filament-kit/config.json", b"{ not json"),
    ])
    out = tmp_path / "out.zip"
    with open(out, "wb") as fh:
        backup.from_daily(tgz, fh)
    with zipfile.ZipFile(out) as zf:
        names = [n for n in zf.namelist() if n.startswith("files/")]
    joined = " ".join(names)
    for gone in ("escape", "double", "link", "node", "huge.json", "other.txt"):
        assert gone not in joined, gone
    assert f"files/{root}/devices.json" in names and "files/etc/filament-kit/config.json" in names
    m = backup.verify(out)
    assert m.modules == []                                   # a config.json that is not JSON names no modules


def test_a_nightly_config_json_that_is_not_an_object_names_no_modules(kit, tmp_path):
    tgz = _daily(tmp_path, [("etc/filament-kit/config.json", b"[1, 2]")])
    out = tmp_path / "out.zip"
    with open(out, "wb") as fh:
        backup.from_daily(tgz, fh)
    assert backup.verify(out).modules == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
def test_a_linked_backup_name_is_not_listed_or_opened(kit, tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir(exist_ok=True)
    real = _daily(tmp_path, [("etc/filament-kit/config.json", b"{}")], name="2026-11-08.tar.gz")
    (folder / "2026-11-09.tar.gz").symlink_to(real)
    assert [e.name for e in backup.listing()] == []
    with pytest.raises(backup.BackupError, match="no such backup"):
        backup.open_for_download("2026-11-09.tar.gz")


def test_listing_names_each_kind(kit, tmp_path):
    z = backup.create()
    (kit / "backups" / "2026-11-08.tar.gz").write_bytes(b"x")
    (kit / "backups" / "notes.txt").write_text("x")
    (kit / "backups" / ".restore-1.zip").write_bytes(b"x")
    rows = {e.name: e for e in backup.listing()}
    assert set(rows) == {z.name, "2026-11-08.tar.gz"}
    assert rows["2026-11-08.tar.gz"].kind == "daily" and rows["2026-11-08.tar.gz"].download.endswith(".zip")
    assert rows[z.name].kind == "made"


# ---------------------------------------------------------------- the commands and the scripts

def test_the_commands_need_root(kit, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: False)
    assert cli.main(["backup", "create"]) == 3 and cli.main(["restore", "x.zip"]) == 3
    assert "sudo spoolwarden" in capsys.readouterr().err


def test_backup_create_and_restore_through_the_cli(kit, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    for mod in (backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "default_run", Runner())
    assert cli.main(["backup", "create", "--out", str(kit / "elsewhere")]) == 0
    z = next((kit / "elsewhere").glob("*.zip"))
    assert cli.main(["backup", "list"]) == 0
    assert cli.main(["restore", "--yes", str(z)]) == 0
    assert cli.main(["restore", "--yes", str(kit / "missing.zip")]) == 1


def test_restore_piped_without_yes_is_refused_with_exit_2_and_changes_nothing(kit, monkeypatch, capsys):
    """/ AUT-9: the typed word cannot be asked, so nothing is read, printed on standard output or changed."""
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    z = backup.create()
    run = Runner()
    for mod in (backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "default_run", run)
    monkeypatch.setattr(cli.output, "terminal", lambda: False)
    capsys.readouterr()
    assert cli.main(["restore", str(z)]) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("Error: ") and "\nFix: run it again with --yes" in err
    assert err.rstrip().endswith("--yes") and run.cmds == []
    assert cli.main(["restore", "-y", str(z)]) == 0 and run.cmds


def test_restore_at_a_terminal_goes_on_only_for_its_word_and_otherwise_exits_5(kit, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    z = backup.create()
    run = Runner()
    for mod in (backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "default_run", run)
    monkeypatch.setattr(cli.output, "terminal", lambda: True)
    answers = iter(["yes", "RESTORE"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert cli.main(["restore", str(z)]) == 5 and run.cmds == []
    assert "Nothing changed." in capsys.readouterr().out
    assert cli.main(["restore", str(z)]) == 0 and run.cmds


def _uploaded(kit):
    z = backup.create(kit / "elsewhere")
    backup.uploaded().parent.mkdir(parents=True, exist_ok=True)
    backup.uploaded().write_bytes(z.read_bytes())
    return z


def test_the_page_upload_is_pinned_confirmed_and_restored(kit, monkeypatch):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    for mod in (backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "default_run", Runner())
    z = _uploaded(kit)
    m, sha = backup.pin_upload()
    assert sha == hashlib.sha256(z.read_bytes()).hexdigest() and m.files
    assert backup.uploaded().exists() and backup.pending().read_bytes() == z.read_bytes()   # root leaves the server's copy
    backup.confirm_pending(sha)
    assert cli.main(["restore", "--uploaded", "--yes"]) == 0
    assert not backup.pending().exists() and not list((kit / "backups").glob(".restore-*"))


def test_a_pinned_upload_swapped_after_the_owner_saw_it_is_not_restored(kit, monkeypatch):
    """Audit v0.5.0 finding 1: what the root job restores is exactly what the owner was shown."""
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    _uploaded(kit)
    _, sha = backup.pin_upload()
    other = b"PK not the zip the owner was shown"
    backup.pending().write_bytes(other)                         # swapped (only root could, but the hash still says)
    with pytest.raises(backup.BackupError, match="not the one that was checked"):
        backup.confirm_pending(sha)
    _uploaded(kit)
    _, sha = backup.pin_upload()
    backup.confirm_pending(sha)
    backup.pending().write_bytes(other)                         # after the confirmation, before the job
    assert cli.main(["restore", "--uploaded", "--yes"]) == 1 and not backup.pending().exists()


def test_without_a_confirmation_the_job_restores_nothing(kit, monkeypatch):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    _uploaded(kit)
    backup.pin_upload()
    assert cli.main(["restore", "--uploaded", "--yes"]) == 1
    with pytest.raises(backup.BackupError, match="upload and check"):
        backup.confirm_pending("not a hash")


def test_the_upload_refusals_name_the_hub_page(kit, monkeypatch):
    with pytest.raises(backup.BackupError, match="no backup was uploaded on the Hub page"):
        backup.pin_upload()
    with pytest.raises(backup.BackupError, match="upload it on the Hub page again"):
        backup.take_upload()


def test_a_backup_larger_than_the_limit_names_spoolwarden(kit, monkeypatch):
    z = backup.create()
    for mod in (backup.policy, _verify_mod()):
        monkeypatch.setattr(mod, "MAX_TOTAL", 1)
    monkeypatch.setattr(_verify_mod(), "_free_bytes", lambda: 0)      # and no room for more
    with pytest.raises(backup.BackupError, match="larger than Spoolwarden restores"):
        backup.verify(z)


def test_a_stopped_restore_with_a_failed_apply_says_how_to_start_again(kit, monkeypatch, capsys):
    z = backup.create()
    _wipe_and_change(kit)

    def extract(zf, items, target, folder=None):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(backup.restore_flow, "_extract", extract)
    assert backup.restore(z, yes=True, run=Runner(rc=1)) == 1
    out = capsys.readouterr().out
    assert "Start Spoolwarden again with: sudo spoolwarden features apply" in out and "the kit" not in out


def _item(root, path, kind="file", mode=0o644, owner="filament-kit", group="filament-kit"):
    return backup.Item(root=root, path=path, kind=kind, mode=mode, owner=owner, group=group)


def test_owners_and_modes_never_come_from_the_zip():
    """Audit v0.5.0 finding 1: a zip naming the service user as owner of root's secrets gets root's fixed set."""
    E = "etc/filament-kit"
    assert backup._policy(_item(E, "setup_code.plain")) == ("root", "root", 0o600)
    assert backup._policy(_item(E, "trusted.xml", mode=0o666)) == ("root", "root", 0o600)
    assert backup._policy(_item(E, "config.json", mode=0o666)) == ("root", "filament-kit", 0o640)
    assert backup._policy(_item(E, "web_passphrase", owner="nobody")) == ("root", "filament-kit", 0o640)
    assert backup._policy(_item(E, "cert.pem", mode=0o600)) == ("root", "root", 0o644)
    assert backup._policy(_item(E, "sub/config.json")) == ("root", "root", 0o600)          # only the top-level name
    assert backup._policy(_item(E, "sub", kind="dir", mode=0o777)) == ("root", "root", 0o700)
    assert backup._policy(_item("etc/filament-kit-station", "pairing/token")) == ("root", "root", 0o600)
    assert backup._policy(_item(E, "", kind="root", mode=0o777), (0, 0, 0o40755)) == ("0", "0", 0o755)
    assert backup._policy(_item("var/lib/filament-kit", "printers.xml", owner="root", mode=0o640)) == \
        ("filament-kit", "filament-kit", 0o640)
    assert backup._policy(_item("var/lib/filament-kit-web", "x", owner="root")) == \
        ("filament-kit-web", "filament-kit-web", 0o644)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_a_restore_gives_root_files_their_fixed_modes_whatever_the_zip_says(kit, monkeypatch):
    for mod in (backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "default_run", Runner())
    (config.paths().etc / "setup_code.plain").write_text("1234-5678\n")
    z = backup.create(kit / "elsewhere")
    with zipfile.ZipFile(z) as zf:                              # the zip claims a world-readable setup code
        data = {n: zf.read(n) for n in zf.namelist()}
    data["manifest.xml"], n = re.subn(rb'(path="setup_code\.plain"[^>]*?mode=")\d+"', rb'\g<1>0666"',
                                      data["manifest.xml"])
    assert n == 1
    bad = kit / "bad.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        for n, d in data.items():
            zf.writestr(n, d)
    assert backup.restore(bad, yes=True) == 0
    assert stat.S_IMODE(os.stat(config.paths().etc / "setup_code.plain").st_mode) == 0o600


def test_keep_days(kit):
    assert backup.keep_days({}) == 14 and backup.keep_days({"backup": {"keep_days": 30}}) == 30
    for bad in (0, 366, "7", True, None):
        assert backup.keep_days({"backup": {"keep_days": bad}}) == 14


def test_the_helper_knows_the_jobs_and_the_restore_needs_the_word(kit):
    assert setup_helper.JOBS["backup"] == ("backup", "create")
    assert setup_helper.JOBS["restore"] == ("restore", "--uploaded", "--yes")
    with pytest.raises(setup_helper.Refused, match="type restore"):
        ops_system._job({"name": "restore", "confirm": "yes"})
    with pytest.raises(setup_helper.Refused, match="upload and check the backup"):
        ops_system._job({"name": "restore", "confirm": "restore"})
    with pytest.raises(setup_helper.Refused, match="upload the backup zip first"):
        ops_system._job({"name": "restore", "confirm": "restore", "sha256": "a" * 64})


@pytest.mark.parametrize("days,ok", [(1, True), (365, True), (0, False), (366, False), ("7", False), (True, False)])
def test_backup_keep_op(kit, days, ok):
    if ok:
        assert ops_backup._backup_keep({"days": days}) == {"days": days}
        assert config.load()["backup"]["keep_days"] == days
    else:
        with pytest.raises(setup_helper.Refused):
            ops_backup._backup_keep({"days": days})


def test_backup_keep_waits_for_a_running_job_and_runs_under_the_lock(kit, monkeypatch):
    assert "backup_keep" in setup_helper.LOCKED_OPS
    monkeypatch.setattr(helper_jobs, "_applying", lambda: True)
    before = config.load()
    with pytest.raises(setup_helper.Refused) as e:
        ops_backup._backup_keep({"days": 9})
    assert e.value.status == 409
    assert config.load() == before


def test_scripts():
    text = (ROOT / "install" / "backup.sh").read_text(encoding="utf-8")
    assert 'chmod 700 "$DEST"' in text and "chgrp" not in text and "chmod 640" not in text
    assert "spoolwarden.backup keep-days" in text and "-mtime +$((KEEP - 1))" in text
    inst = (ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    assert '--restore) [ $# -ge 2 ] || usage; RESTORE="$2"' in inst
    restore = inst[inst.index("# ---------- restore:"):inst.index("# ---------- 4. install mode")]
    assert 'if [ -n "${PASSWORD_FILE:-}" ]; then' in restore
    host = ' ${WITH_HOST_FILES:+--with-host-files}\n'    # --with-host-files is handed on when it was given
    assert 'request_phase restore "$RESTORE" "$PASSWORD_FILE"' + host in restore
    assert 'request_phase restore "$RESTORE"' + host in restore
    owner = inst.split('if terminal[0] == "restore":', 1)[1]
    assert 'password = ["--password-file", paths[1]] if len(paths) == 2 else []' in owner
    argv = 'argv = [cli, "restore", "--yes", *password, *host_files, paths[0]]'    # what the owner process runs
    assert owner.index(argv) < owner.index("os.execv(cli, argv)")
    wrap = (ROOT / "install" / "spoolwarden-cli.sh").read_text(encoding="utf-8")
    assert '    backup | restore) run_as_root "$@" ;;' in wrap


def test_the_manifest_version_parses_as_a_release_version(kit):
    assert release.parse_version(backup.verify(backup.create()).kit)


def test_zip_bytes_are_a_standard_zip(kit):
    data = backup.create().read_bytes()
    assert data[:4] == b"PK\x03\x04" and zipfile.is_zipfile(io.BytesIO(data))


# ---------------------------------------------------------------- the job's step lines (the design, components 8.4)

def test_the_backup_command_writes_its_three_steps(kit, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    assert cli.main(["backup", "create"]) == 0
    assert sentences(capsys.readouterr().out, 3) == [
        "Copying the inventory database", "Collecting the settings and pairings", "Writing the zip"]


def test_the_restore_command_writes_its_six_steps(kit, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    z = backup.create()
    for mod in (backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "default_run", Runner())
    assert cli.main(["restore", "--yes", str(z)]) == 0
    assert sentences(capsys.readouterr().out, 6) == [
        "Checking the backup", "Keeping what is here now as a backup", "Stopping the services",
        "Putting the backup in place", "Starting the services", "Checking that everything answers"]


def test_a_restore_onto_an_empty_machine_has_five_steps(kit, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    z = backup.create()
    (kit / "etc" / "config.json").unlink(missing_ok=True)
    (kit / "etc" / "config.xml").unlink(missing_ok=True)
    for mod in (backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "default_run", Runner())
    assert backup.restore_steps() == 5
    assert cli.main(["restore", "--yes", str(z)]) == 0
    assert "Keeping what is here now as a backup" not in sentences(capsys.readouterr().out, 5)


def test_the_apply_inside_a_restore_writes_no_step_lines_of_its_own(kit, monkeypatch):
    """`modules apply` runs as a child of the restore, into the same log: its Steps stay silent."""
    from spoolwarden import steps
    monkeypatch.setattr(steps.os, "getpid", lambda: 4242)
    monkeypatch.setenv(steps.ENV, "4141")       # another process holds the job
    lines = []
    steps.Steps(2, out=lines.append).next("Anything")
    assert lines == []
    monkeypatch.setenv(steps.ENV, "4242")       # this process is the one
    monkeypatch.setattr(steps, "_made_here", False)
    steps.Steps(2, out=lines.append).next("Anything")
    assert lines == ["==> step 1 of 2 Anything"]


def test_a_second_steps_in_the_same_process_stays_quiet_and_k_stops_at_n(monkeypatch):
    """The design, components: one N per job log, and K never passes N (drift J1, J2)."""
    from spoolwarden import steps
    lines = []
    first = steps.Steps(2, out=lines.append)
    for text in ("a", "b", "c"):
        first.next(text)
    steps.Steps(5, out=lines.append).next("inner")      # e.g. restore calling the apply code directly
    assert lines == ["==> step 1 of 2 a", "==> step 2 of 2 b"]
    with pytest.raises(ValueError):
        steps.Steps(0)


def test_a_restore_carries_the_event_ids_so_none_is_given_twice(kit):
    from spoolwarden import events
    sub, hub = {"type": "hub"}, {"type": "hub"}
    for _ in range(3):
        events.write("print.started", {"type": "printer", "id": "p"}, hub, {"job": "a"})
    z = backup.create(actor=None)
    for _ in range(4):                                           # ids 4 to 7 are newer than the backup
        events.write("print.started", {"type": "printer", "id": "p"}, hub, {"job": "b"})
    assert events.last_id() == 7
    assert backup.restore(z, yes=True, run=Runner(), actor=None) == 0
    assert [e["id"] for e in events.read()["events"]] == [1, 2, 3]           # the newer events went with the state
    assert events.write("print.started", {"type": "printer", "id": "p"}, hub, {"job": "c"})["id"] == 8


def test_a_restore_onto_a_hub_with_no_events_changes_nothing_about_ids(kit):
    from spoolwarden import events
    z = backup.create(actor=None)
    assert backup.restore(z, yes=True, run=Runner(), actor=None) == 0
    assert events.write("print.started", {"type": "printer", "id": "p"}, {"type": "hub"}, {"job": "a"})["id"] == 1


def test_a_store_that_cannot_be_read_does_not_stop_the_restore(kit, monkeypatch):
    from spoolwarden import events
    z = backup.create()

    def boom():
        raise OSError("unreadable")
    monkeypatch.setattr(events, "last_id", boom)
    assert backup.restore(z, yes=True, run=Runner()) == 0

def test_print_management_activation_excluded_from_create_and_restore(kit, monkeypatch):
    marker = config.PRINT_MANAGEMENT_MARKER
    (kit / "etc" / marker).write_bytes(b"enabled\n")
    (kit / "etc" / (marker + ".123.tmp")).write_bytes(b"enabled\n")
    with zipfile.ZipFile(backup.create()) as archive:
        assert not any(marker in name for name in archive.namelist())
    # An older archive may have included local activation state.
    excluded = backup.archive._excluded
    monkeypatch.setattr(backup.archive, "_excluded",
                        lambda root, path: False if marker in path else excluded(root, path))
    old = backup.create()
    with zipfile.ZipFile(old) as archive:
        assert "files/etc/filament-kit/" + marker in archive.namelist()
    restored = backup.verify(old, with_host_files=True)
    assert not any(marker in item.path for item in restored.files)
    assert "etc/filament-kit/" + marker in restored.left_out


def test_admission_epoch_and_temporary_names_excluded_even_with_host_files(kit, monkeypatch):
    name = config.PRINT_ADMISSION_ANCHOR
    for suffix in ("", ".123.tmp", ".lock"):
        (kit / "etc" / (name+suffix)).write_text("archive must not restore this")
    with zipfile.ZipFile(backup.create()) as clean:
        assert not any(name in n for n in clean.namelist())
    excluded = backup.archive._excluded
    monkeypatch.setattr(backup.archive, "_excluded",
                        lambda root, path: False if name in path else excluded(root, path))
    old = backup.create()
    with zipfile.ZipFile(old) as archive:
        assert "files/etc/filament-kit/" + name in archive.namelist()
    plan = backup.verify(old, with_host_files=True)
    assert all(name not in item.path for item in plan.files)
    assert all("etc/filament-kit/"+name+suffix in plan.left_out for suffix in ("", ".123.tmp", ".lock"))


@pytest.mark.skipif(os.name != "posix", reason="the operating admission anchor is POSIX-only")
def test_whole_hub_restore_rotates_active_anchor_before_services(kit, monkeypatch):
    from spoolwarden.plugins.print_management import admission_anchor

    (kit / "etc").chmod(0o750)
    monkeypatch.setattr(admission_anchor, "_trusted_owner", os.geteuid)
    old = admission_anchor.rotate()
    archive = backup.create()
    start_values = []
    runner = Runner()
    def run(args):
        if args[1:3] == ["modules", "apply"]:
            start_values.append(admission_anchor.read())
        return runner(args)
    assert backup.restore(archive, yes=True, run=run) == 0
    fresh = admission_anchor.read()
    assert fresh is not None and fresh != old and start_values == [fresh]
