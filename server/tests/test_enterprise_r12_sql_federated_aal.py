"""Database tests for the federated assurance rule of policy.federated_aal (RC-3)."""

from __future__ import annotations

import hashlib

import pytest


def _sha256(val: bytes | str) -> bytes:
    raw = val.encode("utf-8") if isinstance(val, str) else val
    return hashlib.sha256(raw).digest()


@pytest.fixture
def su(pg_role_conn):
    """A superuser connection to the test database. Until the step_up.service_accounts_exempt column lands in
    0001_base.sql (it is another change's), it is added here with the same definition; the merged tree has it."""
    conn = pg_role_conn("postgres", autocommit=True)
    conn.execute("ALTER TABLE policy.document "
                 "ADD COLUMN IF NOT EXISTS step_up_service_accounts_exempt boolean NOT NULL DEFAULT true")
    return conn


def _seed_policy(cur, **over) -> int:
    vals = {"manager_min_aal": 1, "auditor_min_aal": 1, "admin_min_aal": 1, "admins_local_only": False,
            "sso_mfa_contexts": []}
    vals.update(over)
    doc = "<enterprise version='1'/>"
    cur.execute(
        "INSERT INTO policy.document ("
        "  actor_type, actor_id, actor_name, reason, document, document_sha256, toggles_on, password_max_age_days, "
        "  browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, sso_client_sliding_s, sso_client_abs_s, "
        "  max_sessions_per_user, audit_keep_days, " + ", ".join(vals) +
        ") VALUES ("
        "  'cli', 'root', 'root', 'test', %s, %s, '{}', 0, 1800, 28800, 86400, 604800, 86400, 604800, 10, 400, "
        + ", ".join(["%s"] * len(vals)) + ") RETURNING version",
        (doc, _sha256(doc), *vals.values()),
    )
    return int(cur.fetchone()[0])


_LISTED = "https://refeds.org/profile/mfa"
_SAML_AC = "urn:oasis:names:tc:SAML:2.0:ac:classes:"


@pytest.mark.parametrize(
    ("method", "amr", "acr", "want"),
    [
        ("oidc", ["otp"], "", 1),
        ("oidc", ["pwd", "otp"], "", 2),
        ("oidc", ["mfa"], "", 2),
        ("saml", ["fed", "mfa"], "", 2),
        ("oidc", ["otp", "hwk", "swk", "sms", "tel", "sc"], "", 1),     # one class however many methods
        ("oidc", ["pwd", "pin", "kba"], "", 1),
        ("oidc", ["fpt", "face"], "", 1),
        ("oidc", ["pwd", "fpt"], "", 2),
        ("oidc", ["hwk", "iris"], "", 2),
        ("oidc", ["fed", "user", "bogus"], "", 1),
        ("oidc", [], "", 1),
        ("oidc", None, "", 1),
        ("saml", ["fed"], _SAML_AC + "SoftwarePKI", 1),
        ("saml", ["fed"], _SAML_AC + "TimeSyncToken", 1),
        ("saml", ["fed"], _SAML_AC + "Smartcard", 1),
        ("saml", ["fed"], _LISTED, 2),
        ("oidc", ["pwd"], _LISTED, 2),
        ("ldap", ["pwd", "otp"], "", 1),
        ("ldap", ["mfa"], _LISTED, 1),
        ("local", ["pwd", "otp"], "", 1),
        (None, ["mfa"], _LISTED, 1),
    ],
)
def test_rc3_federated_aal_is_2_only_on_an_asserted_multi_factor_sign_in(pg_role_conn, su, method, amr, acr, want):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, sso_mfa_contexts=[_LISTED, "http://schemas.microsoft.com/claims/multipleauthn"])
    got = su.execute("SELECT policy.federated_aal(%s, %s::text[], %s)", (method, amr, acr)).fetchone()[0]
    assert got == want


def test_rc3_a_class_ref_counts_once_the_policy_lists_it(pg_role_conn, su):
    owner = pg_role_conn("sw_owner")
    q = "SELECT policy.federated_aal('saml', ARRAY['fed'], %s)"
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, sso_mfa_contexts=[_LISTED])
    assert su.execute(q, (_SAML_AC + "Smartcard",)).fetchone()[0] == 1
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, sso_mfa_contexts=[_LISTED, _SAML_AC + "Smartcard"])
    assert su.execute(q, (_SAML_AC + "Smartcard",)).fetchone()[0] == 2
