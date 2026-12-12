"""RTA-X0166 (install side): the reader firmware a release ships is staged where the Hub serves it, and its public key
is where `reader setup` looks for it."""
from __future__ import annotations

import json
import os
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
    assert not [c for c in ran if c[0] in ("chown", "chmod")]        # done on the open folder and files, never by name
    if os.name != "nt":                 # Windows has no POSIX modes: it reports 0o666 / 0o777
        assert (_staged(tmp_path) / "firmware.bin").stat().st_mode & 0o777 == 0o640
        assert _staged(tmp_path).stat().st_mode & 0o777 == 0o750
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


linked = pytest.mark.skipif(not hasattr(__import__("os"), "O_NOFOLLOW"), reason="needs POSIX links")  # marks the tests that need symlinks


@linked
def test_x0166_a_reader_fw_that_is_a_link_is_refused_and_nothing_follows_it(folders):
    tmp_path, ex, ran = folders
    _ship(tmp_path, 5)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "other.txt").write_text("x")
    (elsewhere / "other.txt").chmod(0o644)
    _staged(tmp_path).symlink_to(elsewhere)
    with pytest.raises(OSError):
        executor._reader_fw(ex)
    assert sorted(p.name for p in elsewhere.iterdir()) == ["other.txt"]
    assert (elsewhere / "other.txt").stat().st_mode & 0o777 == 0o644


@linked
def test_x0166_a_link_planted_where_the_image_goes_is_not_written_through(folders):
    tmp_path, ex, ran = folders
    _ship(tmp_path, 5)
    _staged(tmp_path).mkdir()
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (_staged(tmp_path) / "firmware.bin").symlink_to(victim)
    (_staged(tmp_path) / "firmware.bin.tmp").symlink_to(victim)
    with pytest.raises(OSError):
        executor._reader_fw(ex)
    assert victim.read_text() == "keep"


@linked
def test_x0166_a_link_inside_the_folder_keeps_its_targets_mode(folders):
    tmp_path, ex, ran = folders
    _ship(tmp_path, 5)
    _staged(tmp_path).mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    outside.chmod(0o644)
    (_staged(tmp_path) / "extra").symlink_to(outside)
    executor._reader_fw(ex)
    assert outside.stat().st_mode & 0o777 == 0o644
