"""`enterprise db restore ZIP`: the Enterprise database of the backup of a Hub not on PostgreSQL, taken out of the zip
(D950). Before the change every one of these zips was handed to pg_restore as a dump."""
from __future__ import annotations

import os
import shlex
import signal
import tempfile
import zipfile
from pathlib import Path

import pytest
from test_enterprise_c2r_restore_zip import PASSWORD, _plain, kit  # noqa: F401 - kit is a fixture
from test_enterprise_pg_backup_restore import _release, _seed_local_user, _seed_policy
from test_enterprise_pg_cli import _run_cli

from spoolwarden import backup, backup_crypt, config, output
from spoolwarden.backup import restore_flow, verifier
from spoolwarden.enterprise.store import restore as pg_restore
from spoolwarden.enterprise.store.errors import StoreError
from spoolwarden.enterprise.store.restore import command, leftovers, steps
from spoolwarden.enterprise.store.restore.models import manifest_sidecar_path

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
    # a Hub without data must not turn Enterprise on first: that restore would then be refused
    assert any("do not turn Enterprise on" in s and "--modules server,enterprise --restore BACKUP --password-file FILE --key-file KEYFILE" in s
               for s in said), said


def test_a_dump_without_its_manifest_says_so(kit, pg_role_conn, monkeypatch, capsys):  # noqa: F811
    _backup_then_empty(pg_role_conn)
    dump = kit / "alone.dump"
    dump.write_bytes(b"PGDMP a dump the restore cannot use")
    rc, said = _db_restore(monkeypatch, capsys, str(dump), "--disaster")
    assert rc == 1 and "manifest is missing" in said and "alone.dump.manifest.xml" in said, said
    assert _users(pg_role_conn) == []


def _killed(run) -> None:
    """`run` in a process of its own, which must end by the SIGKILL it sends itself."""
    pid = os.fork()
    if pid == 0:
        try:
            run()
        finally:
            os._exit(3)
    status = os.waitpid(pid, 0)[1]
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL, status


def _die(*_a, **_k):
    os.kill(os.getpid(), signal.SIGKILL)


def _opened(kit: Path) -> list[str]:  # noqa: F811
    return sorted(p.name for p in (kit / "backups").glob(".restore-dec-*"))


def _next_restore(z: Path) -> None:
    backup.restore(z.with_name("no-such.zip"), yes=True, run=lambda cmd: 0, out=lambda _line: None)


def _next_db_restore(monkeypatch, capsys, z: Path) -> None:
    _db_restore(monkeypatch, capsys, "--abandon")


def _next_resume(monkeypatch, capsys, z: Path) -> None:
    command.resume(out=lambda _line: None, run=lambda cmd: 0)


def _next_abandon(monkeypatch, capsys, z: Path) -> None:
    command.abandon(out=lambda _line: None, run=lambda cmd: 0)


@pytest.mark.skipif(os.name == "nt", reason="work folders are held by a lock that Windows has not")
@pytest.mark.parametrize("after", [
    lambda monkeypatch, capsys, z: _next_restore(z), _next_db_restore, _next_resume, _next_abandon,
], ids=["restore", "db-abandon", "resume", "abandon"])
@pytest.mark.parametrize("stopped", ["at-the-question", "in-the-run"])
@pytest.mark.parametrize("way", ["restore", "db-restore"])
def test_what_a_killed_restore_opened_is_removed_by_the_next_one_but_never_a_running_ones(
    kit, pg_role_conn, monkeypatch, capsys, way, stopped, after,  # noqa: F811
):
    z = _plain(_backup_then_empty(pg_role_conn), kit)
    if way == "restore":
        cfg = config.load()
        cfg["modules"] = {"server": True}
        config.save(cfg)
        z = _plain(backup.create(), kit)
        asked = dict(yes=False, ask=_die) if stopped == "at-the-question" else dict(yes=True, run=_die)
        _killed(lambda: backup.restore(z, **{"run": lambda cmd: 0, "out": lambda _line: None, **asked}))
    else:
        def child() -> None:
            if stopped == "at-the-question":
                monkeypatch.setattr(output, "confirm", _die)
                _run_cli(monkeypatch, capsys, ["enterprise", "db", "restore", str(z), "--disaster"])
            else:
                monkeypatch.setattr(pg_restore, "run", _die)
                _db_restore(monkeypatch, capsys, str(z), "--disaster")
        _killed(child)
    left = _opened(kit)
    assert len(left) == 1, left

    after(monkeypatch, capsys, z)
    assert _opened(kit) == []
    with leftovers.work_folder(leftovers.DEC_PREFIX) as running:
        after(monkeypatch, capsys, z)
        assert _opened(kit) == [running.name]


def test_a_load_that_fails_on_a_dump_without_its_manifest_says_so(
    kit, pg_role_conn, monkeypatch, capsys,  # noqa: F811
):
    z = _plain(_backup_then_empty(pg_role_conn), kit)
    dump = kit / "alone.dump"
    with zipfile.ZipFile(z) as zf:
        dump.write_bytes(zf.read("enterprise/spoolwarden.dump"))

    def refuse(*_a, **_k):
        raise StoreError("the dump's columns of audit.event are not the table's")

    monkeypatch.setattr(steps, "_load_data", refuse)
    rc, said = _db_restore(monkeypatch, capsys, str(dump), "--disaster")
    assert rc == 1 and "are not the table's" in said, said
    assert "manifest is missing" in said and "alone.dump.manifest.xml" in said, said


