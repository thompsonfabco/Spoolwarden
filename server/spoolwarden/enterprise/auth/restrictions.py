"""Single restricted-session route allow-list across Kit API, Hub, and phone web intake."""
from __future__ import annotations

from typing import Literal

RESTRICTION_CHANGE_PASSWORD = "change_password"
RESTRICTION_ENROL_FACTOR = "enrol_factor"
RESTRICTION_ENROL_PHR = "enrol_phr"

Surface = Literal["api", "hub", "web_intake"]

_KNOWN_RESTRICTIONS = frozenset(
    {
        RESTRICTION_CHANGE_PASSWORD,
        RESTRICTION_ENROL_FACTOR,
        RESTRICTION_ENROL_PHR,
    }
)

# Routes always permitted during any active session restriction (session introspection, the factor list, and
# sign-out). The factor list is public; a restricted session reads its own account's list there to enrol.
_BASE_ROUTES: dict[str, frozenset[tuple[str, str]]] = {
    "api": frozenset(
        {
            ("GET", "/api/auth/me"),
            ("GET", "/api/auth/factors/available"),
            ("POST", "/api/auth/logout"),
        }
    ),
    "hub": frozenset(
        {
            ("GET", "/auth/me"),
            ("GET", "/auth/factors/available"),
            ("GET", "/setup/api/auth/factors/available"),
            ("POST", "/auth/logout"),
            ("GET", "/setup/api/auth/me"),
            ("POST", "/setup/api/auth/logout"),
            ("GET", "/setup/api/state"),
            ("POST", "/setup/api/state"),
        }
    ),
    "web_intake": frozenset(
        {
            ("GET", "/auth/me"),
            ("POST", "/auth/logout"),
            ("GET", "/intake/auth/me"),
            ("POST", "/intake/auth/logout"),
        }
    ),
}

# The TOTP-only enrolment routes (`mfa/enroll`, `mfa/confirm`) are kept apart from the kind-agnostic factor routes:
# enrol_factor takes both sets, enrol_phr only the factor routes (the provider then refuses a non-passkey kind).
# TOTP-only enrolment routes of the kit API
_API_TOTP_ROUTES = frozenset(
    {
        ("POST", "/api/auth/mfa/enroll"),
        ("POST", "/api/auth/mfa/confirm"),
    }
)

# kind-agnostic factor enrolment routes of the kit API
_API_ENROL_ROUTES = frozenset(
    {
        ("GET", "/api/auth/factors"),
        ("POST", "/api/auth/factors/enrol"),
        ("POST", "/api/auth/factors/enrol/begin"),
        ("POST", "/api/auth/factors/enrol/finish"),
        ("POST", "/api/auth/factors/enrol/confirm"),
        ("POST", "/api/auth/factors/enroll"),
        ("POST", "/api/auth/factors/enroll/begin"),
        ("POST", "/api/auth/factors/enroll/finish"),
        ("POST", "/api/auth/factors/enroll/confirm"),
    }
)

# TOTP-only enrolment routes of the Hub page
_HUB_TOTP_ROUTES = frozenset(
    {
        ("POST", "/auth/mfa/enroll"),
        ("POST", "/auth/mfa/confirm"),
        ("POST", "/setup/api/auth/mfa/enroll"),
        ("POST", "/setup/api/auth/mfa/confirm"),
    }
)

# kind-agnostic factor enrolment routes of the Hub page
_HUB_ENROL_ROUTES = frozenset(
    {
        ("GET", "/auth/factors"),
        ("GET", "/setup/api/auth/factors"),
        ("POST", "/auth/factors/enrol"),
        ("POST", "/auth/factors/enrol/begin"),
        ("POST", "/auth/factors/enrol/finish"),
        ("POST", "/auth/factors/enrol/confirm"),
        ("POST", "/auth/factors/enroll"),
        ("POST", "/auth/factors/enroll/begin"),
        ("POST", "/auth/factors/enroll/finish"),
        ("POST", "/auth/factors/enroll/confirm"),
        ("POST", "/setup/api/auth/factors/enrol"),
        ("POST", "/setup/api/auth/factors/enrol/begin"),
        ("POST", "/setup/api/auth/factors/enrol/finish"),
        ("POST", "/setup/api/auth/factors/enrol/confirm"),
        ("POST", "/setup/api/auth/factors/enroll"),
        ("POST", "/setup/api/auth/factors/enroll/begin"),
        ("POST", "/setup/api/auth/factors/enroll/finish"),
        ("POST", "/setup/api/auth/factors/enroll/confirm"),
    }
)

