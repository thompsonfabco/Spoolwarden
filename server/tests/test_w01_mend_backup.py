"""The backup mends of the full review (D2, S1, B2, B3): a large backup restores, a kept dump is sealed, leftover
folders name the way on, and the nightly works in the backups folder."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from test_backup import _verify_mod, kit  # noqa: F401 - fixture
from spoolwarden import backup, backup_crypt
from spoolwarden.backup import restore_flow
from spoolwarden.enterprise.store.restore import bound_run
from spoolwarden.enterprise.store.restore.journal import Refused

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

# ---------------------------------------------------------------- B2: leftover folders name the way on


def _moves(text: str) -> list[list[str]]:
    """The source and destination of each `sudo mv` line of a message."""
    return [line.split()[2:] for line in text.splitlines() if line.strip().startswith("sudo mv ")]


def test_a_refused_restore_names_each_leftover_folder_and_the_command(kit):  # noqa: F811
    z = backup.create()
    old, new = kit / "etc.fk-restore-old", kit / "state.fk-restore-new"
    old.mkdir(mode=0o700)
    new.mkdir(mode=0o700)
    said: list[str] = []
    assert backup.restore(z, yes=True, run=lambda cmd: 0, out=said.append) == 1, said
    moves = _moves("\n".join(said))
    assert [m[0] for m in moves] == [str(old), str(new)] and "restore again" in "\n".join(said), said
    for source, dest in moves:      # what the person runs
        Path(source).rename(dest)
    assert backup.restore(z, yes=True, run=lambda cmd: 0, out=said.append) == 0, said


def test_the_database_restore_names_the_leftover_folder_and_the_command(kit):  # noqa: F811
    old = kit / "etc.fk-restore-old"
    old.mkdir(mode=0o700)
    with pytest.raises(Refused) as refused:
        bound_run._no_unresolved_folders()
    assert _moves(str(refused.value))[0][0] == str(old), str(refused.value)


def test_a_missing_folder_gets_its_earlier_one_back(tmp_path):
    (tmp_path / "etc.fk-restore-old").mkdir()
    advice = restore_flow._leftover_advice({"etc/filament-kit": tmp_path / "etc"})
    assert _moves(advice) == [[str(tmp_path / "etc.fk-restore-old"), str(tmp_path / "etc")]]
