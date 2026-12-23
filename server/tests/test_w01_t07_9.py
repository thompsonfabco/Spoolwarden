"""Unit tests for W01 T07-9: `spoolwarden enterprise remove` on eligible split Hubs."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.datastore_record  # tests patch datastore_mode.record_path

from spoolwarden import backup, backup_crypt, cli, config, datastore_mode, enterprise_removal, output
from spoolwarden.cli import cmd_enterprise, enterprise_ops, help_text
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
    monkeypatch.setattr(enterprise_removal, "unit_state", lambda run=None: ([], []))
    monkeypatch.setattr(enterprise_removal, "start_conf_mode", lambda _major: "auto")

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


def test_recompute_failure_puts_database_xml_back(tmp_path, monkeypatch, capsys):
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
    assert "put back" in doc["message"]
    assert env.db_xml.exists()
    assert not cmd_enterprise._remove_journal_path().exists()
    assert list(env.backups.glob("database-removed-*")) == []
    assert ("start_conf", 16, "auto") in env.events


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


# ---------------------------------------------------------------- 6. Review rework (r3): an unfinished removal at start

_ARGV = ["enterprise", "remove", "-y", "--json"]    # the removal as the tests run it


class _PowerCut(BaseException):
    """Stands for a stop that runs no cleanup of the command."""


def _raiser(exc: BaseException):
    def fail(*_a, **_kw):
        raise exc
    return fail


def _ready(env, monkeypatch) -> list[tuple]:
    """A backup that verifies, a fake establish following database.xml, and the guard's lock and audit."""
    monkeypatch.setattr(backup, "create", lambda **kw: _fake_backup_create(env.backups))
    monkeypatch.setattr(cmd_enterprise, "_verify_encrypted_db_backup",
                        lambda p, _pw: hashlib.sha256(p.read_bytes()).hexdigest())

    def establish(*, recompute=False, **_kw):
        mode = datastore_mode.LEGACY_SPLIT if env.db_xml.exists() else datastore_mode.HOME
        rec = datastore_mode.read_mode(env.rec_path).record
        if rec.mode != mode:
            rec = datastore_mode.Record(mode=mode, generation=rec.generation + 1)
            env.rec_path.write_bytes(datastore_mode.render(rec))
        return datastore_mode.Outcome(datastore_mode.ModeState(mode, record=rec), message=f"mode {mode}")

    monkeypatch.setattr(datastore_mode, "establish", establish)
    monkeypatch.setattr(datastore_mode, "take_transition_lock", lambda: SimpleNamespace(release=lambda: None))
    audits: list[tuple] = []
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", lambda kind, data: audits.append((kind, data)))
    return audits


def _stop_at(stage: str, env, monkeypatch) -> None:
    """Run the removal and cut it off at `stage`, as a power cut would."""
    with monkeypatch.context() as m:
        m.setattr(cli.context, "_is_root", lambda: True)
        m.setattr(cmd_enterprise, "_remove_abort", lambda _found: None)
        real_write = cmd_enterprise._write_remove_journal
        real_establish = datastore_mode.establish
        if stage == "journal_written":
            m.setattr(cmd_enterprise, "_stop_and_disable_enterprise_units", _raiser(_PowerCut()))
        elif stage == "services_stopped":
            m.setattr(cmd_enterprise, "_move_database_xml", _raiser(_PowerCut()))
        elif stage == "copied":
            def copy_only(src, dest, _sha):
                dest.write_bytes(src.read_bytes())
                raise _PowerCut()
            m.setattr(cmd_enterprise, "_move_database_xml", copy_only)
        elif stage == "moved":
            def second_write_dies(data):
                if data["stage"] == "moved":
                    raise _PowerCut()
                return real_write(data)
            m.setattr(cmd_enterprise, "_write_remove_journal", second_write_dies)
        elif stage == "stage_moved":
            m.setattr(datastore_mode, "establish", _raiser(_PowerCut()))
        else:
            assert stage == "home_written"

            def write_then_die(**kw):
                real_establish(**kw)
                raise _PowerCut()
            m.setattr(datastore_mode, "establish", write_then_die)
        with pytest.raises(_PowerCut):
            cli.main(_ARGV)


