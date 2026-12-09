"""Exercise a release installation and a simulated Moonraker ZIP replacement."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile

import pytest

from test_sw_pack import data, sw_pack, moon, pack, shell_command

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the managed pack uses Klipper's Linux symlinks")


def build_release(tmp_path, version):
    out = tmp_path / version
    subprocess.run([sys.executable, str(ROOT / "tools/build_printer_pack.py"),
                    "--source", str(ROOT / "printer-pack"), "--output", str(out),
                    "--version", version], check=True)
    return out


@pytest.fixture
def bootstrap(tmp_path, monkeypatch):
    out = build_release(tmp_path, "0.7.6")
    extract = tmp_path / "bootstrap"
    with tarfile.open(out / "fk-printer-pack.tar.gz") as archive:
        archive.extractall(extract, filter="data")
    source = extract / "fk-printer-pack"
    monkeypatch.setattr(sw_pack, "HERE", str(source))
    return out, source


def setup_installer(data, moon, monkeypatch, effective=None):
    installer = pack(data, moon)
    orig = installer._get
    monkeypatch.setattr(installer, "_get", lambda url: {"config": effective or {}}
                        if url == "/server/config" else orig(url))
    return installer


def test_archive_payload_and_moonraker_release_info_agree(bootstrap):
    out, source = bootstrap
    with zipfile.ZipFile(out / "spoolwarden-printer-pack.zip") as archive:
        assert "release_info.json" in archive.namelist()
        assert not any("tests/" in n or n.startswith("fk-printer-pack/") for n in archive.namelist())
        info = json.loads(archive.read("release_info.json"))
        owner, project = "thompsonfabco/Spoolwarden".split("/")
        assert info == {"project_name": project, "project_owner": owner,
                        "version": "v0.7.6", "asset_name": "spoolwarden-printer-pack.zip"}
        assert set(archive.namelist()) == {p.relative_to(source).as_posix()
                                          for p in source.rglob("*") if p.is_file()}
        for name in archive.namelist():
            assert archive.read(name) == (source / name).read_bytes()


def test_managed_legacy_upgrade_updates_live_payload_but_preserves_settings(data, moon, tmp_path, monkeypatch,
                                                                            bootstrap):
    shell_command(data)
    installer = setup_installer(data, moon, monkeypatch, {"update_manager": {"channel": "stable"}})
    original_conf = (data / "config/moonraker.conf").read_text()
    chose = ["spool", "check", "loadtemp"]
    installer.install(chose, scan_ok="MY_LED_GREEN ID={params.ID}")
    local = data / "config/filament-kit"
    assert "MY_LED_GREEN" in (local / "fk_spool.cfg").read_text()
    assert not (local / "fk_spool.cfg").is_symlink()

    # Opting an existing install in doesn't require re-selecting any parts.
    assert installer.install([], managed_updates=True) == 0
    moon_conf = data / "config/moonraker.conf"
    assert moon_conf.read_text().startswith(original_conf)
    assert "[update_manager]\n" not in moon_conf.read_text()  # existing included manager is respected
    assert moon_conf.read_text().count("[update_manager spoolwarden-printer-pack]") == 1
    assert "type: zip" in moon_conf.read_text() and "managed_services: klipper" in moon_conf.read_text()
    for rel in ("fk_spool.cfg", "fk_spool_check.cfg", "fk_load_temp.cfg",
                "scripts/fk_spool_check.py", "scripts/fk_load_temp.py", "scripts/fk_load_temp.sh"):
        assert (local / rel).is_symlink(), rel
    assert "MY_LED_GREEN" in (local / "fk_scan_feedback.cfg").read_text()
    for name in ("_SW_SCAN_OK", "_FK_SCAN_OK"):     # the feedback (and the earlier names of its macros) lives apart
        assert "[gcode_macro {}]".format(name) not in (local / "fk_spool.cfg").read_text()
    assert installer.moonraker in (local / "fk_load_temp_command.cfg").read_text()
    for name in ("SPOOLWARDEN_PACK_MOONRAKER=", "FK_PACK_MOONRAKER="):   # an earlier pack's scripts read the old name
        assert name in (local / "fk_load_temp_command.cfg").read_text(), name
    assert installer.manifest()["managed_updates"]

    # Simulate Moonraker swapping the entire managed directory to a later zip.
    release = build_release(tmp_path, "0.7.7")
    payload = Path(installer.update_dir)
    shutil.rmtree(payload)
    with zipfile.ZipFile(release / "spoolwarden-printer-pack.zip") as archive:
        archive.extractall(payload)
    assert sw_pack.release_metadata(payload)["version"] == "v0.7.7"
    with (payload / "runtime/fk_spool.cfg").open("a") as file:
        file.write("\n# updated macro payload\n")
    assert "updated macro payload" in (local / "fk_spool.cfg").read_text()
    assert "MY_LED_GREEN" in (local / "fk_scan_feedback.cfg").read_text()
    installer.install([], managed_updates=True)
    assert sw_pack.release_metadata(payload)["version"] == "v0.7.7"
    assert "updated macro payload" in (local / "fk_spool.cfg").read_text()
    assert "MY_LED_GREEN" in (local / "fk_scan_feedback.cfg").read_text()
    assert moon_conf.read_text().count("[update_manager spoolwarden-printer-pack]") == 1

    assert installer.uninstall() == 0
    assert sw_pack.UPDATE_SECTION not in moon_conf.read_text()
    assert "[spoolman]" in moon_conf.read_text()
    assert payload.is_dir()  # uninstall doesn't delete a release payload or another user's files


def test_refuses_managed_setup_during_print(data, moon, monkeypatch, bootstrap):
    moon.status["print_stats"]["state"] = "printing"
    installer = setup_installer(data, moon, monkeypatch)
    with pytest.raises(sw_pack.PackError, match="confirm Klipper is idle"):
        installer.install(["spool"], managed_updates=True)
    assert not Path(installer.update_dir).exists()
    assert not Path(installer.dest).exists()


def test_refuses_foreign_nested_updater(data, moon, monkeypatch, bootstrap):
    installer = setup_installer(data, moon, monkeypatch, {sw_pack.UPDATE_SECTION: {"path": "/another/install"}})
    moon_conf = data / "config/moonraker.conf"
    before = moon_conf.read_text()
    with pytest.raises(sw_pack.PackError, match="already configured"):
        installer.install(["spool"], managed_updates=True)
    assert moon_conf.read_text() == before
    assert not Path(installer.dest).exists() and not Path(installer.update_dir).exists()
