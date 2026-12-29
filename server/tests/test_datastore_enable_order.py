"""The first Enterprise helper connection must see the recomputed database mode."""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import apply, config, datastore_mode as dm, modules
from spoolwarden.apply import executor, systemd_units
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import cluster, remote

# Use a private mode record and the real Linux transition lock.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name != "posix", reason="Linux apply")]


@pytest.mark.parametrize("is_remote", [False, True])
@pytest.mark.parametrize("healthy", [False, True])
def test_enable_checks_helper_after_recompute_before_publishing_dropins(tmp_path, monkeypatch, is_remote, healthy):
    from spoolwarden.enterprise.store import server_ca
    monkeypatch.setattr(server_ca, "sync", lambda source: None)    # no CA file behind this stand-in (D676)
    etc = tmp_path / "etc"
    xml = etc / "enterprise" / "database.xml"
    xml.parent.mkdir(parents=True)
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "authority" / dm.RECORD_NAME)

    # The harness rebases system paths into a temporary sysroot. The test record is
    # already isolated, so both the executor and the guarded helper must see it there.
    def under(root, path):
        if str(path) == str(dm.record_path()):
            return dm.record_path()
        return systemd_units._under(root, path)

    monkeypatch.setattr(executor, "_under", under)
    monkeypatch.setattr(dm, "seal_roots", lambda: (etc,))
    monkeypatch.setattr(dm, "probe_database", lambda path: (dm.DB_NO_ROW, ""))
    monkeypatch.setattr(executor, "_ensure_service_spool_parent", lambda: None)
    monkeypatch.setattr(executor, "_ensure_root_audit_spool", lambda: None)
    monkeypatch.setattr(executor, "_enterprise_db_was_off", lambda ex: True)
    calls = []
    dm.forget_cache()
    assert dm.establish().state.mode == dm.HOME
    cfg = modules.set_mode(config._merge(config.DEFAULTS, dict(NATIVE)), "server")
    cfg["modules"]["enterprise"] = True
    steps = ("datastore_record", "enterprise_db", "datastore_recompute", "enterprise_egress_dropin",
             "daemon_reload", "datastore_check_enable")
    actions = [action for action in apply.plan(cfg) if action.kind in steps]
    assert tuple(action.kind for action in actions) == steps
    actions = [action for action in actions if action.kind != "daemon_reload"]

    def provision(**kwargs):
        xml.write_text("<database/>", encoding="utf-8")
        return SimpleNamespace(major=16), True

    if is_remote:
        xml.write_text("<database/>", encoding="utf-8")
        settings = {"mode": "remote", "hostaddr": "192.0.2.1"}
        monkeypatch.setattr(cluster, "read_database_config", lambda: settings)
        monkeypatch.setattr(remote, "render_remote_dropins", lambda cfg: {})
        monkeypatch.setattr(remote, "render_check_remote_dropin", lambda cfg: {})
        monkeypatch.setattr(remote, "render_inventory_dropins", lambda cfg, units, source_exists: {})
    else:
        monkeypatch.setattr(cluster, "read_database_config", lambda: None)
        monkeypatch.setattr(cluster, "provision_local_cluster", provision)

    def helper(role):
        assert role == "helper"
        dm.guard_store("helper", backend="postgresql")
        assert dm.read_mode().mode == dm.LEGACY_SPLIT
        with pytest.raises(dm.TransitionBusy):
            dm._take_lock_at(dm.record_path()).release()
        calls.append("open")
        return SimpleNamespace(health=lambda: {"connected": healthy}, close=lambda: calls.append("close"))

    def migrate(*, end_sessions, run_self_check=True, db_cfg=None):
        assert end_sessions and xml.is_file() and (db_cfg is not None) == is_remote
        calls.append("import")
        if run_self_check:
            cluster.check_helper_health()

    def publish(ex, *, on, local, **kwargs):
        assert on and local != is_remote
        calls.append("dropins")

    monkeypatch.setattr(store, "get", helper)
    monkeypatch.setattr(cluster, "migrate_and_import_events", migrate)
    monkeypatch.setattr(executor, "_write_enterprise_db_dropins", publish)
    monkeypatch.setattr(executor, "_regrant_web_access", lambda: calls.append("grant"))
    with pytest.raises(dm.DatastoreRefused) as refused:
        cluster.check_helper_health()
    assert refused.value.reason == "recovery_required"
    monkeypatch.setattr(executor, "_enterprise_egress_dropin", lambda ex, on: calls.append("egress"))
    try:
        if healthy:
            executor.execute(actions, resources=tmp_path, run=lambda cmd: calls.append("enable"))
            assert calls == ["import", "open", "close", "dropins", "grant", "egress", "enable"]
        else:
            with pytest.raises(executor.ApplyError, match="database self-check failed"):
                executor.execute(actions, resources=tmp_path, run=lambda cmd: calls.append("enable"))
            assert calls == ["import", "open", "close"]
    finally:
        dm.forget_cache()


@pytest.mark.parametrize(("error", "words"), [
    ("outage", "did not take the change: connection refused."),
    ("rights", "rights check refused: role sw_owner is not permitted to log in. Ask the database administrator")])
def test_a_database_that_refuses_at_apply_is_told_in_a_sentence(monkeypatch, error, words):
    import psycopg
    from spoolwarden.enterprise.store.errors import RoleCheckError

    def refuse(**_kwargs):
        if error == "outage":
            raise psycopg.OperationalError("connection refused")
        raise RoleCheckError("role sw_owner is not permitted to log in", check="login_off")

    monkeypatch.setattr(executor, "_ensure_service_spool_parent", lambda: None)
    monkeypatch.setattr(executor, "_ensure_root_audit_spool", lambda: None)
    monkeypatch.setattr(executor, "_enterprise_db_was_off", lambda ex: False)
    monkeypatch.setattr(executor, "inventory_remote_dropins", lambda ex, cfg: {})
    monkeypatch.setattr(executor, "_server_ca", lambda cfg: None)
    monkeypatch.setattr(cluster, "read_database_config", lambda: {"mode": "remote", "hostaddr": "192.0.2.1"})
    monkeypatch.setattr(remote, "render_remote_dropins", lambda cfg: {})
    monkeypatch.setattr(remote, "render_check_remote_dropin", lambda cfg: {})
    monkeypatch.setattr(cluster, "migrate_and_import_events", refuse)
    monkeypatch.setattr(dm, "read_mode", lambda *_path: SimpleNamespace(mode=dm.LEGACY_SPLIT))
    ex = SimpleNamespace(dry=False, root=Path("/"), pg_prep={})
    with pytest.raises(executor.ApplyError) as told:
        executor._enterprise_db(ex, True)
    assert words in f"{told.value} {told.value.fix}"    # the remedy is the fix: line's