@pytest.mark.parametrize("stage,completes", [
    ("journal_written", False), ("services_stopped", False), ("copied", False),
    ("moved", True), ("stage_moved", True), ("home_written", True),
])
def test_a_stop_at_every_journal_stage_is_resolved_at_the_next_start(tmp_path, monkeypatch, capsys, stage, completes):
    env = _setup_split_hub(tmp_path, monkeypatch)
    original = env.db_xml.read_bytes()
    audits = _ready(env, monkeypatch)
    _stop_at(stage, env, monkeypatch)
    journal = cmd_enterprise._remove_journal_path()
    data = enterprise_removal.read(journal)
    assert data["stage"] == ("moved" if stage in ("stage_moved", "home_written") else "prepared")
    copy = Path(data["dest_db_xml"])

    status, line = datastore_mode.check_start()

    assert status == 0
    assert not journal.exists()
    mode = datastore_mode.read_mode(env.rec_path).mode
    if completes:
        assert "completed" in line and mode == datastore_mode.HOME
        assert not env.db_xml.exists() and copy.read_bytes() == original
        assert [k for k, _d in audits] == ["enterprise.removed"]
    else:
        assert "undone" in line and mode == datastore_mode.LEGACY_SPLIT
        assert env.db_xml.read_bytes() == original and not copy.exists()
        assert audits == []


@pytest.mark.parametrize("damage", ["missing", "changed"])
@pytest.mark.parametrize("stage", ["moved", "home_written"])
def test_a_bad_backup_at_start_puts_the_split_hub_back(tmp_path, monkeypatch, capsys, stage, damage):
    env = _setup_split_hub(tmp_path, monkeypatch)
    original = env.db_xml.read_bytes()
    _ready(env, monkeypatch)
    _stop_at(stage, env, monkeypatch)
    archive = Path(enterprise_removal.read(cmd_enterprise._remove_journal_path())["backup_path"])
    archive.unlink() if damage == "missing" else archive.write_bytes(b"damaged")

    _status, line = datastore_mode.check_start()

    assert "missing or changed" in line
    assert env.db_xml.read_bytes() == original
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.LEGACY_SPLIT
    assert not cmd_enterprise._remove_journal_path().exists()


@pytest.mark.parametrize("state", ["neither", "source_changed", "copy_changed", "journal_damaged"])
def test_a_disagreement_at_start_is_reported_and_nothing_is_written(tmp_path, monkeypatch, capsys, state):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("moved", env, monkeypatch)
    journal = cmd_enterprise._remove_journal_path()
    copy = Path(enterprise_removal.read(journal)["dest_db_xml"])
    if state == "neither":
        copy.unlink()
    elif state == "source_changed":
        env.db_xml.write_text("<other/>", encoding="utf-8")
    elif state == "copy_changed":
        copy.write_text("<other/>", encoding="utf-8")
    else:
        journal.write_text("<enterprise-remove", encoding="utf-8")
    record = env.rec_path.read_bytes()

    status, line = datastore_mode.check_start()

    assert status == 0 and "unfinished" in line and str(journal) in line
    assert journal.exists() and env.rec_path.read_bytes() == record


