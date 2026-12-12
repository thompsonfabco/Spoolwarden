"""Server wave 1, auth group: two policy changes that overlap in time both persist (RTA-X0009, helper half).
Runs on PostgreSQL (the helper's `pg_helper_env` of test_enterprise_helper_pg)."""
from __future__ import annotations

from test_enterprise_helper_pg import _call, CODE, pg_helper_env  # noqa: F401

from spoolwarden.helper import ops_enterprise_policy, tx as helper_tx

# the two settings the two changes set, from different policy sections
SESSION_SECONDS = 1234     # change A: sessions.client_abs_s
HISTORY_COUNT = 7          # change B: password.history_count


def _stored(pg_store) -> dict:
    with pg_store["helper"].read.helper() as rtx:
        return helper_tx._pg_load_policy(rtx)


def test_x0009_a_change_that_lands_during_another_is_not_overwritten(pg_helper_env, monkeypatch):
    """B reads the policy, A commits a change to another section, B then writes: B keeps A's setting."""
    real_prepare = ops_enterprise_policy._prepare_policy_update
    state = {"done": False}   # A runs once, right after B's first read

    def prepare_then_interleave(req):
        out = real_prepare(req)
        if not state["done"]:
            state["done"] = True
            with pg_helper_env["helper"].write.helper() as tx:
                pol = helper_tx._pg_load_policy(tx)
                pol["sessions"]["client_abs_s"] = SESSION_SECONDS
                ops_enterprise_policy._pg_save_policy(
                    tx, pol, actor_type="cli", actor_id="test", actor_name="test", reason="change A")
        return out

    monkeypatch.setattr(ops_enterprise_policy, "_prepare_policy_update", prepare_then_interleave)
    r = _call("enterprise_policy_set", code=CODE, password={"history_count": HISTORY_COUNT})
    assert r["ok"] is True, r
    stored = _stored(pg_helper_env)
    assert stored["password"]["history_count"] == HISTORY_COUNT
    assert stored["sessions"]["client_abs_s"] == SESSION_SECONDS


def test_x0009_an_unraced_change_still_saves_only_what_was_asked(pg_helper_env):
    before = _stored(pg_helper_env)
    r = _call("enterprise_policy_set", code=CODE, password={"history_count": HISTORY_COUNT})
    assert r["ok"] is True, r
    stored = _stored(pg_helper_env)
    assert stored["password"]["history_count"] == HISTORY_COUNT
    assert stored["sessions"] == before["sessions"]
