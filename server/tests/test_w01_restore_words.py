"""The words and the order of a restore: no refusal that leads back to itself, the preset build left running, what the
owner must still do said where it is read, and no stop of a unit this Hub does not have."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from test_backup import Runner, kit  # noqa: F401 - kit is a fixture

from spoolwarden import backup, backup_io as bio, config, datastore_mode as dm, modules
from spoolwarden.apply.systemd_units import _unit_files
from spoolwarden.backup import restore_flow
from spoolwarden.enterprise.store import StoreError
from spoolwarden.enterprise.store.restore import bound_live, command, from_backup, lost_key, steps
from spoolwarden.enterprise.store.restore.journal import Refused
from spoolwarden.hostlayout import BUILD_UNIT, HUB_UNIT


def test_an_empty_hub_on_postgresql_is_sent_to_the_command_that_works(tmp_path, monkeypatch):
    monkeypatch.setattr(bound_live, "find_pg_binary", lambda *_a, **_kw: "pg_restore")
    monkeypatch.setattr(bound_live, "_prepare_restore_load", lambda *_a, **_kw: ([], []))
    monkeypatch.setattr(steps, "_dump_principals", lambda *_a: ([{"id": "u1"}], False))
    live = {"mode": "same_host", "users": [], "service_accounts": []}
    with pytest.raises(Refused) as refused:
        bound_live.apply(None, live, SimpleNamespace(pg_major=16), tmp_path / "d", tmp_path)
    assert "sudo spoolwarden restore FILE --disaster" in str(refused.value)
    assert "enterprise db restore" not in str(refused.value)


def test_the_refusal_names_the_backup_but_not_an_upload():
    def refuse():
        raise Refused("accounts", "run sudo spoolwarden restore FILE --disaster. Nothing was changed.")

    for given, named in (("/root/my backup.zip", "'/root/my backup.zip'"), ("/srv/.restore-12.zip", "FILE")):
        with pytest.raises(Refused, match="restore .* --disaster") as refused:
            command._naming_file(refuse, Path(given))
        assert f"restore {named} --disaster" in str(refused.value).replace("\\", "/")


def test_the_preset_build_is_started_again_after_the_database_restore(monkeypatch):
    names = {n for n, mod in modules.MODULES.items() if any(BUILD_UNIT in _unit_files(u) for u in mod.units)}
    monkeypatch.setattr(restore_flow, "_no_systemd", lambda: False)
    monkeypatch.setattr(restore_flow, "_modules_here", lambda: names | {"enterprise"})
    monkeypatch.setattr(restore_flow, "_audit_restore", lambda *_a: None)
    monkeypatch.setattr(bio, "enterprise_restore", lambda _dump: None)
    ran: list[list[str]] = []
    assert restore_flow._finish_enterprise_and_services(
        SimpleNamespace(modules=names), Path("d"), None, 0, lambda c: ran.append(c) or 0, lambda _l: None)
    after = next(i for i, c in enumerate(ran) if c[1] == "try-restart")
    assert ["systemctl", "start", "--no-block", BUILD_UNIT] in ran[after:], ran


def test_the_lost_authenticator_line_stands_again_at_the_end(monkeypatch):
    said: list[str] = []
    line = f"{lost_key.CODES_LOST} (their key is in no backup) for: olga."
    monkeypatch.setattr(dm, "stop_units", lambda *_a: [])
    monkeypatch.setattr(dm, "freeze_units", lambda: [])
    monkeypatch.setattr(command, "_start_services", lambda _run, out: out("installing packages") or True)
    assert command._with_services_stopped(lambda: [line, "done"], lambda _c: 0, said.append) == 0
    assert said == [line, "done", "installing packages", line]


def test_only_units_this_hub_has_are_stopped(monkeypatch):
    have = Path("/etc/systemd/system", HUB_UNIT)
    monkeypatch.setattr(restore_flow, "_no_systemd", lambda: False)
    monkeypatch.setattr(bio, "exists", lambda p: Path(p) == have)
    ran: list[list[str]] = []
    assert restore_flow._stop_kit(lambda c: ran.append(c) or 0)
    assert ran == [["systemctl", "stop", HUB_UNIT]]


def test_a_mount_refusal_gives_the_fstab_edit_its_own_step(kit):  # noqa: F811
    text = restore_flow._mount_refusal([kit / "state"])
    assert "\n     Then comment its line out in /etc/fstab: sudo nano /etc/fstab\n  3. " in text, text
    assert "\n  2. Unmount: sudo umount " in text, text


def test_another_name_is_explained_before_the_question_and_the_display_name_after(kit, monkeypatch):  # noqa: F811
    cfg = config.load()
    cfg["server_name"] = "kitbox"
    config.save(cfg)
    archive = backup.create()
    monkeypatch.setattr(restore_flow, "host", lambda: "newbox")
    said: list[str] = []
    before: list[str] = []

    def ask(_question):
        before.extend(said)
        return "restore"

    assert backup.restore(archive, run=Runner(), out=said.append, ask=ask) == 0, said
    named = "The backup is from kitbox, this machine is newbox: the Hub gets a new certificate."
    assert any(line.startswith(named) for line in before), before
    assert "The Hub keeps the backup's display name, kitbox; this machine is newbox." in said, said


def _database_step_fails(monkeypatch) -> tuple[list[list[str]], list[str]]:
    """The units run and the lines said by a restore whose database step fails under systemd."""
    names = {n for n, mod in modules.MODULES.items() if any(BUILD_UNIT in _unit_files(u) for u in mod.units)}
    monkeypatch.setattr(restore_flow, "_no_systemd", lambda: False)
    monkeypatch.setattr(restore_flow, "_modules_here", lambda: names | {"enterprise"})
    monkeypatch.setattr(restore_flow, "_installed", lambda units: units)

    def fail(_dump):
        raise OSError("no database")

    monkeypatch.setattr(bio, "enterprise_restore", fail)
    monkeypatch.setattr(bio, "enterprise_restore_next_step", lambda _e: "Restore it again.")
    ran: list[list[str]] = []
    said: list[str] = []
    assert not restore_flow._finish_enterprise_and_services(
        SimpleNamespace(modules=names), Path("d"), None, 0, lambda c: ran.append(c) or 0, said.append)
    return ran, said


def test_a_failed_database_step_leaves_no_preset_build_failed(monkeypatch):
    ran, _said = _database_step_fails(monkeypatch)
    reset = next(i for i, c in enumerate(ran) if c[1] == "reset-failed" and BUILD_UNIT in c)
    assert any(c[1:3] == ["start", "--no-block"] and BUILD_UNIT in c for c in ran[reset:]), ran


def test_a_failed_database_step_ends_with_the_command_that_starts_the_hub(monkeypatch):
    _ran, said = _database_step_fails(monkeypatch)
    assert said[-1].endswith("start them with: sudo spoolwarden features apply"), said


def test_a_file_backup_on_a_postgresql_hub_is_not_sent_to_restore(kit, monkeypatch):  # noqa: F811
    z = backup.create()
    monkeypatch.setattr(dm, "read_mode", lambda *_a, **_kw: SimpleNamespace(mode=dm.ENTERPRISE_PG))
    with pytest.raises(StoreError) as refused, from_backup.dump_of(z, password_file=None, yes=True, ask=input):
        pass
    said = str(refused.value)
    assert "sudo spoolwarden datastore export-legacy DIR" in said and "sudo spoolwarden restore " not in said, said


def test_the_sealed_store_refusal_names_the_export_command():
    said = restore_flow._refusal_text(dm.DatastoreRefused("cutover_row", "row", mode=dm.RECOVERY_REQUIRED))
    assert "sudo spoolwarden datastore export-legacy DIR" in said, said
