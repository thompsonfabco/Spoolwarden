"""Exercise service drain attempts at the boundaries of a ZIP restore."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest
from test_backup import kit  # noqa: F401  (temporary Hub with native inventory)

from spoolwarden import backup, backup_io
from spoolwarden.enterprise.store import audit_spool


@pytest.mark.parametrize("window", ["snapshot", "pre-backup", "apply", "backup-error", "apply-child"])
def test_restore_keeps_service_events_until_the_swap_finishes(kit, monkeypatch, window):
    """A refused event must not change names between listing and copying the live spool."""
    archive = backup.create()
    folder = audit_spool.spool_dir("service")
    folder.mkdir(parents=True, exist_ok=True)
    event = folder / "pending.xml"
    payload = b"<event>only on this host</event>\n"
    event.write_bytes(payload)
    attempts = []
    drains = []

    def quarantine(*, source):
        assert source == "service"
        drains.append(source)
        audit_spool._quarantine_file(event)
        return 0, 1

    # Trigger each scheduler tick explicitly so the background worker cannot steal the event.
    monkeypatch.setattr(audit_spool, 'after_service_write', lambda: None)
    monkeypatch.setattr(audit_spool, 'drain', quarantine)
    monkeypatch.setattr(audit_spool, "_service_drain_due", window != "backup-error")
    original_list = backup_io.list_regular
    listdir = os.listdir

    def list_spool(path):
        if path != folder or window != "snapshot":
            return original_list(path)

        def during_listing(directory):
            names = listdir(directory)
            if event.name in names and not attempts:
                attempts.append(audit_spool.drain_service_spool())
            return names

        with monkeypatch.context() as patch:
            patch.setattr(os, "listdir", during_listing)
            return original_list(path)

    original_create = backup.restore_flow.create

    def pre_backup(**kwargs):
        if window in ("pre-backup", "backup-error"):
            attempts.append(audit_spool.drain_service_spool())
            if window == "backup-error":
                raise OSError("pre-restore backup failed")
        return original_create(**kwargs)

    def drain_in_child():
        # modules apply runs outside the restore process, with its own scheduler state.
        code = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from spoolwarden.enterprise.store import audit_spool

event = Path(sys.argv[2])
if audit_spool.spool_dir("service") != event.parent or not event.is_file():
    raise RuntimeError("child did not see the restored service spool")

def quarantine(*, source):
    audit_spool._quarantine_file(event)
    return 0, 1

audit_spool.drain = quarantine
print(*audit_spool.drain_service_spool())
"""
        reply = subprocess.check_output(
            [sys.executable, "-B", "-c", code, str(Path(__file__).resolve().parents[1]), str(event)],
            stdin=subprocess.DEVNULL, text=True, timeout=20,
        )
        return tuple(map(int, reply.strip().split()))

    def run(cmd):
        if cmd[:3] == [backup.WRAPPER, "modules", "apply"]:
            if window == "apply":
                attempts.append(audit_spool.drain_service_spool())
            elif window == "apply-child":
                attempts.append(drain_in_child())
        return 0

    monkeypatch.setattr(backup_io, "list_regular", list_spool)
    monkeypatch.setattr(backup.restore_flow, "create", pre_backup)
    rc = backup.restore(archive, yes=True, run=run)
    assert rc == (1 if window == "backup-error" else 0)
    if window == "snapshot":
        assert attempts, "service spool listing hook was not reached"
        refused = event.with_name(event.name + audit_spool.REFUSED_SUFFIX)
        assert any(p.is_file() and p.read_bytes() == payload for p in (event, refused)), (
            "service audit spool file lost during ZIP restore: neither original nor .refused retained the event bytes"
        )
    assert attempts == [(0, 0)]
    assert not drains
    assert event.read_bytes() == payload
    assert audit_spool._service_drain_due
    assert audit_spool.drain_service_spool() == (0, 1)
    assert drains == ["service"]
    assert event.with_name(event.name + audit_spool.REFUSED_SUFFIX).read_bytes() == payload
