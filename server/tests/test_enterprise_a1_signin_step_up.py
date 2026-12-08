"""The Hub step-up's freshness limit and service-account keys (A1-10, A1-12).

- `sessions.manage_step_up_max_age_s` (renamed from `manager_step_up_max_age_s`) applies only to writes that change
  another account and to manager-level reads; everyday writes (spools, printers) never get a freshness prompt.
- With `step_up.service_accounts_exempt` off, a key short of a floor gets `step_up_unavailable` instead of no
  challenge; with it on (the default) a key is never challenged.
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise import policy
from spoolwarden.enterprise.auth import signin
from spoolwarden.enterprise.auth.types import Assurance, Principal


def _user(age_s: int, aal: int = 2):
    at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age_s)
    return SimpleNamespace(type="user", source="local", auth_method="local",
                           assurance=Assurance(amr=("pwd", "otp"), aal=aal, phishing_resistant=False, auth_time=at))


def _manage_policy(max_age_s: int) -> dict:
    pol = policy._normalize_policy({})
    pol["sessions"]["manage_step_up_max_age_s"] = max_age_s
    return pol


# ---------------------------------------------------------------- A1-10: freshness only where a floor applies


def test_a1_10_an_hour_old_session_still_records_a_spool_change():
    """Before: `manager_step_up_max_age_s` applied to every RW write, so an hour-old session was prompted for a
    spool change. Now an everyday write never gets a freshness prompt."""
    pol = _manage_policy(60)
    old = _user(3600)
    assert signin.step_up_requirement("spools.inventory", 2, old, pol) is None
    assert signin.step_up_requirement("printers.control", 2, old, pol) is None
    old_key = {**policy._normalize_policy({}), "manager_step_up_max_age_s": 60}
    assert signin.step_up_requirement("spools.inventory", 2, old, old_key) is None


def test_a1_10_a_manager_level_read_is_prompted():
    """Before: a manager-level read never met a freshness limit."""
    pol = _manage_policy(60)
    got = signin.step_up_requirement("enterprise.users", 1, _user(3600), pol)
    assert got is not None and got["error"] == "step_up_required" and got["max_age_s"] == 60, got
    assert signin.step_up_requirement("enterprise.users", 1, _user(10), pol) is None


def test_a1_10_a_write_that_changes_another_account_is_prompted():
    pol = _manage_policy(60)
    got = signin.step_up_requirement("enterprise.users", 2, _user(3600), pol)
    assert got is not None and got["error"] == "step_up_required" and got["max_age_s"] == 60, got
    assert signin.step_up_requirement("enterprise.users", 2, _user(10), pol) is None


def test_a1_10_the_old_key_name_is_gone():
    old_key = {**policy._normalize_policy({}), "manager_step_up_max_age_s": 60}
    assert signin.step_up_requirement("enterprise.users", 1, _user(3600), old_key) is None
    flat = {**policy._normalize_policy({}), "manage_step_up_max_age_s": 60}
    assert signin.step_up_requirement("enterprise.users", 1, _user(3600), flat) is not None


@pytest.mark.parametrize("fn_key, level", [("spools.inventory", 1), ("system.logs", 1), ("enterprise.audit", 1),
                                           ("system.logs", 2)])
def test_a1_10_no_manage_freshness_outside_account_management(fn_key, level):
    pol = _manage_policy(60)
    assert signin.step_up_requirement(fn_key, level, _user(3600), pol) is None


# ---------------------------------------------------------------- A1-12: a key short of a floor


def _key(perms: dict[str, int] | None = None) -> Principal:
    return Principal.from_service_account("sa_test", "operator", perms or {}, name="ci-key", admin_class=False)


def _key_policy(*, exempt: bool) -> dict:
    return policy._normalize_policy({"sessions": {"admin_min_aal": 2, "auditor_min_aal": 2},
                                     "step_up": {"service_accounts_exempt": exempt}})


def test_a1_12_a_key_short_of_a_floor_gets_step_up_unavailable():
    """Before: step_up_requirement answered None (no challenge) for every non-user principal."""
    pol = _key_policy(exempt=False)
    for fn_key, level in (("system.logs", 2), ("enterprise.users", 2), ("enterprise.audit", 1)):
        got = signin.step_up_requirement(fn_key, level, _key(), pol)
        assert got is not None, (fn_key, level)
        assert got["error"] == "step_up_unavailable" and got["required_aal"] == 2, got
        assert got["options"] == [] and got["pending_ref"] == "" and got["max_age_s"] == 0, got
        body = signin.step_up_body(got)
        assert body["error"] == body["code"] == "step_up_unavailable"


def test_a1_12_a_key_with_no_floor_in_the_way_is_not_challenged():
    pol = _key_policy(exempt=False)
    assert signin.step_up_requirement("spools.inventory", 2, _key(), pol) is None
    assert signin.step_up_requirement("system.logs", 1, _key(), pol) is None
    one = policy._normalize_policy({"step_up": {"service_accounts_exempt": False}})
    assert signin.step_up_requirement("system.logs", 2, _key(), one) is None


def test_a1_12_an_exempt_key_is_never_challenged():
    pol = _key_policy(exempt=True)
    for fn_key, level in (("system.logs", 2), ("enterprise.users", 2), ("enterprise.audit", 1)):
        assert signin.step_up_requirement(fn_key, level, _key(), pol) is None
    pol = policy._normalize_policy({"sessions": {"admin_min_aal": 3}})
    assert signin.step_up_requirement("system.logs", 2, _key(), pol) is None


def test_a1_12_a_key_never_meets_freshness_limits():
    """A key has no sign-in time to measure: freshness settings never challenge it, exempt or not."""
    pol = _key_policy(exempt=False)
    pol["sessions"]["manage_step_up_max_age_s"] = 60
    pol["admin_step_up_max_age_s"] = 60
    assert signin.step_up_requirement("spools.inventory", 2, _key(), pol) is None
    assert signin.step_up_requirement("enterprise.users", 1, _key(), pol) is None
