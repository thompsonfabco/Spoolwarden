"""`enterprise db restore ZIP`: the Enterprise database of the backup of a Hub not on PostgreSQL, taken out of the zip
(D950). Before the change every one of these zips was handed to pg_restore as a dump."""
from __future__ import annotations

import shlex
import zipfile
from pathlib import Path

import pytest
from test_enterprise_c2r_restore_zip import PASSWORD, _plain, kit  # noqa: F401 - kit is a fixture
from test_enterprise_pg_backup_restore import _release, _seed_local_user, _seed_policy
from test_enterprise_pg_cli import _run_cli

from spoolwarden import backup, backup_crypt, config
from spoolwarden.enterprise.store import restore as pg_restore

NOT_EMPTY = "has no users or service accounts"      # the refusal of an empty database without --disaster


def _query(pg_role_conn, sql: str) -> list[tuple]:
    conn = pg_role_conn("sw_owner")
    try:
        cur = conn.execute(sql)
        rows = cur.fetchall() if cur.description else []
        conn.commit()
    finally:
        _release(conn)
    return rows


def _users(pg_role_conn) -> list[str]:
    return [row[0] for row in _query(pg_role_conn, "SELECT username FROM identity.app_user ORDER BY username")]


def _backup_then_empty(pg_role_conn) -> Path:
    """The backup of a Hub with one administrator, who has an authenticator; the database is then a new machine's."""
    conn = pg_role_conn("sw_owner")
    _seed_policy(conn, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(conn, user_id="usr_zip00000000001", username="alice", role_id="administrator")
    cred = conn.execute("INSERT INTO identity.credential (user_id, type, state, name) "
                        "VALUES ('usr_zip00000000001', 'totp', 'active', 'phone') RETURNING id").fetchone()[0]
    conn.execute("INSERT INTO identity.credential_totp (credential_id, type, seed_enc) VALUES (%s, 'totp', %s)",
                 (cred, "enc:v2:QUJD"))     # sealed by another machine's key
    conn.commit()
    _release(conn)
    z = backup.create()
    _query(pg_role_conn, "DELETE FROM identity.app_user")
    return z


def _leftovers(kit: Path) -> list[str]:
    return sorted(p.name for p in (kit / "backups").iterdir() if p.name.startswith((".restore", "restore-")))


def _db_restore(monkeypatch, capsys, *args: str) -> tuple[int, str]:
    rc, out, err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "restore", *args, "-y"])
    return rc, " ".join((out + err).split())        # the CLI wraps its messages


@pytest.mark.parametrize("encrypted", [False, True], ids=["plain", "encrypted"])
def test_a_backup_zip_is_restored_with_disaster_and_refused_without(
    kit, pg_role_conn, monkeypatch, capsys, encrypted,  # noqa: F811
):
    z = _plain(_backup_then_empty(pg_role_conn), kit)
    args: list[str] = []
    if encrypted:
        plain, z = z, kit / "hub backup.zip.enc"
        backup_crypt.encrypt_file(plain, z, "another-long-password")
        (kit / "password").write_text("another-long-password\n")
        args = ["--password-file", str(kit / "password")]
    named = shlex.quote(str(z))

    rc, said = _db_restore(monkeypatch, capsys, str(z), *args)
    assert rc == 1 and NOT_EMPTY in said, said
    assert f"enterprise db restore {named} --disaster" in said and f"spoolwarden restore {named}" in said, said
    assert _users(pg_role_conn) == [] and _leftovers(kit) == []

    rc, said = _db_restore(monkeypatch, capsys, str(z), "--disaster", *args)
    assert rc == 0 and "restored (disaster)" in said, said
    assert _users(pg_role_conn) == ["alice"]
    assert "for: alice." in said and "enterprise reset-mfa" in said, said
    assert [n for n in _leftovers(kit) if n.startswith(".restore")] == []


def _without_database(kit: Path, z: Path) -> Path:
    cfg = config.load()
    cfg["modules"] = {"server": True}
    config.save(cfg)
    return _plain(backup.create(), kit)


def _of_postgresql(kit: Path, z: Path) -> Path:
    out = kit / "postgresql.zip"
    with zipfile.ZipFile(z) as src, zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "manifest.xml":
                assert b'mode="' in data
                data = data.replace(b'mode="LEGACY_SPLIT"', b'mode="ENTERPRISE_PG"')
                assert b'mode="ENTERPRISE_PG"' in data
            dst.writestr(info, data)
    return out


def _damaged(kit: Path, z: Path) -> Path:
    out = kit / "damaged.zip"
    out.write_bytes(z.read_bytes()[: z.stat().st_size // 2])
    return out


def _wrong_password(kit: Path, z: Path) -> Path:
    out = kit / "locked.zip.enc"
    backup_crypt.encrypt_file(z, out, "a-password-nobody-gives")
    return out


@pytest.mark.parametrize("make, words", [
    (_without_database, "holds no Enterprise database; restore it with: sudo spoolwarden restore "),
    (_of_postgresql, "Hub on PostgreSQL; restore it with: sudo spoolwarden restore "),
    (_damaged, "not a zip file"),
    (_wrong_password, "password"),
], ids=["no-database", "postgresql", "damaged", "wrong-password"])
def test_a_zip_that_cannot_be_restored_changes_and_leaves_nothing(
    kit, pg_role_conn, monkeypatch, capsys, make, words,  # noqa: F811
):
    z = make(kit, _plain(_backup_then_empty(pg_role_conn), kit))
    backup.write_password(PASSWORD)
    monkeypatch.setattr(pg_restore, "run", lambda *a, **k: pytest.fail("the database restore must not start"))
    rc, said = _db_restore(monkeypatch, capsys, str(z), "--disaster")
    assert rc == 1 and words in said, said
    assert _users(pg_role_conn) == [] and _leftovers(kit) == []


def test_the_zip_restore_names_the_commands_that_take_this_zip(kit, pg_role_conn):  # noqa: F811
    z = _backup_then_empty(pg_role_conn)
    said: list[str] = []
    assert backup.restore(z, yes=True, run=lambda cmd: 0, out=said.append) == 1, said
    named = shlex.quote(str(z))
    assert any(f"enterprise db restore {named} --disaster" in s and f"spoolwarden restore {named}" in s
               for s in said), said

    cfg = config.load()
    cfg["modules"] = {"server": True}
    config.save(cfg)
    said.clear()
    assert backup.restore(z, yes=True, run=lambda cmd: 0, out=said.append) == 1, said
    assert any("set up Enterprise on this Hub" in s and "features on enterprise" in s for s in said), said


def test_a_dump_without_its_manifest_says_so(kit, pg_role_conn, monkeypatch, capsys):  # noqa: F811
    _backup_then_empty(pg_role_conn)
    dump = kit / "alone.dump"
    dump.write_bytes(b"PGDMP a dump the restore cannot use")
    rc, said = _db_restore(monkeypatch, capsys, str(dump), "--disaster")
    assert rc == 1 and "manifest is missing" in said and "alone.dump.manifest.xml" in said, said
    assert _users(pg_role_conn) == []
