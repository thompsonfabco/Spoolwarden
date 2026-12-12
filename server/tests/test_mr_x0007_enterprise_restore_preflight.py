"""X0007: a Home Hub cannot report success for a restore that needs Enterprise PostgreSQL."""
from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
import zipfile

from spoolwarden import backup, backup_crypt
from test_backup import Runner, _rewrite, kit  # noqa: F401 - shared Home Hub fixture


def _add_enterprise_dump(source, destination):
    """Make a structurally valid archive with a stand-in PostgreSQL dump and a matching manifest digest."""
    dump = b"PostgreSQL dump fixture"

    def add_member(name, data):
        if name != "manifest.xml":
            return data
        manifest = ET.fromstring(data)
        ET.SubElement(manifest.find("modules"), "module", name="enterprise")
        ET.SubElement(manifest, "enterprise-db", sha256=hashlib.sha256(dump).hexdigest(), size=str(len(dump)))
        return ET.tostring(manifest, encoding="utf-8", xml_declaration=True)

    _rewrite(source, destination, add_member)
    with zipfile.ZipFile(destination, "a") as archive:
        archive.writestr("enterprise/spoolwarden.dump", dump)


def test_x0007_home_refuses_encrypted_enterprise_archive_before_changing_anything(kit):
    plain = kit / "enterprise.zip"
    _add_enterprise_dump(backup.create(), plain)
    assert backup.verify(plain).enterprise_db is not None
    archive = kit / "enterprise.zip.enc"
    password = "test-only-backup-password"
    backup_crypt.encrypt_file(plain, archive, password)

    devices = kit / "state" / "devices.json"
    devices.write_bytes(b'[]\n')
    settings = kit / "etc" / "config.xml"
    inventory = kit / "native" / "inventory.db"
    before = {p: p.read_bytes() for p in (devices, settings, inventory)}
    kept = sorted((kit / "backups").iterdir())
    run = Runner()
    said: list[str] = []

    assert backup.restore(archive, yes=True, password=password, run=run, out=said.append) == 1, said
    assert any("set up Enterprise on this Hub" in line and "Nothing was changed" in line for line in said), said
    assert run.cmds == []
    assert {p: p.read_bytes() for p in before} == before
    assert sorted((kit / "backups").iterdir()) == kept


def test_x0007_home_archive_without_enterprise_dump_still_restores(kit):
    archive = backup.create()
    devices = kit / "state" / "devices.json"
    original = devices.read_bytes()
    devices.write_bytes(b'[]\n')

    assert backup.restore(archive, yes=True, run=Runner()) == 0
    assert devices.read_bytes() == original
