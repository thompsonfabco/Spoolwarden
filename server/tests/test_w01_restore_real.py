"""A restore when it is really needed: a folder that is a mount of its own, the nightly file, and present data that is
damaged or missing."""
from __future__ import annotations

import os
import shutil
import tarfile
from pathlib import Path

import pytest
from test_backup import Runner, _spools, kit  # noqa: F401 - kit is a fixture

from spoolwarden import backup, backup_crypt, backup_io as bio, config
from spoolwarden.backup import restore_flow
from spoolwarden.inventory_backends import NATIVE_UNIT

PASSWORD = "another-long-password"  # encrypts the nightly file
NIGHT = "2026-11-09.tar.gz"  # the nightly file's name


def _restore(z: Path, **kw) -> tuple[int, str, list]:
    said: list[str] = []
    run = Runner()
    rc = backup.restore(z, yes=True, run=run, out=said.append, **kw)
    return rc, "\n".join(said), run.cmds


def _nightly(root: Path) -> Path:
    night = root / "backups" / NIGHT
    night.parent.mkdir(mode=0o700, exist_ok=True)
    night.touch(mode=0o600)     # backup.sh reserves the name first
    backup.archive.nightly_tar(night, night.parent, night)
    return night


def _lose_a_spool(root: Path) -> None:
    import sqlite3

    db = sqlite3.connect(root / "native" / "inventory.db")
    db.execute("delete from spool")
    db.commit()
    db.close()


def _kept(root: Path) -> list[Path]:
    return sorted((root / "backups").glob("present-data-*"))


def _working(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "backups").glob(".*")
                  if p.name.startswith((".restore-dec-", ".present-data-")) and p.is_dir())


# ---------------------------------------------------------------- a folder that is a mount of its own

def test_a_mounted_folder_is_refused_before_anything_is_stopped_or_written(kit, monkeypatch):  # noqa: F811
    z = backup.create()
    (kit / "state" / "devices.json").write_text("[]\n")
    point = str((kit / "state").resolve()).replace("\\", "\\134").replace(" ", "\\040")
    table = kit / "mountinfo"
    table.write_text(f"36 25 8:16 /hub {point} rw,relatime shared:1 - ext4 /dev/sdb rw\n")
    monkeypatch.setattr(bio, "MOUNTS", table, raising=False)
    before = sorted((kit / "backups").iterdir())
    rc, said, cmds = _restore(z)
    assert rc == 1 and str(kit / "state") in said and "mounted on its own" in said, said
    assert "{" not in said and NATIVE_UNIT in said, said
    for step in ("systemctl stop", "umount", "plain folder", "sudo install -d -m ", "Run this restore again", "copy",
                 "mount it"):
        assert step in said, said
    assert cmds == [] and sorted((kit / "backups").iterdir()) == before
    assert (kit / "state" / "devices.json").read_text() == "[]\n"
    assert not list(kit.glob(f"*{restore_flow.OLD}"))


def test_a_mount_inside_a_folder_is_refused_too(kit, monkeypatch):  # noqa: F811
    z = backup.create()
    (kit / "state" / "library").mkdir(exist_ok=True)
    point = str((kit / "state" / "library").resolve()).replace("\\", "\\134").replace(" ", "\\040")
    table = kit / "mountinfo"
    table.write_text(f"36 25 8:16 /hub {point} rw,relatime shared:1 - ext4 /dev/sdb rw\n")
    monkeypatch.setattr(bio, "MOUNTS", table)
    rc, said, cmds = _restore(z)
    assert rc == 1 and str(kit / "state" / "library") in said and "Nothing was changed" in said, said
    assert cmds == []


# ---------------------------------------------------------------- the nightly file

@pytest.mark.parametrize("encrypted", [False, True], ids=["plain", "encrypted"])
def test_the_nightly_file_is_restored_and_leaves_no_copy(kit, encrypted):  # noqa: F811
    spools = _spools(kit)
    night = _nightly(kit)
    args = {}
    if encrypted:
        plain, night = night, night.with_name(NIGHT + ".enc")
        backup_crypt.encrypt_file(plain, night, PASSWORD)
        plain.unlink()
        (kit / "password").write_text(PASSWORD + "\n")
        args = {"password_file": kit / "password"}
    _lose_a_spool(kit)
    rc, said, _ = _restore(night, **args)
    assert rc == 0, said
    assert _spools(kit) == spools and _working(kit) == []


