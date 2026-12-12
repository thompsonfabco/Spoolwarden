"""Server wave 1, auth group: a step-up never offers a factor that cannot reach the level asked (RTA-X0135)."""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

from spoolwarden.enterprise import policy
from spoolwarden.enterprise.auth import signin
from spoolwarden.enterprise.auth.types import Assurance

# an admin-function write: its floor is `sessions.admin_min_aal`
ADMIN_FN, ADMIN_LEVEL = "system.logs", 2


def _user(aal: int, age_s: int = 0, source: str = "local", method: str = "local"):
    at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age_s)
    return SimpleNamespace(type="user", source=source, auth_method=method,
                           assurance=Assurance(amr=("pwd", "otp"), aal=aal, phishing_resistant=False, auth_time=at))


def _policy(admin_min_aal: int, admin_step_up_max_age_s: int = 0) -> dict:
    pol = policy._normalize_policy({"sessions": {"admin_min_aal": admin_min_aal}})
    pol["admin_step_up_max_age_s"] = admin_step_up_max_age_s
    return pol


def test_x0135_aal3_floor_offers_no_factor_that_tops_out_at_aal2():
    """No step-up factor yields more than AAL 2: a floor of 3 is `step_up_unavailable` with no options."""
    got = signin.step_up_requirement(ADMIN_FN, ADMIN_LEVEL, _user(aal=2), _policy(3))
    assert got is not None
    assert got["error"] == "step_up_unavailable" and got["required_aal"] == 3 and got["options"] == [], got


def test_x0135_aal2_floor_still_offers_the_second_factors():
    got = signin.step_up_requirement(ADMIN_FN, ADMIN_LEVEL, _user(aal=1), _policy(2))
    assert got is not None and got["error"] == "step_up_required" and got["options"], got


def test_x0135_a_session_already_at_aal3_is_still_asked_for_a_fresh_factor():
    """Only freshness is missing for an AAL-3 session, and a second factor does refresh it."""
    got = signin.step_up_requirement(ADMIN_FN, ADMIN_LEVEL, _user(aal=3, age_s=3600), _policy(3, 60))
    assert got is not None and got["error"] == "step_up_required" and got["options"], got


def test_x0135_federated_session_at_aal2_is_not_offered_an_idp_reauth_for_aal3():
    """An IdP re-authentication is asked for at most AAL 2, so it cannot satisfy a floor of 3."""
    got = signin.step_up_requirement(ADMIN_FN, ADMIN_LEVEL, _user(aal=2, source="saml", method="saml"), _policy(3))
    assert got is not None and got["error"] == "step_up_unavailable" and got["options"] == [], got