# TOTP-only enrolment routes of the web intake
_WEB_INTAKE_TOTP_ROUTES = frozenset(
    {
        ("POST", "/auth/mfa/enroll"),
        ("POST", "/auth/mfa/confirm"),
    }
)

# kind-agnostic factor enrolment routes of the web intake
_WEB_INTAKE_ENROL_ROUTES = frozenset(
    {
        ("GET", "/auth/factors"),
        ("POST", "/auth/factors/enrol"),
        ("POST", "/auth/factors/enrol/begin"),
        ("POST", "/auth/factors/enrol/finish"),
        ("POST", "/auth/factors/enrol/confirm"),
        ("POST", "/auth/factors/enroll"),
        ("POST", "/auth/factors/enroll/begin"),
        ("POST", "/auth/factors/enroll/finish"),
        ("POST", "/auth/factors/enroll/confirm"),
    }
)

# Per-restriction remediation routes on each surface.
_REMEDIATION_ROUTES: dict[str, dict[str, frozenset[tuple[str, str]]]] = {
    "api": {
        RESTRICTION_CHANGE_PASSWORD: frozenset(
            {
                ("POST", "/api/auth/change-password"),
            }
        ),
        RESTRICTION_ENROL_FACTOR: _API_ENROL_ROUTES | _API_TOTP_ROUTES,
        RESTRICTION_ENROL_PHR: _API_ENROL_ROUTES,
    },
    "hub": {
        RESTRICTION_CHANGE_PASSWORD: frozenset(
            {
                ("POST", "/auth/change-password"),
                ("POST", "/setup/api/auth/change-password"),
            }
        ),
        RESTRICTION_ENROL_FACTOR: _HUB_ENROL_ROUTES | _HUB_TOTP_ROUTES,
        RESTRICTION_ENROL_PHR: _HUB_ENROL_ROUTES,
    },
    "web_intake": {
        RESTRICTION_CHANGE_PASSWORD: frozenset(
            {
                ("POST", "/auth/change-password"),
            }
        ),
        RESTRICTION_ENROL_FACTOR: _WEB_INTAKE_ENROL_ROUTES | _WEB_INTAKE_TOTP_ROUTES,
        RESTRICTION_ENROL_PHR: _WEB_INTAKE_ENROL_ROUTES,
    },
}


def allowed_during_restriction(
    surface: Surface,
    method: str,
    path: str,
    restrictions: tuple[str, ...],
) -> bool:
    """Return True iff `(method, path)` on `surface` is allowed while `restrictions` are active."""
    if not restrictions:
        return True
    base = _BASE_ROUTES.get(surface)
    remediation = _REMEDIATION_ROUTES.get(surface)
    if base is None or remediation is None:
        return False

    key = ((method or "").strip().upper(), (path or "").strip())
    if key in base:
        return True

    for restriction in restrictions:
        if restriction not in _KNOWN_RESTRICTIONS:
            continue
        if key in remediation.get(restriction, frozenset()):
            return True
    return False


def denial_code(restrictions: tuple[str, ...]) -> str:
    """Return the machine denial code for an active restriction tuple (highest priority first)."""
    if not restrictions:
        return ""
    if RESTRICTION_CHANGE_PASSWORD in restrictions:
        return "must_change_password"
    if RESTRICTION_ENROL_FACTOR in restrictions:
        return "mfa_enroll_required"
    if RESTRICTION_ENROL_PHR in restrictions:
        return "phr_enroll_required"
    return "restricted"
