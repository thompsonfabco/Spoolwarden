"""The catalog update and the Hub run as one account, and the update is open to the internet. The Hub and the update
are not dumpable, so the account opens none of their `/proc` entries and a crash leaves no core; and the update's unit
runs in its own user namespace, which closes the `/proc` entries of every other process to it."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import __main__ as hub
from spoolwarden import config, logging_cfg, procguard
from spoolwarden.cli import cmd_catalog_presets

UNIT = Path(__file__).resolve().parents[2] / "install" / "systemd" / "filament-kit-library.service"   # the job's unit
CHILD = ("import sys\nfrom spoolwarden import procguard\nif sys.argv[1] == 'close':\n    procguard.close_to_account()\n"
         "print('ready', flush=True)\nsys.stdin.read()\n")     # a process of this account that waits to be looked at


class _Stop(Exception):
    """Ends a start right after the step under test."""


def _opens_root(mode: str) -> bool:
    child = subprocess.Popen([sys.executable, "-c", CHILD, mode], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
    try:
        assert child.stdout.readline().strip() == b"ready"
        try:
            os.listdir(f"/proc/{child.pid}/root/")
        except PermissionError:
            return False
        return True
    finally:
        child.communicate(timeout=20)


@pytest.mark.skipif(not sys.platform.startswith("linux") or os.geteuid() == 0, reason="needs Linux, not as root")
def test_the_account_cannot_open_a_closed_process():
    assert _opens_root("open") is True
    assert _opens_root("close") is False


def _record(monkeypatch) -> list:
    calls = []          # what happened, in order
    monkeypatch.setattr(procguard, "close_to_account", lambda: calls.append("closed"))
    return calls


def test_the_hub_closes_itself_before_it_reads_anything_else(monkeypatch):
    calls = _record(monkeypatch)

    def stop():
        calls.append("next")
        raise _Stop

    monkeypatch.setattr(config, "load_for_start", lambda: {})
    monkeypatch.setattr(logging_cfg, "configure", lambda cfg: None)
    monkeypatch.setattr(config, "paths", stop)
    with pytest.raises(_Stop):
        hub.main()
    assert calls == ["closed", "next"]


def test_the_catalog_update_closes_itself_before_it_starts(monkeypatch):
    calls = _record(monkeypatch)

    def stop():
        calls.append("next")
        raise _Stop

    monkeypatch.setattr(config, "load", stop)
    with pytest.raises(_Stop):
        cmd_catalog_presets.cmd_library_update(True)
    assert calls == ["closed", "next"]


def test_the_catalog_unit_has_its_own_user_namespace():
    assert "PrivateUsers=yes" in UNIT.read_text(encoding="utf-8").splitlines()
