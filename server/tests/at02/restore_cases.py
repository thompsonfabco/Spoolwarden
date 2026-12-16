"""Refuse unsafe archive restores before the first service stop, file swap or dump application."""
from __future__ import annotations

import os

import pytest

from .pg_fixture import bind, checked_xml, isolated_pg_paths, load_rig, pin_etc, second_cluster  # noqa: F401
from test_backup import Runner
from test_enterprise_c2r_restore_zip import PASSWORD, _plain, kit  # noqa: F401 - real encrypted Hub backup fixture

from spoolwarden import backup, backup_io, config, datastore_mode as dm
from spoolwarden.enterprise.store import conninfo

# Prepare the source archive on today's Enterprise layout, before any cutover.
pytestmark = [pytest.mark.datastore_legacy_split, pytest.mark.skipif(os.name != "posix", reason="Linux Hub only")]


@pytest.fixture(autouse=True)
def _archive_paths(isolated_pg_paths, pg_store, tmp_path, monkeypatch):
    # kit copies the database configuration into its own settings directory, then
    # redirects the legacy alias there. Point the preferred alias at that destination first.
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    assert checked_xml(tmp_path) == tmp_path / "etc" / "enterprise" / "database.xml"
    for name in ("STATE", "OPT", "WEB_STATE", "BACKUPS", "CREDSTORE", "NATIVE_INVENTORY_DB"):
        monkeypatch.delenv(f"SPOOLWARDEN_{name}", raising=False)


def _cut_over(pg_role_conn):
    rig = load_rig()
    with pg_role_conn("postgres") as conn:
        conn.execute(rig.SINGLETON_DDL_PATH.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) "
                     "VALUES ('installed-after-backup', 1, 1)")
        database, system = conn.execute(
            "SELECT current_database(), system_identifier::text FROM pg_control_system()").fetchone()
    assert dm.probe_database(conninfo.database_xml_path())[0] == dm.DB_ROW
    return {"database": database, "system_identifier": system,
            "generation": 1, "cutover_id": "installed-after-backup"}


def _refused(root, archive, monkeypatch, reason, *, with_host_files=False):
    def unexpected(*args, **kwargs):
        pytest.fail("reached a destructive restore step")

    monkeypatch.setattr(backup.restore_flow, "_stop_kit", unexpected)
    monkeypatch.setattr(backup.restore_flow, "_swap_in_archive", unexpected)
    monkeypatch.setattr(backup_io, "enterprise_restore", unexpected)
    devices = root / "state" / "devices.json"
    devices.write_bytes(b'[{"id":"after-backup"}]\n')
    paths = [devices, root / "etc" / "config.xml", root / "native" / "inventory.db",
             conninfo.database_xml_path(), dm.record_path()]

    def snapshot():
        return [(p.stat().st_ino, p.read_bytes()) if p.exists() else None for p in paths]

    run, messages = Runner(), []
    before = snapshot()
    kept = sorted((root / "backups").iterdir())
    rc = backup.restore(archive, yes=True, password=PASSWORD, with_host_files=with_host_files,
                        run=run, out=messages.append)
    assert rc == 1 and not run.cmds, messages
    assert any(reason in line and "Nothing was changed" in line for line in messages), messages
    assert snapshot() == before and sorted((root / "backups").iterdir()) == kept


@pytest.mark.parametrize("scenario", ["pre-cutover", "modeless", "remote", "host-files", "unconfigured"])
def test_at02_6_destination(kit, pg_role_conn, monkeypatch, scenario):
    assert dm.read_mode().mode == dm.LEGACY_SPLIT
    xml = pin_etc(kit, monkeypatch)
    assert dm.probe_database(xml)[0] == dm.DB_NO_ROW
    archive = backup.create()
    manifest = backup.verify(_plain(archive, kit), with_host_files=True)
    assert manifest.enterprise_db is not None and "enterprise/database.xml" in manifest.etc_files()
    if scenario == "unconfigured":  # AT02-6b
        cfg = config.load()
        cfg["modules"] = {"server": True}
        config.save(cfg)
        checked_xml(kit).unlink()
        _refused(kit, archive, monkeypatch, "set up Enterprise on this Hub")
    elif scenario == "remote":
        with second_cluster(kit, remote=True):
            _refused(kit, archive, monkeypatch, "cutover row")
    else:
        installed = _cut_over(pg_role_conn)
        if scenario == "host-files":
            # The archive names the now-bound source. The new Hub has only a fresh local database.
            with second_cluster(kit, remote=False):
                _refused(kit, archive, monkeypatch, "--with-host-files", with_host_files=True)
        elif scenario == "pre-cutover":
            bind(installed, 1)
            _refused(kit, archive, monkeypatch, "sealed_source")
        else:
            # The current manifest has no trusted datastore metadata. A row alone must stop it.
            _refused(kit, archive, monkeypatch, "cutover row")


@pytest.mark.parametrize("mode", [dm.LEGACY_SPLIT, dm.ENTERPRISE_PG])
def test_at02_7_restore_admin_floor(kit, pg_role_conn, monkeypatch, mode):
    """A verified restore that disables Enterprise still needs the built-in administrator after settings loss."""
    from spoolwarden.helper import access

    pin_etc(kit, monkeypatch)
    assert dm.read_mode().mode == dm.LEGACY_SPLIT
    cfg = config.load()
    cfg["modules"] = {"server": True}
    config.save(cfg)
    archive = _plain(backup.create(), kit)
    manifest = backup.verify(archive, with_host_files=False)
    assert manifest.enterprise_db is None and "enterprise" not in (manifest.modules or [])
    monkeypatch.setattr(backup, "pending", lambda: archive)
    request = {"name": "restore", "with_host_files": False, "sha256": backup_io.sha256_file(archive)}

    # A damaged or mismatched pending file would always require an administrator, even here.
    assert not access._enterprise_requires_admin("job", request)
    cfg["modules"]["enterprise"] = True
    config.save(cfg)
    if mode == dm.ENTERPRISE_PG:
        bind(_cut_over(pg_role_conn), 1)
    assert access._enterprise_requires_admin("job", request)
    # Simulate settings loss without removing the installed Enterprise database configuration.
    (kit / "etc" / "config.xml").unlink()
    (kit / "etc" / "config.json").unlink(missing_ok=True)
    assert "modules" not in config.load_raw()
    assert (kit / "etc" / "enterprise" / "database.xml").is_file()
    assert dm.read_mode().mode == mode and dm.enterprise_auth_forced()
    assert access._enterprise_requires_admin("job", request)
