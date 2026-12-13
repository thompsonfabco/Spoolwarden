"""RTA-X0009: a policy save from a form opened before another change landed is refused when it says which version it
was opened on (`policy_version`), so a stale form cannot put back settings another administrator changed. A save
without the field works as before. Runs on PostgreSQL (the helper's `pg_helper_env` of test_enterprise_helper_pg)."""
from __future__ import annotations

from test_enterprise_helper_pg import _call, CODE, pg_helper_env  # noqa: F401

from spoolwarden.helper import ops_enterprise_policy, tx as helper_tx


def _version(pg_store) -> int:
    with pg_store["helper"].read.helper() as rtx:
        return helper_tx._repos().policy.current(rtx).version


def _stored(pg_store) -> dict:
    with pg_store["helper"].read.helper() as rtx:
        return helper_tx._pg_load_policy(rtx)


def test_x0009_a_save_on_the_current_version_is_kept_and_names_the_new_one(pg_helper_env):
    opened = _version(pg_helper_env)
    r = _call("enterprise_policy_set", code=CODE, policy_version=opened, password={"history_count": 7})
    assert r["ok"] is True, r
    assert r["policy_version"] == _version(pg_helper_env) > opened
    assert _stored(pg_helper_env)["password"]["history_count"] == 7


def test_x0009_a_stale_form_is_refused_and_changes_nothing(pg_helper_env):
    opened = _version(pg_helper_env)
    assert _call("enterprise_policy_set", code=CODE, sessions={"client_abs_s": 1234})["ok"] is True   # admin A
    before = _stored(pg_helper_env)
    r = _call("enterprise_policy_set", code=CODE, policy_version=opened, password={"history_count": 7})   # admin B
    assert r["ok"] is False and r["status"] == 409, r
    assert r["code"] == "policy_changed" and r["field"] == "policy_version"
    assert _stored(pg_helper_env) == before and before["sessions"]["client_abs_s"] == 1234


def test_x0009_a_save_without_a_version_works_as_before(pg_helper_env):
    _call("enterprise_policy_set", code=CODE, sessions={"client_abs_s": 1234})
    r = _call("enterprise_policy_set", code=CODE, password={"history_count": 7})
    assert r["ok"] is True, r
    stored = _stored(pg_helper_env)
    assert stored["password"]["history_count"] == 7 and stored["sessions"]["client_abs_s"] == 1234


def test_x0009_a_version_that_is_not_a_whole_number_is_refused(pg_helper_env):
    r = _call("enterprise_policy_set", code=CODE, policy_version="3", password={"history_count": 7})
    assert r["ok"] is False and r["status"] == 400 and r["field"] == "policy_version", r


def test_x0009_the_op_takes_the_field():
    spec = next(s for s in ops_enterprise_policy.OP_SPECS if s.name == "enterprise_policy_set")
    assert "policy_version" in spec.schema
