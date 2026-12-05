"""Explicit archive negotiation rejects mismatches and unsafe filenames."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest
from fksync.slicer_exports import read_archive


def archive(name="PLA.ini", data=b"temperature = 205\n", target="prusa", version=1, lineage=None):
    manifest = json.dumps({**({"lineage": lineage} if lineage else {}), "version": version, "target": target, "format": "ini", "schema_version": 1,
                           "files": [{"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}]}).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("EXPORT.json", manifest)
        z.writestr(name, data)
    return buf.getvalue(), hashlib.sha256(manifest).hexdigest()


def read(data, digest):
    return read_archive(data, target="prusa", format="ini", schema_version=1, manifest_sha256=digest)


def test_read_export():
    data, digest = archive()
    assert read(data, digest) == {"PLA.ini": b"temperature = 205\n"}


@pytest.mark.parametrize("kw", [{"name": "../x.ini"}, {"name": "CON.ini"}, {"target": "other"}, {"version": 2}])
def test_reject_invalid(kw):
    with pytest.raises(ValueError):
        read(*archive(**kw))


def test_digest_mismatch():
    data, _ = archive()
    with pytest.raises(ValueError):
        read(data, "0" * 64)

@pytest.mark.parametrize("target", ["prusa", "superslicer"])
def test_per_pc_build_lineage_survives_offline_restore(tmp_path, target):
    from fksync import store
    from fksync.export_install import NativeAdapter, install, local_status, restore_previous, stage
    live = tmp_path / "filament"
    live.mkdir()
    dirs = store.AppDirs(tmp_path / "pc")
    dirs.ensure()  # The exports CLI initializes a fresh client before staging or installing.
    state = dirs.base / "native-installs"
    adapter = NativeAdapter(target, "ini", 1, lambda: live, lambda: False, lambda *args: None)
    stamps = ["20261205-120000", "20261205-130000"]
    for data, stamp in zip([b"temperature = 205", b"temperature = 210"], stamps):
        raw, digest = archive(data=data, target=target, lineage={"version": 1, "build_id": stamp})
        args = {"target": target, "format": "ini", "schema_version": 1, "manifest_sha256": digest}
        with pytest.raises(ValueError, match="lineage"):
            read_archive(raw, expected_build="20261205-140000", **args)
        files = read_archive(raw, expected_build=stamp, **args)
        stage(dirs, target, files, {**args, "files": 1})
        install(adapter, files, state, apply=True)
        assert ("PLA.ini", "staged", stamp) in local_status(adapter, dirs)
        assert ("PLA.ini", "installed", stamp) in local_status(adapter, dirs)
    restore_previous(adapter, state, "PLA.ini", apply=True)
    assert ("PLA.ini", "recovered", stamps[0]) in local_status(adapter, dirs)
    (live / "PLA.ini").write_bytes(b"local")
    assert ("PLA.ini", "local_edit", stamps[0]) in local_status(adapter, dirs)

@pytest.mark.parametrize("target", ["prusa", "superslicer"])
def test_packaged_exports_status_reads_real_pc_receipts(tmp_path, monkeypatch, target):
    """Invoke the frozen client in an unpaired home, using receipts created by the managed writers."""
    from dataclasses import replace
    from fksync import __version__, store
    from fksync.export_install import install, restore_previous, stage
    from fksync.sync_slicers import native_adapters

    supplied = os.environ.get("FK_TEST_PACKAGED_SYNC")
    if not supplied:
        pytest.skip("Set FK_TEST_PACKAGED_SYNC to the packaged console executable")
    binary = Path(supplied).resolve(strict=True)
    with binary.open("rb") as f:
        magic = f.read(4)
    assert magic.startswith(b"MZ") if sys.platform == "win32" else magic == b"\x7fELF"

    for key, directory in (("HOME", "home"), ("USERPROFILE", "home"), ("XDG_CONFIG_HOME", "config"),
                           ("XDG_DATA_HOME", "data"), ("APPDATA", "roaming"), ("LOCALAPPDATA", "local"),
                           ("SPOOLWARDEN_SUPERSLICER_DATADIR", "super")):
        monkeypatch.setenv(key, str(tmp_path / directory))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    adapter = replace(native_adapters()[target], running=lambda: False)
    live = adapter.destination()
    assert live.resolve().is_relative_to(tmp_path.resolve())
    live.mkdir(parents=True)
    base = store.linux_data_dir(os.environ) if sys.platform.startswith("linux") else tmp_path / "local" / "filament-kit-sync"
    dirs = store.AppDirs(base)
    state = dirs.base / "native-installs"

    def run(*args):
        result = subprocess.run([str(binary), *args], stdin=subprocess.DEVNULL, cwd=tmp_path,
                                capture_output=True, text=True, timeout=25)
        assert result.returncode == 0, result.stderr + result.stdout
        return result.stdout.strip().splitlines()

    def status():
        return run("exports", "--status", "--target", target)

    assert run("--version") == ["filament-kit-sync " + __version__]
    assert status() == ["No local receipts for this target."]
    first, second = "20261205-120000", "20261205-130000"
    for temperature, stamp in [(205, first), (210, second)]:
        preset = f"filament_type = PLA\ntemperature = {temperature}\n".encode("ascii")
        raw, digest = archive(data=preset, target=target, lineage={"version": 1, "build_id": stamp})
        args = {"target": target, "format": "ini", "schema_version": 1, "manifest_sha256": digest}
        files = read_archive(raw, expected_build=stamp, **args)
        stage(dirs, target, files, {**args, "files": 1})
        assert f"staged: PLA.ini (build {stamp})" in status()
        install(adapter, files, state, apply=True)
        assert f"installed: PLA.ini (build {stamp})" in status()
    restore_previous(adapter, state, "PLA.ini", apply=True)
    assert f"recovered: PLA.ini (build {first})" in status()
    (live / "PLA.ini").write_bytes(b"operator edit")
    assert f"local_edit: PLA.ini (build {first})" in status()
    assert (live / "PLA.ini").read_bytes() == b"operator edit"
