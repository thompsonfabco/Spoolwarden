"""The page helper runs under ProtectSystem=strict: it may write only what its unit's ReadWritePaths lists. Each test
makes every other folder of a Hub read-only (the real folders mapped to temporary ones) and runs the helper steps of
one console screen, so a write outside the list fails here as it did on a 0.8.0 Hub (F-15-1)."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest

from spoolwarden import backup, config, hostlayout, inventory_migration as mig
from spoolwarden.helper import ops_backup, ops_system
from test_backup import kit  # noqa: F401  (a Hub's folders with a native inventory)
from test_inventory_migration import _spoolman_db, jobs, native  # noqa: F401  (a native Hub with the job start recorded)

UNIT = next((Path(__file__).resolve().parents[2] / "install" / "systemd").glob("*-setup@.service"))  # the page helper's unit
pytestmark = pytest.mark.skipif(os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                                reason="needs POSIX permissions that a non-root user cannot bypass")  # whole-module skip


def _read_write_paths() -> set[str]:
    """The paths the unit lists in ReadWritePaths (a leading `-` only means the folder may be missing)."""
    found = re.findall(r"^ReadWritePaths=(.*)$", UNIT.read_text(encoding="utf-8"), re.M)
    return {p.lstrip("-") for line in found for p in line.split()}


@pytest.fixture
def sandbox():
    """`lock(folders)` makes every folder of the Hub (`folders`: etc, backups, state, store) read-only unless the unit's
    ReadWritePaths lists it; undone when the test ends."""
    locked: list[Path] = []

    def lock(folders: dict[str, Path]) -> None:
        store = folders["store"]
        open_folders = []
        for path in sorted(_read_write_paths()):
            if path == hostlayout.ETC_DIR:
                open_folders.append(folders["etc"])
            elif path == "/etc/spoolwarden-authority":
                open_folders.append(folders["etc"].with_name("spoolwarden-authority"))
            elif path == hostlayout.BACKUPS_DIR:
                open_folders.append(folders["backups"])
            else:       # a path under /var/lib would let the root helper write a folder the Hub user owns: do not add one
                pytest.fail(f"the helper unit lists a new writable path: {path}")
        assert len(open_folders) == 3, "the helper may write only settings, authority and root-only backups"
        for fake in open_folders:
            fake.mkdir(parents=True, exist_ok=True)
        for fake in [*folders.values(), store.parent]:
            for folder in [fake, *(p for p in fake.rglob("*") if p.is_dir())]:
                if any(o == folder or o in folder.parents for o in open_folders):
                    continue                # a folder the unit lists, or one inside it, stays writable
                folder.chmod(0o555)
                locked.append(folder)

    yield lock
    for folder in locked:
        folder.chmod(0o755)


def _hub_folders() -> dict[str, Path]:
    """This test's Hub folders by role."""
    paths = config.paths()
    return {"etc": paths.etc, "backups": paths.backups, "state": paths.state, "store": mig.native_db().parent}


def test_the_console_inventory_import_steps_write_only_where_the_helper_may(jobs, tmp_path, monkeypatch, sandbox):  # noqa: F811
    stage = config.paths().state / "inventory-upload"
    stage.mkdir(parents=True, exist_ok=True)
    good = _spoolman_db(tmp_path / "good.db")
    (stage / "import.bin").write_bytes(good.read_bytes())
    monkeypatch.setattr(config, "uid_of", lambda user: os.getuid())
    sandbox(_hub_folders())
    assert ops_system._inventory_file_upload({})["size"] == good.stat().st_size
    ops_system._job({"name": "inventory_import_file", "confirm": "import"})
    ops_system._job({"name": "inventory_import_url", "confirm": "import", "url": "http://192.0.2.7:7912"})
    ops_system._job({"name": "klipper_compat", "action": "disable"})
    assert mig.request_path().is_file() and mig.request_path().parent == config.paths().backups
    assert mig.inventory_file_path().parent == config.paths().backups


def test_the_console_backup_and_restore_helper_steps_write_only_where_the_helper_may(kit, monkeypatch, sandbox):  # noqa: F811
    z = backup.create(kit / "elsewhere")
    backup.uploaded().parent.mkdir(parents=True, exist_ok=True)
    backup.uploaded().write_bytes(z.read_bytes())
    backup.create()                                           # a retained backup to list, open and check
    backup.backups_dir().mkdir(parents=True, exist_ok=True)
    sandbox(_hub_folders())
    monkeypatch.setattr(ops_backup._jobs, "_not_applying", lambda: None)
    assert ops_backup._restore_pin({})["sha256"]
    ops_backup._restore_forget({})
    rows = ops_backup._backup_list({})["backups"]
    assert rows
    fd = ops_backup._backup_open({"name": rows[0]["name"]})["fd"]
    os.close(fd)
    assert ops_backup._backup_assurance({"mode": "verify", "name": rows[0]["name"]})
    ops_backup._backup_keep({"days": 9})
    ops_backup._backup_password_set({"password": "a long enough password"})
    ops_backup._backup_password_remove({})
