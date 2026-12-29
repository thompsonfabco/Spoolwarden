"""The restore of a whole Hub onto a new machine, on PostgreSQL: a real backup, loaded as the restore loads it, holds
the work it carries; and the new machine's approval of Print Management."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, output
from spoolwarden.backup import restore_flow
from spoolwarden.cli import enterprise_ops
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import restore
from spoolwarden.enterprise.store.restore import bound_live, load as restore_load, swap
from spoolwarden.plugins.print_management import admission_anchor
from spoolwarden.plugins.print_management import service as print_management
from test_enterprise_pg_job_lifecycle import _paused_run, _session

pytestmark = pytest.mark.datastore_record      # the Hub of these tests has a datastore record
posix_only = pytest.mark.skipif(os.name == "nt", reason="needs os.geteuid: the test account is the trusted owner")    # a real restore

# what the backup's work is, asked of a database: (claim, reservation, command)
_WORK = ("SELECT state FROM production.execution_claim", "SELECT state FROM production.material_reservation",
         "SELECT state FROM production.command_intent")


@posix_only
def test_a_new_machine_holds_the_work_of_a_real_backup(epg, pg_store, pg_role_conn, tmp_path, monkeypatch):
    psycopg = pytest.importorskip("psycopg")

    def raw(name, autocommit, user="postgres"):
        return psycopg.connect(epg.cluster.conninfo(dbname=name, user=user), autocommit=autocommit)

    owner = pg_role_conn("sw_owner", autocommit=True)
    uid, _digest = _session(owner, "restore-r4")
    _paused_run(owner, pg_store, uid, prestart=True)    # an open attempt, its claim and reservation, a start not sent
    attempt = owner.execute("SELECT attempt_id FROM production.attempt").fetchone()[0]    # the started run's attempt
    owner.execute("INSERT INTO production.spool_guard VALUES('spool','7','birth')")
    owner.execute("INSERT INTO production.material_reservation(attempt_id,owner_id,project_key,channel,authority_id,"
                  "spool_id,registration_marker,authority_generation,mapping_revision,source_revision,"
                  "remaining_lower_g,reserved_g,expires_at,state) VALUES(%s,%s,'',0,'spool','7','birth',1,1,'source-v1',100,"
                  "15,now()+interval '1 hour','held')", (attempt, uid))
    before = [owner.execute(query).fetchone()[0] for query in _WORK]
    assert before[:2] == ["active", "held"]
    with contextlib.closing(raw(epg.dbname, True)) as conn:    # the set-up's staging rows: a dump refuses waiting ones
        conn.execute("DELETE FROM sw_meta.import_pending")
    manifest = restore.pg_dump_restore.dump_to_file(tmp_path / "d.dump")

    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(admission_anchor, "_trusted_owner", os.geteuid)
    monkeypatch.setattr(admission_anchor.perms, "apply", lambda name, fd, *a, **k: os.fchmod(fd, 0o640))
    etc = config.paths().etc    # a new machine: the settings folder is there, no epoch anchor in it
    etc.mkdir(parents=True, exist_ok=True)
    etc.chmod(0o755)
    (etc / config.PRINT_ADMISSION_ANCHOR).unlink(missing_ok=True)
    work = tmp_path / "work"    # the restore's work folder
    work.mkdir()
    scratch = f"{epg.dbname}_restore"    # the database the backup is loaded into
    with contextlib.closing(raw("postgres", True)) as admin:
        swap.create_scratch(admin, scratch, "r4")
        try:
            with contextlib.closing(raw(scratch, True)) as superuser:
                swap.lock_down_scratch(superuser)
            with contextlib.closing(raw(scratch, False)) as conn:
                restore_load.load(conn, tmp_path / "d.dump", manifest, work)
            bound_live.fence(raw, scratch, new_machine=True)
            with contextlib.closing(raw(scratch, True)) as conn:
                after = [conn.execute(query).fetchone()[0] for query in _WORK]
                held, epoch = conn.execute(
                    "SELECT recovery_hold, admission_epoch FROM production.control WHERE singleton").fetchone()
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{scratch}" WITH (FORCE)')
    assert after == ["uncertain", "uncertain", "cancelled"]
    assert held is True and epoch is not None and (etc / config.PRINT_ADMISSION_ANCHOR).is_file()


_PM_ON = {"server": True, "enterprise": True, "print_management": True, "printers": True}    # restored module flags


@pytest.mark.parametrize("modules, approval, expect", [
    (_PM_ON, None, "written"),    # the new machine: the restored settings are approved
    (_PM_ON, b"earlier", "kept"),    # a machine with an approval keeps it
    ({"server": True, "enterprise": True}, None, "none"),
])
def test_the_approval_of_print_management_on_a_new_machine(monkeypatch, tmp_path, modules, approval, expect):
    cfg = {"modules": modules, "print_management": {}}
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path))
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(config, "load_raw", lambda: cfg)
    marker = tmp_path / config.PRINT_MANAGEMENT_MARKER
    if approval:
        marker.write_bytes(approval)
    assert print_management.approve_restored() is None
    found = marker.read_bytes() if marker.exists() else None
    record = print_management.policy_record(cfg) if expect == "written" else None    # what a save would approve
    assert found == (approval or record)


_REPO = Path(__file__).resolve().parents[2]      # the checkout: the installer and the guide


def test_enter_at_the_key_question_says_how_to_go_on(monkeypatch, tmp_path, capsys):
    key = tmp_path / "master.export"      # stands for the key-export file
    key.write_bytes(b"x")
    for owner, name, value in (
            (enterprise_ops.modules, "enabled", lambda _cfg: set()), (enterprise_ops.config, "load", dict),
            (enterprise_ops.secret_input, "ask", lambda _prompt: "pw"), (output, "terminal", lambda: True),
            (enterprise_ops, "_enterprise_audit", lambda *_a: None)):
        monkeypatch.setattr(owner, name, value)
    monkeypatch.setattr("builtins.input", lambda *_a: "")      # Enter at the [y/N]
    store = SimpleNamespace(EXPORT_MAX_BYTES=64, unwrap_export=lambda *_a: b"k", SecretsError=ValueError)
    rc = enterprise_ops._enterprise_key_import(SimpleNamespace(file=str(key), yes=False), store)
    out = " ".join(capsys.readouterr().out.split())
    assert rc == output.CANCELLED
    assert "enterprise key-import" in out and "answer y" in out and "spoolwarden restore" in out


def test_a_home_backup_of_another_machine_says_to_switch_it_off(monkeypatch):
    monkeypatch.setattr(restore_flow, "_has_data", lambda: False)
    monkeypatch.setattr(restore_flow, "password_set", lambda: True)
    manifest = SimpleNamespace(      # a backup of another machine, as far as the confirmation reads it
        summary=lambda: {"files": 1}, modules=[], host="the-old-hub", created="now", kit="0", native_inventory=True,
        import_report=None, left_out=[])
    said: list[str] = []      # every line shown before the question
    restore_flow._confirm_restore_prompt(manifest, None, with_host_files=False, yes=False, ask=lambda _p: "no",
                                         out=said.append)
    assert any("Switch the old Hub off" in line for line in said)


def test_the_installer_says_it_before_it_sets_anything_up():
    script = (_REPO / "install" / "install.sh").read_text(encoding="utf-8")
    assert 0 < script.find("switch that Hub off now and leave it off") < script.find('say "Installing system packages"')


def test_the_guide_says_the_old_hub_is_off_and_what_is_asked():
    guide = " ".join((_REPO / "docs" / "enterprise.md").read_text(encoding="utf-8").split())
    begin = guide.index("### Restore a Hub on PostgreSQL")
    assert guide.index("Switch the old Hub off first", begin) < guide.index("./install.sh --modules server,enterprise", begin)
    asked = [guide.index(words, begin) for words in (
        "The display name shown in the phone app", "Use the default storage locations?",
        "The passphrase of the key file", "Whether to replace this Hub's master key")]
    assert asked == sorted(asked)
