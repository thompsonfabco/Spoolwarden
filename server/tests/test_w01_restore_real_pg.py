"""A restore onto an Enterprise database whose user tables are emptied or gone: the refusal names the command that
takes the backup file itself, and that command restores it."""
from __future__ import annotations

import shlex
from pathlib import Path

import pytest
from test_enterprise_c2r_restore_zip import _plain, kit  # noqa: F401 - kit is a fixture
from test_enterprise_restore_database_from_zip import (_backup_then_empty, _db_restore, _leftovers, _query, _users)

from spoolwarden import backup

NIGHT = "2026-11-09.tar.gz"  # the nightly file's name


def _nightly(kit: Path) -> Path:  # noqa: F811
    night = kit / "backups" / NIGHT
    night.touch(mode=0o600)     # backup.sh reserves the name first
    backup.archive.nightly_tar(night, night.parent, night)
    return night


@pytest.mark.parametrize("gone", [False, True], ids=["emptied", "gone"])
@pytest.mark.parametrize("nightly", [False, True], ids=["zip", "nightly"])
def test_the_refusal_names_the_command_that_restores_this_file(
    kit, pg_role_conn, monkeypatch, capsys, nightly, gone,  # noqa: F811
):
    z = _plain(_backup_then_empty(pg_role_conn), kit)
    if nightly:     # made while the Hub had its account
        assert _db_restore(monkeypatch, capsys, str(z), "--disaster")[0] == 0
        z = _nightly(kit)
        _query(pg_role_conn, "DELETE FROM identity.app_user")
    if gone:
        _query(pg_role_conn, "DROP TABLE identity.app_user CASCADE")
    named = shlex.quote(str(z))

    rc, said = _db_restore(monkeypatch, capsys, str(z))
    assert rc == 1 and f"enterprise db restore {named} --disaster" in said, said
    assert f"spoolwarden restore {named}" in said, said

    rc, said = _db_restore(monkeypatch, capsys, str(z), "--disaster")
    assert rc == 0 and "restored (disaster)" in said, said
    assert _users(pg_role_conn) == ["alice"]
    assert [n for n in _leftovers(kit) if n.startswith(".restore")] == []


@pytest.mark.parametrize("gone", [False, True], ids=["emptied", "gone"])
def test_the_whole_restore_refuses_with_the_same_command(kit, pg_role_conn, gone):  # noqa: F811
    z = _plain(_backup_then_empty(pg_role_conn), kit)
    if gone:
        _query(pg_role_conn, "DROP TABLE identity.app_user CASCADE")
    said: list[str] = []
    assert backup.restore(z, yes=True, run=lambda cmd: 0, out=said.append) == 1, said
    assert f"enterprise db restore {shlex.quote(str(z))} --disaster" in " ".join(said), said
