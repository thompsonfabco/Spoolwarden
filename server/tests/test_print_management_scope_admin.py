"""Local provisioning and restore cannot grant implicit production memberships."""
import json

import pytest

from spoolwarden import cli, config
from spoolwarden.cli import context
from spoolwarden.enterprise.store import restore
from spoolwarden.plugins.print_management import scope_admin
from test_enterprise_pg_restore_scope import _ci, _dump, _release, _seed_policy


def _policy():
    domain = {"department_key": "engineering", "site_key": "north", "project_scope": "reviewed-project"}
    project = {"owner_id": "usr_keeper00000001", "project_key": "parts"}
    member = {**domain, "user_id": project["owner_id"]}
    return {"enabled": True, "domains": [domain], "projects": [{**project, **domain}],
            "pools": [{**project, "pool_id": "lab", "pool_scope": "floor"}],
            "memberships": [{**member, "pool_scope": ""}, {**member, "pool_scope": "floor"}]}


def test_root_scope_policy_cli_atomic_revision(pg_store, pg_role_conn, tmp_path, monkeypatch):
    owner = pg_role_conn("sw_owner", autocommit=True)
    _seed_policy(owner)
    config.save({"modules": {"server": True, "enterprise": True, "print_management": True},
                 "print_management": {"profile": "observe_only"}})
    path = tmp_path / "policy.json"
    policy = _policy()
    path.write_text(json.dumps(policy))
    command = ["print-management", "scope-policy"]
    apply = command + ["--file", str(path), "--expected-revision"]
    monkeypatch.setattr(context, "_require_root", lambda: False)
    assert cli.main(apply + ["0"]) == 1
    monkeypatch.setattr(context, "_require_root", lambda: True)
    assert cli.main(command) == 0
    assert cli.main(apply + ["0"]) == 0
    with owner.cursor() as cur:
        assert scope_admin.current(cur) == {"mode": "scoped", "revision": 1}
    policy["memberships"].clear()
    path.write_text(json.dumps(policy))
    assert cli.main(apply + ["0"]) == 1
    assert owner.execute("SELECT count(*) FROM production.scope_membership").fetchone() == (2,)
    policy["enabled"] = False
    path.write_text(json.dumps(policy))
    assert cli.main(apply + ["1"]) == 0
    with owner.cursor() as cur:
        result = scope_admin.current(cur)
        assert result["mode"] == "locked" and result["revision"] > 1
    assert owner.execute("SELECT count(*) FROM production.scope_membership").fetchone() == (0,)
    policy = _policy()
    for member in policy["memberships"]:
        member["user_id"] = "missing"
    path.write_text(json.dumps(policy))
    assert cli.main(apply + [str(result["revision"])]) == 1
    with owner.cursor() as cur:
        assert scope_admin.current(cur) == result


def test_scope_policy_rejects_incomplete_or_ambiguous_tuples(tmp_path):
    path = tmp_path / "policy.json"
    policy = _policy()
    policy["memberships"].pop(0)
    path.write_text(json.dumps(policy))
    with pytest.raises(ValueError, match="explicit project membership"):
        scope_admin.read_policy(path)
    policy = _policy()
    policy["projects"][0]["site_key"] = "another-site"
    path.write_text(json.dumps(policy))
    with pytest.raises(ValueError, match="explicit domain"):
        scope_admin.read_policy(path)
    path.write_text('{"enabled":false,"enabled":true}')
    with pytest.raises(ValueError, match="duplicate"):
        scope_admin.read_policy(path)


@pytest.mark.parametrize("dump_has_policy", [False, True])
def test_restore_requires_new_review_if_either_side_scoped(pg_cluster, pg_db, pg_role_conn, tmp_path, dump_has_policy):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    if dump_has_policy:
        owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")
    owner.commit()
    _release(owner)
    backup = tmp_path / "before.dump"
    _dump(pg_role_conn, backup)
    owner = pg_role_conn("sw_owner")
    owner.execute("INSERT INTO production.scope_deployment(enabled,revision) VALUES(true,51) "
                  "ON CONFLICT(singleton) DO UPDATE SET revision=51")
    owner.commit()
    _release(owner)
    result = restore.run(backup, marker_path=tmp_path / "marker.xml", work_dir=tmp_path / "restore-work",
                         target_conninfo=_ci(pg_cluster, pg_db))
    assert result.ok, result.details
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        assert scope_admin.current(cur) == {"mode": "locked", "revision": 52}