def test_a_nightly_of_a_renamed_hub_is_told_as_another_machine(kit, monkeypatch):  # noqa: F811
    with monkeypatch.context() as m:
        m.setattr(backup.archive, "host", lambda: "oldbox")
        night = _nightly(kit)
    rc, said, _ = _restore(night)
    assert rc == 0 and "Backup of oldbox" in said and restore_flow.OLD_HUB_LINE in said, said


def test_a_nightly_of_a_newer_release_is_refused(kit, monkeypatch):  # noqa: F811
    with monkeypatch.context() as m:
        m.setattr(backup.archive, "__version__", "9.9.9")
        night = _nightly(kit)
    rc, said, cmds = _restore(night)
    assert rc == 1 and "made by Spoolwarden 9.9.9, newer than this" in said, said
    assert cmds == []


def test_another_tar_gz_is_refused_before_anything_is_stopped(kit):  # noqa: F811
    other = kit / "photos.tar.gz"
    (kit / "holiday.txt").write_text("x")
    with tarfile.open(other, "w:gz") as tf:
        tf.add(kit / "holiday.txt", "holiday.txt")
    rc, said, cmds = _restore(other)
    assert rc == 1 and "not a Spoolwarden backup" in said and "Nothing was changed" in said, said
    assert cmds == [] and _working(kit) == []


def test_a_nightly_file_that_is_cut_short_changes_nothing(kit):  # noqa: F811
    night = _nightly(kit)
    night.write_bytes(night.read_bytes()[:200])
    rc, said, cmds = _restore(night)
    assert rc == 1 and "nightly backup" in said and "Nothing was changed" in said, said
    assert cmds == [] and _working(kit) == []


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork to die as a killed run does")
def test_a_kill_in_the_conversion_leaves_the_hub_and_the_next_start_removes_the_copy(kit, monkeypatch):  # noqa: F811
    night = _nightly(kit)
    _lose_a_spool(kit)

    def die(_tar, out):
        out.write(b"half a zip")
        os._exit(9)

    with monkeypatch.context() as m:
        m.setattr(restore_flow, "from_daily", die)
        _killed(night)
    assert _spools(kit) == [] and _working(kit) != [] and _kept(kit) == []
    rc, said, _ = _restore(night)
    assert rc == 0 and _working(kit) == [], said


def _killed(z: Path) -> None:
    pid = os.fork()
    if pid == 0:
        try:
            _restore(z)
        finally:
            os._exit(1)
    assert os.waitpid(pid, 0)[1] >> 8 == 9


# ---------------------------------------------------------------- present data that is damaged or missing

def _remove(db: Path) -> None:
    db.unlink()


def _rubbish(db: Path) -> None:
    db.write_bytes(b"not a database " * 500)


@pytest.mark.parametrize("harm", [_remove, _rubbish], ids=["removed", "rubbish"])
def test_a_damaged_inventory_is_copied_as_it_is_and_restored_over(kit, harm):  # noqa: F811
    spools = _spools(kit)
    z = backup.create()
    db = kit / "native" / "inventory.db"
    harm(db)
    (kit / "native" / "inventory.db-journal").write_bytes(b"left over")
    harmed = db.read_bytes() if db.exists() else None
    (kit / "state" / "devices.json").write_text('[{"id": "since"}]\n')
    rc, said, _ = _restore(z)
    assert rc == 0, said
    assert _spools(kit) == spools and not (kit / "native" / "inventory.db-journal").exists()
    [kept] = _kept(kit)
    assert str(kept) in said and "as they are" in said, said
    held = bio.as_is_place(kept, db)
    assert (held.read_bytes() if held.exists() else None) == harmed
    assert bio.as_is_place(kept, db.with_name("inventory.db-journal")).read_bytes() == b"left over"
    assert bio.as_is_place(kept, kit / "state" / "devices.json").read_text() == '[{"id": "since"}]\n'
    if os.name == "posix":
        assert os.stat(kept).st_mode & 0o777 == 0o700
    assert _working(kit) == [] and not list((kit / "native").glob(f"*{restore_flow.OLD}"))


