"""RTA-X0166 (review note): the release carries the reader's signed OTA files only as committed, and the image only
with a manifest that names it; a copy left in reader/firmware (an older build, a test signing) does not ship."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fakes.shells import git_bash

ROOT = Path(__file__).resolve().parents[2]                     # the repository root
OTA_FILES = ROOT / "tools" / "reader_ota_files.sh"              # the release step under test
# marks the tests that run the step
needs_tools = pytest.mark.skipif(git_bash() is None or shutil.which("git") is None, reason="needs bash and git")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test"})


def _publish(fw: Path, image: bytes, *, manifest_of: bytes | None = None) -> None:
    described = image if manifest_of is None else manifest_of
    (fw / "firmware.bin").write_bytes(image)
    (fw / "manifest.json").write_text(json.dumps({"build": 7, "size": len(described),
                                                  "sha256": hashlib.sha256(described).hexdigest()}))
    (fw / "ota.pub").write_text("-----BEGIN PUBLIC KEY-----\nx\n-----END PUBLIC KEY-----\n")


def _python_shim(folder: Path) -> Path:
    """A folder whose `python3` is this test's own interpreter: the step's manifest check runs `python3`, which on a
    Windows test box is the Microsoft Store alias that only prints an install hint."""
    folder.mkdir(parents=True, exist_ok=True)
    shim = folder / "python3"
    shim.write_text(f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n', encoding="utf-8", newline="\n")
    shim.chmod(0o755)
    return folder


def _ship(fw: Path, dest: Path) -> subprocess.CompletedProcess:
    dest.mkdir(parents=True, exist_ok=True)
    path = f"{_python_shim(dest.parent / 'py-shim')}{os.pathsep}{os.environ.get('PATH', '')}"
    return subprocess.run([git_bash(), str(OTA_FILES), str(fw), str(dest)], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60, env={**os.environ, "PATH": path})


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / "checkout"
    fw = repo / "reader" / "firmware"
    fw.mkdir(parents=True)
    (fw / "VERSION").write_text("1\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo, fw, tmp_path / "stage"


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "publish")


@needs_tools
def test_x0166_untracked_ota_files_are_left_out(checkout):
    repo, fw, dest = checkout
    _publish(fw, b"image")
    r = _ship(fw, dest)
    assert r.returncode == 0, r.stderr
    assert list(dest.iterdir()) == [] and "not committed" in r.stderr


@needs_tools
def test_x0166_committed_ota_files_ship(checkout):
    repo, fw, dest = checkout
    _publish(fw, b"image")
    _commit(repo)
    r = _ship(fw, dest)
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in dest.iterdir()) == ["firmware.bin", "manifest.json", "ota.pub"]


@needs_tools
def test_x0166_an_image_changed_since_its_commit_stops_the_release(checkout):
    repo, fw, dest = checkout
    _publish(fw, b"image")
    _commit(repo)
    (fw / "firmware.bin").write_bytes(b"another image")
    r = _ship(fw, dest)
    assert r.returncode != 0 and "firmware.bin" in r.stderr
    assert not (dest / "firmware.bin").exists() and not (dest / "manifest.json").exists()


@needs_tools
def test_x0166_a_manifest_that_does_not_name_the_image_stops_the_release(checkout):
    repo, fw, dest = checkout
    _publish(fw, b"image", manifest_of=b"an older image")
    _commit(repo)
    r = _ship(fw, dest)
    assert r.returncode != 0 and "manifest.json" in r.stderr
    assert not (dest / "firmware.bin").exists()


@needs_tools
def test_x0166_outside_a_checkout_nothing_ships(tmp_path):
    fw = tmp_path / "copy" / "reader" / "firmware"
    fw.mkdir(parents=True)
    _publish(fw, b"image")
    r = _ship(fw, tmp_path / "stage")
    assert r.returncode == 0, r.stderr
    assert list((tmp_path / "stage").iterdir()) == []


def test_x0166_the_release_script_uses_the_step():
    text = (ROOT / "tools" / "make_release.sh").read_text(encoding="utf-8")
    assert "tools/reader_ota_files.sh reader/firmware" in text
