"""RTA-X0166 (install side): the reader firmware a release ships is staged where the Hub serves it, and its public key
is where `reader setup` looks for it."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from spoolwarden import apply, config, hostlayout
from spoolwarden.apply import executor

ROOT = Path(__file__).resolve().parents[2]      # the repository root


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """The installed resources (opt) and the Hub's state; `ran` holds the commands the step ran."""
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(tmp_path / "opt"))
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    (tmp_path / "opt" / "resources" / "reader").mkdir(parents=True)
    (tmp_path / "state").mkdir()
    ran = []
    ex = apply._Exec(lambda cmd: ran.append(list(cmd)), tmp_path / "opt" / "resources", Path("/"))
    return tmp_path, ex, ran


def _ship(tmp_path, build=5):
    src = tmp_path / "opt" / "resources" / "reader"
    (src / "firmware.bin").write_bytes(b"image-%d" % build)
    (src / "manifest.json").write_text(json.dumps({"build": build, "size": 7, "sha256": "ab", "sig": "cd"}))
    return src


def _staged(tmp_path) -> Path:
    return tmp_path / "state" / "reader-fw"


def test_x0166_the_shipped_image_and_manifest_are_staged_for_the_hub(folders):
    tmp_path, ex, ran = folders
    _ship(tmp_path, 5)
    executor._reader_fw(ex)
    assert (_staged(tmp_path) / "firmware.bin").read_bytes() == b"image-5"
    assert json.loads((_staged(tmp_path) / "manifest.json").read_text())["build"] == 5
    assert ["chown", "-R", "root:" + hostlayout.HUB_GROUP, str(_staged(tmp_path))] in ran
    assert ["chmod", "-R", "u=rwX,g=rX,o=", str(_staged(tmp_path))] in ran
    assert not list(_staged(tmp_path).glob("*.tmp"))


def test_x0166_a_newer_build_the_owner_published_is_not_replaced(folders):
    tmp_path, ex, ran = folders
    _ship(tmp_path, 5)
    _staged(tmp_path).mkdir()
    (_staged(tmp_path) / "firmware.bin").write_bytes(b"own-9")
    (_staged(tmp_path) / "manifest.json").write_text(json.dumps({"build": 9}))
    executor._reader_fw(ex)
    assert (_staged(tmp_path) / "firmware.bin").read_bytes() == b"own-9"


def test_x0166_an_older_staged_build_is_replaced_by_the_release(folders):
    tmp_path, ex, ran = folders
    _staged(tmp_path).mkdir()
    (_staged(tmp_path) / "firmware.bin").write_bytes(b"old-3")
    (_staged(tmp_path) / "manifest.json").write_text(json.dumps({"build": 3}))
    _ship(tmp_path, 5)
    executor._reader_fw(ex)
    assert (_staged(tmp_path) / "firmware.bin").read_bytes() == b"image-5"


def test_x0166_a_release_without_a_signed_image_stages_nothing(folders):
    tmp_path, ex, ran = folders
    (tmp_path / "opt" / "resources" / "reader" / "printer-station.bin").write_bytes(b"settings-bearing image")
    executor._reader_fw(ex)
    assert not _staged(tmp_path).exists() and ran == []


@pytest.mark.parametrize("missing", ["firmware.bin", "manifest.json"])
def test_x0166_half_a_pair_is_not_staged(folders, missing):
    tmp_path, ex, ran = folders
    src = _ship(tmp_path, 5)
    (src / missing).unlink()
    executor._reader_fw(ex)
    assert not _staged(tmp_path).exists()


def test_x0166_a_manifest_that_is_not_a_build_is_not_staged(folders):
    tmp_path, ex, ran = folders
    src = _ship(tmp_path, 5)
    (src / "manifest.json").write_text("not json")
    executor._reader_fw(ex)
    assert not _staged(tmp_path).exists()


def test_x0166_the_server_plan_stages_it_after_the_server_is_set_up():
    acts = apply.plan(config._merge(config.DEFAULTS, __import__("fakes.hub_settings", fromlist=["NATIVE"]).NATIVE))
    kinds = [a.kind for a in acts]
    assert "reader_fw" in kinds and kinds.index("reader_fw") > kinds.index("server_setup")


def test_x0166_the_installer_and_the_release_script_carry_the_three_files():
    installer = (ROOT / "install" / "install.sh").read_text()
    release = (ROOT / "tools" / "make_release.sh").read_text()
    for name in ("firmware.bin", "manifest.json", "ota.pub"):
        assert name in installer and name in release, name
