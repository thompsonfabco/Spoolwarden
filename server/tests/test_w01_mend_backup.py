"""The backup mends of the full review (D2, S1, B2, B3): a large backup restores, a kept dump is sealed, leftover
folders name the way on, and the nightly works in the backups folder."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from test_backup import _verify_mod, kit  # noqa: F401 - fixture
from spoolwarden import backup, backup_crypt
from spoolwarden.backup import restore_flow

# ---------------------------------------------------------------- D2: the size limit follows the free space


def test_a_backup_over_the_limit_restores_when_the_disk_has_room(kit, monkeypatch):  # noqa: F811
    z = backup.create()
    for mod in (backup.policy, _verify_mod()):
        monkeypatch.setattr(mod, "MAX_TOTAL", 1)
    assert backup.verify(z).files


def test_a_backup_that_does_not_fit_says_the_sizes_and_what_to_do(kit, monkeypatch):  # noqa: F811
    z = backup.create()
    for mod in (backup.policy, _verify_mod()):
        monkeypatch.setattr(mod, "MAX_TOTAL", 1)
    monkeypatch.setattr(_verify_mod().shutil, "disk_usage", lambda _place: SimpleNamespace(free=0))
    with pytest.raises(backup.BackupError, match=r"unpacks to 0\.0 GiB and 0\.0 GiB is free\. Free more space"):
        backup.verify(z)

# ---------------------------------------------------------------- S1: the dump a failed restore keeps is sealed


def test_the_dump_a_failed_restore_keeps_is_sealed_with_the_backup_password(kit):  # noqa: F811
    backup.write_password("a-long-backup-password")
    dump = kit / "spoolwarden.dump"
    dump.write_bytes(b"PGDMP the dump")
    dump.with_name("spoolwarden.dump.manifest.xml").write_bytes(b"<manifest/>")
    kept = restore_flow._keep_enterprise_dump(dump)
    assert kept is not None and kept.name.endswith(".dump.enc") and backup_crypt.is_encrypted(kept)
    assert kept.with_name(kept.name + ".manifest.xml").read_bytes() == b"<manifest/>"
    assert sorted(p.name for p in kept.parent.glob("enterprise-restore-*")) == [kept.name, kept.name + ".manifest.xml"]
    opened = kit / "opened.dump"
    backup_crypt.decrypt_file(kept, opened, "a-long-backup-password")
    assert opened.read_bytes() == b"PGDMP the dump"
