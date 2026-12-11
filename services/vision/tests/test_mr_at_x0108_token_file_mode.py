"""MR-AT-X0108 / RTA-X0108: the file that holds the daemon's bearer token is 0600 from its creation.

1. The installer's own token block (spoolwarden-vision.sh, from `CFG_FILE=` to its `chmod 600`), run unmodified under
   umask 022 with a PATH shim for `chmod` that records the file's mode at the moment the installer calls it.
2. save_service_config (used by `spoolwarden-vision config` on every upgrade) under umask 022: new and rewritten files.
Control: write_xml_atomic without a mode still follows the umask (files that hold no secret)."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from spoolwarden_vision.service.daemon import save_service_config
from spoolwarden_vision.xml_io import write_xml_atomic

INSTALLER = Path(__file__).resolve().parents[1] / "install" / "spoolwarden-vision.sh"   # the script under test
posix_only = pytest.mark.skipif(os.name == "nt", reason="file modes and umask are POSIX")  # runs on Linux CI and WSL


def _token_block() -> str:
    lines = INSTALLER.read_text(encoding="utf-8").splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith('CFG_FILE="${STATE_DIR}/service_config.xml"'))
    end = next(i for i in range(start, len(lines)) if lines[i].strip() == 'chmod 600 "$CFG_FILE"')
    return "\n".join(lines[start:end + 1] + ["fi"])


@posix_only
def test_installer_creates_the_token_file_0600_before_its_chmod(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    shim = tmp_path / "bin"
    shim.mkdir()
    seen = tmp_path / "seen"
    (shim / "chmod").write_text(f'#!/bin/bash\nstat -c %a "${{@: -1}}" > "{seen}"\nexec "{shutil.which("chmod")}" "$@"\n')
    (shim / "chmod").chmod(0o755)
    script = "umask 022\nTIER=cpu HOST=127.0.0.1 PORT=8765 FEEDBACK_OPT_IN=false FEEDBACK_ENDPOINT=\n" + _token_block()
    env = dict(os.environ, STATE_DIR=str(state), PATH=f"{shim}:{os.environ['PATH']}")
    p = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    assert seen.read_text().strip() == "600"                                  # before the installer's chmod
    cfg = state / "service_config.xml"
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    assert len(ET.parse(cfg).getroot().attrib["token"]) >= 40


@posix_only
def test_config_rewrite_keeps_the_token_file_0600(tmp_path):
    old = os.umask(0o022)
    try:
        target = tmp_path / "service_config.xml"
        save_service_config({"tier": "cpu", "token": "t" * 43}, target)
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        save_service_config({"tier": "auto", "token": "t" * 43}, target)     # the upgrade's `config --tier`
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert ET.parse(target).getroot().attrib["tier"] == "auto"
        assert not (tmp_path / "service_config.xml.tmp").exists()
    finally:
        os.umask(old)


@posix_only
def test_control_files_without_a_secret_still_follow_the_umask(tmp_path):
    old = os.umask(0o022)
    try:
        target = write_xml_atomic(tmp_path / "plain.xml", ET.Element("x"))
        assert stat.S_IMODE(target.stat().st_mode) == 0o644
    finally:
        os.umask(old)