def test_a_password_file_that_is_not_there_is_named(kit, pg_role_conn, monkeypatch, capsys):  # noqa: F811
    z = _wrong_password(kit, _plain(_backup_then_empty(pg_role_conn), kit))
    absent = kit / "no-such-password"
    rc, said = _db_restore(monkeypatch, capsys, str(z), "--disaster", "--password-file", str(absent))
    assert rc == 1 and f"password file {absent} does not exist" in said and "Wrong password" not in said, said


def test_the_reason_why_what_is_here_could_not_be_kept_is_printed(kit, pg_role_conn, monkeypatch):  # noqa: F811
    z = _without_database(kit, _plain(_backup_then_empty(pg_role_conn), kit))

    def refuse(**_k):
        raise backup.BackupError("a backup password is required for this test")

    monkeypatch.setattr(restore_flow, "create", refuse)
    said: list[str] = []
    assert backup.restore(z, yes=True, run=lambda cmd: 0, out=said.append) == 1, said
    assert any("could not keep a backup of what is here first (a backup password is required for this test)" in s
               for s in said), said


def test_a_wrong_password_says_once_that_nothing_changed(kit, pg_role_conn, monkeypatch, capsys):  # noqa: F811
    z = _wrong_password(kit, _plain(_backup_then_empty(pg_role_conn), kit))
    rc, said = _db_restore(monkeypatch, capsys, str(z), "--disaster")
    assert rc == 1 and said.count("Nothing was changed") == 1 and ".." not in said, said


def test_the_kept_dump_has_its_manifest_beside_it(kit):  # noqa: F811
    backup.policy.password_path().unlink(missing_ok=True)      # with one the kept dump is sealed
    dump = kit / "spoolwarden.dump"
    dump.write_bytes(b"PGDMP the dump")
    dump.with_name("spoolwarden.dump.manifest.xml").write_bytes(b"<manifest/>")
    kept = restore_flow._keep_enterprise_dump(dump)
    assert kept is not None and kept.read_bytes() == b"PGDMP the dump"
    assert kept.with_name(kept.name + ".manifest.xml").read_bytes() == b"<manifest/>"


def _in_leftover(kit: Path, z: Path, way: str) -> tuple[Path, Path]:  # noqa: F811
    """The file of `way` put in a work folder that a killed run left, and a second such folder beside it."""
    holding, beside = (Path(tempfile.mkdtemp(prefix=leftovers.DEC_PREFIX, dir=kit / "backups")) for _ in range(2))
    (beside / "database.dump").write_bytes(b"x")
    if way != "db-restore-dump":
        return z.rename(holding / "hub.zip"), beside
    dump = holding / "hub.dump"
    with zipfile.ZipFile(z) as zf:
        dump.write_bytes(zf.read("enterprise/spoolwarden.dump"))
    manifest_sidecar_path(dump).write_bytes(verifier.verify(z).enterprise_db_xml)
    return dump, beside


@pytest.mark.skipif(os.name == "nt", reason="work folders are held by a lock that Windows has not")
@pytest.mark.parametrize("linked", [False, True], ids=["path", "link"])
@pytest.mark.parametrize("way", ["db-restore-zip", "db-restore-dump", "restore", "restore-postgresql-hub"])
def test_a_given_file_in_a_leftover_folder_stays_and_the_leftover_beside_it_goes(
    kit, pg_role_conn, monkeypatch, capsys, way, linked,  # noqa: F811
):
    z = _plain(_backup_then_empty(pg_role_conn), kit)
    if way.startswith("restore"):
        z = _without_database(kit, z)
    given, beside = _in_leftover(kit, z, way)
    real = given
    if linked:
        link = kit / ("link to " + given.name)
        link.symlink_to(given)
        if way == "db-restore-dump":
            manifest_sidecar_path(link).symlink_to(manifest_sidecar_path(given))
        given = link

    if way.startswith("db-restore"):
        rc, said = _db_restore(monkeypatch, capsys, str(given), "--disaster")
        assert rc == 0 and "restored (disaster)" in said, said
    elif way == "restore":
        said = []
        assert backup.restore(given, yes=True, run=lambda cmd: 0, out=said.append) == 0, said
    else:
        monkeypatch.setattr(command, "database_hub", lambda: True)
        said = []
        assert command.restore(given, yes=True, ask=input, out=said.append) == (None, None), said
    assert real.is_file() and given.is_file()
    assert not beside.exists()


@pytest.mark.skipif(os.name == "nt", reason="upload copies are told dead by a lock that Windows has not")
@pytest.mark.parametrize("linked", [False, True], ids=["path", "link"])
def test_a_given_file_with_the_name_of_an_upload_stays_and_another_upload_goes(
    kit, pg_role_conn, monkeypatch, linked,  # noqa: F811
):
    z = _without_database(kit, _plain(_backup_then_empty(pg_role_conn), kit))
    real = z.rename(kit / "backups" / ".restore-1700000000.zip")
    other = kit / "backups" / ".restore-1600000000.zip"
    other.write_bytes(b"x")
    given = real
    if linked:
        given = kit / "link to upload.zip"
        given.symlink_to(real)
    monkeypatch.setattr(command, "database_hub", lambda: True)
    said: list[str] = []
    assert command.restore(given, yes=True, ask=input, out=said.append) == (None, None), said
    assert real.is_file() and not other.exists()
