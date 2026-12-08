"""`spoolwarden restore --with-host-files` (RG-006): the command line takes the flag and hands it to backup.restore as
`with_host_files=True`; without it a restore is called as before (backup.restore keeps this Hub's host-bound files)."""
from __future__ import annotations

import pytest

from spoolwarden import backup, cli, output
from spoolwarden import firstrun


@pytest.fixture
def restore_calls(tmp_path, monkeypatch):
    seen: list[dict] = []

    def fake_restore(path, **kw):
        seen.append(kw)
        return 0
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    for mod in (backup, backup.restore_flow):
        monkeypatch.setattr(mod, "restore", fake_restore)
    monkeypatch.setattr(firstrun, "hide_after_restore", lambda: None)
    z = tmp_path / "b.zip"
    z.write_bytes(b"PK")
    return z, seen


def test_rg006_with_host_files_reaches_the_restore(restore_calls):
    """Before: the command line had no such flag (a usage error)."""
    z, seen = restore_calls
    assert cli.main(["restore", str(z), "--with-host-files", "-y"]) == 0
    assert seen and seen[0].get("with_host_files") is True


def test_rg006_without_the_flag_the_restore_is_called_as_before(restore_calls):
    z, seen = restore_calls
    assert cli.main(["restore", str(z), "-y"]) == 0
    assert seen and "with_host_files" not in seen[0]


def test_rg006_the_flag_parses_with_uploaded():
    ap, _, _ = cli._build_parser()
    ns = ap.parse_args(["restore", "--uploaded", "--with-host-files", "-y"])
    assert ns.with_host_files is True and ns.uploaded is True
    with pytest.raises(SystemExit) as e:
        ap.parse_args(["restore", "--with-host-files=1"])
    assert e.value.code == output.USAGE
