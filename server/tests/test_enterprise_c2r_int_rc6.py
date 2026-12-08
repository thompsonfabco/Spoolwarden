"""The owner's rule for second factors off: while policy asks no second factor of administrators, the built-in
administrator's own session without a seal, with the setup code checked by the helper in the same request, passes for
the ops only the built-in administrator may do. Once policy asks a second factor of administrators the seal is needed again; a
session of another role, a session without the code, and a revoked session are refused.

Each test first shows the unsealed built-in administrator with the code passing, which was refused before (401 "this
sign-in was not confirmed by the Hub"), then the case that stays refused."""
from __future__ import annotations

import enterprise_seal
import pytest
from test_enterprise_r12_helper_ops import (  # noqa: F401  (enterprise_env is a fixture)
    ADMIN_PW,
    CODE,
    OPS_PW,
    _call,
    _multiuser,
    enterprise_env,
)

from spoolwarden.enterprise import policy, rbac, sessions, users


def _boss() -> tuple[str, dict]:
    """The built-in administrator signed in with its password only: a session the helper never sealed."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    tok, sess = enterprise_seal.mint_test_session(boss, kind="browser")
    assert sess["sealed"] is False
    return tok, sess


def _policy_set(tok: str, **fields) -> dict:
    """A built-in-administrator op on the permission map: a security-critical section of the policy."""
    return _call("enterprise_policy_set", tok, sessions={"root_op_max_age_s": 300}, **fields)


def _max_age() -> int:
    return int(policy.load_policy()["sessions"]["root_op_max_age_s"])


def test_rc6_mfa_off_the_unsealed_builtin_administrator_with_the_code_passes(enterprise_env):
    _multiuser()
    tok, sess = _boss()
    before = sessions.validate_session(tok, touch=False)
    r = _policy_set(tok, code=CODE)
    assert r.get("ok") is True, r
    assert _max_age() == 300
    # an op outside the permission map (the break-glass and code ops' path) too
    r = _call("trust_list", tok, code=CODE)
    assert r.get("ok") is True, r
    # the code proved presence for this request only: no seal, the factor time unchanged
    after = sessions.validate_session(tok, touch=False)
    assert after["sealed"] is False and after["auth_time"] == before["auth_time"]


@pytest.mark.parametrize("toggle", ["mfa_require_admins", "mfa_require_all_local"])
def test_rc6_once_policy_asks_a_second_factor_of_administrators_the_seal_is_needed(enterprise_env, toggle):
    _multiuser()
    tok, _ = _boss()
    assert _policy_set(tok, code=CODE).get("ok") is True
    pol = policy.load_policy()
    pol["toggles"][toggle] = True
    pol["sessions"]["root_op_max_age_s"] = 900
    policy.save_policy(pol)
    r = _call("enterprise_policy_set", tok, code=CODE, sessions={"root_op_max_age_s": 120})
    assert r.get("ok") is False and r["status"] == 401, r
    r = _call("trust_list", tok, code=CODE)
    assert r.get("ok") is False and r["status"] == 401, r
    assert _max_age() == 900


def test_rc6_a_session_of_another_role_with_the_code_is_refused(enterprise_env):
    _multiuser()
    tok, _ = _boss()
    assert _policy_set(tok, code=CODE).get("ok") is True
    rbac.create_role("toggler", "Toggler", sections={}, functions={"enterprise.toggles": rbac.RW})
    tina = users.create_user("tina", "toggler", password=OPS_PW)
    other, _ = enterprise_seal.mint_test_session(tina, kind="browser")
    r = _call("enterprise_policy_set", other, code=CODE, sessions={"root_op_max_age_s": 120})
    assert r.get("ok") is False and r["status"] in (401, 403), r
    r = _call("trust_list", other, code=CODE)
    assert r.get("ok") is False and r["status"] == 401, r
    assert _max_age() == 300


def test_rc6_the_unsealed_builtin_administrator_without_the_code_is_refused(enterprise_env):
    _multiuser()
    tok, _ = _boss()
    assert _policy_set(tok, code=CODE).get("ok") is True
    r = _call("enterprise_policy_set", tok, sessions={"root_op_max_age_s": 120})
    assert r.get("ok") is False and r["status"] == 403 and r.get("field") == "code", r
    r = _call("enterprise_policy_set", tok, code="00000000", sessions={"root_op_max_age_s": 120})
    assert r.get("ok") is False and r["status"] == 403, r
    r = _call("trust_list", tok)
    assert r.get("ok") is False, r
    assert _max_age() == 300


def test_rc6_a_revoked_session_with_the_code_is_refused(enterprise_env):
    _multiuser()
    tok, sess = _boss()
    assert _policy_set(tok, code=CODE).get("ok") is True
    assert sessions.revoke_session(sess["id"]) is True
    r = _call("enterprise_policy_set", tok, code=CODE, sessions={"root_op_max_age_s": 120})
    assert r.get("ok") is False and r["status"] == 401, r
    r = _call("trust_list", tok, code=CODE)
    assert r.get("ok") is False and r["status"] == 401, r
    assert _max_age() == 300
