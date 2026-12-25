"""Unit tests for W01 T07-9: `spoolwarden enterprise remove` on eligible split Hubs."""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.datastore_record  # tests patch datastore_mode.record_path

from spoolwarden import alerts_api, audit_read, backup, backup_crypt, cli, config, datastore_mode, enterprise_removal, events, hostlayout, modules, output
from spoolwarden.cli import cmd_enterprise, enterprise_ops, help_text
from spoolwarden.enterprise.store import audit_spool, cluster, conversion_recovery


# Linux Hub only: these write the mode record under its flock. A Windows Hub has no record (HOME, fixed in code) and
# `enterprise remove` refuses HOME before it gets there.
linux_removal = pytest.mark.skipif(os.name == "nt", reason="writes the mode record under a flock: a Windows Hub is "
                                   "always HOME and never removes Enterprise")

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs os.O_NOFOLLOW: the Linux record reader of datastore_mode")    # the starts that read it

REAL_AUDIT = enterprise_ops._enterprise_audit    # the real writers, for the tests that count stored events
REAL_CMD_AUDIT = cmd_enterprise._enterprise_audit    # the command's own name for the same writer
REAL_TAKE_LOCK = datastore_mode.take_transition_lock    # the real lock, for the test that hands one down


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
    if os.name == "nt":    # Windows settles a new file's times late, so the Linux reader's steadiness check can call it damaged
        monkeypatch.setattr(datastore_mode, "_record_bytes", lambda p: Path(p).read_bytes())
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
    monkeypatch.setattr(cmd_enterprise, "_enterprise_audit", 
                        lambda kind, data: (events.append(("audit", kind, data)), REAL_CMD_AUDIT(kind, data)))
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


def _fake_backup_create(backups: Path, name: str = f"{hostlayout.UNIT_PREFIX}-backup-hub-20261222-1200-v0.8.0.zip.enc") -> Path:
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
    assert not cmd_enterprise._remove_journal_path().exists()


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
        zf.writestr("manifest.xml", f"<{hostlayout.UNIT_PREFIX}-backup format='1'/>")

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

@linux_removal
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

    real_record = datastore_mode.write_record

    def write_record(rec, path=None):
        assert not env.db_xml.exists()    # the journal says final before HOME is written
        assert enterprise_removal.read(cmd_enterprise._remove_journal_path())["stage"] == "final"
        real_record(rec, path)

    monkeypatch.setattr(datastore_mode, "write_record", write_record)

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


