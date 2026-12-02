"""Rework cycle 2, builder restore: what a zip restore keeps of this Hub (RG-006, RG-007, RG-009) and its pre-checks
failing closed (RG-041).

Each test names in its docstring what it saw before the change."""
from __future__ import annotations

import os
import sqlite3
import zipfile
from pathlib import Path

import enterprise_seal
import pytest
from test_enterprise_pg_backup_restore import _release

from filament_kit import backup, backup_io, config
from filament_kit.enterprise.store import audit_spool, break_glass
from filament_kit.enterprise.store import restore as pg_restore

PASSWORD = "a-long-backup-password"
LKG = b'<?xml version="1.0" encoding="utf-8"?>\n<network-lkg version="1"><admin-allowlist/></network-lkg>\n'
BREAK_GLASS = (b'<break-glass version="1" login="off" set_at="2026-11-30T00:00:00Z" set_by="cli" '
               b'reason="outage"/>\n')


@pytest.fixture
def kit(tmp_path, monkeypatch, pg_store):
    db_xml = (Path(os.environ["FK_ETC"]) / "enterprise" / "database.xml").read_bytes()    # pg_db's: the dump uses it
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    (tmp_path / "etc" / "enterprise").mkdir()
    (tmp_path / "etc" / "enterprise" / "database.xml").write_bytes(db_xml)
    (tmp_path / "etc" / "cert.pem").write_bytes(b"CERT OF THE BACKUP\n")
    (tmp_path / "etc" / "key.pem").write_bytes(b"KEY OF THE BACKUP\n")
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_SPOOLMAN_DB", str(tmp_path / "spoolman" / "spoolman.db"))
    monkeypatch.setenv("FK_CREDSTORE", str(tmp_path / "credstore"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    for var in ("CREDENTIALS_DIRECTORY", "SPOOLWARDEN_SECRETS_KEY", "SPOOLWARDEN_KEY_MODE"):
        monkeypatch.delenv(var, raising=False)
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "kitbox")
    enterprise_seal.fast_scrypt(monkeypatch)
    cfg = config.load()
    cfg["modules"] = {"spoolman": True, "server": True, "enterprise": True}
    config.save(cfg)
    backup.write_password(PASSWORD)
    (tmp_path / "state" / "devices.json").write_text('[{"id": "d1"}]\n')
    (tmp_path / "spoolman").mkdir()
    db = sqlite3.connect(tmp_path / "spoolman" / "spoolman.db")
    db.execute("create table spool (id integer, name text)")
    db.execute("insert into spool values (1, 'E2E PLA')")
    db.commit()
    db.close()
    return tmp_path


def _this_hubs_files(kit: Path) -> dict[Path, bytes]:
    """This Hub's own copies, changed after the backup was made."""
    db_xml = kit / "etc" / "enterprise" / "database.xml"
    files = {
        db_xml: db_xml.read_bytes() + b"<!-- this Hub's -->\n",
        kit / "etc" / "key.pem": b"KEY OF THIS HUB\n",
        kit / "etc" / "cert.pem": b"CERT OF THIS HUB\n",
    }
    for path, data in files.items():
        path.write_bytes(data)
    return files


# ---------------------------------------------------------------- RG-006: host-bound files stay this Hub's


def test_rg006_verify_lists_database_xml_under_left_out(kit):
    """Before: database.xml, cert.pem and key.pem were items of the manifest, so a restore wrote the zip's."""
    z = _plain(backup.create(), kit)
    m = backup.verify(z)
    for name in ("enterprise/database.xml", "cert.pem", "key.pem"):
        assert f"etc/filament-kit/{name}" in m.left_out
        assert name not in m.etc_files()
    wide = backup.verify(z, with_host_files=True)
    assert {"enterprise/database.xml", "cert.pem", "key.pem"} <= set(wide.etc_files())
    assert "etc/filament-kit/enterprise/database.xml" not in wide.left_out


def test_rg006_a_pinned_zip_restore_keeps_this_hubs_database_xml_and_key_pem_byte_identical(kit):
    """Before: the zip's database.xml and key.pem replaced this Hub's."""
    z = backup.create()
    ours = _this_hubs_files(kit)
    (kit / "state" / "devices.json").write_text('[{"id": "d2"}]\n')
    said: list[str] = []
    assert backup.restore(z, yes=True, run=lambda cmd: 0, out=said.append) == 0, said
    for path, data in ours.items():
        assert path.read_bytes() == data, path
    assert (kit / "state" / "devices.json").read_text() == '[{"id": "d1"}]\n'       # the rest is the backup's
    assert any("keeps its own setup code, certificate and database connection" in s for s in said), said


def test_rg006_with_host_files_brings_the_backups_back(kit):
    z = backup.create()
    _this_hubs_files(kit)
    assert backup.restore(z, yes=True, run=lambda cmd: 0, with_host_files=True) == 0
    assert (kit / "etc" / "key.pem").read_bytes() == b"KEY OF THE BACKUP\n"
    assert (kit / "etc" / "cert.pem").read_bytes() == b"CERT OF THE BACKUP\n"
    assert b"this Hub's" not in (kit / "etc" / "enterprise" / "database.xml").read_bytes()


# ---------------------------------------------------------------- RG-009 / RG-007: spools, network-lkg, break-glass


def _spooled(kit: Path) -> dict[Path, bytes]:
    for source in ("root", "service"):
        audit_spool.spool_event(kind="audit.restored", severity="high",
                                subject={"type": "database", "id": "restore", "name": "enterprise"},
                                actor={"type": "cli", "id": "restore", "name": "restore"},
                                data={"outcome": "refused", "reason": f"probe {source}"}, source=source)
    out = {}
    for source in ("root", "service"):
        folder = audit_spool.spool_dir(source)
        out.update({p: p.read_bytes() for p in folder.iterdir() if p.is_file() and p.name.endswith(".xml")})
    assert len([p for p in out if not p.name.startswith(".")]) >= 2
    return out


def _drained(pg_role_conn, spool_ids: set[str]) -> set[str]:
    conn = pg_role_conn("sw_owner")
    try:
        rows = conn.execute("SELECT spool_id::text FROM audit.spool_seen WHERE spool_id::text = ANY (%s)",
                            (sorted(spool_ids),)).fetchall()
    finally:
        _release(conn)
    return {str(r[0]) for r in rows}


def test_rg009_rg007_a_zip_restore_keeps_spooled_events_network_lkg_and_break_glass(kit, pg_role_conn):
    """Before: the spools, network-lkg.xml and break-glass.xml went with the old etc/ and state folders."""
    z = backup.create()
    spooled = _spooled(kit)
    ent = kit / "etc" / "enterprise"
    (ent / "network-lkg.xml").write_bytes(LKG)
    (ent / "break-glass.xml").write_bytes(BREAK_GLASS)
    said: list[str] = []
    assert backup.restore(z, yes=True, run=lambda cmd: 0, out=said.append) == 0, said
    assert (ent / "network-lkg.xml").read_bytes() == LKG
    assert (ent / "break-glass.xml").read_bytes() == BREAK_GLASS
    # each spooled event is still a file (as it was, or set aside as refused by a drain) or a drained row
    missing = {p for p, data in spooled.items()
               if not any(f.is_file() and f.read_bytes() == data for f in (p, p.with_name(p.name + ".refused")))}
    event_files = {p for p in missing if not p.name.startswith(".")}
    ids = {"-".join(p.stem.split("-")[-5:]) for p in event_files}         # <time>-<spool id>.xml
    lost = sorted(p.name for p in event_files)
    assert not event_files or _drained(pg_role_conn, ids) == ids, f"spooled events lost: {lost}"


def test_rg009_a_break_glass_the_restore_cannot_put_back_is_a_security_event(kit, monkeypatch):
    """Before: an active break-glass ended with the swap and nothing said so."""
    z = backup.create()
    bg = kit / "etc" / "enterprise" / "break-glass.xml"
    bg.write_bytes(BREAK_GLASS)
    real = backup_io.write_atomic

    def refuse_break_glass(path, data, mode):
        if Path(path).name == "break-glass.xml":
            raise PermissionError(13, "refused for the test")
        return real(path, data, mode)
    monkeypatch.setattr(backup.bio, "write_atomic", refuse_break_glass)
    seen: list[dict] = []
    monkeypatch.setattr(break_glass, "_emit_break_glass_event", lambda **kw: seen.append(kw))
    said: list[str] = []
    assert backup.restore(z, yes=True, run=lambda cmd: 0, out=said.append) == 1
    assert [e["severity"] for e in seen] == ["high"] and "dropped by a restore" in seen[0]["reason"], seen
    assert any("could not be put back" in s and backup.OLD in s for s in said), said
    old = kit / ("etc" + backup.OLD)
    assert (old / "enterprise" / "break-glass.xml").read_bytes() == BREAK_GLASS        # kept, not deleted


# ---------------------------------------------------------------- RG-041: the pre-checks fail closed


def test_rg041_a_pre_check_that_raises_refuses_with_nothing_changed(kit, monkeypatch):
    """Before: the exception was logged and the files were swapped in; the database step then failed after them."""
    z = backup.create()
    (kit / "state" / "devices.json").write_text('[{"id": "d2"}]\n')

    def broken(_dump, check_only=False):
        raise RuntimeError("the check cannot decide")
    monkeypatch.setattr(backup.bio, "enterprise_restore", broken)
    ran: list[list[str]] = []
    said: list[str] = []
    assert backup.restore(z, yes=True, run=lambda cmd: ran.append(cmd) or 0, out=said.append) == 1
    assert any("could not be checked" in s and "Nothing was changed" in s for s in said), said
    assert ran == []
    assert (kit / "state" / "devices.json").read_text() == '[{"id": "d2"}]\n'


def test_rg041_an_unreadable_restore_row_refuses_a_zip_with_a_dump(kit, monkeypatch):
    """Before: a database that could not be read counted as "no unfinished restore"."""
    monkeypatch.setattr(pg_restore, "restore_pending_row", lambda *a, **k: None)
    assert "cannot be read" in backup_io.enterprise_restore_unfinished(True, has_dump=True)
    assert backup_io.enterprise_restore_unfinished(True, has_dump=False) == ""


def test_rg041_the_last_admin_check_records_a_refusal_when_it_cannot_decide(kit, monkeypatch, tmp_path):
    """Before: an exception left no event; the zip restore went on as if the check had passed."""
    z = backup.create()
    with zipfile.ZipFile(_plain(z, tmp_path)) as zf:
        dump = tmp_path / "check.dump"
        dump.write_bytes(zf.read("enterprise/spoolwarden.dump"))

    from filament_kit.enterprise.store import errors as store_errors
    from filament_kit.enterprise.store.restore import steps as restore_steps

    def no_live(*_a, **_k):
        raise store_errors.StoreUnavailable("the live database cannot be read")
    monkeypatch.setattr(pg_restore, "_capture_live_state", no_live)
    recorded: list[str] = []
    monkeypatch.setattr(restore_steps, "_record_refused_restore", lambda reason, sha: recorded.append(reason))
    with pytest.raises(store_errors.StoreUnavailable):
        pg_restore.last_admin_refusal(dump)
    assert len(recorded) == 1 and "could not be checked" in recorded[0], recorded


def _plain(z: Path, tmp_path: Path) -> Path:
    from filament_kit import backup_crypt
    if not backup_crypt.is_encrypted(z):
        return z
    out = tmp_path / "plain.zip"
    backup_crypt.decrypt_file(z, out, PASSWORD)
    return out
