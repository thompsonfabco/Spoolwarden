"""T07-3, fourth round (D735): which settings files the export takes, the settings of a Hub without PostgreSQL, the
owners and modes with the guide's copy command, the free space, and the low points."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import config, datastore_mode as dm, hostlayout, inventory_identity, modules, perms
from spoolwarden.backup import policy as backup_policy
from spoolwarden.cli import cmd_certs
from spoolwarden.enterprise.store import conversion_freeze, reverse_export as rx
from spoolwarden.enterprise.store import reverse_export_settings as settings_files
from spoolwarden.import_adapters import core
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from test_w01_t07_3 import windows_lock  # the skip mark for cases that take the transition lock
from test_w01_t07_3 import (  # noqa: F401  (fixtures)
    _convert, _empty_live, _export, command, connection, posix, small,
)

HERE = Path(__file__).resolve().parent                  # this folder, where the namespace's driver is
USERNS = ("unshare", "--user", "--map-root-user", "--map-auto", "--mount")    # root with the Hub's accounts
# settings files that must never leave the Hub (D735)
NEVER = ("backup_password", "root-mfa/key", "root-mfa/store.db", "setup_code", "setup_code.plain", "setup_trusted.xml",
         "setup_lockout.xml", config.SPLIT_MARKER, config.START_COPY, config.PRINT_ADMISSION_ANCHOR,
         config.PRINT_MANAGEMENT_MARKER, "corrections-send.xml", "reader-setup.xml", "enterprise/database.xml",
         "enterprise/master.key", "enterprise/db/password", "cert.pem.moved-to-postgresql")


def _sample(pattern: str) -> str:
    """A file name below the settings folder that a pattern of the table stands for."""
    return re.sub(r"(?<=/)\*", "x", pattern.removeprefix("etc/")).replace("*", "")


def test_every_settings_file_the_program_has_is_classified():
    """A new settings file has to be put in GOES or STAYS, with its reason."""
    named = {_sample(p) for p, _ in perms.TABLE if p.startswith("etc/")}
    named |= set(backup_policy.EXCLUDE[settings_files.BACKED_ETC])
    for name in sorted(named | set(NEVER)):
        goes, why = settings_files.classify(name)
        assert goes is not None and why, f"classify {name} in reverse_export_settings"
    for name in (*NEVER, *backup_policy.EXCLUDE[settings_files.BACKED_ETC]):
        assert settings_files.classify(name)[0] is False, name
    assert settings_files.classify("a-file-nobody-knows") == (None, "")


@posix
def test_only_listed_settings_files_go_out_and_the_report_names_the_rest(small):
    goes = ("web_passphrase", "cert.pem", "key.pem", "bambu_hardware.xml", "klipper_hardware.xml", "reader-ota.pub")
    for name in (*goes, *NEVER, "a-file-nobody-knows"):
        (small.live.etc / name).parent.mkdir(parents=True, exist_ok=True)
        (small.live.etc / name).write_bytes(b"made up")
    report = _export(small.connection, small.live, small.out)
    etc = small.out / "etc"
    assert sorted(p.relative_to(etc).as_posix() for p in etc.rglob("*") if p.is_file()) == sorted(
        [*goes, "config.xml"])
    assert set(report["settings_left_out"]) == {*NEVER, "a-file-nobody-knows"}
    note, = [n for n in report["notes"] if "does not know" in n]
    assert "a-file-nobody-knows" in note and "setup_code" not in note
    assert any("password hashes too" in n and "password is not in the folder" in n for n in report["notes"])


def test_enterprise_and_what_needs_it_are_off_for_a_hub_without_postgresql():
    cfg = {"modules": {"server": True, "printers": True, "enterprise": True, "print_management": True}}
    home, off = settings_files.home(cfg)
    assert off == ["enterprise", "print_management"]
    assert [n for n, v in home["modules"].items() if v] == ["server", "printers"]
    assert settings_files.home(home) == (home, [])


@posix
def test_the_exported_settings_have_enterprise_off(moved_pg, connection, tmp_path):
    cfg = config.load()
    config.save({**cfg, "modules": modules.module_map(modules.enabled(cfg) | {"enterprise"}, cfg)})
    connection.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, 1, 1)"
                       " ON CONFLICT DO NOTHING", ("cut-t07-3",))
    live = _empty_live(tmp_path)
    shutil.copytree(config.paths().etc, live.etc, dirs_exist_ok=True)
    report = _export(connection, live, tmp_path / "out")
    assert rx._files_settings(tmp_path / "out" / "etc")["modules"]["enterprise"] is False
    assert "enterprise" in report["modules_off"]
    assert any(n.startswith("Switched off") and "enterprise" in n for n in report["notes"])


@posix
def test_print_files_are_asked_four_times(connection, tmp_path):
    data, live = rx.Data(connection), _empty_live(tmp_path)
    before, size, chunk = rx.needed_bytes(data, live), 8 << 20, 1 << 20
    connection.execute("INSERT INTO production.artifact_blob (digest, byte_length, chunk_count) VALUES (%s, %s, %s)",
                       ("a" * 64, size, size // chunk))
    for seq in range(size // chunk):       # zeros: the database holds them in a small part of their length
        connection.execute("INSERT INTO production.artifact_chunk (digest, seq, data, chunk_sha256)"
                           " VALUES (%s, %s, %s, %s)", ("a" * 64, seq, bytes(chunk), "b" * 64))
    assert rx.needed_bytes(data, live) - before >= 4 * size


@posix
def test_an_address_changed_after_the_move_is_said(connection):
    data = rx.Data(connection)
    data.selection_epochs = {}
    held = {**config.DEFAULTS, "inventory_backend": "native"}    # an address the database keeps no identity for
    connection.execute("INSERT INTO inventory.usage_entry (printer_id, id, source_kind, month, inventory_authority)"
                       " VALUES ('p', 'e', 'bambu', '2026-01', 'authority')")
    note, = rx._identity_note(data, held)
    assert "refuses to undo" in note
    key = inventory_identity.selection_key(*inventory_identity.selected(held), False)
    data.selection_epochs = {key: "epoch"}
    assert rx._identity_note(data, held) == []


@windows_lock  # the Windows Hub refuses the transition lock
def test_the_command_says_so_when_a_service_manager_does_not_answer(command, monkeypatch, capsys):
    unit = next(iter(command.running))
    answered = conversion_freeze._is_active

    def late(asked):
        if f"start {unit}" in command.seen:
            raise subprocess.TimeoutExpired("systemctl", 30)
        return answered(asked)

    monkeypatch.setattr(conversion_freeze, "_is_active", late)
    assert command.run() == 1
    said = " ".join(capsys.readouterr().err.split())      # the line is wrapped for a terminal
    assert f"did not start again, start them by hand: {unit}" in said


@windows_lock  # the Windows Hub refuses the transition lock
@pytest.mark.parametrize("written", [False, True])
def test_a_stopped_export_names_a_folder_only_when_there_is_one(command, monkeypatch, capsys, written):
    def stopped(folder, connection, live, **kw):
        if written:
            folder.mkdir()
            (folder / rx.MARKER).write_bytes(b"")
        raise conversion_freeze.Interrupted("a lost terminal")

    monkeypatch.setattr(rx, "export", stopped)
    assert command.run() == 1
    said = " ".join(capsys.readouterr().err.split())
    assert ("says unfinished" in said) is written and ("nothing was written" in said) is not written


def _accounts_work() -> bool:
    if sys.platform != "linux" or shutil.which("unshare") is None:
        return False
    try:    # inside another user namespace the id mapping can wait for ever; no pipe for its helper to hold open
        return subprocess.run([*USERNS, "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=20).returncode == 0
    except subprocess.TimeoutExpired:
        return False


@posix
@pytest.mark.skipif(not _accounts_work(), reason="needs user namespaces with subordinate ids")
def test_the_guide_s_copy_and_apply_give_the_hub_its_files_and_nobody_else_a_secret(connection, pg_db, pg_cluster,
                                                                                   tmp_path, monkeypatch):
    live = _empty_live(tmp_path)
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(live.etc))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    config.save({**config.load(), "server_name": "old-hub"})
    assert cmd_certs.cmd_cert() == 0
    secrets = ("web_passphrase", "anthropic_key", "local_intake_token", "github_token")
    for name in (*secrets, "backup_password"):
        (live.etc / name).write_text(f"made-up-{name}-0123456789abcdef\n", encoding="utf-8")
    (live.web / "vapid.pem").write_text("-----BEGIN PRIVATE KEY-----\nbWFkZS11cA==\n-----END PRIVATE KEY-----\n")
    copy = core.Source(*(tmp_path / "copy" / name for name in rx.ROOTS))    # converted from: nothing writes into it
    shutil.copytree(tmp_path / "live", tmp_path / "copy")
    _convert(connection, copy)
    here = os.pathsep.join([str(HERE.parent), str(HERE), os.environ.get("PYTHONPATH", "")])
    done = subprocess.run([*USERNS, sys.executable, str(HERE / "reverse_export_home_driver.py"), str(dm.record_path()),
                           pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), str(tmp_path)],
                          env={**os.environ, "PYTHONPATH": here}, capture_output=True, text=True, timeout=240)
    assert done.returncode == 0, done.stdout + done.stderr
    got = json.loads(next(x for x in done.stdout.splitlines() if x.startswith("RESULT "))[7:])
    assert got["folders"] == {"etc": [0, 998, 0o2750], "state": [998, 998, 0o750], "web": [997, 997, 0o750],
                              "inventory": [999, 999, 0o700], "backups": [0, 0, 0o700]}
    kept = {f"etc/{n}" for n in ("config.xml", "key.pem", "cert.pem", *secrets)}
    kit, web, inventory = config.KIT_USER, config.WEB_USER, hostlayout.INVENTORY_USER
    hub = set(got["accounts"][kit]["read"])
    assert kept <= set(got["exported"]) and kept <= hub and got["accounts"][kit]["writes_state"]
    assert {n for n in got["exported"] if n.startswith("state/")} <= hub
    hidden = (kept - {"etc/cert.pem"}) | {n for n in got["exported"] if n.startswith(("state/", "web/", "backups/"))}
    assert "web/vapid.pem" in got["exported"]
    for name in (web, inventory, "other"):
        own = {web: "web/", inventory: "inventory/"}.get(name, "nothing/")
        read = set(got["accounts"][name]["read"])
        assert not {n for n in read & hidden if not n.startswith(own)}, name
        assert not got["accounts"][name]["writes_state"], name
    assert "web/vapid.pem" in got["accounts"][web]["read"]
