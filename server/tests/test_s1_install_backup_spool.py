"""The daily backup runs as root under ProtectSystem=strict; on an Enterprise Hub whose database cannot be reached its
events go to root's audit spool in the settings folder, so its unit must list that folder writable and the apply must
make it before the unit starts (RTA-X0183)."""
from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import audit_spool, cluster

UNIT = Path(__file__).resolve().parents[2] / "install" / "systemd" / "filament-kit-backup.service"   # the daily backup's unit
REAL_ETC = Path("/etc/filament-kit")       # the settings folder on a Hub, as the units name it


def _writable() -> list[str]:
    """The folders the unit lists in ReadWritePaths, without the "-" that only skips a missing one."""
    found = re.findall(r"^ReadWritePaths=(.*)$", UNIT.read_text(encoding="utf-8"), re.M)
    return [p.lstrip("-") for line in found for p in line.split()]


def test_x0183_the_backup_unit_may_write_roots_audit_spool_and_nothing_else_in_the_settings():
    spool = audit_spool.spool_dir("root").relative_to(config.paths().etc)
    assert (REAL_ETC / spool).as_posix() in _writable()
    assert not any(p == REAL_ETC.as_posix() or (p.startswith(REAL_ETC.as_posix() + "/") and p != (REAL_ETC / spool).as_posix())
                   for p in _writable())


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_x0183_the_enterprise_apply_makes_the_root_spool_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(cluster, "read_database_config", lambda: None)
    monkeypatch.setattr(cluster, "provision_local_cluster", lambda **kw: (SimpleNamespace(major=16), False))
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: None)
    monkeypatch.setattr(executor, "_write_enterprise_db_dropins", lambda ex, **kw: None)
    monkeypatch.setattr(executor, "_regrant_web_access", lambda: None)
    monkeypatch.setattr(executor, "_enterprise_db_was_off", lambda ex: False)
    spool = audit_spool.spool_dir("root")
    assert not spool.exists()
    executor._enterprise_db(SimpleNamespace(dry=False, root=tmp_path, _run=None, pg_prep={}), "on")
    assert spool.is_dir() and (spool.stat().st_mode & 0o777) == 0o700
