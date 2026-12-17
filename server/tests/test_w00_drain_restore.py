"""A data restore rebuilds drain authority from the final manifest."""
import pytest

from test_enterprise_pg_backup_restore import _InjectedCrash, _dump_as_backup, _release
from test_enterprise_pg_restore_scope import _ci, _run, _seed_policy
from test_w00_drain_manifest import assert_drain_acl

from spoolwarden.enterprise.store import migrate, render, restore


@pytest.mark.parametrize("crash_step", [None, 3, 4], ids=["normal", "loaded", "committed"])
def test_restore_reapplies_drain_acl_under_recovery_hold(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch, crash_step
):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    old_epoch, = owner.execute(
        "UPDATE production.control SET admission_open=true, recovery_hold=false "
        "WHERE singleton RETURNING event_epoch"
    ).fetchone()
    owner.commit()
    _release(owner)
    dump = tmp_path / "drain.dump"
    _dump_as_backup(pg_role_conn, dump)

    phases = []
    run_migrations = migrate.run_migrations
    apply_manifest = render.apply_manifest

    def rebuild(conn, **kwargs):
        result = run_migrations(conn, **kwargs)
        phases.append(("schema", kwargs["render"]))
        return result

    def reapply(conn, **kwargs):
        phases.append(("manifest", kwargs["additive"]))
        return apply_manifest(conn, **kwargs)

    def interrupt(step, restore_id):
        if step == crash_step:
            raise _InjectedCrash(restore_id)

    full_restore = [("schema", False), ("schema", False), ("manifest", False)]
    committed_epoch = None
    marker = tmp_path / "drain.xml"
    ci = _ci(pg_cluster, pg_db)
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "run_migrations", rebuild)
        patch.setattr(render, "apply_manifest", reapply)
        if crash_step is None:
            result = _run(pg_cluster, pg_db, tmp_path, dump, "drain")
        else:
            patch.setattr(restore.models, "_after_step_hook", interrupt)
            with pytest.raises(_InjectedCrash) as crash:
                _run(pg_cluster, pg_db, tmp_path, dump, "drain")
            assert marker.is_file()
            assert restore._has_restore_pending_row(ci) == (crash_step == 3)
            if crash_step == 4:
                assert phases == full_restore
                committed = pg_role_conn("sw_owner", autocommit=True)
                assert_drain_acl(committed)
                committed_epoch, = committed.execute("SELECT event_epoch FROM production.control WHERE singleton").fetchone()
                _release(committed)
            else:
                assert phases == [("schema", False)]
            phases.clear()
            patch.setattr(restore.models, "_after_step_hook", None)
            result = restore.run(None, resume=True, target_conninfo=ci, live_conninfo=ci, marker_path=marker)
            assert result.restore_id == str(crash.value)
    assert result.ok
    assert phases == ([] if crash_step == 4 else full_restore)
    assert not marker.exists()
    assert not restore._has_restore_pending_row(ci)

    restored = pg_role_conn("sw_owner", autocommit=True)
    epoch, opened, held = restored.execute(
        "SELECT event_epoch, admission_open, recovery_hold FROM production.control WHERE singleton"
    ).fetchone()
    assert epoch is not None and epoch != old_epoch
    if crash_step == 4:
        assert epoch == committed_epoch
    assert opened is False and held is True
    assert_drain_acl(restored)
    for role in ("sw_helper_r", "sw_service_r"):
        reader = pg_role_conn(role, autocommit=True)
        assert reader.execute("SELECT ctx.production_drain_clear()").fetchone() == (False,)
