"""Checks report obsolete emergency files without changing the normal database row."""
import os

import pytest

from spoolwarden import cli, safe_fs, status


@pytest.fixture
def folder(tmp_path, monkeypatch):
    etc = tmp_path / "etc"
    monkeypatch.setenv("FK_ETC", str(etc))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    path = etc / "enterprise"
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_normal_home_and_explicit_off_have_no_warning(folder):
    assert not list(status._ignored_emergency_files())
    (folder / "setup_code_fallback").write_bytes(b"off\n")
    assert not list(status._ignored_emergency_files())


@pytest.mark.parametrize("xml, fallback", [(True, None), (False, "on"), (True, "on"), (True, "off")])
def test_ignored_files_have_a_separate_recovery_action(folder, monkeypatch, xml, fallback):
    if xml:
        (folder / "break-glass.xml").write_text("private detail", encoding="utf-8")
    if fallback:
        (folder / "setup_code_fallback").write_text(fallback, encoding="ascii")
    monkeypatch.setattr(cli, "_no_systemd", lambda: True)
    monkeypatch.setattr(status.modules, "enabled", lambda cfg: frozenset())
    rows = status.rows({})
    assert next(rows).key == "hub.service-checks"
    mode = next(rows)
    assert mode.key == "hub.datastore-mode" and mode.state == status.OK
    assert mode.text == ("database mode: HOME" if os.name == "nt" else "database mode: HOME (generation 1)")
    row = next(rows)
    assert row.key == "hub.ignored-emergency-files" and row.state == status.FAIL
    assert "ignored" in row.text and "private detail" not in row.text and str(folder) not in row.text
    assert ("break-glass.xml" in row.text) is xml
    assert ("setup_code_fallback" in row.text) is (fallback == "on")
    assert "sudo spoolwarden enterprise reset-password <username>" in row.fix
    assert "sudo spoolwarden enterprise create-admin <username>" in row.fix


def test_unreadable_switch_is_still_ignored(folder, monkeypatch):
    (folder / "setup_code_fallback").write_bytes(b"on")

    def unreadable(*args, **kwargs):
        raise PermissionError("private detail")

    monkeypatch.setattr(safe_fs, "read_bytes", unreadable)
    row, = status._ignored_emergency_files()
    assert "setup_code_fallback" in row.text and "private detail" not in row.text
