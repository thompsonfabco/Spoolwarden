"""Enterprise provisioning prepares only the service spool parent before database work."""
import os
import stat
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm, perms
from spoolwarden.apply import executor
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import audit_spool, cluster, health
from spoolwarden.enterprise.store.errors import StoreUnavailable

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
    from spoolwarden.enterprise.store import server_ca
    monkeypatch.setattr(server_ca, "sync", lambda source: None)    # no CA file behind this stand-in (D676)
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
        monkeypatch.setattr(remote_store, "render_inventory_dropins", lambda cfg, units, source_exists: {})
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


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT, dm.ENTERPRISE_PG])
def test_service_never_provisions_its_parent(parent, monkeypatch, mode):
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(mode))
    with pytest.raises(dm.DatastoreRefused) as refused:
        audit_spool.spool_event(kind="hub.started", severity="info", subject={}, actor={}, source="service")
    assert refused.value.reason == "recovery_required"
    assert not list(parent.parent.iterdir())


def test_outage_with_missing_service_parent_reaches_checks_and_api(parent, monkeypatch):
    from spoolwarden.enterprise.store import server_ca
    monkeypatch.setattr(server_ca, "problem", lambda: None)    # the outage is the server's, the CA copy is there
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from spoolwarden.api import middleware, routes_enterprise
    from spoolwarden.enterprise.store.health import probes

    def down(process):
        raise StoreUnavailable(reason="unreachable")

    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.ENTERPRISE_PG))
    monkeypatch.setattr(store, "get", down)
    monkeypatch.setattr(probes, "_read_database_xml", lambda: {"mode": "remote", "server": {}})
    monkeypatch.setattr(probes, "_restore_pending_file_step", lambda: None)
    monkeypatch.setattr(probes, "_last_drill_safe", lambda: None)
    monkeypatch.setattr(probes, "_UNREACHABLE_SINCE", None)
    monkeypatch.setattr(routes_enterprise, "_auth_on", lambda request: True)

    row = health.status_row()
    assert row["state"] == "fail" and "recovery_required" in row["text"]
    assert "modules apply" in row["fix"]
    route = Route("/api/auth/login", middleware._handle(routes_enterprise.auth_login), methods=["POST"])
    with TestClient(Starlette(routes=[route])) as client:
        for _ in range(2):
            reply = client.post("/api/auth/login", json={})
            assert reply.status_code == 503
            assert reply.json()["error"] == dm.REFUSAL_CODE
            assert reply.json()["reason"] == "recovery_required"
            assert reply.json()["action"] == row["fix"]
            assert str(parent) not in reply.text
    assert not list(parent.parent.iterdir())


@pytest.mark.parametrize("link", ["parent", "spool"])
def test_service_refuses_links_without_changing_target(parent, monkeypatch, tmp_path, link):
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.ENTERPRISE_PG))
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o750)
    if link == "spool":
        parent.mkdir()
        audit_spool.spool_dir("service").symlink_to(outside, target_is_directory=True)
    else:
        parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(dm.DatastoreRefused):
        audit_spool.spool_event(kind="hub.started", severity="info", subject={}, actor={}, source="service")
    with pytest.raises(dm.DatastoreRefused):
        audit_spool.check_service_spool_parent()
    assert stat.S_IMODE(outside.stat().st_mode) == 0o750
    assert not list(outside.iterdir())