def test_a_second_run_refuses_while_the_journal_is_unresolved(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("moved", env, monkeypatch)
    journal = cmd_enterprise._remove_journal_path()
    before = journal.read_bytes()
    capsys.readouterr()

    rc, out, _err = _run_cli(monkeypatch, capsys, _ARGV)

    assert rc == 1 and json.loads(out)["error"] == "removal_unfinished"
    assert journal.read_bytes() == before


# ---------------------------------------------------------------- 7. Review rework (r3): failures, prompt, checks

@pytest.mark.parametrize("broken,error", [
    ("second_journal", "recompute_failed"), ("establish", "recompute_failed"), ("move", "move_failed"),
    ("cluster_stop", "cluster_stop_failed"), ("units", "unit_stop_failed"),
    ("first_journal", "journal_write_failed"),
])
def test_a_failure_puts_the_hub_back_as_it_was(tmp_path, monkeypatch, capsys, broken, error):
    env = _setup_split_hub(tmp_path, monkeypatch)    # the cluster runs
    original = env.db_xml.read_bytes()
    _ready(env, monkeypatch)
    monkeypatch.setattr(enterprise_removal, "unit_state", lambda run=None: (["a.timer"], ["a.timer"]))
    systemctl: list[list[str]] = []
    monkeypatch.setattr(enterprise_removal, "_systemctl",
                        lambda cmd: systemctl.append(cmd) or SimpleNamespace(returncode=0))
    real_write = cmd_enterprise._write_remove_journal
    if broken in ("first_journal", "second_journal"):
        stage = "prepared" if broken == "first_journal" else "moved"

        def write(data):
            if data["stage"] == stage:
                raise OSError(28, "No space left on device")
            return real_write(data)
        monkeypatch.setattr(cmd_enterprise, "_write_remove_journal", write)
    elif broken == "establish":
        monkeypatch.setattr(datastore_mode, "establish",
                            _raiser(datastore_mode.RecordWriteError(28, "No space left on device")))
    elif broken == "move":
        monkeypatch.setattr(cmd_enterprise, "_move_database_xml", _raiser(OSError(28, "full")))
    elif broken == "cluster_stop":
        monkeypatch.setattr(cluster, "stop_cluster", _raiser(cluster.ClusterError("stuck")))
    else:
        monkeypatch.setattr(cmd_enterprise, "_stop_and_disable_enterprise_units", lambda run=None: ["a.timer: no"])

    rc, out, _err = _run_cli(monkeypatch, capsys, _ARGV)

    doc = json.loads(out)
    assert rc == 1 and doc["error"] == error and "put back" in doc["message"]
    assert env.db_xml.read_bytes() == original
    assert list(env.backups.glob("database-removed-*")) == []
    assert not cmd_enterprise._remove_journal_path().exists()
    assert ["systemctl", "enable", "a.timer"] in systemctl
    assert ["systemctl", "start", "--no-block", "a.timer"] in systemctl
    assert ("cluster_start", 16) in env.events


def test_what_cannot_be_put_back_is_named_and_the_journal_stays(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    monkeypatch.setattr(cmd_enterprise, "_move_database_xml", _raiser(OSError(28, "full")))
    monkeypatch.setattr(cluster, "start_cluster", _raiser(cluster.ClusterError("will not start")))

    rc, out, _err = _run_cli(monkeypatch, capsys, _ARGV)

    message = json.loads(out)["message"]
    assert rc == 1 and "Not put back" in message and "will not start" in message
    assert cmd_enterprise._remove_journal_path().exists()


def test_ctrl_c_during_the_backup_stops_the_cluster_this_command_started(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    monkeypatch.setattr(backup, "create", _raiser(_PowerCut()))
    with monkeypatch.context() as m, pytest.raises(_PowerCut):
        m.setattr(cli.context, "_is_root", lambda: True)
        cli.main(_ARGV)
    assert ("cluster_stop", 16) in env.events


def test_the_question_comes_before_the_lock_and_every_check_runs_again_under_it(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)

    def save_on_while_waiting(*_a, **_kw):
        env.events.append(("asked",))
        env.cfg["modules"]["enterprise"] = True

    monkeypatch.setattr(cmd_enterprise.context, "_confirm", save_on_while_waiting)
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove", "--json"])
    assert rc == 1 and json.loads(out)["error"] == "enterprise_enabled"
    assert env.events[:2] == [("asked",), ("lock_enter",)]
    assert env.db_xml.exists()


def test_no_at_the_question_changes_nothing(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    monkeypatch.setattr(cmd_enterprise.context, "_confirm", lambda *_a, **_kw: 1)
    monkeypatch.setattr(backup, "create", _raiser(AssertionError("no backup after a no")))
    rc, _out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "remove"])
    assert rc == 1
    assert env.events == []


@pytest.mark.parametrize("broken", ["config", "start"])
def test_a_database_that_cannot_be_checked_is_answered_without_a_traceback(tmp_path, monkeypatch, capsys, broken):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    monkeypatch.setattr(datastore_mode, "probe_database", lambda _p: (datastore_mode.DB_NO_ANSWER, "down"))
    if broken == "config":
        monkeypatch.setattr(cluster, "read_database_config", _raiser(cluster.ClusterError("invalid database.xml")))
    else:
        monkeypatch.setattr(cluster, "start_cluster", _raiser(subprocess.CalledProcessError(1, "systemctl")))
    rc, out, _err = _run_cli(monkeypatch, capsys, _ARGV)
    assert rc == 1 and json.loads(out)["error"] == "database_check_failed"
    assert env.db_xml.exists()
    assert (("cluster_stop", 16) in env.events) == (broken == "start")


def test_an_unreadable_cutover_table_has_its_own_refusal(tmp_path, monkeypatch, capsys):
    _setup_split_hub(tmp_path, monkeypatch)
    monkeypatch.setattr(datastore_mode, "probe_database", lambda _p: (datastore_mode.DB_UNREADABLE, "denied"))
    rc, out, _err = _run_cli(monkeypatch, capsys, _ARGV)
    assert rc == 1 and json.loads(out)["error"] == "cutover_unreadable"


@pytest.mark.parametrize("kind", ["link", "folder"])
def test_database_xml_that_is_not_a_plain_file_is_refused(tmp_path, monkeypatch, capsys, kind):
    env = _setup_split_hub(tmp_path, monkeypatch, write_db_xml=False)
    if kind == "folder":
        env.db_xml.mkdir()
    else:
        target = tmp_path / "elsewhere.xml"
        target.write_text("<enterprise-database/>", encoding="utf-8")
        try:
            os.symlink(target, env.db_xml)
        except OSError:
            pytest.skip("symlinks need a privilege on this system")
    rc, out, _err = _run_cli(monkeypatch, capsys, _ARGV)
    assert rc == 1 and json.loads(out)["error"] == "missing_database_xml"


def test_the_move_checks_the_source_and_the_copy(tmp_path, monkeypatch):
    src, dest = tmp_path / "database.xml", tmp_path / "copy.xml"
    src.write_bytes(b"<x/>")
    with pytest.raises(OSError, match="changed before"):
        cmd_enterprise._move_database_xml(src, dest, "00" * 32)
    assert src.exists() and not dest.exists()
    monkeypatch.setattr(cmd_enterprise.bio, "sha256_file", lambda _p: "00" * 32)
    with pytest.raises(OSError, match="did not match"):
        cmd_enterprise._move_database_xml(src, dest, hashlib.sha256(b"<x/>").hexdigest())
    assert src.exists() and not dest.exists()


def test_the_move_reads_no_more_than_the_bound(tmp_path, monkeypatch):
    src = tmp_path / "database.xml"
    src.write_bytes(b"x" * (cmd_enterprise._REMOVE_MAX_CONFIG_BYTES + 100))
    monkeypatch.setattr(Path, "read_bytes", _raiser(AssertionError("unbounded read of database.xml")))
    with pytest.raises(OSError, match="exceeds"):
        cmd_enterprise._move_database_xml(src, tmp_path / "copy.xml", "00" * 32)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_the_journal_is_for_root_alone(tmp_path, monkeypatch):
    _setup_split_hub(tmp_path, monkeypatch)
    old = os.umask(0)
    try:
        path = cmd_enterprise._write_remove_journal({"stage": "prepared"})
    finally:
        os.umask(old)
    assert path.stat().st_mode & 0o777 == 0o600
