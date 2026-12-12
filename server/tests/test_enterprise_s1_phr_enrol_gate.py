"""Server wave 1, auth group, rework 1: a session restricted to enrol_phr may not begin or finish enrolment of a
factor that is not phishing resistant, through any route (RTA-X0077). No database: the refusal comes first."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from spoolwarden.enterprise.auth import registry
from spoolwarden.enterprise.auth.signin import flow_continue
from spoolwarden.enterprise.auth.types import Assurance, ClientContext, FactorError, Principal

# every enrolable provider id that is not phishing resistant, and the passkey provider that is
NON_PHR_PROVIDERS = ("totp",)
PHR_PROVIDER = "webauthn"  # the passkey provider, the one enrol_phr sessions may enrol


def _principal(restrictions: tuple[str, ...]) -> Principal:
    """A local administrator session carrying `restrictions`."""
    return Principal(
        type="user", id="usr_1", username="root", role_id="administrator", admin_class=True,
        assurance=Assurance(amr=("pwd", "otp"), aal=2, phishing_resistant=False, auth_time=datetime.now(timezone.utc)),
        session_id="ses_1", source="local", auth_method="password", restrictions=restrictions)


def _client() -> ClientContext:
    return ClientContext(kind="client", surface="api", client_type="api", client_ip="127.0.0.1")


@pytest.mark.parametrize("provider", NON_PHR_PROVIDERS)
def test_enrol_begin_refuses_a_non_phr_factor_under_enrol_phr(provider):
    with pytest.raises(FactorError) as exc:
        flow_continue.enrol_begin(_principal(("enrol_phr",)), provider, {}, _client())
    assert exc.value.http_status == 403 and exc.value.code == "phr_enroll_required"


@pytest.mark.parametrize("provider", NON_PHR_PROVIDERS)
def test_enrol_finish_refuses_a_non_phr_factor_under_enrol_phr(provider):
    with pytest.raises(FactorError) as exc:
        flow_continue.enrol_finish(_principal(("enrol_phr",)), provider, {"code": "000000"}, _client())
    assert exc.value.http_status == 403 and exc.value.code == "phr_enroll_required"


def test_the_gate_names_only_non_phr_providers():
    registry.ensure_builtins_loaded()
    assert not registry.get("totp").phishing_resistant
    assert registry.get(PHR_PROVIDER).phishing_resistant
