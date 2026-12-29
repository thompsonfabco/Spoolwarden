"""PC Sync with Windows paths over 260 characters.

The folder tests keep the folder itself under the limit and give its files long names: that is the case a prefix
chosen by the folder's own length misses. They fail without the fix on a Windows PC that has LongPathsEnabled off.
"""
import io
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from sw_sync import __main__ as cli
from sw_sync import (config_gui, export_install, installer, store, submit_client, sync, sync_diff, sync_io, treehash,
                     zips)

WIN_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows path limit")  # marker of the file tests
NAME = "P" * 90  # preset file stem that pushes a file in a long folder over the limit
DRIVE = "\\\\?\\"  # the extended-length prefix
DATA = b'{"name": "x"}'  # content of the preset files made here


def test_no_change_off_windows(monkeypatch):
    path = Path("a" * 400)
    monkeypatch.setattr(store.os, "name", "posix")
    assert store.win_long_path(path) is path
    assert store.win_long_path(path, tree=True) is path


def test_plain_text_removes_the_prefix_also_from_an_os_error():
    drive = DRIVE + "C:\\data\\preset.json"
    unc = DRIVE + "UNC\\server\\share\\preset.json"
    assert store.plain_text(drive) == "C:\\data\\preset.json"
    assert store.plain_text(unc) == "\\\\server\\share\\preset.json"
    for long, plain in ((drive, "C:\\data\\preset.json"), (unc, "\\\\server\\share\\preset.json")):
        message = store.plain_text(FileNotFoundError(2, "No such file", long))
        assert message == str(FileNotFoundError(2, "No such file", plain))


def test_a_failed_write_stores_and_shows_the_plain_path(tmp_path, monkeypatch, capsys):
    long = DRIVE + "C:\\" + "d" * 250 + "\\preset.json"  # as an OSError of a prefixed file call names it

    def fail(*args, **kwargs):
        raise PermissionError(13, "Permission denied", long)

    monkeypatch.setattr(zips, "pack", fail)
    dirs = store.AppDirs(tmp_path / "data")
    run = sync.Run(None, None, dirs, running=lambda: False, install=None, now=1000.0, echo=cli._out,
                    orca=SimpleNamespace(user_filament=tmp_path / "live", system_bbl=None))
    run.orca_on = True
    run.upload_live()
    written = {"state.json": dirs.state.read_text(encoding="utf-8"),
               "state.xml": dirs.state.with_suffix(".xml").read_text(encoding="utf-8"),
               "sync.log": dirs.log_file.read_text(encoding="utf-8"),
               "console": capsys.readouterr().out}
    for where, text in written.items():
        assert "preset.json" in text, where
        assert "\\?" not in text, where
    assert run.st["rejected"]["orca_live"]["error"].count("preset.json") == 1


def test_open_log_says_so_when_the_viewer_cannot_open_it(tmp_path, monkeypatch):
    def fail(path):
        raise FileNotFoundError(2, "No such file", DRIVE + str(path))

    monkeypatch.setattr(config_gui, "_open_log_file", fail)
    shown = []
    app = SimpleNamespace(controller=SimpleNamespace(dirs=store.AppDirs(tmp_path)), root=None,
                          messagebox=SimpleNamespace(showinfo=lambda title, text, **kw: shown.append(text)))
    config_gui.ConfigWindow.on_open_log(app)
    assert len(shown) == 1 and shown[0].startswith("Could not open the log file at:") and DRIVE not in shown[0]


