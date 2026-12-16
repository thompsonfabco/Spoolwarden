"""Enterprise provisioning prepares only the service spool parent before database work."""
import os
import stat
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm, perms
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import audit_spool, cluster

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux service permissions")  # Service installs only.


@pytest.fixture
def parent(tmp_path, monkeypatch):
    state = tmp_path / "service"
    state.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(state))
    monkeypatch.setattr(perms, "ids", lambda perm: (os.getuid(), os.getgid()))
    return state / "enterprise"


@pytest.mark.parametrize("remote", [False, True])
def test_first_enable_and_upgrade_prepare_parent_before_database(parent, monkeypatch, tmp_path, remote):
    ex = SimpleNamespace(root=tmp_path, dry=False, _run=None, pg_prep={})
    was_off = iter((True, False))
    monkeypatch.setattr(executor, "_enterprise_db_was_off", lambda ex: next(was_off))
    monkeypatch.setattr(executor, "_write_enterprise_db_dropins", lambda *a, **kw: None)
    monkeypatch.setattr(executor, "_regrant_web_access", lambda: None)
    settings = {"mode": "remote", "hostaddr": "192.0.2.1"} if remote else None
    if remote:
        from spoolwarden.enterprise.store import remote as remote_store
        monkeypatch.setattr(remote_store, "render_remote_dropins", lambda cfg: {})
        monkeypatch.setattr(remote_store, "render_check_remote_dropin", lambda cfg: {}, raising=False)
    else:
        monkeypatch.setattr(cluster, "provision_local_cluster", lambda **kw: (SimpleNamespace(major=16), False))

    observed = []

    def read_database_config():
        info = parent.stat()
        assert (info.st_uid, info.st_gid) == (os.getuid(), os.getgid())
        assert stat.S_IMODE(info.st_mode) == 0o750
        assert not audit_spool.spool_dir("service").exists()
        observed.append(info.st_ino)
        return settings

    session_resets = []

    def migrate(*, end_sessions, **kwargs):
        session_resets.append(end_sessions)

    monkeypatch.setattr(cluster, "read_database_config", read_database_config)

    monkeypatch.setattr(cluster, "migrate_and_import_events", migrate)
    executor._enterprise_db(ex, "on")
    parent.chmod(0o755)
    executor._enterprise_db(ex, "on")
    assert observed == [parent.stat().st_ino] * 2
    assert session_resets == [True, False]


@pytest.mark.parametrize("mode", [dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_guard_precedes_parent_creation(parent, monkeypatch, mode):
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(mode))
    with pytest.raises(dm.DatastoreRefused):
        executor._ensure_service_spool_parent()
    assert not parent.exists()


def test_symlink_parent_refused(parent, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(executor.ApplyError):
        executor._ensure_service_spool_parent()
    assert stat.S_IMODE(outside.stat().st_mode) == 0o700
    assert not list(outside.iterdir())


def test_dry_run_does_not_create_parent(parent):
    executor._enterprise_db(SimpleNamespace(dry=True), "on")
    assert not parent.exists()
