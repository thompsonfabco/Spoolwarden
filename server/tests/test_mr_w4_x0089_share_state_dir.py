"""RTA-X0089: the share-corrections config command names the reader's state dir.

Without SPOOLWARDEN_VISION_STATE_DIR the reader's CLI falls back to the root-owned configs folder of its prefix and
exits non-zero, so every Hub -> local Label Reader sharing change failed. The command must carry the state dir of the
active install (the new name or the legacy one) to the process it starts."""
from __future__ import annotations

import os
import stat
import subprocess
import sys

import pytest

from spoolwarden import local_intake_install as lii, share_corrections as sc

STATE_ENV = "SPOOLWARDEN_VISION_STATE_DIR"  # the variable the Label Reader's CLI reads its state dir from


def _after_the_user_switch(cmd: list[str]) -> list[str]:
    return cmd[cmd.index("--") + 1:]


@pytest.mark.parametrize("identity,state", [
    ((lii.NAME, lii.PREFIX, lii.SERVICE_USER, lii.SERVICE), "/var/lib/" + lii.NAME),
    ((lii.LEGACY_NAME, lii.LEGACY_PREFIX, lii.LEGACY_SERVICE_USER, lii.LEGACY_SERVICE), "/var/lib/" + lii.LEGACY_NAME),
])
def test_the_command_carries_the_state_dir_of_the_active_install(monkeypatch, identity, state):
    monkeypatch.setattr(lii, "installed_identity", lambda have=None: identity)
    rest = _after_the_user_switch(sc.config_command(True))
    assert rest[0] == "env" and f"{STATE_ENV}={state}" in rest[:3], rest
    assert rest[-2:] == ["--feedback-opt-in", "true"]


@pytest.mark.skipif(sys.platform == "win32", reason="runs a shell script as the program")
def test_the_started_program_sees_the_state_dir(tmp_path, monkeypatch):
    prog = tmp_path / "prog"
    prog.write_text(f'#!/bin/sh\nprintf "%s" "${STATE_ENV}"\n')
    prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(lii, "installed_identity", lambda have=None: (lii.NAME, str(tmp_path), lii.SERVICE_USER, lii.SERVICE))
    rest = _after_the_user_switch(sc.config_command(False))
    rest = [str(prog) if a.endswith("/.venv/bin/" + lii.NAME) else a for a in rest]
    env = {k: v for k, v in os.environ.items() if k != STATE_ENV}
    out = subprocess.run(rest, capture_output=True, text=True, env=env, check=True).stdout
    assert out == "/var/lib/" + lii.NAME
