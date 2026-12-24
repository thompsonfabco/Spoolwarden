"""What a restart needs is on disk before the apply goes on: a file's content before its rename, then the folder's entry.
The calls are watched in their order (POSIX: a folder cannot be opened for an fsync on Windows)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from spoolwarden.apply import systemd_units
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store import cluster

pytestmark = pytest.mark.skipif(os.name == "nt", reason="a folder's fsync is POSIX")  # not where a folder cannot be opened


@pytest.fixture
def calls(monkeypatch):
    """The fsyncs and renames of the code under test, in order: ("fsync", path) and ("rename", new path)."""
    seen: list[tuple[str, str]] = []  # what was called, on what
    fsync, replace = os.fsync, os.replace

    def watched_fsync(fd):
        seen.append(("fsync", os.readlink(f"/proc/self/fd/{fd}")))
        fsync(fd)

    def watched_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        folder = os.readlink(f"/proc/self/fd/{dst_dir_fd}") + "/" if dst_dir_fd is not None else ""
        seen.append(("rename", folder + os.fspath(dst)))

    monkeypatch.setattr(os, "fsync", watched_fsync)
    monkeypatch.setattr(os, "replace", watched_replace)
    return seen


def assert_durable(seen: list[tuple[str, str]], path: Path) -> None:
    """Content, rename, folder entry, in that order (the temporary file is named after the file)."""
    renamed = seen.index(("rename", str(path)))
    assert any(what == "fsync" and Path(on).parent == path.parent and path.name in Path(on).name and on != str(path.parent)
               for what, on in seen[:renamed]), seen
    assert ("fsync", str(path.parent)) in seen[renamed:], seen


def test_a_unit_drop_in_and_its_new_folder_are_on_disk(tmp_path, calls):
    root = tmp_path.resolve()
    (root / "etc/systemd/system").mkdir(parents=True)
    ex = systemd_units._Exec(lambda cmd: None, root, root)
    path = ex.write("/etc/systemd/system/spoolwarden.service.d/40-enterprise-db.conf", b"[Service]\n", 0o644)
    assert_durable(calls, path)
    assert ("fsync", str(path.parent.parent)) in calls      # the new folder's own name
    assert path.read_bytes() == b"[Service]\n" and path.stat().st_mode & 0o777 == 0o644


def test_a_file_given_to_another_owner_is_synced_after_that(tmp_path, calls):
    root = tmp_path.resolve()
    ex = systemd_units._Exec(lambda cmd: calls.append(("run", cmd[0])), root, root)
    ex.dry = False
    path = ex.write("/etc/kit.conf", b"x\n", 0o644, "root:root")
    assert ("fsync", str(path)) in calls[calls.index(("run", "chown")):], calls


def test_a_postgresql_settings_file_is_on_disk_with_its_name(tmp_path, calls):
    folder = tmp_path.resolve()
    path = folder / "pg_hba.conf"
    dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        cluster._write_pg_file_at(dfd, path.name, b"local all all peer\n", 0o640, None, where=path)
    finally:
        os.close(dfd)
    assert_durable(calls, path)


def test_a_key_file_is_on_disk_with_its_name(tmp_path, calls):
    path = tmp_path.resolve() / "web.key"
    secrets_store._write_root_file(path, b"key\n", 0o600)
    assert_durable(calls, path)