@pytest.mark.skipif(os.name != "posix", reason="links")
@pytest.mark.parametrize("linked", ["folder", "database"])
def test_sound_data_behind_a_link_is_refused_before_anything_is_stopped(kit, linked):  # noqa: F811
    z = backup.create()
    at = kit / "native" if linked == "folder" else kit / "native" / "inventory.db"
    elsewhere = kit / "elsewhere"
    at.rename(elsewhere)
    at.symlink_to(elsewhere)
    rc, said, cmds = _restore(z)
    assert rc == 1 and "through a link" in said and "Nothing was changed" in said, said
    assert cmds == [] and at.is_symlink() and _kept(kit) == [] and _working(kit) == []


def test_the_kept_folders_hold_no_password_and_no_master_key(kit):  # noqa: F811
    z = backup.create()
    _rubbish(kit / "native" / "inventory.db")
    etc = config.paths().etc
    (etc / "enterprise").mkdir(exist_ok=True)
    secrets = [etc / "backup_password", etc / "enterprise" / "master.key", etc / "enterprise" / "master.key.new"]
    for secret in secrets:
        secret.write_text("a-secret-of-this-hub\n")
    rc, said, _ = _restore(z)
    assert rc == 0, said
    [kept] = _kept(kit)
    assert not [s for s in secrets if bio.as_is_place(kept, s).exists()]


def test_it_refuses_when_the_copy_fails_too(kit, monkeypatch):  # noqa: F811
    z = backup.create()
    _rubbish(kit / "native" / "inventory.db")
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(1, 1, 0))
    rc, said, cmds = _restore(z)
    assert rc == 1 and "could not keep a backup of what is here first" in said and "Nothing was changed" in said, said
    assert "MB free are needed" in said, said
    assert cmds == [] and _kept(kit) == [] and _working(kit) == []


def test_another_reason_refuses_and_keeps_no_copy(kit, monkeypatch):  # noqa: F811
    z = backup.create()

    def refuse(**_k):
        raise backup.policy.PresentData("sound data, another failure")

    monkeypatch.setattr(restore_flow, "create", refuse)
    rc, said, cmds = _restore(z)
    assert rc == 1 and "sound data, another failure" in said, said
    assert cmds == [] and _kept(kit) == [] and _working(kit) == []


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork to die as a killed run does")
def test_a_kill_in_the_copy_leaves_the_hub_and_the_next_start_removes_the_part(kit, monkeypatch):  # noqa: F811
    z = backup.create()
    db = kit / "native" / "inventory.db"
    _rubbish(db)
    harmed = db.read_bytes()

    def die(*_a):
        os._exit(9)

    with monkeypatch.context() as m:
        m.setattr(bio, "_copy_one_as_is", die)
        _killed(z)
    assert db.read_bytes() == harmed and _kept(kit) == [] and _working(kit) != []
    rc, said, _ = _restore(z)
    assert rc == 0 and _working(kit) == [] and len(_kept(kit)) == 1, said


@pytest.mark.skipif(os.name != "posix", reason="links")
def test_the_copy_keeps_links_as_links_and_leaves_pipes_out(tmp_path):
    top = tmp_path / "top"
    (top / "sub").mkdir(parents=True)
    (top / "sub" / "f").write_text("x")
    os.chmod(top / "sub" / "f", 0o640)
    os.symlink("/etc/passwd", top / "link")
    os.symlink("/etc", top / "folder-link")
    os.mkfifo(top / "pipe")
    dest = tmp_path / "dest"
    bio.copy_as_is([top, tmp_path / "absent"], dest, skip=tmp_path / "none")
    got = bio.as_is_place(dest, top)
    assert os.readlink(got / "link") == "/etc/passwd" and os.readlink(got / "folder-link") == "/etc"
    assert (got / "sub" / "f").read_text() == "x" and os.stat(got / "sub" / "f").st_mode & 0o777 == 0o640
    assert not (got / "pipe").exists()


@pytest.mark.skipif(not Path("/proc/self/mountinfo").exists(), reason="the kernel's mount table")
def test_the_mount_table_is_read(tmp_path):
    found = bio.mounted_folders([Path("/proc"), tmp_path])
    assert found[0] == Path("/proc") and all(f.is_relative_to("/proc") for f in found)
