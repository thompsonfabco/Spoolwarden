"""Unit tests for W01 T07-9: `spoolwarden enterprise remove` on eligible split Hubs."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.datastore_record  # tests patch datastore_mode.record_path

from spoolwarden import backup, backup_crypt, cli, config, datastore_mode, output
from spoolwarden.cli import cmd_enterprise, help_text
from spoolwarden.enterprise.store import cluster


def _run_cli(monkeypatch, capsys, argv: list[str], *, root: bool = True):
    monkeypatch.setattr(cli.context, "_is_root", lambda: root)
    rc = cli.main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _setup_split_hub(tmp_path: Path, monkeypatch, *, mode: str = datastore_mode.LEGACY_SPLIT,
                     enterprise_on: bool = False, password: str | None = "StrongBackupPass-99",
                     cluster_running: bool = True, write_db_xml: bool = True):
    """Prepare a fake Hub layout with an authority record, config, and optional database.xml."""
    etc = tmp_path / "etc"
    state = tmp_path / "state"
    backups = tmp_path / "backups"
    authority = tmp_path / "authority"
    for d in (etc / "enterprise", state, backups, authority):
        d.mkdir(parents=True, exist_ok=True)

    rec_path = authority / datastore_mode.RECORD_NAME
    rec = datastore_mode.Record(mode=mode, generation=2)
    rec_path.write_bytes(datastore_mode.render(rec))

    db_xml = etc / "enterprise" / "database.xml"
    if write_db_xml:
        db_xml.write_text(
            '<enterprise-database version="1"><server mode="local" major="16"/></enterprise-database>\n',
            encoding="utf-8",
        )

    cfg = {"modules": {"server": True, "enterprise": enterprise_on}}
    monkeypatch.setattr(config, "paths", lambda: SimpleNamespace(etc=etc, state=state, web=tmp_path / "web", backups=backups))
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(datastore_mode, "record_path", lambda: rec_path)
    monkeypatch.setattr(datastore_mode, "windows", lambda: False)
    monkeypatch.setattr(datastore_mode, "forget_cache", lambda: None)
    monkeypatch.setattr(datastore_mode, "find_seals", lambda *a, **kw: [])
    monkeypatch.setattr(datastore_mode, "probe_database", lambda _p: (datastore_mode.DB_NO_ROW, "no cutover row"))
    monkeypatch.setattr(cluster, "database_xml_path", lambda: db_xml)
    monkeypatch.setattr(cluster, "read_database_config", lambda _p=None: {"mode": "local", "server": {"major": 16}})
    monkeypatch.setattr(
        cluster,
        "cluster_info",
        lambda **kw: SimpleNamespace(major=16, name="spoolwarden", running=cluster_running),
    )

    events: list[tuple] = []

    @contextlib.contextmanager
    def fake_lock():
        events.append(("lock_enter",))
        yield datastore_mode.TransitionLock(fd=99)
        events.append(("lock_exit",))

    monkeypatch.setattr(datastore_mode, "transition_lock", fake_lock)
    monkeypatch.setattr(cluster, "start_cluster", lambda *, major=None, **kw: events.append(("cluster_start", major)))
    monkeypatch.setattr(cluster, "stop_cluster", lambda *, major=None, **kw: events.append(("cluster_stop", major)))
    monkeypatch.setattr(cluster, "set_start_conf", lambda major, start_mode, **kw: events.append(("start_conf", major, start_mode)) or True)
    monkeypatch.setattr(cmd_enterprise, "_stop_and_disable_enterprise_units", lambda run=None: events.append(("units_stopped",)) or [])
    monkeypatch.setattr(cmd_enterprise, "_enterprise_audit", lambda kind, data: events.append(("audit", kind, data)))
    monkeypatch.setattr(backup, "backups_dir", lambda: backups)
    monkeypatch.setattr(backup, "read_password", lambda: password)

    return SimpleNamespace(
        etc=etc,
        state=state,
        backups=backups,
        authority=authority,
        rec_path=rec_path,
        db_xml=db_xml,
        events=events,
        cfg=cfg,
    )


def _fake_backup_create(backups: Path, name: str = "filament-kit-backup-hub-20261222-1200-v0.8.0.zip.enc") -> Path:
    path = backups / name
    path.write_bytes(b"encrypted-backup-payload")
    return path


# ---------------------------------------------------------------- 1. CLI wiring & root check

def test_enterprise_remove_parses_in_help_table_and_requires_root(monkeypatch, capsys):
    ap, _, _ = cli._build_parser()
    ns = ap.parse_args(["enterprise", "remove", "-y"])
    assert ns.cmd == "enterprise"
    assert ns.enterprise_cmd == "remove"
    assert ns.yes is True

    table_spans = [
        re.sub(r"\s+", " ", sp)
        for row in help_text._COMMAND_TABLE
        for sp in re.findall(r"`([^`]+)`", row[0])
    ]
    assert any(sp.startswith("enterprise remove") for sp in table_spans)

    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y"], root=False)
    assert rc == output.NEEDS_SUDO
    assert "sudo" in err


# ---------------------------------------------------------------- 2. Eligibility refusals

def test_refuses_bound_enterprise_pg_hub_naming_section_5_6(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, mode=datastore_mode.ENTERPRISE_PG)
    called = []
    monkeypatch.setattr(backup, "create", lambda **kw: called.append(kw))

    rc, out, err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "enterprise_pg_bound"
    assert "5.6" in doc["message"]
    assert "export-legacy" in doc["message"]
    assert "5.6" in err
    assert called == []
    assert env.db_xml.exists()
    assert not any(ev[0] in ("units_stopped", "cluster_stop", "cluster_start") for ev in env.events)


@pytest.mark.parametrize("mode,expected_err", [
    (datastore_mode.HOME, "not_split"),
    (datastore_mode.MIGRATING, "invalid_mode"),
    (datastore_mode.RECOVERY_REQUIRED, "invalid_mode"),
])
def test_refuses_non_legacy_split_modes(tmp_path, monkeypatch, capsys, mode, expected_err):
    env = _setup_split_hub(tmp_path, monkeypatch, mode=mode)
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == expected_err
    assert env.db_xml.exists()


def test_refuses_when_enterprise_still_enabled_in_settings(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, enterprise_on=True)
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "enterprise_enabled"
    assert env.db_xml.exists()


def test_refuses_when_seals_exist(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    monkeypatch.setattr(datastore_mode, "find_seals", lambda *a, **kw: [env.state / "foo.db.moved-to-postgresql"])

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "sealed_source"
    assert "5.6" in doc["message"]
    assert env.db_xml.exists()


def test_refuses_when_database_xml_missing(tmp_path, monkeypatch, capsys):
    _setup_split_hub(tmp_path, monkeypatch, write_db_xml=False)
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "missing_database_xml"


def test_refuses_when_cutover_row_exists(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    monkeypatch.setattr(datastore_mode, "probe_database", lambda _p: (datastore_mode.DB_ROW, "cutover row found"))

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "cutover_row"
    assert "5.6" in doc["message"]
    assert env.db_xml.exists()


def test_refuses_when_cutover_row_found_after_starting_stopped_cluster(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    answers = iter([(datastore_mode.DB_NO_ANSWER, "down"), (datastore_mode.DB_ROW, "found")])
    monkeypatch.setattr(datastore_mode, "probe_database", lambda _p: next(answers))

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "cutover_row"
    assert ("cluster_start", 16) in env.events
    assert ("cluster_stop", 16) in env.events
    assert env.db_xml.exists()


def test_refuses_when_backup_password_missing(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, password=None)
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "backup_password_missing"
    assert env.db_xml.exists()
    assert not any(ev[0] == "cluster_start" for ev in env.events)


def test_refuses_when_transition_lock_is_busy(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)

    @contextlib.contextmanager
    def busy_lock():
        raise datastore_mode.TransitionBusy("held by apply")
        yield  # pragma: no cover

    monkeypatch.setattr(datastore_mode, "transition_lock", busy_lock)
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "transition_busy"
    assert env.db_xml.exists()


# ---------------------------------------------------------------- 3. Backup creation & verification failures

def test_backup_creation_failure_leaves_split_hub_intact_and_stops_started_cluster(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    monkeypatch.setattr(backup, "create", lambda **kw: (_ for _ in ()).throw(backup.BackupError("pg_dump failed")))

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "backup_failed"
    assert "pg_dump failed" in doc["message"]
    assert env.db_xml.exists()
    assert ("cluster_start", 16) in env.events
    assert ("cluster_stop", 16) in env.events
    assert not any(ev[0] == "units_stopped" for ev in env.events)
    assert not cmd_enterprise._remove_journal_path().exists()
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.LEGACY_SPLIT


def test_backup_verification_failure_leaves_split_hub_intact(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    monkeypatch.setattr(backup, "create", lambda **kw: _fake_backup_create(env.backups))
    monkeypatch.setattr(
        cmd_enterprise,
        "_verify_encrypted_db_backup",
        lambda _p, _pw: (_ for _ in ()).throw(backup.BackupError("missing Enterprise database dump")),
    )

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "backup_failed"
    assert env.db_xml.exists()
    assert not any(ev[0] == "units_stopped" for ev in env.events)
    assert not cmd_enterprise._remove_journal_path().exists()
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.LEGACY_SPLIT


def test_verify_encrypted_db_backup_checks_encryption_and_dump_member(tmp_path, monkeypatch):
    import zipfile

    plain_zip = tmp_path / "plain.zip"
    with zipfile.ZipFile(plain_zip, "w") as zf:
        zf.writestr("manifest.xml", "<filament-kit-backup format='1'/>")

    # Rejects unencrypted archive.
    with pytest.raises(backup.BackupError, match="encrypted"):
        cmd_enterprise._verify_encrypted_db_backup(plain_zip, "StrongBackupPass-99")

    # Real encrypted archive without enterprise_db is refused.
    enc_path = tmp_path / "backup.zip.enc"
    backup_crypt.encrypt_file(plain_zip, enc_path, "StrongBackupPass-99")
    monkeypatch.setattr(
        backup,
        "verify",
        lambda _p, *, with_host_files=False: SimpleNamespace(enterprise_db=None),
    )
    with pytest.raises(backup.BackupError, match="Enterprise database dump"):
        cmd_enterprise._verify_encrypted_db_backup(enc_path, "StrongBackupPass-99")

    # Wrong password is refused.
    with pytest.raises(backup.BackupError, match="decryption verification failed"):
        cmd_enterprise._verify_encrypted_db_backup(enc_path, "WrongPassword-0000")

    # Valid encrypted archive with enterprise_db passes and returns SHA-256.
    monkeypatch.setattr(
        backup,
        "verify",
        lambda _p, *, with_host_files=False: SimpleNamespace(enterprise_db=object()),
    )
    digest = cmd_enterprise._verify_encrypted_db_backup(enc_path, "StrongBackupPass-99")
    assert digest == hashlib.sha256(enc_path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- 4. Full eligible removal & journal retention

def test_eligible_saved_off_split_hub_removes_enterprise_and_recomputes_home(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    original_xml = env.db_xml.read_bytes()
    backup_calls: list[dict] = []

    def fake_create(**kw):
        backup_calls.append(kw)
        return _fake_backup_create(env.backups)

    fake_sha = "ab" * 32
    monkeypatch.setattr(backup, "create", fake_create)
    monkeypatch.setattr(cmd_enterprise, "_verify_encrypted_db_backup", lambda _p, _pw: fake_sha)

    def fake_establish(*, recompute=False, **kw):
        assert recompute is True
        assert not env.db_xml.exists()
        # Journal must still exist when establish() runs.
        assert cmd_enterprise._remove_journal_path().exists()
        new_rec = datastore_mode.Record(mode=datastore_mode.HOME, generation=3)
        env.rec_path.write_bytes(datastore_mode.render(new_rec))
        return datastore_mode.Outcome(datastore_mode.ModeState(datastore_mode.HOME, record=new_rec), written=True)

    monkeypatch.setattr(datastore_mode, "establish", fake_establish)

    rc, out, err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 0, err
    doc = json.loads(out)
    assert doc["removed"] is True
    assert doc["mode"] == datastore_mode.HOME
    assert doc["backup_sha256"] == fake_sha
    assert backup_calls and backup_calls[0]["database"] is True
    assert not env.db_xml.exists()

    moved = Path(doc["moved_database_xml"])
    assert moved.exists()
    assert moved.parent == env.backups
    assert moved.read_bytes() == original_xml

    assert ("cluster_start", 16) in env.events
    assert ("units_stopped",) in env.events
    assert ("cluster_stop", 16) in env.events
    assert ("start_conf", 16, "manual") in env.events
    assert ("audit", "enterprise.removed", {
        "backup": Path(doc["backup"]).name,
        "moved_database_xml": moved.name,
        "mode": datastore_mode.HOME,
    }) in env.events
    # Journal is cleared once HOME recompute succeeds.
    assert not cmd_enterprise._remove_journal_path().exists()


def test_recompute_failure_retains_journal_and_returns_error(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    monkeypatch.setattr(backup, "create", lambda **kw: _fake_backup_create(env.backups))
    monkeypatch.setattr(cmd_enterprise, "_verify_encrypted_db_backup", lambda _p, _pw: "cd" * 32)
    monkeypatch.setattr(
        datastore_mode,
        "establish",
        lambda *, recompute=False, **kw: datastore_mode.Outcome(
            datastore_mode.ModeState(datastore_mode.RECOVERY_REQUIRED, "record_unreadable")
        ),
    )

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "recompute_failed"
    assert cmd_enterprise._remove_journal_path().exists()
    assert not env.db_xml.exists()


def test_unit_stop_failure_keeps_database_xml_and_clears_journal(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    monkeypatch.setattr(backup, "create", lambda **kw: _fake_backup_create(env.backups))
    monkeypatch.setattr(cmd_enterprise, "_verify_encrypted_db_backup", lambda _p, _pw: "ef" * 32)
    monkeypatch.setattr(
        cmd_enterprise,
        "_stop_and_disable_enterprise_units",
        lambda run=None: ["filament-kit-egress.timer: failed"],
    )

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["error"] == "unit_stop_failed"
    assert env.db_xml.exists()
    assert not cmd_enterprise._remove_journal_path().exists()
    assert ("cluster_stop", 16) in env.events


# ---------------------------------------------------------------- 5. Review rework (r2)

def test_refuses_when_database_never_answers_after_cluster_start(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    monkeypatch.setattr(datastore_mode, "probe_database", lambda _p: (datastore_mode.DB_NO_ANSWER, "down"))
    called: list[dict] = []
    monkeypatch.setattr(backup, "create", lambda **kw: called.append(kw))

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    assert json.loads(out)["error"] == "database_no_answer"
    assert called == []
    assert env.db_xml.exists()
    assert ("cluster_stop", 16) in env.events
    assert not any(ev[0] == "units_stopped" for ev in env.events)


def test_oversized_database_xml_is_refused_without_an_unbounded_read(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    env.db_xml.write_bytes(b"x" * (cmd_enterprise._REMOVE_MAX_CONFIG_BYTES + 100))
    real_read = Path.read_bytes

    def bounded_only(self):
        assert self != env.db_xml, "unbounded read of database.xml"
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", bounded_only)
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    assert json.loads(out)["error"] == "invalid_database_xml"


def test_unreadable_database_xml_is_refused(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)

    def denied(*_a, **_kw):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(cmd_enterprise.bio, "read_bytes", denied)
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert rc == 1
    assert json.loads(out)["error"] == "database_xml_unreadable"
    assert env.db_xml.exists()


def test_backup_is_created_with_the_password_used_to_verify_it(tmp_path, monkeypatch, capsys):
    _setup_split_hub(tmp_path, monkeypatch, password="StrongBackupPass-99")
    calls: list[dict] = []

    def fake_create(**kw):
        calls.append(kw)
        raise backup.BackupError("stop here")

    monkeypatch.setattr(backup, "create", fake_create)
    _run_cli(monkeypatch, capsys, ["enterprise", "remove", "-y", "--json"])
    assert calls[0]["password"] == "StrongBackupPass-99"


def test_journal_descriptor_is_closed_when_fchmod_fails(tmp_path, monkeypatch):
    _setup_split_hub(tmp_path, monkeypatch)
    real_open = os.open
    opened: list[int] = []

    def tracking_open(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        if cmd_enterprise._REMOVE_JOURNAL_NAME in str(path):
            opened.append(fd)
        return fd

    def failing_fchmod(_fd, _mode):
        raise OSError("fchmod refused")

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "fchmod", failing_fchmod, raising=False)
    with pytest.raises(OSError, match="fchmod refused"):
        cmd_enterprise._write_remove_journal({"stage": "prepared"})
    assert len(opened) == 1
    with pytest.raises(OSError):
        os.fstat(opened[0])
