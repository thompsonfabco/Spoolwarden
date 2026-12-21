"""A restore that was killed leaves its work folder; the next one removes it, and never a running one's."""
from __future__ import annotations

import os

import pytest

from spoolwarden.backup import policy
from spoolwarden.enterprise.store.restore import command

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the database restore runs on Linux only")


def test_a_dead_restores_folder_goes_and_a_running_ones_stays(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "_scratch_parent", lambda: tmp_path)
    dead = tmp_path / ".restore-db-dead"
    other = tmp_path / "backup-1"
    for folder in (dead, other):
        folder.mkdir()
        (folder / "database.dump").write_bytes(b"x")
    (tmp_path / ".restore-db-link").symlink_to(other)
    with command._work_folder() as running:
        (running / "archive.zip").write_bytes(b"x")
        command._remove_dead_work()
        assert not dead.exists()
        assert (running / "archive.zip").is_file() and (other / "database.dump").is_file()
    assert not running.exists()
