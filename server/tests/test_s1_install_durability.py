"""What the backup code writes is on the disk before it counts as written: a failed sync is an error, never ignored, and a
rename is followed by a sync of its folder (RTA-X0030, RTA-X0129)."""
from __future__ import annotations

import errno
import io
import os
import stat

import pytest

from spoolwarden import backup_io as bio, config
from test_backup import kit  # noqa: F401  (a Hub's folders with a native inventory)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="fsync of a folder is POSIX")  # whole-module skip


@pytest.fixture
def syncs(monkeypatch):
    """Every fsync of this test as (is a folder, the path behind the descriptor), the real fsync still done."""
    seen = []
    real = os.fsync

    def record(fd):
        seen.append((stat.S_ISDIR(os.fstat(fd).st_mode), os.readlink(f"/proc/self/fd/{fd}")))
        return real(fd)

    monkeypatch.setattr(os, "fsync", record)
    return seen


def test_x0030_a_sync_that_fails_on_a_file_is_raised(kit, monkeypatch):  # noqa: F811
    def broken(fd):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "fsync", broken)
    target = config.paths().etc / "durable.bin"
    with pytest.raises(OSError, match="Input/output"):
        bio.write_file(target, b"data")
    with pytest.raises(OSError, match="Input/output"):
        bio.write_atomic(config.paths().etc / "atomic.bin", b"data", 0o600)


def test_x0030_a_file_object_that_cannot_be_synced_is_only_flushed(tmp_path):
    bio.write_all(io.BytesIO(), b"in memory")                 # no descriptor
    r, w = os.pipe()
    try:
        with os.fdopen(w, "wb") as fh:
            bio.write_all(fh, b"through a pipe")              # fsync of a pipe: EINVAL
    finally:
        os.close(r)


def test_x0030_the_folder_is_synced_after_the_rename(kit, syncs):  # noqa: F811
    etc = config.paths().etc
    bio.write_file(etc / "durable.bin", b"data")
    assert (True, str(etc)) in syncs
    syncs.clear()
    bio.write_atomic(etc / "atomic.bin", b"data", 0o600)
    assert (True, str(etc)) in syncs


def test_x0129_an_unencrypted_backup_is_synced_before_and_after_its_rename(kit, syncs, monkeypatch):  # noqa: F811
    from spoolwarden import backup
    renamed = []
    real = bio.replace

    def replace(src, dst):
        renamed.append((len(syncs), str(src), str(dst)))
        return real(src, dst)

    monkeypatch.setattr(bio, "replace", replace)
    out = backup.create(now=1762700000.0)
    before, part, done = next(r for r in renamed if r[2] == str(out))
    assert (False, part) in syncs[:before]                       # the zip's data before its finished name
    assert (True, str(out.parent)) in syncs[before:]             # the backups folder after the rename
