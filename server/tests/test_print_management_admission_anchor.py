"""Root admission epochs are external to the restored database and survive ordinary process restarts."""
import hashlib
import os
from uuid import uuid4

import pytest

from spoolwarden import config
from spoolwarden.plugins.print_management import admission_anchor as anchor


@pytest.fixture
def host(pg_db, monkeypatch):
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    # In an isolated PostgreSQL test installation, only the fixture account is the owner.
    etc = config.paths().etc
    assert etc.stat().st_uid == os.geteuid()
    etc.chmod(0o750)
    monkeypatch.setattr(anchor, "_trusted_owner", os.geteuid)
    return etc / config.PRINT_ADMISSION_ANCHOR


def test_anchor_provision_restart_corruption_and_guarded_recovery(host, pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    assert anchor.read() is None
    with owner.transaction(), owner.cursor() as cur:
        initial = anchor.prepare(cur)
    assert anchor.read() == initial and host.stat().st_mode & 0o777 == 0o640
    with owner.transaction(), owner.cursor() as cur:
        assert anchor.prepare(cur) == initial
    assert not owner.execute("SELECT admission_open FROM production.control").fetchone()[0]
    # An independently restored file can never rebind an existing DB on startup.
    host.write_text(str(uuid4()) + "\n")
    with pytest.raises(PermissionError), owner.transaction(), owner.cursor() as cur:
        anchor.prepare(cur)
    host.unlink()
    with pytest.raises(PermissionError), owner.transaction(), owner.cursor() as cur:
        anchor.prepare(cur)
    with owner.transaction(), owner.cursor() as cur:
        fresh = anchor.prepare(cur, recover=True)
    assert fresh != initial and fresh == anchor.read()
    assert owner.execute("SELECT admission_epoch,admission_open,recovery_hold FROM production.control").fetchone() == (
        fresh, False, True)
    host.chmod(0o666)
    with pytest.raises(PermissionError):
        anchor.read()
    host.chmod(0o640)
    host.write_text("invalid\n")
    with pytest.raises(OSError):
        anchor.read()
    host.unlink()
    outside = host.with_name("outside")
    outside.write_text("untouched")
    host.symlink_to(outside)
    with pytest.raises(OSError):
        anchor.rotate()
    assert outside.read_text() == "untouched"


@pytest.mark.parametrize("configured", [False, True])
def test_restore_fences_alt_target_and_rotates_only_serving_host(host, pg_cluster, pg_db, pg_role_conn, tmp_path, configured):
    from spoolwarden.enterprise.store import restore
    from test_enterprise_pg_restore_scope import _ci, _dump, _release, _seed_policy

    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    with owner.cursor() as cur:
        first = anchor.prepare(cur)
    owner.commit()
    _release(owner)
    backup = tmp_path / "original.dump"
    _dump(pg_role_conn, backup)
    # Simulate live work after the snapshot. Restoring the older dump cannot recover this authority.
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        active = anchor.prepare(cur, recover=True)
        cur.execute("UPDATE production.control SET recovery_hold=false,admission_open=true")
    owner.commit()
    _release(owner)
    args = {} if configured else {"target_conninfo": _ci(pg_cluster, pg_db)}
    result = restore.run(backup, marker_path=tmp_path / "marker.xml", work_dir=tmp_path / "restore-work", **args)
    assert result.ok, result.details
    owner = pg_role_conn("sw_owner")
    mirror, opened, held = owner.execute("SELECT admission_epoch,admission_open,recovery_hold FROM production.control").fetchone()
    assert not opened and held
    rules = owner.execute("SELECT machine,from_state,to_state,guard FROM production.lifecycle_edge").fetchall()
    assert len(rules) == 70
    canonical = "\n".join("\t".join(row) for row in sorted(rules))
    # Exact fingerprint of the 70 sorted (machine, source, target, guard) tuples in revision-eight transitions.csv.
    assert hashlib.sha256(canonical.encode()).hexdigest() == "fa25097630f0db545aa92e0bfab28486113878d919b7275912dc8b21ffb3bcaa"
    if configured:
        assert mirror == anchor.read() and mirror not in (first, active)
    else:
        assert mirror is None and anchor.read() == active


def test_rolled_back_recovery_needs_a_new_root_reconciliation(host, pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        previous = anchor.prepare(cur)
        cur.execute("UPDATE production.control SET admission_open=true")
    with pytest.raises(RuntimeError), owner.transaction(), owner.cursor() as cur:
        interrupted = anchor.prepare(cur, recover=True)
        raise RuntimeError("simulated transaction interruption")
    assert previous != interrupted and anchor.read() == interrupted
    assert owner.execute("SELECT admission_epoch,admission_open FROM production.control").fetchone() == (previous, True)
    with pytest.raises(PermissionError), owner.transaction(), owner.cursor() as cur:
        anchor.prepare(cur)
    with owner.transaction(), owner.cursor() as cur:
        reconciled = anchor.prepare(cur, recover=True)
    assert reconciled not in (previous, interrupted) and anchor.read() == reconciled
    assert owner.execute("SELECT admission_open,recovery_hold FROM production.control").fetchone() == (False, True)

def test_settings_directory_must_be_owner_controlled(host, monkeypatch):
    host.parent.chmod(0o770)
    with pytest.raises(PermissionError, match="directory is not protected"):
        anchor.read()
    host.parent.chmod(0o750)
    monkeypatch.setattr(anchor, "_trusted_owner", lambda: os.geteuid()+1)
    with pytest.raises(PermissionError, match="directory is not protected"):
        anchor.read()


def test_explicit_intake_on_fresh_host_and_denied_after_recovery(host, pg_role_conn, pg_store, monkeypatch):
    from spoolwarden import cli
    from spoolwarden.cli import context

    config.save({"modules": {"server": True, "enterprise": True, "print_management": True},
                 "print_management": {"profile": "manual_core"}})
    command = ["print-management", "admission-anchor"]
    monkeypatch.setattr(context, "_require_root", lambda: False)
    assert cli.main(command + ["--open-intake"]) == 1
    assert anchor.read() is None
    monkeypatch.setattr(context, "_require_root", lambda: True)
    assert cli.main(command) == 0
    owner = pg_role_conn("sw_owner", autocommit=True)
    initial = anchor.read()
    assert owner.execute("SELECT admission_epoch,admission_open,recovery_hold FROM production.control").fetchone() == (
        initial, False, False)
    assert cli.main(command + ["--open-intake"]) == 0
    assert owner.execute("SELECT admission_open FROM production.control").fetchone() == (True,)
    assert cli.main(command + ["--recover", "--open-intake"]) == 1
    assert anchor.read() == initial
    assert cli.main(command + ["--recover"]) == 0
    assert cli.main(command + ["--open-intake"]) == 1
    assert owner.execute("SELECT admission_open,recovery_hold FROM production.control").fetchone() == (False, True)

def test_restore_integrity_refuses_additional_compiled_policy_row(pg_role_conn):
    from spoolwarden.enterprise.store import StoreError
    from spoolwarden.enterprise.store.restore.steps import _refuse_schema_only_rows

    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        cur.execute("INSERT INTO production.lifecycle_edge VALUES ('test-only','absent','absent','unreachable_fixture')")
        with pytest.raises(StoreError, match="lifecycle|catalog"):
            _refuse_schema_only_rows(cur)
    owner.rollback()

def test_restore_refuses_dump_that_includes_guard_catalogue(pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    from spoolwarden.enterprise.store import StoreError
    from test_enterprise_pg_restore_scope import _dump_with_data_of, _release, _run, _seed_policy

    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _release(owner)
    archive = tmp_path / "old-format.dump"
    _dump_with_data_of(pg_role_conn, archive, monkeypatch, ("production.lifecycle_edge",))
    with pytest.raises(StoreError, match="lifecycle guard catalogue"):
        _run(pg_cluster, pg_db, tmp_path, archive, "reject-guard-data")
    assert not (tmp_path / "reject-guard-data.xml").exists()


def test_populated_manual_restore_holds_uncertain_run_and_acknowledged_command(pg_store, pg_cluster, pg_db, pg_role_conn, tmp_path):
    from test_enterprise_pg_job_lifecycle import _paused_run
    from test_enterprise_pg_restore_scope import _dump, _release, _run, _seed_policy, _seed_user

    owner = pg_role_conn("sw_owner", autocommit=True)
    _seed_policy(owner)
    actor = "usr_restoremanual01"
    _seed_user(owner, actor, "manual-history", role_id="operator")
    plate, attempt, _, claim, command, _ = _paused_run(owner, pg_store, actor)
    _release(owner)
    archive = tmp_path / "paused.dump"
    _dump(pg_role_conn, archive)
    result = _run(pg_cluster, pg_db, tmp_path, archive, "restore-manual-run")
    assert result.ok, result.details
    check = pg_role_conn("sw_owner")
    assert check.execute("SELECT admission_open,recovery_hold FROM production.control").fetchone() == (False, True)
    assert check.execute("SELECT p.state,j.recovery_held FROM production.plate p JOIN production.job j USING(job_id) "
                         "WHERE p.plate_id=%s", (plate,)).fetchone() == ("executing", True)
    assert check.execute("SELECT state,previous_known_state FROM production.attempt WHERE attempt_id=%s",
                         (attempt,)).fetchone() == ("uncertain", "paused")
    assert check.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (command,)).fetchone() == (
        "uncertain",)
    assert check.execute("SELECT state FROM production.execution_claim WHERE claim_id=%s", (claim,)).fetchone() == (
        "uncertain",)
    assert set(check.execute("SELECT machine,from_state,to_state FROM production.lifecycle_fact WHERE subject_id IN (%s,%s)",
                             (attempt, command)).fetchall()) == {("attempt", "paused", "uncertain"),
                                                                ("command", "acknowledged", "uncertain")}
