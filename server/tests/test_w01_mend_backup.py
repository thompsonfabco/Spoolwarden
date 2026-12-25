"""The backup mends of the full review (D2, S1, B2, B3): a large backup restores, a kept dump is sealed, leftover
folders name the way on, and the nightly works in the backups folder."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from test_backup import _verify_mod, kit  # noqa: F401 - fixture
from spoolwarden import backup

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
