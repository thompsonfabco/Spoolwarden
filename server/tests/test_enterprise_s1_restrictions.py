"""Server wave 1, auth group: the restricted-session route allow-list (RTA-X0077)."""
from __future__ import annotations

import pytest

from spoolwarden.enterprise.auth import restrictions

# TOTP-only enrolment routes per surface: a phishing-resistant enrolment must not be satisfiable through them
TOTP_ONLY_ROUTES = (
    ("api", "POST", "/api/auth/mfa/enroll"),
    ("api", "POST", "/api/auth/mfa/confirm"),
    ("hub", "POST", "/auth/mfa/enroll"),
    ("hub", "POST", "/auth/mfa/confirm"),
    ("hub", "POST", "/setup/api/auth/mfa/enroll"),
    ("hub", "POST", "/setup/api/auth/mfa/confirm"),
    ("web_intake", "POST", "/auth/mfa/enroll"),
    ("web_intake", "POST", "/auth/mfa/confirm"),
)


@pytest.mark.parametrize("restriction", ["change_password", "enrol_factor", "enrol_phr"])
def test_x0077_hub_factor_list_under_setup_prefix_is_allowed(restriction):
    """The Hub page reads the factor list at /setup/api/auth/factors/available; every restricted session may."""
    assert restrictions.allowed_during_restriction(
        "hub", "GET", "/setup/api/auth/factors/available", (restriction,)
    )


@pytest.mark.parametrize("surface,method,path", TOTP_ONLY_ROUTES)
def test_x0077_phr_enrolment_refuses_totp_only_routes(surface, method, path):
    """enrol_phr asks for a passkey: the TOTP-only enrol and confirm routes stay closed to it."""
    assert not restrictions.allowed_during_restriction(surface, method, path, ("enrol_phr",))


@pytest.mark.parametrize("surface,method,path", TOTP_ONLY_ROUTES)
def test_x0077_plain_factor_enrolment_keeps_totp_routes(surface, method, path):
    """enrol_factor (any second factor) keeps TOTP enrolment, and a mixed set follows the open restriction."""
    assert restrictions.allowed_during_restriction(surface, method, path, ("enrol_factor",))
    assert restrictions.allowed_during_restriction(surface, method, path, ("enrol_phr", "enrol_factor"))


def test_x0077_phr_enrolment_keeps_generic_factor_routes():
    """The kind-agnostic enrolment routes stay open to enrol_phr (the provider decides the kind)."""
    assert restrictions.allowed_during_restriction("api", "POST", "/api/auth/factors/enrol/begin", ("enrol_phr",))
    assert restrictions.allowed_during_restriction("hub", "POST", "/setup/api/auth/factors/enrol/confirm", ("enrol_phr",))