@linux_removal
def test_home_that_cannot_be_written_leaves_the_removal_final(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(datastore_mode, "write_record",
                  _raiser(datastore_mode.RecordWriteError(28, "No space left on device")))
        rc, out, _err = _run_cli(m, capsys, _ARGV)
    doc = json.loads(out)
    assert rc == 1 and doc["error"] == "recompute_failed" and "can no longer be taken back" in doc["message"]
    assert str(_journal()) in doc["message"] and _journal().exists() and not env.db_xml.exists()

    datastore_mode.check_start()

    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.HOME
    assert not _journal().exists() and _all_removed_events(env) == 1


def test_unit_stop_failure_keeps_database_xml_and_clears_journal(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    monkeypatch.setattr(backup, "create", lambda **kw: _fake_backup_create(env.backups))
    monkeypatch.setattr(cmd_enterprise, "_verify_encrypted_db_backup", lambda _p, _pw: "ef" * 32)
    monkeypatch.setattr(
        cmd_enterprise,
        "_stop_and_disable_enterprise_units",
        lambda run=None: [f"{hostlayout.EGRESS_TIMER}: failed"],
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
        if rec is None:    # a damaged or missing record is not this fake's to write
            return datastore_mode.Outcome(datastore_mode.read_mode(env.rec_path), message="record left as it is")
        if rec.mode != mode:
            rec = datastore_mode.Record(mode=mode, generation=rec.generation + 1)
            env.rec_path.write_bytes(datastore_mode.render(rec))
        return datastore_mode.Outcome(datastore_mode.ModeState(mode, record=rec), message=f"mode {mode}")

    monkeypatch.setattr(datastore_mode, "establish", establish)
    monkeypatch.setattr(datastore_mode, "take_transition_lock", lambda: SimpleNamespace(release=lambda: None, inherited=False))
    audits: list[tuple] = []
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", 
                        lambda kind, data: (audits.append((kind, data)), REAL_AUDIT(kind, data)))
    return audits


def _stop_at(stage: str, env, monkeypatch) -> None:
    """Run the removal and cut it off at `stage`, as a power cut would."""
    with monkeypatch.context() as m:
        m.setattr(cli.context, "_is_root", lambda: True)
        m.setattr(cmd_enterprise, "_remove_abort", lambda _found: None)
        real_write = cmd_enterprise._write_remove_journal
        real_record = datastore_mode.write_record
        if stage == "journal_written":
            m.setattr(cmd_enterprise, "_stop_and_disable_enterprise_units", _raiser(_PowerCut()))
        elif stage == "services_stopped":
            m.setattr(cmd_enterprise, "_move_database_xml", _raiser(_PowerCut()))
        elif stage == "copied":
            def copy_only(src, dest, _sha):
                dest.write_bytes(src.read_bytes())
                raise _PowerCut()
            m.setattr(cmd_enterprise, "_move_database_xml", copy_only)
        elif stage == "moved":    # after the move, before the journal says final
            def note_dies(data):
                if data["stage"] == enterprise_removal.FINAL:
                    raise _PowerCut()
                return real_write(data)
            m.setattr(cmd_enterprise, "_write_remove_journal", note_dies)
        elif stage == "noted":
            m.setattr(datastore_mode, "write_record", _raiser(_PowerCut()))
        else:
            assert stage == "home_written"

            def write_then_die(rec, path=None):
                real_record(rec, path)
                raise _PowerCut()
            m.setattr(datastore_mode, "write_record", write_then_die)
        with pytest.raises(_PowerCut):
            cli.main(_ARGV)


def _as_older(journal: Path) -> None:
    """The journal as it was written before it said itself whether the removal is final (D635)."""
    data = enterprise_removal.read(journal)
    for copy in enterprise_removal._seconds():
        copy.unlink()
    del data["id"]
    if data["stage"] == enterprise_removal.FINAL:
        data["stage"] = "moved"
    enterprise_removal.write(journal, data)


@posix_only
@pytest.mark.parametrize("stage,completes", [
    ("journal_written", False), ("services_stopped", False), ("copied", False),
    ("moved", False), pytest.param("noted", True, marks=linux_removal), pytest.param("home_written", True, marks=linux_removal),
])
def test_a_stop_at_every_journal_stage_is_resolved_at_the_next_start(tmp_path, monkeypatch, capsys, stage, completes):
    env = _setup_split_hub(tmp_path, monkeypatch)
    original = env.db_xml.read_bytes()
    audits = _ready(env, monkeypatch)
    _stop_at(stage, env, monkeypatch)
    journal = cmd_enterprise._remove_journal_path()
    data = enterprise_removal.read(journal)
    assert data["stage"] == ("final" if stage in ("noted", "home_written") else "prepared")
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


@posix_only
@pytest.mark.parametrize("damage", ["missing", "changed"])
@pytest.mark.parametrize("stage", ["moved"])
def test_a_bad_backup_at_start_puts_the_split_hub_back(tmp_path, monkeypatch, capsys, stage, damage):
    env = _setup_split_hub(tmp_path, monkeypatch)
    original = env.db_xml.read_bytes()
    _ready(env, monkeypatch)
    _stop_at(stage, env, monkeypatch)
    _as_older(_journal())    # only an older journal is completed on the strength of the backup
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
    else:    # one copy damaged is read from the other: the files still disagree
        journal.write_text("<enterprise-remove", encoding="utf-8")
        copy.write_text("<other/>", encoding="utf-8")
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
    ("second_journal", "journal_write_failed"), ("move", "move_failed"),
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
        stage = "prepared" if broken == "first_journal" else "final"

        def write(data):
            if data["stage"] == stage:
                raise OSError(28, "No space left on device")
            return real_write(data)
        monkeypatch.setattr(cmd_enterprise, "_write_remove_journal", write)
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


# ---------------------------------------------------------------- 8. Review rework (r4): old journals, event, owner



def _apply_reaching(env, monkeypatch) -> list[tuple[str, bool, bool]]:
    """`modules apply` cut off at its planning; each entry is what the planning saw: the mode, database.xml present,
    the journal present."""
    seen: list[tuple[str, bool, bool]] = []

    def plan():
        seen.append((datastore_mode.read_mode(env.rec_path).mode, env.db_xml.exists(),
                     cmd_enterprise._remove_journal_path().exists()))
        raise modules.ModuleError("stop here")

    monkeypatch.setattr(cli.context, "_plan_after_migration", plan)
    monkeypatch.setattr(cli.context, "_require_root", lambda: True)
    return seen


def _service_events(env) -> list[tuple]:
    return [e for e in env.events if e[0] in ("cluster_stop", "cluster_start", "start_conf")]


def _removed_events() -> list[dict]:
    return events.store().read(0, 1000, ["enterprise.removed"], audit=audit_read.token("cli"))["events"]


@pytest.mark.parametrize("journal_left", [True, False])
def test_apply_after_enterprise_is_on_again_sets_the_old_journal_aside(tmp_path, monkeypatch, capsys, journal_left):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    _ready(env, monkeypatch)
    if journal_left:
        _stop_at("journal_written", env, monkeypatch)
    env.cfg["modules"]["enterprise"] = True
    env.events.clear()
    seen = _apply_reaching(env, monkeypatch)

    _run_cli(monkeypatch, capsys, ["modules", "apply"])
    datastore_mode.check_start()

    assert seen == [(datastore_mode.LEGACY_SPLIT, True, False)]
    assert _service_events(env) == []


@pytest.mark.parametrize("journal_left", [pytest.param(True, marks=posix_only), False])
def test_a_start_with_enterprise_on_again_touches_no_service(tmp_path, monkeypatch, capsys, journal_left):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    _ready(env, monkeypatch)
    if journal_left:
        _stop_at("journal_written", env, monkeypatch)
    env.cfg["modules"]["enterprise"] = True
    env.events.clear()
    journal = cmd_enterprise._remove_journal_path()

    _status, line = datastore_mode.check_start()

    assert _service_events(env) == [] and not journal.exists()
    assert (str(journal) in line) == journal_left


@pytest.mark.skipif(os.name == "nt", reason="POSIX record lock")
@pytest.mark.parametrize("journal", ["stale", "damaged", "none"])
def test_an_old_journal_never_keeps_an_interrupted_migration_from_being_undone(tmp_path, monkeypatch, capsys, journal):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    _ready(env, monkeypatch)
    if journal != "none":
        _stop_at("journal_written", env, monkeypatch)
    if journal == "damaged":
        cmd_enterprise._remove_journal_path().write_text("<enterprise-remove", encoding="utf-8")
    env.cfg["modules"]["enterprise"] = True
    record = datastore_mode.read_mode(env.rec_path).record
    env.rec_path.write_bytes(datastore_mode.render(datastore_mode.transition(
        record, datastore_mode.MIGRATING, earlier_mode=datastore_mode.LEGACY_SPLIT)))
    monkeypatch.setattr(datastore_mode, "past_point_of_no_return", lambda *_a: False)
    monkeypatch.setattr(datastore_mode, "_take_lock_at", lambda _p: SimpleNamespace(release=lambda: None))
    env.events.clear()

    _status, line = datastore_mode.check_start()

    assert "mode LEGACY_SPLIT restored" in line
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.LEGACY_SPLIT
    assert _service_events(env) == []


@pytest.mark.parametrize("journal_left", [True, False])
@pytest.mark.parametrize("final", [True, False])
def test_apply_settles_a_moved_database_xml_before_anything_is_written(tmp_path, monkeypatch, capsys, final,
                                                                      journal_left):
    if os.name == "nt" and final and journal_left:    # the only case that writes HOME
        pytest.skip(linux_removal.kwargs["reason"])
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    if journal_left:
        _stop_at("noted" if final else "moved", env, monkeypatch)
    seen = _apply_reaching(env, monkeypatch)

    _run_cli(monkeypatch, capsys, ["modules", "apply"])

    completed = journal_left and final
    mode = datastore_mode.HOME if completed else datastore_mode.LEGACY_SPLIT
    assert seen == [(mode, not completed, False)]


@pytest.mark.parametrize("journal_left", [pytest.param(True, marks=linux_removal), False])
@pytest.mark.parametrize("damaged", [True, False])
def test_enterprise_on_again_after_the_mode_became_home(tmp_path, monkeypatch, capsys, damaged, journal_left):
    env = _setup_split_hub(tmp_path, monkeypatch)
    original = env.db_xml.read_bytes()
    audits = _ready(env, monkeypatch)
    if journal_left:
        _stop_at("home_written", env, monkeypatch)
        if damaged:
            Path(enterprise_removal.read(cmd_enterprise._remove_journal_path())["backup_path"]).write_bytes(b"bad")
    env.cfg["modules"]["enterprise"] = True
    env.events.clear()
    seen = _apply_reaching(env, monkeypatch)

    _run_cli(monkeypatch, capsys, ["modules", "apply"])
    _status, line = datastore_mode.check_start()

    assert len(seen) == 1 and not seen[0][2] and "unfinished" not in line
    assert _service_events(env) == []
    if journal_left:    # HOME was written: the removal is final, whatever became of the backup
        assert not env.db_xml.exists() and [k for k, _d in audits] == ["enterprise.removed"]
    else:
        assert env.db_xml.read_bytes() == original and audits == []


@pytest.mark.parametrize("command", [["modules", "apply"], ["datastore", "migrate"]])
@pytest.mark.parametrize("blocked", ["disagrees", "busy"])
def test_a_journal_that_cannot_be_settled_refuses_and_changes_nothing(tmp_path, monkeypatch, capsys, command,
                                                                      blocked):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("moved", env, monkeypatch)
    journal = cmd_enterprise._remove_journal_path()
    if blocked == "disagrees":
        Path(enterprise_removal.read(journal)["dest_db_xml"]).write_text("<other/>", encoding="utf-8")
    else:
        monkeypatch.setattr(datastore_mode, "take_transition_lock", _raiser(datastore_mode.TransitionBusy()))
    before = (journal.read_bytes(), env.rec_path.read_bytes())
    seen = _apply_reaching(env, monkeypatch)
    monkeypatch.setattr(conversion_recovery, "start", lambda **_kw: seen.append("converted"))

    rc, _out, err = _run_cli(monkeypatch, capsys, command)

    assert rc == 1 and "unfinished" in err and seen == []
    assert (journal.read_bytes(), env.rec_path.read_bytes()) == before


@linux_removal
@pytest.mark.parametrize("cut", ["before_event", "after_event", "event_refused"])
def test_a_removal_cut_off_around_its_event_has_exactly_one(tmp_path, monkeypatch, capsys, cut):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", REAL_AUDIT)
    monkeypatch.setattr(cmd_enterprise, "_enterprise_audit", REAL_CMD_AUDIT)
    with monkeypatch.context() as m:
        m.setattr(cli.context, "_is_root", lambda: True)
        if cut == "before_event":
            m.setattr(cmd_enterprise, "_enterprise_audit", _raiser(_PowerCut()))
            m.setattr(cmd_enterprise, "_remove_abort", lambda _found: None)
        elif cut == "after_event":
            m.setattr(enterprise_removal, "clear", _raiser(_PowerCut()))
            m.setattr(cmd_enterprise, "_remove_abort", lambda _found: None)
        else:
            m.setattr(cmd_enterprise, "_enterprise_audit", _raiser(OSError(28, "full")))
        if cut == "event_refused":
            assert cli.main(_ARGV) == 1
        else:
            with pytest.raises(_PowerCut):
                cli.main(_ARGV)
    assert cmd_enterprise._remove_journal_path().exists()
    assert len(_removed_events()) == (1 if cut == "after_event" else 0)

    datastore_mode.check_start()

    assert not cmd_enterprise._remove_journal_path().exists()
    assert len(_removed_events()) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX owner and mode")
def test_a_put_back_cut_off_never_leaves_the_wrong_owner_or_mode(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    env.db_xml.chmod(0o640)
    original = env.db_xml.read_bytes()
    _ready(env, monkeypatch)
    _stop_at("moved", env, monkeypatch)
    data = enterprise_removal.read(cmd_enterprise._remove_journal_path())
    Path(data["backup_path"]).write_bytes(b"bad")
    owners: list[tuple[int, int]] = []
    at_rename: list[tuple] = []
    real_replace = os.replace

    def replace(src, dest, *a, **kw):
        if Path(dest) == env.db_xml:
            at_rename.append((os.stat(src).st_mode & 0o777, list(owners), env.db_xml.exists()))
            raise _PowerCut()
        return real_replace(src, dest, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(os, "geteuid", lambda: 0)
        m.setattr(os, "fchown", lambda _fd, uid, gid: owners.append((uid, gid)))
        m.setattr(os, "replace", replace)
        with pytest.raises(_PowerCut):
            datastore_mode.check_start()
    found = (int(data["db_xml_uid"]), int(data["db_xml_gid"]))
    assert at_rename == [(0o640, [found], False)] and not env.db_xml.exists()
    env.db_xml.with_name(f".{env.db_xml.name}.restore").write_bytes(b"left by the power cut")

    datastore_mode.check_start()

    assert env.db_xml.read_bytes() == original and env.db_xml.stat().st_mode & 0o777 == 0o640
    assert not cmd_enterprise._remove_journal_path().exists()


@pytest.mark.parametrize("enterprise_on", [False, True])
def test_a_cluster_this_command_started_is_journaled_before_the_start(tmp_path, monkeypatch, capsys, enterprise_on):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    _ready(env, monkeypatch)
    journal = cmd_enterprise._remove_journal_path()
    with monkeypatch.context() as m:
        m.setattr(cli.context, "_is_root", lambda: True)
        m.setattr(cmd_enterprise, "_stop_started_cluster", lambda *_a: None)
        m.setattr(cluster, "start_cluster", _raiser(_PowerCut()))
        with pytest.raises(_PowerCut):
            cli.main(_ARGV)
    assert enterprise_removal.read(journal)["cluster_major"] == "16"
    env.cfg["modules"]["enterprise"] = enterprise_on
    env.events.clear()

    datastore_mode.check_start()

    assert (("cluster_stop", 16) in env.events) != enterprise_on
    assert not journal.exists()


def test_a_cluster_is_not_started_when_the_journal_cannot_be_written(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    _ready(env, monkeypatch)
    monkeypatch.setattr(cmd_enterprise, "_write_remove_journal", _raiser(OSError(28, "full")))

    rc, out, _err = _run_cli(monkeypatch, capsys, _ARGV)

    assert rc == 1 and json.loads(out)["error"] == "journal_write_failed"
    assert _service_events(env) == []


def test_a_journal_that_appears_at_the_question_is_seen_under_the_lock(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    journal = cmd_enterprise._remove_journal_path()
    monkeypatch.setattr(cmd_enterprise.context, "_confirm",
                        lambda *_a, **_kw: journal.write_text("earlier", encoding="utf-8") and None)

    rc, out, _err = _run_cli(monkeypatch, capsys, _ARGV)

    assert rc == 1 and json.loads(out)["error"] == "removal_unfinished"
    assert env.db_xml.exists() and journal.read_text(encoding="utf-8") == "earlier"


@pytest.mark.parametrize("changed", ["source_path", "copy_folder"])
def test_a_journal_for_another_path_is_set_aside_and_nothing_is_touched(tmp_path, monkeypatch, capsys, changed):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("journal_written", env, monkeypatch)
    journal = cmd_enterprise._remove_journal_path()
    data = enterprise_removal.read(journal)
    if changed == "source_path":
        other = tmp_path / "other.xml"
        other.write_bytes(env.db_xml.read_bytes())
        data["source_db_xml"] = str(other)
    else:
        data["dest_db_xml"] = str(tmp_path / Path(data["dest_db_xml"]).name)
    enterprise_removal.write(journal, data)    # both copies
    before = (env.rec_path.read_bytes(), env.db_xml.exists())
    env.events.clear()

    _status, line = datastore_mode.check_start()

    assert "cannot be read" in line and "another" in line or "outside the backup folder" in line
    assert not journal.exists() and len(list(journal.parent.glob(journal.name + ".damaged-*"))) == 1
    assert (env.rec_path.read_bytes(), env.db_xml.exists()) == before
    assert _service_events(env) == []


@linux_removal
@pytest.mark.parametrize("stop", [_PowerCut(), OSError(28, "full")])
def test_nothing_is_put_back_once_home_is_written(tmp_path, monkeypatch, capsys, stop):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    real = datastore_mode.write_record

    def write_then_fail(rec, path=None):
        real(rec, path)
        raise stop

    monkeypatch.setattr(datastore_mode, "write_record", write_then_fail)
    if isinstance(stop, _PowerCut):
        with pytest.raises(_PowerCut):
            _run_cli(monkeypatch, capsys, _ARGV)
    else:
        rc, out, _err = _run_cli(monkeypatch, capsys, _ARGV)
        assert rc == 1 and "can no longer be taken back" in json.loads(out)["message"]

    assert not env.db_xml.exists() and _journal().exists()
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.HOME


def test_the_start_leaves_a_running_removal_alone(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("moved", env, monkeypatch)
    monkeypatch.setattr(datastore_mode, "take_transition_lock", _raiser(datastore_mode.TransitionBusy()))

    _status, line = datastore_mode.check_start()

    assert "holds the transition lock" in line
    assert cmd_enterprise._remove_journal_path().exists() and not env.db_xml.exists()


def test_enterprise_on_again_before_home_was_written_gets_its_file_back(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    original = env.db_xml.read_bytes()
    audits = _ready(env, monkeypatch)
    _stop_at("moved", env, monkeypatch)
    env.cfg["modules"]["enterprise"] = True
    env.events.clear()

    datastore_mode.check_start()

    assert env.db_xml.read_bytes() == original and audits == [] and _service_events(env) == []
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.LEGACY_SPLIT


@linux_removal
def test_a_stored_event_means_complete_even_when_the_backup_is_gone(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    monkeypatch.setattr(cmd_enterprise, "_enterprise_audit", REAL_CMD_AUDIT)
    with monkeypatch.context() as m:
        m.setattr(cli.context, "_is_root", lambda: True)
        m.setattr(enterprise_removal, "clear", _raiser(_PowerCut()))
        m.setattr(cmd_enterprise, "_remove_abort", lambda _found: None)
        with pytest.raises(_PowerCut):
            cli.main(_ARGV)
    Path(enterprise_removal.read(cmd_enterprise._remove_journal_path())["backup_path"]).unlink()

    datastore_mode.check_start()

    assert not env.db_xml.exists() and not cmd_enterprise._remove_journal_path().exists()
    assert len(_removed_events()) == 1


# ---------------------------------------------------------------- the fifth round (D600)

def _journal() -> Path:
    return cmd_enterprise._remove_journal_path()


def _all_removed_events(env) -> int:
    """The removal events in the event files and the audit spools together."""
    stored = events.EventStore(env.state / "events").read(0, 1000, ["enterprise.removed"],
                                                          audit=audit_read.token("cli"))["events"]
    spooled = [f for base in (env.etc, env.state)
               for f in (base / "enterprise" / "audit-spool").glob("*.xml")
               if b'"enterprise.removed"' in f.read_bytes()]
    return len(stored) + len(spooled)


def _no_room(m, env, code: int) -> None:
    """A full or read-only event store: the flush of every file under events/ fails."""
    real = os.fsync
    folder = os.path.realpath(env.state / "events")

    def fsync(fd):
        if os.readlink(f"/proc/self/fd/{fd}").startswith(folder + os.sep):
            raise OSError(code, os.strerror(code))
        return real(fd)

    m.setattr(os, "fsync", fsync)


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="Linux descriptor names")
@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS])
@pytest.mark.parametrize("writer", ["command", "start"])
def test_an_event_that_is_not_stored_keeps_the_record_open(tmp_path, monkeypatch, capsys, writer, code):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    if writer == "start":
        _stop_at("home_written", env, monkeypatch)
    with monkeypatch.context() as m:
        _no_room(m, env, code)
        if writer == "command":
            rc, out, err = _run_cli(m, capsys, _ARGV)
            answer = json.loads(out)
            assert rc == 1 and answer["removed"] is True and answer["record_open"] is True
            assert "Enterprise is removed, but the record of it is still open" in err and str(_journal()) in err
        _status, line = datastore_mode.check_start()
        assert "still open" in line and _journal().exists()
    assert _all_removed_events(env) == 0

    datastore_mode.check_start()
    datastore_mode.check_start()

    assert not _journal().exists() and _all_removed_events(env) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX record lock")
@pytest.mark.parametrize("stage", ["journal_written", "moved"])
def test_the_updaters_handed_down_lock_stays_open(tmp_path, monkeypatch, capsys, stage):
    import fcntl

    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at(stage, env, monkeypatch)
    monkeypatch.setattr(datastore_mode, "take_transition_lock", REAL_TAKE_LOCK)
    parent = os.open(datastore_mode.transition_lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(parent, fcntl.LOCK_EX)
    handed = os.dup(parent)    # install.sh's descriptor, as `modules apply` inherits it
    monkeypatch.setenv(datastore_mode.TRANSITION_FD_ENV, str(handed))
    try:
        assert enterprise_removal.settle() == "" and not _journal().exists()
        lock = datastore_mode.apply_transition_lock()    # what the executor does next
        assert lock.inherited and lock.fd == handed
        lock.release()
    finally:
        os.close(parent)


@linux_removal
@pytest.mark.parametrize("first", ["by_the_command", "with_enterprise_on_again"])
def test_enterprise_on_again_between_the_event_and_the_clear_gives_no_second_one(tmp_path, monkeypatch, capsys,
                                                                                 first):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    if first == "with_enterprise_on_again":    # cut before the event, written by a later look
        _stop_at("home_written", env, monkeypatch)
        env.cfg["modules"]["enterprise"] = True
    with monkeypatch.context() as m:
        m.setattr(cli.context, "_is_root", lambda: True)
        m.setattr(enterprise_removal, "clear", _raiser(_PowerCut()))
        m.setattr(cmd_enterprise, "_remove_abort", lambda _found: None)
        with pytest.raises(_PowerCut):
            datastore_mode.check_start() if first == "with_enterprise_on_again" else cli.main(_ARGV)
    assert _journal().exists() and _all_removed_events(env) == 1
    env.cfg["modules"]["enterprise"] = True

    assert enterprise_removal.settle() == ""

    assert not _journal().exists() and _all_removed_events(env) == 1


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0, reason="POSIX mode, not as root")
def test_event_files_that_cannot_be_read_get_no_second_event(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(cli.context, "_is_root", lambda: True)
        m.setattr(enterprise_removal, "clear", _raiser(_PowerCut()))
        m.setattr(cmd_enterprise, "_remove_abort", lambda _found: None)
        with pytest.raises(_PowerCut):
            cli.main(_ARGV)
    month = next((env.state / "events").glob("????-??.xml"))
    mode = month.stat().st_mode & 0o777
    month.chmod(0)
    try:
        _status, line = datastore_mode.check_start()
    finally:
        month.chmod(mode)
    assert "not known" in line and "the event files" in line and _journal().exists()
    assert _all_removed_events(env) == 1

    datastore_mode.check_start()

    assert not _journal().exists() and _all_removed_events(env) == 1


@pytest.mark.parametrize("database", ["holds_it_on_page_two", "does_not_answer"])
def test_the_database_is_looked_in_before_an_event_is_written(tmp_path, monkeypatch, database):
    env = _setup_split_hub(tmp_path, monkeypatch)    # database.xml is there: a database is configured

    class Database:
        def read(self, since, _limit, _kinds, **_kw):
            if database == "does_not_answer":
                raise RuntimeError("no answer")
            name = "moved.xml" if since else "another.xml"
            found = {"kind": "enterprise.removed", "data": {"moved_database_xml": name}}
            return {"events": [found] if since < 2 else [], "next": min(since + 1, 2)}

    monkeypatch.setattr(events, "PgEventStore", Database)
    written: list[str] = []

    why = enterprise_removal.record_removed("backup", "moved.xml", lambda kind, _data: written.append(kind))

    assert written == []
    assert why == "" if database == "holds_it_on_page_two" else "the database" in why


@linux_removal
def test_an_event_waiting_in_the_audit_spool_counts(tmp_path, monkeypatch, capsys):
    from spoolwarden.enterprise.store import audit_spool

    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("home_written", env, monkeypatch)
    moved = Path(enterprise_removal.read(_journal())["dest_db_xml"]).name
    audit_spool.spool_event(kind="enterprise.removed", severity="info", subject={"type": "hub", "id": "enterprise"},
                            actor={"type": "cli", "id": "0"}, data={"moved_database_xml": moved}, source="root")

    datastore_mode.check_start()

    assert not _journal().exists() and _all_removed_events(env) == 1


@linux_removal
def test_another_removals_event_does_not_count(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    REAL_CMD_AUDIT("enterprise.removed", {"backup": "old", "moved_database_xml": "old.xml", "mode": "HOME"})
    _stop_at("home_written", env, monkeypatch)

    datastore_mode.check_start()

    assert not _journal().exists() and _all_removed_events(env) == 2


@linux_removal
@pytest.mark.parametrize("enterprise_on", [False, True])
@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_once_home_is_written_the_backup_is_not_looked_at(tmp_path, monkeypatch, capsys, damage, enterprise_on):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("home_written", env, monkeypatch)
    archive = Path(enterprise_removal.read(_journal())["backup_path"])
    archive.unlink() if damage == "missing" else archive.write_bytes(b"damaged")
    env.cfg["modules"]["enterprise"] = enterprise_on
    env.events.clear()

    _status, line = datastore_mode.check_start()

    assert "completed" in line and not _journal().exists() and not env.db_xml.exists()
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.HOME and _service_events(env) == []
    assert _all_removed_events(env) == 1


@pytest.mark.parametrize("stage", ["journal_written", "cluster_start"])
@pytest.mark.parametrize("listed", ["not_installed", "down", pytest.param("online", marks=posix_only),
                                    pytest.param("unknown", marks=posix_only)])
def test_a_cluster_that_is_gone_or_down_counts_as_stopped(tmp_path, monkeypatch, capsys, stage, listed):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    _ready(env, monkeypatch)
    if stage == "journal_written":
        _stop_at(stage, env, monkeypatch)
    else:
        with monkeypatch.context() as m:
            m.setattr(cli.context, "_is_root", lambda: True)
            m.setattr(cmd_enterprise, "_stop_started_cluster", lambda *_a: None)
            m.setattr(cluster, "start_cluster", _raiser(_PowerCut()))
            with pytest.raises(_PowerCut):
                cli.main(_ARGV)
    found = {"name": cluster.CLUSTER_NAME, "major": 16, "status": listed}
    answer = {"not_installed": [], "down": [found], "online": [found], "unknown": None}[listed]
    monkeypatch.setattr(cluster, "stop_cluster", _raiser(subprocess.CalledProcessError(5, "systemctl")))
    monkeypatch.setattr(cluster, "list_clusters_checked", lambda **_kw: answer)

    _status, line = datastore_mode.check_start()

    stopped = listed in ("not_installed", "down")
    assert _journal().exists() != stopped
    if not stopped:
        assert f"The journal {_journal()} may be deleted only when" in line
        assert "the PostgreSQL cluster is stopped or removed" in line


def _damaged(journal: Path, kind: str, *, both: bool = False) -> None:
    """Damage the journal beside the record; with `both`, the second copy the same way."""
    seconds = {p: p.read_bytes() for p in enterprise_removal._seconds()}    # the second copy as it was
    if kind in ("empty", "binary"):
        journal.write_bytes(b"" if kind == "empty" else bytes(range(256)))
    elif kind == "folder":
        journal.unlink()
        journal.mkdir()
    else:
        data = enterprise_removal.read(journal)
        if kind.startswith("without_"):
            del data[kind.removeprefix("without_")]
        else:
            key, value = {"superscript_generation": ("prior_generation", "\u00b2"),
                          "endless_generation": ("prior_generation", "1" * 5000),
                          "odd_cluster": ("cluster_major", "sixteen"), "odd_owner": ("db_xml_uid", "-"),
                          "bad_mode": ("db_xml_mode", "9x"), "bad_stage": ("stage", "halfway")}[kind]
            data[key] = value
        enterprise_removal.write(journal, data)
    for copy, content in seconds.items():
        if not both:
            copy.write_bytes(content)
        elif journal.is_dir():
            copy.unlink()
        else:
            copy.write_bytes(journal.read_bytes())


@pytest.mark.skipif(os.name == "nt", reason="POSIX record lock")
@pytest.mark.parametrize("kind", ["without_stage", "without_backup_sha256", "superscript_generation",
                                  "endless_generation", "odd_cluster", "odd_owner", "bad_mode", "bad_stage",
                                  "empty", "binary", "folder", "unforeseen"])
def test_a_damaged_journal_is_named_and_never_holds_back_the_migration(tmp_path, monkeypatch, capsys, kind):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("journal_written", env, monkeypatch)
    journal = _journal()
    if kind == "unforeseen":
        monkeypatch.setattr(enterprise_removal, "file_state", _raiser(RuntimeError("unforeseen")))
    else:
        _damaged(journal, kind, both=True)
    record = datastore_mode.read_mode(env.rec_path).record
    env.rec_path.write_bytes(datastore_mode.render(datastore_mode.transition(
        record, datastore_mode.MIGRATING, earlier_mode=datastore_mode.LEGACY_SPLIT)))
    monkeypatch.setattr(datastore_mode, "past_point_of_no_return", lambda *_a: False)
    monkeypatch.setattr(datastore_mode, "_take_lock_at", lambda _p: SimpleNamespace(release=lambda: None))
    refusal = enterprise_removal.settle()

    _status, line = datastore_mode.check_start()

    assert "mode LEGACY_SPLIT restored" in line
    if kind == "unforeseen":
        assert str(journal) in refusal and str(journal) in line and journal.exists()
        assert "could not be acted on (RuntimeError" in line
    else:    # no copy can be used: nothing is written while the record says MIGRATING, so it waits for the next start
        assert "still open" in refusal and "still open" in line and journal.exists()
        datastore_mode.check_start()
        assert not journal.exists() and _all_removed_events(env) == 1
        assert list(journal.parent.glob(journal.name + ".damaged-*"))
        assert enterprise_removal.settle() == ""


def test_a_stale_journal_takes_the_second_copy_with_it(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("copied", env, monkeypatch)
    copy = Path(enterprise_removal.read(_journal())["dest_db_xml"])
    env.cfg["modules"]["enterprise"] = True

    datastore_mode.check_start()

    assert env.db_xml.exists() and not copy.exists() and not _journal().exists()


@linux_removal
def test_the_backup_is_taken_as_the_command_line(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    actors: list[str] = []
    monkeypatch.setattr(backup, "create",
                        lambda **kw: actors.append(kw["actor"]) or _fake_backup_create(env.backups))

    rc, _out, _err = _run_cli(monkeypatch, capsys, _ARGV)

    assert rc == 0 and actors == ["cli"]


# ---------------------------------------------------------------- the sixth round (D621)

_HOME_STOPS = ("killed_after_home", "event_open", "event_stored")    # how a removal can be left once HOME is written
_ADVICE_NEVER = ("nothing was changed", "then delete", "may be deleted")    # not to be said once HOME is written


def _left_at_home(stop: str, env, monkeypatch, capsys) -> None:
    """A removal that wrote HOME and left its journal."""
    if stop == "killed_after_home":
        _stop_at("home_written", env, monkeypatch)
    elif stop == "event_open":
        with monkeypatch.context() as m:
            _no_room(m, env, errno.ENOSPC)
            rc, _out, _err = _run_cli(m, capsys, _ARGV)
        assert rc == 1
    else:
        with monkeypatch.context() as m:
            m.setattr(cli.context, "_is_root", lambda: True)
            m.setattr(enterprise_removal, "clear", _raiser(_PowerCut()))
            m.setattr(cmd_enterprise, "_remove_abort", lambda _found: None)
            with pytest.raises(_PowerCut):
                cli.main(_ARGV)
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.HOME


def _put_database_xml_back(env) -> None:
    env.db_xml.write_bytes(next(env.backups.glob("database-removed-*.xml")).read_bytes())


def _turn_on(env, monkeypatch) -> None:
    env.cfg["modules"]["enterprise"] = True
    monkeypatch.setattr(config, "load_bootstrap", lambda: env.cfg)


def _damage_settings(monkeypatch) -> None:
    monkeypatch.setattr(config, "load", _raiser(ValueError("damaged")))
    monkeypatch.setattr(config, "load_bootstrap", _raiser(ValueError("damaged")))
    monkeypatch.setattr("spoolwarden.events.sink._USE_PG_LAST", [])    # as in a new process


@linux_removal
@pytest.mark.parametrize("enterprise_on", [False, True])
@pytest.mark.parametrize("back", [1, 2, 3])
def test_an_open_record_is_settled_before_database_xml_is_taken_up(tmp_path, monkeypatch, capsys, back,
                                                                   enterprise_on):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _left_at_home("event_open", env, monkeypatch, capsys)
    if enterprise_on:
        _turn_on(env, monkeypatch)
    with monkeypatch.context() as m:
        _no_room(m, env, errno.ENOSPC)
        for start in range(1, back + 1):
            if start == back:
                _put_database_xml_back(env)
            _status, line = datastore_mode.check_start()
            assert "still open" in line and str(_journal()) in line
            assert ("database.xml is there again" in line) == (start == back)
            assert _journal().exists() and datastore_mode.read_mode(env.rec_path).mode == datastore_mode.HOME
        assert str(_journal()) in enterprise_removal.settle()    # what `modules apply` refuses with
    assert _all_removed_events(env) == 0

    datastore_mode.check_start()

    assert not _journal().exists() and _all_removed_events(env) == 1
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.HOME    # it ends at HOME
    datastore_mode.check_start()
    assert _all_removed_events(env) == 1


@linux_removal
@pytest.mark.parametrize("database_back", [False, True])
@pytest.mark.parametrize("stop", _HOME_STOPS)
def test_damaged_settings_do_not_keep_the_record_from_being_written(tmp_path, monkeypatch, capsys, stop,
                                                                    database_back):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _left_at_home(stop, env, monkeypatch, capsys)
    if database_back:
        _put_database_xml_back(env)
    _damage_settings(monkeypatch)
    if stop != "event_stored":
        with monkeypatch.context() as m:
            _no_room(m, env, errno.ENOSPC)
            _status, line = datastore_mode.check_start()
            assert "still open" in line and _journal().exists()
            assert not any(words in line for words in _ADVICE_NEVER)

    datastore_mode.check_start()

    assert not _journal().exists() and _all_removed_events(env) == 1


@linux_removal
@pytest.mark.parametrize("kind", ["without_prior_generation", "without_stage", "without_dest_db_xml",
                                  "superscript_generation", "bad_mode", "bad_stage", "empty", "binary", "folder"])
@pytest.mark.parametrize("stop", _HOME_STOPS)
def test_a_damaged_journal_after_home_still_ends_with_one_event(tmp_path, monkeypatch, capsys, stop, kind):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _left_at_home(stop, env, monkeypatch, capsys)
    _damaged(_journal(), kind)    # read from the second copy

    _status, line = datastore_mode.check_start()
    if kind != "folder":    # a folder cannot be removed: a second start finds no copy left
        datastore_mode.check_start()

    assert not any(words in line for words in _ADVICE_NEVER) and _all_removed_events(env) == 1
    if kind == "folder":
        assert "by hand" in line
        _journal().rmdir()
    assert not _journal().exists()


@linux_removal
@pytest.mark.parametrize("record", ["damaged", "missing", "moved_on"])
@pytest.mark.parametrize("stop", ["noted", "home_written", "event_open"])
def test_a_final_removal_writes_home_over_any_record(tmp_path, monkeypatch, capsys, stop, record):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    if stop == "event_open":
        _left_at_home(stop, env, monkeypatch, capsys)
    else:
        _stop_at(stop, env, monkeypatch)
    if record == "damaged":
        env.rec_path.write_bytes(b"<broken")
    elif record == "missing":
        env.rec_path.unlink()
    else:
        env.rec_path.write_bytes(datastore_mode.render(datastore_mode.Record(mode=datastore_mode.LEGACY_SPLIT,
                                                                             generation=9)))

    _status, line = datastore_mode.check_start()

    assert "completed" in line and "revalidate" not in line
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.HOME
    assert not _journal().exists() and _all_removed_events(env) == 1


@linux_removal
def test_a_start_that_completes_keeps_a_refused_event_open(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("noted", env, monkeypatch)    # HOME is not written yet: the start completes the removal itself
    with monkeypatch.context() as m:
        _no_room(m, env, errno.ENOSPC)
        _status, line = datastore_mode.check_start()
        assert "still open" in line and _journal().exists()

    datastore_mode.check_start()

    assert not _journal().exists() and _all_removed_events(env) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX record lock")
def test_settle_releases_the_lock_it_took(tmp_path, monkeypatch, capsys):
    import fcntl

    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("journal_written", env, monkeypatch)
    monkeypatch.setattr(datastore_mode, "take_transition_lock", REAL_TAKE_LOCK)

    assert enterprise_removal.settle() == ""

    other = os.open(datastore_mode.transition_lock_path(), os.O_RDWR)
    try:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)    # raises while settle() still holds it
    finally:
        os.close(other)


@linux_removal
@pytest.mark.parametrize("where", ["service_spool", "refused"])
def test_an_event_in_the_service_spool_or_set_aside_counts(tmp_path, monkeypatch, capsys, where):
    from spoolwarden.enterprise.store import audit_spool

    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("home_written", env, monkeypatch)
    moved = Path(enterprise_removal.read(_journal())["dest_db_xml"]).name
    audit_spool.spool_event(kind="enterprise.removed", severity="info", subject={"type": "hub", "id": "enterprise"},
                            actor={"type": "cli", "id": "0"}, data={"moved_database_xml": moved}, source="root")
    spooled = next(f for f in (env.etc / "enterprise" / "audit-spool").glob("*.xml")    # not the chain head
                   if b'"enterprise.removed"' in f.read_bytes())
    if where == "refused":
        spooled.rename(spooled.with_name(spooled.name + audit_spool.REFUSED_SUFFIX))
    else:
        folder = env.state / "enterprise" / "audit-spool"
        folder.mkdir(parents=True, exist_ok=True)
        spooled.rename(folder / spooled.name)

    datastore_mode.check_start()

    stored = events.EventStore(env.state / "events").read(0, 10, ["enterprise.removed"], audit=audit_read.token("cli"))
    assert not _journal().exists() and stored["events"] == []


def test_a_refused_writer_reaches_the_event_files_only_under_home(tmp_path, monkeypatch):
    env = _setup_split_hub(tmp_path, monkeypatch, write_db_xml=False)    # the record says LEGACY_SPLIT

    why = enterprise_removal.record_removed("backup", "moved.xml",
                                            _raiser(datastore_mode.DatastoreRefused("recovery_required", "refused")))

    assert "DatastoreRefused" in why and _all_removed_events(env) == 0


# ---------------------------------------------------------------- the seventh round (D635)

@linux_removal
@pytest.mark.parametrize("second", ["record", "event", "clear"])
@pytest.mark.parametrize("first", ["noted", "home_written"])
def test_a_second_stop_after_the_note_still_ends_with_one_event(tmp_path, monkeypatch, capsys, first, second):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at(first, env, monkeypatch)
    if first == "home_written" and second == "record":
        env.rec_path.write_bytes(b"<broken")    # so that the start writes it
    with monkeypatch.context() as m:
        target, name = {"record": (datastore_mode, "write_record"), "event": (enterprise_removal, "record_removed"),
                        "clear": (enterprise_removal, "clear")}[second]
        if (first, second) != ("home_written", "record") or env.rec_path.read_bytes() == b"<broken":
            m.setattr(target, name, _raiser(_PowerCut()))
        with pytest.raises(_PowerCut):
            datastore_mode.check_start()

    datastore_mode.check_start()

    assert not _journal().exists() and _all_removed_events(env) == 1
    assert datastore_mode.read_mode(env.rec_path).mode == datastore_mode.HOME and not env.db_xml.exists()


@posix_only
@pytest.mark.parametrize("damaged", [False, True])
@pytest.mark.parametrize("stage", ["journal_written", "services_stopped", "copied", "moved"])
def test_before_the_note_a_start_only_goes_back(tmp_path, monkeypatch, capsys, stage, damaged):
    env = _setup_split_hub(tmp_path, monkeypatch)
    original = env.db_xml.read_bytes()
    audits = _ready(env, monkeypatch)
    _stop_at(stage, env, monkeypatch)
    env.rec_path.write_bytes(b"<broken")    # whatever the record says
    if damaged:
        _journal().write_bytes(b"<broken")    # read from the second copy
    with monkeypatch.context() as m:    # and a second stop, after everything is back
        m.setattr(enterprise_removal, "clear", _raiser(_PowerCut()))
        with pytest.raises(_PowerCut):
            datastore_mode.check_start()

    _status, line = datastore_mode.check_start()

    assert "undone" in line and env.db_xml.read_bytes() == original and audits == []
    assert not _journal().exists() and enterprise_removal._seconds() == []
    assert list(env.backups.glob("database-removed-*")) == []


@linux_removal
@pytest.mark.parametrize("seconds", ["damaged", "gone", "two"])
def test_with_no_usable_copy_it_is_said_once_and_nothing_stays_refused(tmp_path, monkeypatch, capsys, seconds):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("home_written", env, monkeypatch)
    second = enterprise_removal._seconds()[0]
    moved = next(env.backups.glob("database-removed-*.xml"))
    _journal().write_bytes(b"<broken")
    if seconds == "damaged":
        second.write_bytes(b"<broken")
    elif seconds == "gone":
        second.unlink()
    else:    # a second one that nothing tells apart
        second.with_name(second.name.replace(".xml", "-old.xml")).write_bytes(second.read_bytes())
    record = env.rec_path.read_bytes()
    with monkeypatch.context() as m:    # cut off after the event, before the files are moved
        m.setattr(os, "replace", _raiser(_PowerCut()))
        with pytest.raises(_PowerCut):
            datastore_mode.check_start()

    _status, line = datastore_mode.check_start()

    assert "record cannot be read" in line and "may already be recorded" in line and moved.name in line
    assert _all_removed_events(env) == 1 and env.rec_path.read_bytes() == record
    assert not _journal().exists() and enterprise_removal._seconds() == []
    assert len(list(_journal().parent.glob("*.damaged-*"))) == 1    # moved, not deleted
    assert len(list(env.backups.glob("*.damaged-*"))) == {"damaged": 1, "gone": 0, "two": 2}[seconds]
    assert enterprise_removal.settle() == ""


def test_the_second_copy_is_written_first_and_removed_first(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("journal_written", env, monkeypatch)
    journal = _journal()
    second = enterprise_removal._seconds()[0]
    data = enterprise_removal.read(journal)
    assert enterprise_removal.read(second) == data and data["id"] in second.name
    assert data["id"] in Path(data["dest_db_xml"]).name
    order: list[Path] = []
    real_replace = os.replace
    with monkeypatch.context() as m:
        m.setattr(os, "replace", lambda src, dest: order.append(Path(dest)) or real_replace(src, dest))
        enterprise_removal.write(journal, data)
    assert order == [second, journal]    # the rename beside the record commits
    real_unlink = Path.unlink

    def unlink(path, *a, **kw):
        if path == second:
            raise OSError(30, "read-only")
        real_unlink(path, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", unlink)
        enterprise_removal.clear(journal)
    assert journal.exists() and second.exists()


@linux_removal
def test_a_second_removal_has_its_own_id_copy_and_event(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    original = env.db_xml.read_bytes()
    audits = _ready(env, monkeypatch)
    assert _run_cli(monkeypatch, capsys, _ARGV)[0] == 0
    env.db_xml.write_bytes(original)    # set up anew
    env.rec_path.write_bytes(datastore_mode.render(datastore_mode.Record(mode=datastore_mode.LEGACY_SPLIT,
                                                                         generation=5)))
    _stop_at("home_written", env, monkeypatch)
    for copy in env.backups.glob(f"database-removed-*{enterprise_removal.read(_journal())['id']}.xml"):
        copy.unlink()    # its own copy gone: the older one does not stand in

    datastore_mode.check_start()

    assert not _journal().exists() and _all_removed_events(env) == 2 and len(audits) == 1
    assert len(list(env.backups.glob("database-removed-*.xml"))) == 1


@linux_removal
@pytest.mark.parametrize("record", ["at_home", "marked", "before_home", "unreadable"])
def test_an_older_journal_is_judged_as_before(tmp_path, monkeypatch, capsys, record):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("home_written" if record == "at_home" else "noted", env, monkeypatch)
    _as_older(_journal())
    if record == "marked":    # HOME was written, the event is open, and the record has moved on since
        enterprise_removal.write(_journal(), {**enterprise_removal.read(_journal()), "home_written": "true"})
        env.rec_path.write_bytes(datastore_mode.render(datastore_mode.Record(mode=datastore_mode.LEGACY_SPLIT,
                                                                             generation=9)))
    elif record == "unreadable":
        env.rec_path.write_bytes(b"<broken")
    with monkeypatch.context() as m:
        if record != "unreadable":
            _no_room(m, env, errno.ENOSPC)
        _status, line = datastore_mode.check_start()

    assert "revalidate" not in line
    if record == "unreadable":    # it cannot be judged: it waits for a record that can be read
        assert "cannot be read" in line and _journal().exists()
        env.rec_path.write_bytes(datastore_mode.render(datastore_mode.Record(mode=datastore_mode.HOME, generation=3)))
        datastore_mode.check_start()
        assert not _journal().exists() and _all_removed_events(env) == 1
        return
    assert enterprise_removal.read(_journal())["stage"] == "final"    # judged final once, and noted
    env.rec_path.write_bytes(b"<broken")
    datastore_mode.check_start()
    assert not _journal().exists() and _all_removed_events(env) == 1


@linux_removal
def test_ctrl_c_after_the_note_puts_nothing_back(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    monkeypatch.setattr(datastore_mode, "write_record", _raiser(KeyboardInterrupt()))

    with contextlib.suppress(KeyboardInterrupt):
        _run_cli(monkeypatch, capsys, _ARGV)

    assert not env.db_xml.exists() and enterprise_removal.read(_journal())["stage"] == "final"


def test_the_event_for_an_unreadable_record_waits_for_no_database(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("journal_written", env, monkeypatch)    # database.xml is there, its cluster does not answer
    _damaged(_journal(), "empty", both=True)
    monkeypatch.setattr(enterprise_removal, "_in_database", _raiser(OSError("no answer")))

    datastore_mode.check_start()

    assert not _journal().exists() and _all_removed_events(env) == 1


# ---------------------------------------------------------------- the eighth round (D663)

def _event_files(env) -> list[dict]:
    return events.EventStore(env.state / "events").read(0, 100, ["enterprise.removed"],
                                                         audit=audit_read.token("cli"))["events"]


def _enterprise_on(env) -> None:
    env.cfg["modules"]["enterprise"] = True
    config.save(env.cfg)


def _stuck(monkeypatch, journal: Path) -> None:
    """The journal beside the record cannot be removed."""
    real_unlink = Path.unlink

    def unlink(path, *a, **kw):
        if path == journal:
            raise OSError(errno.EROFS, os.strerror(errno.EROFS), str(path))
        real_unlink(path, *a, **kw)

    monkeypatch.setattr(Path, "unlink", unlink)


def _unreadable(env, monkeypatch, stage: str = "journal_written", *, enterprise_on: bool = False) -> None:
    """A removal stopped at `stage` whose two journal files are both empty."""
    _ready(env, monkeypatch)
    _stop_at(stage, env, monkeypatch)
    _damaged(_journal(), "empty", both=True)
    if enterprise_on:
        _enterprise_on(env)


def test_an_unreadable_record_with_postgresql_selected_is_queued_once(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _unreadable(env, monkeypatch, enterprise_on=True)
    monkeypatch.setattr(events, "store", lambda: events.PgEventStore.__new__(events.PgEventStore))
    monkeypatch.setattr(enterprise_removal, "_in_database", _raiser(OSError("no answer")))
    monkeypatch.setattr(audit_spool, "drain", _raiser(OSError("no answer")))
    with monkeypatch.context() as m:    # cut off after the event, before the files are moved
        real_replace = os.replace
        m.setattr(os, "replace", lambda src, dest, **kw: (_raiser(_PowerCut()) if ".damaged-" in str(dest)
                                                           else real_replace)(src, dest, **kw))
        with pytest.raises(_PowerCut):
            datastore_mode.check_start()

    datastore_mode.check_start()

    assert not _journal().exists() and enterprise_removal.settle() == ""
    assert _all_removed_events(env) == 1 and _event_files(env) == []


@posix_only
@pytest.mark.parametrize("stage,on", [("moved", False), ("journal_written", True), ("journal_written", False)])
def test_a_journal_that_stays_on_the_way_back_is_said_and_refuses_nothing(tmp_path, monkeypatch, capsys, stage, on):
    env = _setup_split_hub(tmp_path, monkeypatch)
    original = env.db_xml.read_bytes()
    _ready(env, monkeypatch)
    _stop_at(stage, env, monkeypatch)
    if on:
        _enterprise_on(env)
    journal = _journal()
    _stuck(monkeypatch, journal)

    _status, line = datastore_mode.check_start()

    assert "could not be removed (" in line and str(journal) in line and os.strerror(errno.EROFS) in line
    assert "was undone" not in line and "was removed" not in line
    assert env.db_xml.read_bytes() == original and journal.exists() and enterprise_removal.settle() == ""


@linux_removal
@pytest.mark.parametrize("on", [False, True])
def test_a_journal_that_stays_after_the_event_is_said(tmp_path, monkeypatch, capsys, on):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("home_written", env, monkeypatch)
    if on:
        _enterprise_on(env)
    _stuck(monkeypatch, _journal())

    _status, line = datastore_mode.check_start()
    refusal = enterprise_removal.settle()

    assert "the record of it is stored" in line and os.strerror(errno.EROFS) in line
    assert ("not set up again" in refusal) if on else refusal == ""
    assert _all_removed_events(env) == 1


@linux_removal
def test_the_command_says_a_journal_it_could_not_remove(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stuck(monkeypatch, _journal())

    rc, _out, err = _run_cli(monkeypatch, capsys, _ARGV)

    said = "".join(err.split())    # the terminal line is wrapped
    assert rc == 0 and "couldnotberemoved(" in said and str(_journal()) in said


def test_a_journal_that_cannot_be_set_aside_is_said_and_refuses_nothing(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _unreadable(env, monkeypatch)
    real_replace = os.replace

    def replace(src, dest, **kw):
        if ".damaged-" in str(dest):
            raise OSError(errno.EACCES, os.strerror(errno.EACCES))
        return real_replace(src, dest, **kw)

    monkeypatch.setattr(os, "replace", replace)

    _status, line = datastore_mode.check_start()

    first = enterprise_removal._seconds()[0]    # the first to be moved
    assert "could not be moved aside" in line and str(first) in line
    assert enterprise_removal.settle() == "" and _all_removed_events(env) == 1


@linux_removal
def test_every_text_that_says_delete_names_both_copies_and_another_removals_copy_goes(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    stale = env.backups / "enterprise-remove-journal-aaaaaaaaaaaa.xml"    # left by an earlier removal
    stale.write_bytes(b"<broken")

    _stop_at("noted", env, monkeypatch)

    journal = _journal()
    second = enterprise_removal._seconds()
    assert len(second) == 1 and second[0] != stale
    data = enterprise_removal.read(journal)
    for text in (enterprise_removal.delete_when(journal, data), enterprise_removal._by_hand(journal)):
        assert str(journal) in text and str(second[0]) in text
    journal.write_bytes(b"<broken")    # the copy of this removal stands in
    datastore_mode.check_start()
    assert not journal.exists() and len(_event_files(env)) == 1
    assert "cannot be read" not in _event_files(env)[0]["data"]["backup"]


def test_the_set_aside_event_says_what_is_so(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch, cluster_running=False)
    _unreadable(env, monkeypatch, "services_stopped")

    _status, line = datastore_mode.check_start()

    stored, = _event_files(env)
    commands = ("sudo pg_ctlcluster 16 spoolwarden start", "sudo systemctl enable --now ")
    assert all(c in line and c in stored["data"]["backup"] for c in commands)
    assert stored["data"]["mode"] == datastore_mode.LEGACY_SPLIT
    title, text = alerts_api.words(stored)
    assert title == alerts_api.MESSAGES["event_enterprise_removal_unreadable"] and text == stored["data"]["backup"]
    assert "No service was changed" not in line


@pytest.mark.parametrize("kind", ["empty", "folder"])
def test_two_unreadable_journals_give_two_events_and_two_kept_files(tmp_path, monkeypatch, capsys, kind):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("journal_written", env, monkeypatch)
    _damaged(_journal(), kind, both=True)
    datastore_mode.check_start()
    if kind == "folder":
        _journal().mkdir()
    else:
        _journal().write_bytes(b"")

    datastore_mode.check_start()

    assert not _journal().exists() and len(_event_files(env)) == 2
    assert len(list(_journal().parent.glob(_journal().name + ".damaged-*"))) == 2


@pytest.mark.parametrize("run", ["start", pytest.param("command", marks=linux_removal)])
def test_temporary_files_left_by_a_stop_go_at_the_next_run(tmp_path, monkeypatch, capsys, run):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    journal = _journal()
    left = [journal.parent / f".{journal.name}.41.tmp", env.backups / ".enterprise-remove-journal-ab.xml.41.tmp",
            env.backups / "database-removed-20261223-000000-ab.xml.tmp"]    # what a stop inside each write leaves
    if run == "start":
        _stop_at("journal_written", env, monkeypatch)
    for f in left:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"half")

    if run == "start":
        datastore_mode.check_start()
    else:
        assert _run_cli(monkeypatch, capsys, _ARGV)[0] == 0

    assert [f.name for f in left if f.exists()] == []


def test_a_stop_between_the_two_moves_leaves_no_copy_behind(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _unreadable(env, monkeypatch)
    moves: list[str] = []
    real_replace = os.replace

    def replace(src, dest, **kw):
        if ".damaged-" in str(dest):
            moves.append(str(dest))
            if len(moves) == 2:
                raise _PowerCut()
        return real_replace(src, dest, **kw)

    with monkeypatch.context() as m:
        m.setattr(os, "replace", replace)
        with pytest.raises(_PowerCut):
            datastore_mode.check_start()

    datastore_mode.check_start()

    assert not _journal().exists() and enterprise_removal._seconds() == []
    stored, = _event_files(env)    # and the same files give the same mark, so one event
    assert stored["data"]["moved_database_xml"].removeprefix("unreadable-record-") in moves[0]


def test_an_event_in_the_selected_store_is_found(tmp_path, monkeypatch):
    _setup_split_hub(tmp_path, monkeypatch)    # the record says LEGACY_SPLIT
    held = {"kind": "enterprise.removed", "data": {"moved_database_xml": "moved.xml"}}    # in no event file
    monkeypatch.setattr(events, "store", lambda: SimpleNamespace(
        read=lambda *_a, **_kw: {"events": [held], "next": 0}))

    assert enterprise_removal.record_removed("backup", "moved.xml", _raiser(AssertionError("written again"))) == ""


@posix_only
def test_an_older_journal_is_not_completed_while_enterprise_is_on(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    original = env.db_xml.read_bytes()
    _ready(env, monkeypatch)
    _stop_at("moved", env, monkeypatch)
    _as_older(_journal())
    _enterprise_on(env)

    _status, line = datastore_mode.check_start()

    assert "turned on again" in line and env.db_xml.read_bytes() == original
    assert not _journal().exists() and _all_removed_events(env) == 0


@linux_removal
def test_a_folder_in_the_journals_place_keeps_the_second_copy_and_one_event(tmp_path, monkeypatch, capsys):
    env = _setup_split_hub(tmp_path, monkeypatch)
    _ready(env, monkeypatch)
    _stop_at("home_written", env, monkeypatch)
    second = enterprise_removal._seconds()[0]
    _journal().unlink()
    _journal().mkdir()    # it cannot be removed

    _status, first = datastore_mode.check_start()
    _status, again = datastore_mode.check_start()

    assert all("the record of it is stored" in line and str(_journal()) in line for line in (first, again))
    assert second.exists() and _all_removed_events(env) == 1 and enterprise_removal.settle() == ""
