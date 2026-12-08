"""Proving tests for policy_eval (CONTRACT.md §2.2) and restrictions (CONTRACT.md §2.3)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from spoolwarden.enterprise.auth import policy_eval, restrictions
from spoolwarden.enterprise.auth.types import (
    AccountRef,
    Challenge,
    ClientContext,
    CredentialMeta,
    EnrolChallenge,
    EventSpec,
    FactorResult,
    Kind,
    UiDescriptor,
)


class _StubProvider:
    def __init__(
        self,
        pid: str,
        *,
        kind: Kind,
        roles: frozenset[str],
        credential_type: str | None,
        phishing_resistant: bool = False,
        verifier: str = "helper",
        surfaces: frozenset[str] = frozenset({"hub", "api", "web_intake", "web_relay", "client_browser"}),
    ) -> None:
        self.id = pid
        self.kind = kind
        self.roles = roles
        self.phishing_resistant = phishing_resistant
        self.verifier = verifier
        self.credential_type = credential_type
        self.events = EventSpec()
        self.ui = UiDescriptor(
            label_key=f"label_{pid}",
            prompt_key=f"prompt_{pid}",
            input_kind="code",
            surfaces=surfaces,
        )

    def applicable(self, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> bool:
        return client.surface in self.ui.surfaces or client.surface == "pkce"

    def begin(self, pending: Any, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> Challenge:
        return Challenge(provider_id=self.id, input_kind=self.ui.input_kind)

    def verify(self, pending: Any, account: AccountRef | None, proof: dict[str, Any], policy: dict[str, Any], client: ClientContext) -> FactorResult:
        return FactorResult(provider_id=self.id, kind=self.kind, amr=("tst",), phishing_resistant=self.phishing_resistant)

    def enrol_begin(self, account: AccountRef, ctx: dict[str, Any], policy: dict[str, Any]) -> EnrolChallenge:
        return EnrolChallenge(provider_id=self.id, credential_id=None)

    def enrol_finish(self, account: AccountRef, ctx: dict[str, Any], proof: dict[str, Any], policy: dict[str, Any]) -> CredentialMeta:
        now = datetime.now(timezone.utc)
        return CredentialMeta(
            id="cr_test0001",
            user_id=account.id,
            type=self.credential_type or self.id,
            state="active",
            name="Test",
            created_at=now,
            changed_at=now,
            last_used_at=None,
            expires_at=None,
        )

    def revoke(self, account: AccountRef, credential_id: str, policy: dict[str, Any]) -> None:
        return None


def _client(surface: str = "hub", kind: str = "browser") -> ClientContext:
    return ClientContext(
        kind=kind,  # type: ignore[arg-type]
        surface=surface,  # type: ignore[arg-type]
        client_type="browser" if kind == "browser" else "android",
        client_ip="192.0.2.10",
    )


def _account(
    *,
    source: str = "local",
    admin_class: bool = False,
    active: bool = True,
    must_change_password: bool = False,
    credential_types: frozenset[str] = frozenset({"primary_k"}),
) -> AccountRef:
    return AccountRef(
        id="usr_0123456789abcdef",
        username="alice",
        display_name="Alice",
        email="alice@example.test",
        source=source,
        issuer=None if source == "local" else "https://idp.example.test",
        subject=None if source == "local" else "sub-alice",
        role_id="administrator" if admin_class else "operator",
        active=active,
        must_change_password=must_change_password,
        admin_class=admin_class,
        credential_types=credential_types,
    )


def _providers():
    p_first = _StubProvider("first_k", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}), credential_type="primary_k")
    p_second_k = _StubProvider("second_k", kind=Kind.KNOWLEDGE, roles=frozenset({"second"}), credential_type="alt_k")
    p_second_p = _StubProvider("second_p", kind=Kind.POSSESSION, roles=frozenset({"second"}), credential_type="token_p")
    p_phr = _StubProvider(
        "phr_key",
        kind=Kind.POSSESSION,
        roles=frozenset({"first", "second"}),
        credential_type="fido_key",
        phishing_resistant=True,
        surfaces=frozenset({"hub", "api", "web_intake", "client_browser"}),
    )
    p_fed = _StubProvider("fed_sso", kind=Kind.FEDERATED, roles=frozenset({"first"}), credential_type=None, verifier="kit")
    return (p_first, p_second_k, p_second_p, p_phr, p_fed)


def test_inactive_account_refused():
    acct = _account(active=False)
    out = policy_eval.evaluate(acct, (), {}, _client(), _providers(), second_factor_required_flag=False)
    assert out.state == "REFUSED"
    assert out.refusal_code == "account_disabled"


@pytest.mark.parametrize("source", ["ldap", "saml", "oidc", "scim"])
def test_non_local_sources_never_require_or_offer_local_second_factors(source: str):
    """Non-local accounts always have min_factors=1 and never get local 2FA or enrol_factor."""
    acct = _account(source=source, admin_class=False, credential_types=frozenset({"token_p"}))
    req = policy_eval.requirements(acct, {}, _client(), second_factor_required_flag=True, registered_providers=_providers())
    assert req.min_factors == 1
    assert req.distinct_kinds is False
    assert req.allow_enrolment_if_missing is False

    fed_res = FactorResult(
        provider_id="fed_sso",
        kind=Kind.FEDERATED,
        amr=("fed", "mfa"),
        phishing_resistant=True,
        verified_by="kit",
        idp_acr="urn:example:acr",
        idp_amr=("mfa",),
    )
    out = policy_eval.evaluate(acct, (fed_res,), {}, _client(), _providers(), second_factor_required_flag=True)
    assert out.state == "COMPLETE"
    assert out.restrictions == ()
    assert out.needed_providers == ()
    assert out.assurance is not None
    # Federated sessions always record aal=1 and phishing_resistant=False
    assert out.assurance.aal == 1
    assert out.assurance.phishing_resistant is False
    assert out.assurance.idp_acr == "urn:example:acr"


@pytest.mark.parametrize("source", ["ldap", "saml", "oidc", "scim"])
def test_admins_local_only_refuses_non_local_admins(source: str):
    acct = _account(source=source, admin_class=True)
    fed_res = FactorResult(provider_id="fed_sso", kind=Kind.FEDERATED, amr=("fed",), phishing_resistant=False, verified_by="kit")
    out = policy_eval.evaluate(
        acct,
        (fed_res,),
        {"admins_local_only": True},
        _client(),
        _providers(),
        second_factor_required_flag=False,
    )
    assert out.state == "REFUSED"
    assert out.refusal_code == "admins_local_only"

    # Non-admin from same source is still allowed.
    non_admin = _account(source=source, admin_class=False)
    ok_out = policy_eval.evaluate(
        non_admin,
        (fed_res,),
        {"admins_local_only": True},
        _client(),
        _providers(),
        second_factor_required_flag=False,
    )
    assert ok_out.state == "COMPLETE"

    # Local admin is allowed under admins_local_only.
    local_admin = _account(source="local", admin_class=True)
    local_res = FactorResult(provider_id="first_k", kind=Kind.KNOWLEDGE, amr=("pwd",), phishing_resistant=False)
    local_out = policy_eval.evaluate(
        local_admin,
        (local_res,),
        {"admins_local_only": True},
        _client(),
        _providers(),
        second_factor_required_flag=False,
    )
    assert local_out.state == "COMPLETE"


def test_local_account_downgrade_trap_closed_for_any_enrolled_second_factor():
    """Holding ANY enrolled second-factor credential forces min_factors=2 even if flag=False."""
    acct = _account(source="local", credential_types=frozenset({"primary_k", "token_p"}))
    req = policy_eval.requirements(acct, {}, _client(), second_factor_required_flag=False, registered_providers=_providers())
    assert req.min_factors == 2
    assert req.distinct_kinds is True
    assert req.allow_enrolment_if_missing is False

    first = FactorResult(provider_id="first_k", kind=Kind.KNOWLEDGE, amr=("pwd",), phishing_resistant=False)
    out = policy_eval.evaluate(acct, (first,), {}, _client(), _providers(), second_factor_required_flag=False)
    assert out.state == "NEED"
    assert out.needed_providers == ("second_p",)
    assert out.assurance is not None
    assert out.assurance.aal == 1

    # Satisfying a second factor of a distinct kind achieves COMPLETE with AAL=2.
    second = FactorResult(provider_id="second_p", kind=Kind.POSSESSION, amr=("otp",), phishing_resistant=False)
    out2 = policy_eval.evaluate(acct, (first, second), {}, _client(), _providers(), second_factor_required_flag=False)
    assert out2.state == "COMPLETE"
    assert out2.assurance is not None
    assert out2.assurance.aal == 2
    assert out2.assurance.amr == ("pwd", "otp")


def test_same_kind_second_factor_does_not_satisfy_distinct_kinds():
    """Two KNOWLEDGE factors do not satisfy distinct_kinds=True."""
    acct = _account(source="local", credential_types=frozenset({"primary_k", "alt_k", "token_p"}))
    first = FactorResult(provider_id="first_k", kind=Kind.KNOWLEDGE, amr=("pwd",), phishing_resistant=False)
    same_kind = FactorResult(provider_id="second_k", kind=Kind.KNOWLEDGE, amr=("pin",), phishing_resistant=False)
    out = policy_eval.evaluate(acct, (first, same_kind), {}, _client(), _providers(), second_factor_required_flag=True)
    assert out.state == "NEED"
    assert out.needed_providers == ("second_p",)
    assert out.assurance is not None
    assert out.assurance.aal == 1


def test_missing_second_factor_when_required_returns_restricted_enrol():
    acct = _account(source="local", must_change_password=False, credential_types=frozenset({"primary_k"}))
    first = FactorResult(provider_id="first_k", kind=Kind.KNOWLEDGE, amr=("pwd",), phishing_resistant=False)
    out = policy_eval.evaluate(acct, (first,), {}, _client(), _providers(), second_factor_required_flag=True)
    assert out.state == "RESTRICTED"
    assert out.restrictions == (restrictions.RESTRICTION_ENROL_FACTOR,)
    assert out.assurance is not None
    assert out.assurance.aal == 1

    # Combined with must_change_password produces both restrictions in order.
    acct_both = _account(source="local", must_change_password=True, credential_types=frozenset({"primary_k"}))
    out_both = policy_eval.evaluate(acct_both, (first,), {}, _client(), _providers(), second_factor_required_flag=True)
    assert out_both.state == "RESTRICTED"
    assert out_both.restrictions == (
        restrictions.RESTRICTION_CHANGE_PASSWORD,
        restrictions.RESTRICTION_ENROL_FACTOR,
    )


def test_enrolled_factor_unavailable_on_surface_refuses_without_downgrade():
    """If an account has a passkey-like credential that cannot run on web_relay, refuse rather than downgrade."""
    acct = _account(source="local", credential_types=frozenset({"primary_k", "fido_key"}))
    first = FactorResult(provider_id="first_k", kind=Kind.KNOWLEDGE, amr=("pwd",), phishing_resistant=False)
    out = policy_eval.evaluate(
        acct,
        (first,),
        {},
        _client(surface="web_relay"),
        _providers(),
        second_factor_required_flag=True,
    )
    assert out.state == "REFUSED"
    assert out.refusal_code == "factor_not_applicable"


def test_single_combo_phishing_resistant_factor_achieves_aal2():
    """A single first+second UV phishing-resistant factor satisfies min_factors=2 and AAL=2."""
    acct = _account(source="local", admin_class=True, credential_types=frozenset({"primary_k", "fido_key"}))
    combo = FactorResult(provider_id="phr_key", kind=Kind.POSSESSION, amr=("hwk", "user"), phishing_resistant=True)
    out = policy_eval.evaluate(
        acct,
        (combo,),
        {"require_phishing_resistant_admins": True},
        _client(),
        _providers(),
        second_factor_required_flag=True,
    )
    assert out.state == "COMPLETE"
    assert out.assurance is not None
    assert out.assurance.aal == 2
    assert out.assurance.phishing_resistant is True


def test_require_phishing_resistant_admins_prefers_phr_and_restricts_non_phr():
    pol = {"require_phishing_resistant_admins": True}
    first = FactorResult(provider_id="first_k", kind=Kind.KNOWLEDGE, amr=("pwd",), phishing_resistant=False)

    # Admin with both non-PHR and PHR enrolled: NEED offers only PHR provider.
    acct_both = _account(source="local", admin_class=True, credential_types=frozenset({"primary_k", "token_p", "fido_key"}))
    out_need = policy_eval.evaluate(acct_both, (first,), pol, _client(), _providers(), second_factor_required_flag=True)
    assert out_need.state == "NEED"
    assert out_need.needed_providers == ("phr_key",)

    # Admin who satisfies 2 factors via non-PHR (e.g. recovery) gets RESTRICTED(enrol_phr).
    second_non_phr = FactorResult(provider_id="second_p", kind=Kind.POSSESSION, amr=("otp",), phishing_resistant=False)
    out_rest = policy_eval.evaluate(
        acct_both,
        (first, second_non_phr),
        pol,
        _client(),
        _providers(),
        second_factor_required_flag=True,
    )
    assert out_rest.state == "RESTRICTED"
    assert out_rest.restrictions == (restrictions.RESTRICTION_ENROL_PHR,)


def test_restrictions_allowlist_and_denial_codes():
    r_pw = (restrictions.RESTRICTION_CHANGE_PASSWORD,)
    r_mfa = (restrictions.RESTRICTION_ENROL_FACTOR,)
    r_phr = (restrictions.RESTRICTION_ENROL_PHR,)
    r_both = (restrictions.RESTRICTION_CHANGE_PASSWORD, restrictions.RESTRICTION_ENROL_FACTOR)

    assert restrictions.denial_code(()) == ""
    assert restrictions.denial_code(r_pw) == "must_change_password"
    assert restrictions.denial_code(r_mfa) == "mfa_enroll_required"
    assert restrictions.denial_code(r_phr) == "phr_enroll_required"
    assert restrictions.denial_code(r_both) == "must_change_password"
    assert restrictions.denial_code(("unknown_flag",)) == "restricted"

    # Empty restrictions allow everything.
    assert restrictions.allowed_during_restriction("api", "GET", "/api/spools", ()) is True

    # API surface
    assert restrictions.allowed_during_restriction("api", "GET", "/api/auth/me", r_pw) is True
    assert restrictions.allowed_during_restriction("api", "POST", "/api/auth/logout", r_pw) is True
    assert restrictions.allowed_during_restriction("api", "POST", "/api/auth/change-password", r_pw) is True
    assert restrictions.allowed_during_restriction("api", "POST", "/api/auth/mfa/enroll", r_pw) is False
    assert restrictions.allowed_during_restriction("api", "POST", "/api/auth/mfa/enroll", r_mfa) is True
    assert restrictions.allowed_during_restriction("api", "POST", "/api/auth/factors/enrol/begin", r_mfa) is True
    assert restrictions.allowed_during_restriction("api", "POST", "/api/auth/factors/enrol/finish", r_mfa) is True
    assert restrictions.allowed_during_restriction("api", "DELETE", "/api/auth/factors/cr_1", r_mfa) is False
    assert restrictions.allowed_during_restriction("api", "POST", "/api/auth/change-password", r_mfa) is False
    assert restrictions.allowed_during_restriction("api", "POST", "/api/auth/change-password", r_both) is True
    assert restrictions.allowed_during_restriction("api", "POST", "/api/auth/mfa/enroll", r_both) is True
    assert restrictions.allowed_during_restriction("api", "GET", "/api/spools", r_both) is False

    # Hub surface
    assert restrictions.allowed_during_restriction("hub", "GET", "/setup/api/state", r_pw) is True
    assert restrictions.allowed_during_restriction("hub", "POST", "/setup/api/auth/change-password", r_pw) is True
    assert restrictions.allowed_during_restriction("hub", "POST", "/auth/mfa/confirm", r_mfa) is True
    assert restrictions.allowed_during_restriction("hub", "POST", "/setup/api/auth/factors/enrol/begin", r_mfa) is True
    assert restrictions.allowed_during_restriction("hub", "POST", "/setup/api/enterprise/users", r_both) is False

    # Web intake surface: blocks all /intake/api/* routes while restricted
    assert restrictions.allowed_during_restriction("web_intake", "GET", "/intake/api/spools", r_pw) is False
    assert restrictions.allowed_during_restriction("web_intake", "GET", "/intake/api/spools", r_mfa) is False
    assert restrictions.allowed_during_restriction("web_intake", "POST", "/auth/logout", r_mfa) is True
    assert restrictions.allowed_during_restriction("web_intake", "POST", "/auth/mfa/enroll", r_mfa) is True

    # Unknown surface fails closed
    assert restrictions.allowed_during_restriction("unknown", "GET", "/api/auth/me", r_pw) is False  # type: ignore[arg-type]