@pytest.mark.parametrize("length, starts", [(259, True), (260, False), (291, False)])
def test_open_log_starts_no_viewer_over_the_windows_limit(monkeypatch, length, starts):
    path = "C:\\" + "d" * (length - 3)  # a log path of exactly `length` characters
    started, shown = [], []
    monkeypatch.setattr(config_gui.store, "win_long_path", lambda p: SimpleNamespace(exists=lambda: True))
    monkeypatch.setattr(config_gui, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(config_gui, "os", SimpleNamespace(startfile=started.append))
    app = SimpleNamespace(controller=SimpleNamespace(dirs=SimpleNamespace(log_file=path)), root=None,
                          messagebox=SimpleNamespace(showinfo=lambda title, text, **kw: shown.append(text)))
    config_gui.ConfigWindow.on_open_log(app)
    assert started == ([path] if starts else [])
    if starts:
        assert shown == []
    else:
        assert len(shown) == 1 and path in shown[0] and f"{length} characters" in shown[0]


def test_ca_file_goes_through_the_long_path_helper(monkeypatch):
    seen = []
    monkeypatch.setattr(submit_client, "win_long_path", lambda path: f"long:{path}")

    def context(cafile=None):
        seen.append(cafile)
        return SimpleNamespace()

    monkeypatch.setattr(submit_client.ssl, "create_default_context", context)
    submit_client.build_ssl_context(ca_cert="ca.pem")
    assert seen == ["long:ca.pem"]


@WIN_ONLY
def test_prefix_forms():
    long = "C:\\" + "d" * 250
    assert str(store.win_long_path("C:\\short")) == "C:\\short"
    assert str(store.win_long_path("C:\\short", tree=True)) == DRIVE + "C:\\short"
    assert str(store.win_long_path(long)) == DRIVE + long
    assert str(store.win_long_path(DRIVE + long)) == DRIVE + long
    assert str(store.win_long_path("\\\\server\\share\\x", tree=True)) == DRIVE + "UNC\\server\\share\\x"
    assert str(store.plain_path(store.win_long_path(long))) == long


@pytest.fixture
def deep(tmp_path):
    """A folder of about 200 characters: short enough itself, over the limit with a NAME file in it."""
    folder = tmp_path
    while len(str(folder)) < 200:
        folder = folder / ("s" * min(40, max(1, 200 - len(str(folder)))))
    os.makedirs(DRIVE + str(folder), exist_ok=True)
    assert len(str(folder / f"{NAME}.json")) > 260
    yield folder
    shutil.rmtree(DRIVE + str(tmp_path), ignore_errors=True)


def put(path: Path, data: bytes = DATA) -> Path:
    os.makedirs(DRIVE + str(path.parent), exist_ok=True)
    with open(DRIVE + str(path), "wb") as f:
        f.write(data)
    return path


def got(path: Path) -> bytes:
    with open(DRIVE + str(path), "rb") as f:
        return f.read()


@WIN_ONLY
def test_tree_hash_and_pack_see_long_files(deep):
    put(deep / "tree" / f"{NAME}.json")
    assert [rel for rel, _ in treehash.preset_files(deep / "tree")] == [f"{NAME}.json"]
    with zipfile.ZipFile(io.BytesIO(zips.pack(deep / "tree"))) as zf:
        assert zf.read(f"{NAME}.json") == DATA


@WIN_ONLY
def test_unpack_build_writes_long_files(deep):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("BUILD.json", json.dumps({"stamp": "20260101-000000"}))
        zf.writestr(f"base/{NAME}.json", DATA)
    zips.unpack_build(buf.getvalue(), deep / "build")
    assert got(deep / "build" / "base" / f"{NAME}.json") == DATA


@WIN_ONLY
def test_installer_reads_backs_up_and_prunes_long_files(deep):
    live = deep / "live"
    put(live / f"{NAME}.json")
    assert installer._names(live) == [NAME]
    backups = deep / "backups"
    for n in range(installer.KEEP_BACKUPS + 1):
        dest = installer._backup(live, backups, f"20260101-00000{n}")
        assert got(dest / f"{NAME}.json") == DATA
        assert not str(dest).startswith(DRIVE)
    assert len(os.listdir(DRIVE + str(backups))) == installer.KEEP_BACKUPS


@WIN_ONLY
def test_atomic_write_and_rename_and_delete(deep):
    path = deep / f"{NAME}.json"
    store._write_atomic(path, DATA)
    assert got(path) == DATA
    assert installer._write_live(path, b"{}", expected=DATA)
    assert got(path) == b"{}"


@WIN_ONLY
def test_partial_and_differing_copies(deep):
    dirs = store.AppDirs(deep / "data")
    dirs.ensure()
    build = deep / "build"
    put(build / "base" / f"{NAME}.json")
    state = {}
    sync_io.keep_partial(dirs, state, "20260101-000000", build, 0.0, ("base",))
    assert got(dirs.partial / "base" / f"{NAME}.json") == DATA
    sync_io.clear_partial(dirs, state, ("base",))
    assert not os.path.exists(DRIVE + str(dirs.partial))
    sync_io.keep_build_copies(dirs, build, [NAME])
    assert got(sync_io.held_dir(dirs) / f"{NAME}.json") == DATA
    sync_io.keep_build_copies(dirs, build, [])
    assert not os.path.exists(DRIVE + str(sync_io.held_dir(dirs)))


@WIN_ONLY
def test_export_stage_install_status_and_restore(deep):
    dirs = store.AppDirs(deep / "data")
    dirs.ensure()
    name = f"{NAME}.json"
    row = {"target": "orca", "format": "json", "schema_version": 1, "files": 1, "manifest_sha256": "0" * 64}
    staged = export_install.stage(dirs, "orca", {name: DATA}, row)
    assert not str(staged).startswith(DRIVE)
    assert got(staged / name) == DATA
    native = deep / "native"
    os.makedirs(DRIVE + str(native))
    adapter = export_install.NativeAdapter("orca", "json", 1, lambda: native, lambda: False, lambda n, d: None)
    state_dir = dirs.base / "native-installs"
    assert export_install.install(adapter, {name: DATA}, state_dir, apply=True) == {name: "create"}
    assert export_install.install(adapter, {name: b"{}"}, state_dir, apply=True) == {name: "update"}
    assert got(native / name) == b"{}"
    assert {state for _, state, _ in export_install.local_status(adapter, dirs)} == {"staged", "installed"}
    assert export_install.restore_previous(adapter, state_dir, name, apply=True) == "restored"
    assert got(native / name) == DATA


@WIN_ONLY
def test_long_live_preset_is_same_changed_or_absent(deep, tmp_path):
    snap, live = tmp_path / "snap", deep / "live"
    put(snap / f"{NAME}.json", b'{"name": "x", "nozzle_temperature": ["215"]}')
    put(live / f"{NAME}.json", b'{"name": "x", "nozzle_temperature": ["215"]}')
    assert sync_diff.tree_changed(snap, live) is False
    put(live / f"{NAME}.json", b'{"name": "x", "nozzle_temperature": ["230"]}')  # a key the comparison reads
    assert sync_diff.tree_changed(snap, live) is True
    os.remove(DRIVE + str(live / f"{NAME}.json"))
    assert sync_diff.tree_changed(snap, live) is True
