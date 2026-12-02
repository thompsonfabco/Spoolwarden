"""Single factor-agnostic sign-in, enrolment, revocation, PKCE, and step-up engine."""
from __future__ import annotations

from typing import Any

from ..pending import PendingSignIn
from ..policy_eval import EvalOutcome
from ..types import (
    AccountRef,
    AuthenticatorProvider,
    Challenge,
    ClientContext,
    CredentialMeta,
    EnrolChallenge,
    FactorError,
    Principal,
)
from . import factor_dispatch as _fd
from . import flow_begin as _fb
from . import flow_continue as _fc
from . import lockout as _lockout
from . import step_up as _step_up
from .factor_dispatch import EVAL_TRANSITIONS, SignInOutcome, _note_store_state
from .lockout import (
    ADMIN_ACCOUNT_MAX_FAILS,
    ADMIN_ACCOUNT_WINDOW_S,
    ADMIN_BACKOFF_BASE_S,
    ADMIN_BACKOFF_CAP_S,
    ADMIN_FAIL_COUNT_CAP,
    DEFAULT_IP_RATE_MAX,
    DEFAULT_IP_RATE_WINDOW_S,
    DEFAULT_LOCK_MAX,
    DEFAULT_LOCK_WINDOW_S,
    GatePlace,
)
from .step_up import REAUTHENTICATE_AT_IDP


def store_check() -> bool:
    return _fd.store_check()


def gate_place(client: ClientContext, *, username: str = "", pending_ref: str = "") -> GatePlace:
    return _lockout.gate_place(client, username=username, pending_ref=pending_ref)


def begin(
    provider_id: str,
    proof_or_init: dict[str, Any],
    client: ClientContext,
    *,
    pkce_challenge: str = "",
    redirect_uri: str = "",
    reauth_aal: int = 0,
) -> SignInOutcome:
    return _fb.begin(
        provider_id,
        proof_or_init,
        client,
        pkce_challenge=pkce_challenge,
        redirect_uri=redirect_uri,
        reauth_aal=reauth_aal,
    )


def legacy_mfa_step(code: str, recovery_code: str) -> tuple[str, dict[str, str]]:
    return _fb.legacy_mfa_step(code, recovery_code)


def begin_identify(proof: dict[str, Any], client: ClientContext) -> SignInOutcome:
    return _fb.begin_identify(proof, client)


def continue_step(
    pending_ref: str,
    provider_id: str,
    proof: dict[str, Any],
    client: ClientContext,
) -> SignInOutcome:
    return _fc.continue_step(pending_ref, provider_id, proof, client)


def complete(
    pending: PendingSignIn,
    account: AccountRef,
    outcome: EvalOutcome,
    client: ClientContext,
    *,
    _saml_name_id: str = "",
    _saml_session_index: str = "",
    _oidc_sid: str = "",
    _login_kind: str = "auth.login",
    _provider_id: str = "",
    _reservation: Any = None,
    _reauth: Any = None,
) -> SignInOutcome:
    return _fc.complete(
        pending,
        account,
        outcome,
        client,
        _saml_name_id=_saml_name_id,
        _saml_session_index=_saml_session_index,
        _oidc_sid=_oidc_sid,
        _login_kind=_login_kind,
        _provider_id=_provider_id,
        _reservation=_reservation,
        _reauth=_reauth,
    )


def exchange_pkce(
    code: str,
    code_verifier: str,
    redirect_uri: str | None,
    client: ClientContext,
) -> SignInOutcome:
    return _fc.exchange_pkce(code, code_verifier, redirect_uri, client)


def create_pkce_handoff(
    user: dict[str, Any],
    *,
    code_challenge: str,
    redirect_uri: str,
    client_type: str,
    client_ip: str = "",
    source_token: str = "",
    pkce_kw: dict[str, Any] | None = None,
) -> str:
    return _fc.create_pkce_handoff(
        user,
        code_challenge=code_challenge,
        redirect_uri=redirect_uri,
        client_type=client_type,
        client_ip=client_ip,
        source_token=source_token,
        pkce_kw=pkce_kw,
    )


def available_factors(
    principal: Principal | None,
    client: ClientContext,
    *,
    role: str | None = None,
) -> tuple[tuple[AuthenticatorProvider, bool | None], ...]:
    return _fc.available_factors(principal, client, role=role)


def enrol_begin(
    principal: Principal,
    provider_id: str,
    req: dict[str, Any],
    client: ClientContext,
) -> EnrolChallenge:
    return _fc.enrol_begin(principal, provider_id, req, client)


def enrol_finish(
    principal: Principal,
    provider_id: str,
    proof: dict[str, Any],
    client: ClientContext,
) -> CredentialMeta:
    return _fc.enrol_finish(principal, provider_id, proof, client)


def revoke_credential(
    principal: Principal,
    target_user_id: str,
    credential_id: str,
    proof: dict[str, Any],
    client: ClientContext,
) -> None:
    _fc.revoke_credential(principal, target_user_id, credential_id, proof, client)


def step_up_begin(
    principal: Principal,
    provider_id: str,
    client: ClientContext,
) -> Challenge:
    return _step_up.step_up_begin(principal, provider_id, client)


def step_up_verify(
    principal: Principal,
    provider_id: str,
    proof: dict[str, Any],
    client: ClientContext,
) -> SignInOutcome:
    return _step_up.step_up_verify(principal, provider_id, proof, client)


def step_up_requirement(
    fn_key: str,
    level: int,
    principal: Principal,
    policy: dict[str, Any],
) -> dict[str, Any] | None:
    return _step_up.step_up_requirement(fn_key, level, principal, policy)


def step_up_body(step_up: dict[str, Any]) -> dict[str, Any]:
    return _step_up.step_up_body(step_up)


__all__ = [
    "ADMIN_ACCOUNT_MAX_FAILS",
    "ADMIN_ACCOUNT_WINDOW_S",
    "ADMIN_BACKOFF_BASE_S",
    "ADMIN_BACKOFF_CAP_S",
    "ADMIN_FAIL_COUNT_CAP",
    "AccountRef",
    "AuthenticatorProvider",
    "Challenge",
    "ClientContext",
    "CredentialMeta",
    "DEFAULT_IP_RATE_MAX",
    "DEFAULT_IP_RATE_WINDOW_S",
    "DEFAULT_LOCK_MAX",
    "DEFAULT_LOCK_WINDOW_S",
    "EVAL_TRANSITIONS",
    "EnrolChallenge",
    "FactorError",
    "GatePlace",
    "Principal",
    "REAUTHENTICATE_AT_IDP",
    "SignInOutcome",
    "available_factors",
    "begin",
    "begin_identify",
    "complete",
    "continue_step",
    "create_pkce_handoff",
    "enrol_begin",
    "enrol_finish",
    "exchange_pkce",
    "gate_place",
    "legacy_mfa_step",
    "revoke_credential",
    "step_up_begin",
    "step_up_body",
    "step_up_requirement",
    "step_up_verify",
    "store_check",
]
