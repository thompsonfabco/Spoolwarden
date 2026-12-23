"""Sign-in continuation (`continue_step`), session minting (`complete`), PKCE exchange, and credential lifecycle."""
from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Literal

from .. import helper_client, password_hash, pending as pending_mod, policy_eval, registry
from ..helper_client import HelperRefused
from ...store.errors import UNCONFIRMED_CODE
from ..pending import PendingSignIn
from ..policy_eval import EvalOutcome
from ..restrictions import RESTRICTION_ENROL_PHR
from ..types import (
    AccountRef,
    AuthenticatorProvider,
    ClientContext,
    CredentialMeta,
    EnrolChallenge,
    FactorError,
    Kind,
    Principal,
)
from . import factor_dispatch as _fd
from . import lockout as _lockout
from .factor_dispatch import (
    SignInOutcome,
    _dispatch_eval_outcome,
    _emit_tx_event,
    _event_surface,
    _federated_refusal_ref,
    _helper_refusal_reason,
    _holds_credential,
    _pre_proof_reason,
    _proof_refusal,
    _reauth_of,
    _reauth_short,
    _reconstruct_prior_results,
    _resolve_verified_account,
)
from .lockout import (
    _admins_local_only_enabled,
    _clear_admin_delay,
    _hold,
    _ip_in_allowlist,
    _record_admin_delay,
    _refund_attempt,
    _reserve_attempt,
)

_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_FEDERATED_PKCE_KEYS = frozenset(
    {"auth_method", "amr", "idp_acr", "auth_time", "saml_name_id", "saml_session_index", "oidc_sid"}
)


def _is_recovery_result(res: Any) -> bool:
    """True when `res` was verified by a recovery-code provider (identified by credential_type)."""
    try:
        prov = registry.get(res.provider_id)
    except KeyError:
        return False
    return getattr(prov, "credential_type", None) == "recovery_codes"


def continue_step(
    pending_ref: str,
    provider_id: str,
    proof: dict[str, Any],
    client: ClientContext,
) -> SignInOutcome:
    """Advance an in-progress sign-in by initiating or verifying the next factor."""
    registry.ensure_builtins_loaded()
    try:
        provider = registry.get(provider_id)
    except KeyError:
        return SignInOutcome(state="REFUSED", error_code="provider_unknown", http_status=400)

    store_unavail = _fd._lost_store_excs()
    perm_denied = _fd._permission_denied_exc()
    constraint_viol = _fd._constraint_violation_exc()
    try:
        pol = _fd._load_policy()
        # a typed first factor (a name and its secret) is a login guess wherever it is sent: it counts in the `login`
        # bucket `begin` counts it in, never in a bucket of its own beside it. An SSO answer guesses nothing.
        guess_bucket = "login" if ("first" in provider.roles and provider.kind != Kind.FEDERATED) else "factor_verify"
        retry_after = _lockout._check_ip_rate_limit(
            client.client_ip, "factor_verify" if "second" in provider.roles else guess_bucket, pol
        )
        if retry_after > 0:
            return SignInOutcome(
                state="REFUSED",
                error_code="rate_limited",
                http_status=429,
                retry_after_s=retry_after,
            )

        st = _fd._store()
        account: AccountRef | None = None
        reservation: Any = None
        reserved_for = ""
        admin_delay_s = 0
        delay_key = ""

        with st.write.task("signin") as tx:
            pend = pending_mod.get(tx, pending_ref)
            if (
                pend is not None and not pend.satisfied and guess_bucket == "login" and "second" in provider.roles
                and (retry_after := _lockout._check_ip_rate_limit(client.client_ip, "login", pol)) > 0
            ):
                # a factor that serves as either: used as the first one here, it counts as a login guess too
                return SignInOutcome(
                    state="REFUSED", error_code="rate_limited", http_status=429, retry_after_s=retry_after,
                )
            if pend is None:
                if "first" not in provider.roles:
                    _emit_tx_event(
                        tx,
                        provider.events.fail_kind,
                        {"type": "hub", "id": "mfa"},
                        {"type": "hub", "id": "", "name": ""},
                        {
                            "username": "",
                            "provider": provider.id,
                            "ip": client.client_ip,
                            "surface": _event_surface(client),
                            "reason": "invalid_token",
                        },
                    )
                return SignInOutcome(state="REFUSED", error_code="invalid_pending_ref", http_status=401)
            if pend.fails >= pending_mod.MAX_PENDING_FAILS:
                pending_mod.take(tx, pend.ref)
                return SignInOutcome(state="REFUSED", error_code="too_many_attempts", http_status=401)

            if pend.satisfied:
                if "second" not in provider.roles or provider.id in pend.satisfied:
                    return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)
            else:
                if "first" not in provider.roles:
                    return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

            proof_username = str(proof.get("username") or "").strip() if isinstance(proof, dict) else ""
            known_reason = ""
            ip_denied = False
            if pend.user_id:
                found = _fd._lookup_account(tx, user_id=pend.user_id)
                if found is None:
                    pending_mod.take(tx, pend.ref)
                    return SignInOutcome(state="REFUSED", error_code="invalid_pending_ref", http_status=401)
                account = found[0]
                if not account.active:
                    pending_mod.take(tx, pend.ref)
                    return SignInOutcome(state="REFUSED", error_code="account_disabled", http_status=401)
            elif proof_username and provider.kind != Kind.FEDERATED:
                found = _fd._lookup_account(tx, username=proof_username)
                if found is not None:
                    cand_acct = found[0]
                    if provider.verifier == "helper" and cand_acct.source != "local":
                        cand_acct = None
                    elif provider.verifier == "kit" and cand_acct.source == "local":
                        cand_acct = None
                    account = cand_acct
                known_reason = _pre_proof_reason(account, proof_username, provider)
                if account is not None and not account.active:
                    account = None
            if account is not None and not pend.user_id:
                ip_denied = bool(account.admin_class and not _ip_in_allowlist(client.client_ip, pol))
            elif account is not None:
                if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
                    pending_mod.take(tx, pend.ref)
                    _emit_tx_event(
                        tx,
                        provider.events.fail_kind,
                        {"type": "hub", "id": account.username},
                        {"type": "hub", "id": "", "name": ""},
                        {
                            "username": account.username,
                            "provider": provider.id,
                            "ip": client.client_ip,
                            "surface": _event_surface(client),
                            "reason": "admin_ip_denied",
                        },
                    )
                    return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)

            if not provider.applicable(account, pol, client) or not _holds_credential(provider, account):
                return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

            if isinstance(proof, dict) and proof.get("init_only"):
                try:
                    challenge = provider.begin(pend, account, pol, client)
                except HelperRefused as exc:
                    return helper_client.map_refusal_to_outcome(exc)
                except (FactorError, ValueError) as exc:
                    return SignInOutcome(
                        state="REFUSED",
                        error_code=str(getattr(exc, "code", None) or "bad_request"),
                        http_status=int(getattr(exc, "http_status", 400)),
                        retry_after_s=int(getattr(exc, "retry_after_s", 0)),
                    )
                return SignInOutcome(
                    state="CHALLENGE",
                    pending_ref=pend.ref,
                    challenge=challenge,
                    http_status=200,
                )

            if account is not None or proof_username:
                reserved_for = account.id if account is not None else ""
                allowed, reservation, admin_delay_s, delay_key = _lockout._reserve_attempt(
                    tx,
                    account=account,
                    username=account.username if account is not None else proof_username,
                    client=client,
                    pol=pol,
                )
                if not allowed:
                    target_name = account.username if account is not None else proof_username
                    _emit_tx_event(
                        tx,
                        provider.events.fail_kind,
                        {"type": "hub", "id": target_name or "unknown"},
                        {"type": "hub", "id": "", "name": ""},
                        {
                            "username": target_name,
                            "provider": provider.id,
                            "ip": client.client_ip,
                            "surface": _event_surface(client),
                            "reason": "locked",
                        },
                    )
                    if not pend.satisfied and provider.kind != Kind.FEDERATED:
                        password_hash.dummy_verify()
                        return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)
                    return SignInOutcome(
                        state="REFUSED",
                        error_code="account_locked",
                        http_status=429,
                        retry_after_s=admin_delay_s,
                    )

        if ip_denied:
            dummy_fn = getattr(provider, "verify_ip_denied_dummy", None)
            if callable(dummy_fn):
                dummy_fn(pend, proof, pol, client)
            else:
                password_hash.dummy_verify()
            with st.write.task("signin") as tx:
                _record_admin_delay(tx, delay_key, admin_delay_s)
                fails = pending_mod.record_fail(tx, pend.ref)
                if fails is not None and fails >= pending_mod.MAX_PENDING_FAILS:
                    pending_mod.take(tx, pend.ref)
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": account.username if account else "unknown"},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": account.username if account else "",
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": "admin_ip_denied",
                    },
                )
            return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)

        reauth = _reauth_of(pend, pol) if provider.kind == Kind.FEDERATED else None
        from ... import oidc_auth

        def _record_verify_fail(reason_str: str) -> None:
            with st.write.task("signin") as ftx:
                _record_admin_delay(ftx, delay_key, admin_delay_s)
                fails = pending_mod.record_fail(ftx, pend.ref)
                if fails is not None and fails >= pending_mod.MAX_PENDING_FAILS:
                    pending_mod.take(ftx, pend.ref)
                _emit_tx_event(
                    ftx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": account.username if account else "unknown"},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": account.username if account else "",
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": reason_str,
                    },
                )

        try:
            with oidc_auth.reauth_scope(reauth):
                result = provider.verify(pend, account, proof, pol, client)
        except HelperRefused as exc:
            if exc.code == UNCONFIRMED_CODE:    # it may have gone through: not a wrong proof
                with st.write.task("signin") as tx:
                    _refund_attempt(tx, reservation, clear_key=False)
                return helper_client.map_refusal_to_outcome(exc)
            _record_verify_fail(known_reason or _helper_refusal_reason(provider, client, exc))
            return _proof_refusal(exc)
        except (FactorError, ValueError) as exc:
            reason = str(getattr(exc, "reason", None) or getattr(exc, "code", None) or "bad_code")
            code = str(getattr(exc, "code", None) or "invalid_credentials")
            status = int(getattr(exc, "http_status", 401))
            wait_s = int(getattr(exc, "retry_after_s", 0))
            if known_reason:
                reason, code, status, wait_s = known_reason, "invalid_credentials", 401, 0
            _record_verify_fail(reason)
            return SignInOutcome(
                state="REFUSED",
                error_code=code,
                http_status=status,
                retry_after_s=wait_s,
                error_ref=_federated_refusal_ref(provider, exc),
            )
        except store_unavail:
            raise
        except Exception:  # noqa: BLE001 - fail closed and record attempt/audit
            _record_verify_fail(known_reason or "verify_error")
            return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)

        with st.write.task("signin") as tx:
            try:
                resolved = _resolve_verified_account(tx, provider, result, account)
            except (perm_denied, constraint_viol) as exc:
                pending_mod.take(tx, pend.ref)
                msg = str(exc).lower()
                err_code = "jit_disabled" if "jit" in msg else ("account_disabled" if "disabled" in msg else "invalid_credentials")
                err_status = 403 if isinstance(exc, perm_denied) else 400
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": account.username if account else "unknown"},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": account.username if account else "",
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": err_code,
                    },
                )
                return SignInOutcome(state="REFUSED", error_code=err_code, http_status=err_status)

            if resolved is None:
                pending_mod.take(tx, pend.ref)
                return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)
            account, sf_flag = resolved

            if reservation is not None and reserved_for != account.id:
                _refund_attempt(tx, reservation, clear_key=False)
                reservation = None
            if reservation is None:
                reserved_for = account.id
                allowed, reservation, admin_delay_s, delay_key = _lockout._reserve_attempt(
                    tx,
                    account=account,
                    username=account.username,
                    client=client,
                    pol=pol,
                )
                if not allowed:
                    pending_mod.take(tx, pend.ref)
                    _emit_tx_event(
                        tx,
                        provider.events.fail_kind,
                        {"type": "hub", "id": account.username},
                        {"type": "hub", "id": "", "name": ""},
                        {
                            "username": account.username,
                            "provider": provider.id,
                            "ip": client.client_ip,
                            "surface": _event_surface(client),
                            "reason": "locked",
                        },
                    )
                    if not pend.satisfied and provider.kind != Kind.FEDERATED:
                        return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)
                    return SignInOutcome(
                        state="REFUSED",
                        error_code="account_locked",
                        http_status=429,
                        retry_after_s=admin_delay_s,
                    )
            reservation = _hold(reservation, result)

            if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
                pending_mod.take(tx, pend.ref)
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": account.username},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": account.username,
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": "admin_ip_denied",
                    },
                )
                after_proof = provider.kind == Kind.FEDERATED or not pend.user_id
                return SignInOutcome(
                    state="REFUSED",
                    error_code="admin_ip_denied" if after_proof else "invalid_credentials",
                    http_status=403 if after_proof else 401,
                )

            first_method = pend.first_method or (
                "local"
                if (account.source == "local" or provider.verifier == "helper")
                else (account.source or provider.id)
            )
            pending_mod.add_satisfied(
                tx,
                pend.ref,
                user_id=account.id,
                provider_id=provider.id,
                first_method=first_method,
                amr=result.amr,
                phishing_resistant=result.phishing_resistant,
            )
            updated_pend = pending_mod.get(tx, pend.ref) or PendingSignIn(
                ref=pend.ref,
                ref_hash=pend.ref_hash,
                user_id=account.id,
                client_kind=pend.client_kind,
                client_type=pend.client_type,
                client_ip=pend.client_ip,
                network=pend.network,
                pkce_challenge=pend.pkce_challenge,
                redirect_uri=pend.redirect_uri,
                first_method=first_method,
                amr=tuple(dict.fromkeys([*pend.amr, *result.amr])),
                phishing_resistant=bool(pend.phishing_resistant or result.phishing_resistant),
                satisfied=tuple(dict.fromkeys([*pend.satisfied, provider.id])),
                fails=pend.fails,
                created_at=pend.created_at,
                expires_at=pend.expires_at,
            )
            all_results = tuple([*_reconstruct_prior_results(pend), result])
            eval_outcome = policy_eval.evaluate(
                account,
                all_results,
                pol,
                client,
                registry.all_providers(),
                second_factor_required_flag=sf_flag,
            )
            if (
                eval_outcome.state == "RESTRICTED"
                and RESTRICTION_ENROL_PHR in eval_outcome.restrictions
                and any(_is_recovery_result(r) for r in all_results)
            ):
                _emit_tx_event(
                    tx,
                    "auth.recovery_under_phr",
                    {"type": "hub", "id": account.username},
                    {"type": "user", "id": account.id, "name": account.username},
                    {
                        "username": account.username,
                        "ip": client.client_ip,
                        "surface": _event_surface(client, updated_pend.client_type),
                        "role": account.role_id,
                    },
                )
            non_terminal = _dispatch_eval_outcome(
                tx,
                updated_pend,
                account,
                provider,
                eval_outcome,
                client,
                reservation,
                emit_refusal_event=False,
            )
            if non_terminal is not None:
                return non_terminal

        return complete(
            updated_pend,
            account,
            eval_outcome,
            client,
            _saml_name_id=result.saml_name_id,
            _saml_session_index=result.saml_session_index,
            _oidc_sid=result.oidc_sid,
            _login_kind=provider.events.login_kind,
            _provider_id=provider.id,
            _reservation=reservation,
            _reauth=reauth,
        )
    except store_unavail as exc:
        return _fd._store_refusal(exc)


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
    """Finalize sign-in: single-use pending consume and sole Python call to `sessions._mint_session`."""
    if outcome.state not in ("COMPLETE", "RESTRICTED") or outcome.assurance is None:
        return SignInOutcome(
            state="REFUSED",
            error_code=outcome.refusal_code or "invalid_credentials",
            http_status=403 if outcome.refusal_code == "admins_local_only" else 401,
        )

    store_unavail = _fd._lost_store_excs()
    try:
        pol = _fd._load_policy()
        st = _fd._store()
        with st.write.task("signin") as tx:
            if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
                if pending.ref:
                    pending_mod.take(tx, pending.ref)
                _emit_tx_event(
                    tx,
                    "auth.login_failed",
                    {"type": "hub", "id": account.username},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": account.username,
                        "provider": _provider_id or account.source,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": "admin_ip_denied",
                    },
                )
                return SignInOutcome(
                    state="REFUSED",
                    error_code="admin_ip_denied" if account.source != "local" else "invalid_credentials",
                    http_status=403 if account.source != "local" else 401,
                )

            if pending.ref:
                consumed = pending_mod.take(tx, pending.ref)
                if consumed is None:
                    return SignInOutcome(
                        state="REFUSED",
                        error_code="invalid_pending_ref",
                        http_status=401,
                    )

        auth_method: Any = (
            "local"
            if account.source == "local"
            else (pending.first_method or account.source)
        )
        should_seal = bool(
            account.source == "local"
            and client.kind == "browser"
            and outcome.assurance.aal >= 2
        )

        # Sole Python caller of enterprise.sessions._mint_session (Invariant 2).
        from ... import sessions as ent_sessions

        try:
            raw_token, session_dict = ent_sessions._mint_session(
                account=account,
                kind=client.kind,
                client_type=pending.client_type or client.client_type,
                auth_method=auth_method,
                amr=outcome.assurance.amr,
                aal=outcome.assurance.aal,
                phishing_resistant=outcome.assurance.phishing_resistant,
                auth_time=outcome.assurance.auth_time,
                client_ip=client.client_ip,
                user_agent=client.user_agent,
                pending_ref=pending.ref,
                idp_acr=outcome.assurance.idp_acr,
                saml_name_id=_saml_name_id,
                saml_session_index=_saml_session_index,
                oidc_sid=_oidc_sid,
                seal=should_seal,
            )
        except HelperRefused as exc:
            if exc.code == UNCONFIRMED_CODE:    # it may have gone through: the attempt was not a wrong one
                with st.write.task("signin") as tx:
                    _refund_attempt(tx, _reservation, clear_key=False)
            return helper_client.map_refusal_to_outcome(exc)

        if account.source != "local" and _reauth_short(session_dict, _reauth):
            from ...store.repos import sessions as sessions_repo

            with st.write.user(
                hashlib.sha256(raw_token.encode("utf-8")).digest(),
                expected_session_id=session_dict["id"],
                expected_user_id=account.id,
            ) as (wtx, _wrow):
                sessions_repo.revoke(wtx, session_dict["id"])
            with st.write.task("signin") as tx:
                _refund_attempt(tx, _reservation, clear_key=False)
                _emit_tx_event(
                    tx,
                    "auth.login_failed",
                    {"type": "hub", "id": account.username},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": account.username,
                        "provider": _provider_id or account.source,
                        "ip": client.client_ip,
                        "surface": _event_surface(client, pending.client_type),
                        "reason": "step_up_unavailable",
                    },
                )
            return SignInOutcome(state="REFUSED", error_code="step_up_unavailable", http_status=403)

        session_restrictions = tuple(session_dict.get("restrictions") or ())
        final_restrictions = tuple(dict.fromkeys([*outcome.restrictions, *session_restrictions]))
        final_state: Literal["COMPLETE", "RESTRICTED"] = (
            "RESTRICTED" if final_restrictions else "COMPLETE"
        )

        perms = _fd._effective_permissions(account.role_id)
        principal = Principal.from_session(session_dict, perms)

        from ... import users
        from ...store.repos import users as users_repo

        device_marker_out = ""
        with st.write.task("signin") as tx:
            if final_state == "COMPLETE":
                _refund_attempt(tx, _reservation, clear_key=True)
                _clear_admin_delay(tx, account.id, client)
                if users.device_marker_known(tx, account.id, client.device_marker):
                    users.remember_network(account.id, client.client_ip, client.device_marker, tx=tx)
                    device_marker_out = ""
                else:
                    device_marker_out = users.remember_network(
                        account.id, client.client_ip, users.issue_device_marker(), tx=tx
                    )
            else:
                _refund_attempt(tx, _reservation, clear_key=False)
            users_repo.touch_login(tx, account.id)
            _emit_tx_event(
                tx,
                _login_kind,
                {"type": "hub", "id": account.username},
                {"type": "user", "id": account.id, "name": account.username},
                {
                    "method": str(auth_method),
                    "provider": _provider_id or str(auth_method),
                    "amr": " ".join(outcome.assurance.amr),
                    "aal": str(session_dict.get("aal", outcome.assurance.aal)),
                    "ip": client.client_ip,
                    "surface": _event_surface(client, pending.client_type),
                },
            )

        return SignInOutcome(
            state=final_state,
            session_token=raw_token,
            session=session_dict,
            principal=principal,
            restrictions=final_restrictions,
            http_status=200,
            device_marker=device_marker_out,
        )
    except store_unavail as exc:
        return _fd._store_refusal(exc)


def exchange_pkce(
    code: str,
    code_verifier: str,
    redirect_uri: str | None,
    client: ClientContext,
) -> SignInOutcome:
    """Exchange a single-use PKCE authorization code for a client session."""
    if not isinstance(code, str) or not code.strip():
        return SignInOutcome(state="REFUSED", error_code="bad_request", http_status=400)
    if not isinstance(code_verifier, str) or not code_verifier.strip():
        return SignInOutcome(state="REFUSED", error_code="bad_request", http_status=400)
    if not _PKCE_VERIFIER_RE.fullmatch(code_verifier):
        return SignInOutcome(state="REFUSED", error_code="invalid_code", http_status=401)

    store_unavail = _fd._lost_store_excs()
    try:
        pol = _fd._load_policy()
        retry_after = _lockout._check_ip_rate_limit(client.client_ip, "pkce_exchange", pol)
        if retry_after > 0:
            return SignInOutcome(
                state="REFUSED",
                error_code="rate_limited",
                http_status=429,
                retry_after_s=retry_after,
            )

        try:
            verifier_digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
            verifier_s256 = base64.urlsafe_b64encode(verifier_digest).rstrip(b"=").decode("ascii")
        except UnicodeEncodeError:
            return SignInOutcome(state="REFUSED", error_code="invalid_code", http_status=401)

        code_hash = hashlib.sha256(code.strip().encode("utf-8")).digest()
        from ... import sessions as ent_sessions

        raw_token = ent_sessions.new_session_token()
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).digest()

        st = _fd._store()
        from ...store.repos import sessions as sessions_repo

        with st.write.task("signin") as tx:
            ex = sessions_repo.pkce_exchange_federated(
                tx,
                code_hash=code_hash,
                verifier_s256=verifier_s256,
                redirect_uri=redirect_uri,
                token_hash=token_hash,
                client_ip=client.address,
                user_agent=client.user_agent,
            )

        if ex.status == "invalid":
            with st.write.task("signin") as tx:
                _emit_tx_event(
                    tx,
                    "auth.login_failed",
                    {"type": "hub", "id": "pkce"},
                    {"type": "hub", "id": "", "name": ""},
                    {"ip": client.client_ip, "surface": _event_surface(client), "reason": "invalid_code"},
                )
            return SignInOutcome(state="REFUSED", error_code="invalid_code", http_status=401)

        if ex.status == "helper_required":
            payload: dict[str, Any] = {
                "code": code.strip(),
                "code_verifier": code_verifier,
                "client_ip": client.client_ip,
                # the helper takes at most 512 characters and stores no more; a longer browser string is clipped here
                "user_agent": (client.user_agent or "")[:512],
            }
            if redirect_uri is not None:
                payload["redirect_uri"] = redirect_uri
            try:
                reply = helper_client.call(
                    "enterprise_pkce_exchange",
                    payload,
                    client=client.client_ip,
                )
            except HelperRefused as exc:
                return helper_client.map_refusal_to_outcome(exc)
            raw_token = str(reply.get("token") or "")
            if not raw_token:
                return SignInOutcome(state="REFUSED", error_code="invalid_code", http_status=401)
            token_hash = hashlib.sha256(raw_token.encode("utf-8")).digest()

        with st.read.user(token_hash) as (_tx, user_row):
            if user_row is None:
                return SignInOutcome(state="REFUSED", error_code="invalid_code", http_status=401)
            session_dict = _fd._session_dict_from_user_row(user_row)
            perms = _fd._effective_permissions(user_row.role_id)
            principal = Principal.from_session(user_row, perms)

        if _admins_local_only_enabled(pol) and principal.source != "local" and principal.admin_class:
            with st.write.task("maintenance") as tx:
                if principal.session_id:
                    sessions_repo.revoke(tx, principal.session_id)
            return SignInOutcome(state="REFUSED", error_code="admins_local_only", http_status=403)

        if principal.admin_class and not _ip_in_allowlist(client.client_ip, pol):
            with st.write.task("maintenance") as tx:
                if principal.session_id:
                    sessions_repo.revoke(tx, principal.session_id)
                _emit_tx_event(
                    tx,
                    "auth.login_failed",
                    {"type": "hub", "id": principal.username},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": principal.username,
                        "method": principal.auth_method,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": "admin_ip_denied",
                    },
                )
            return SignInOutcome(state="REFUSED", error_code="admin_ip_denied", http_status=403)

        with st.write.task("signin") as tx:
            _emit_tx_event(
                tx,
                "auth.login",
                {"type": "hub", "id": principal.username},
                {"type": "user", "id": principal.id, "name": principal.username},
                {
                    "method": principal.auth_method,
                    "amr": " ".join(principal.assurance.amr),
                    "aal": str(principal.assurance.aal),
                    "ip": client.client_ip,
                    "surface": _event_surface(client),
                },
            )

        restrictions = principal.restrictions
        return SignInOutcome(
            state="RESTRICTED" if restrictions else "COMPLETE",
            session_token=raw_token,
            session=session_dict,
            principal=principal,
            restrictions=restrictions,
            http_status=200,
        )
    except store_unavail as exc:
        return _fd._store_refusal(exc)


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
    """Issue a single-use PKCE authorization code for local (helper) or federated (kit PG) handoff."""
    kw = dict(pkce_kw or {})
    account_source = str((user or {}).get("source") or kw.get("auth_method") or "local").strip().lower()
    if account_source == "local":
        if not source_token:
            raise FactorError(
                "local browser session required for PKCE handoff",
                code="forbidden",
                http_status=401,
            )
        try:
            reply = helper_client.call(
                "enterprise_pkce_create_local",
                {
                    "code_challenge": str(code_challenge or "").strip(),
                    "redirect_uri": str(redirect_uri or "").strip(),
                    "client_type": str(client_type or "client").strip() or "client",
                },
                client=str(client_ip or ""),
                enterprise_session=str(source_token),
            )
        except HelperRefused as exc:
            from ...store.errors import busy_reason

            if exc.datastore_fields() is not None or busy_reason(exc):
                raise  # The setup gate maps the original refusal to a safe, actionable 503.
            raise FactorError(
                str(exc),
                code=exc.code or "bad_request",
                http_status=int(exc.status or 400),
            ) from exc
        code = str(reply.get("code") or "")
        if not code:
            raise FactorError("ent_db_unavailable", code="ent_db_unavailable", http_status=503)
        return code

    from ... import sessions as ent_sessions

    fed_kw = {k: v for k, v in kw.items() if k in _FEDERATED_PKCE_KEYS}
    try:
        return ent_sessions.create_federated_pkce_code(
            user,
            client_type,
            code_challenge,
            redirect_uri,
            **fed_kw,
        )
    except ent_sessions.SessionError as exc:
        raise FactorError(str(exc), code="bad_request", http_status=400) from exc


def available_factors(
    principal: Principal | None,
    client: ClientContext,
    *,
    role: str | None = None,
) -> tuple[tuple[AuthenticatorProvider, bool | None], ...]:
    """The factor list both surfaces serve, as `(provider, enrolled)` pairs."""
    registry.ensure_builtins_loaded()
    pol = _fd._load_policy()
    if principal is None:
        return tuple((p, None) for p in registry.first_factors(pol, client))
    if principal.type != "user" or not principal.id:
        raise FactorError("user session required", code="forbidden", http_status=403)
    if role not in (None, "first", "second"):
        raise FactorError("role must be first, second or all", code="bad_request", http_status=400)
    with _fd._store().write.task("signin") as tx:
        found = _fd._lookup_account(tx, user_id=principal.id)
    if found is None or not found[0].active:
        raise FactorError("account unavailable", code="forbidden", http_status=403)
    account = found[0]
    if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
        raise FactorError("admin IP denied", code="admin_ip_denied", http_status=403)
    out: list[tuple[AuthenticatorProvider, bool | None]] = []
    for p in registry.available(account, pol, client, role=role):
        ctype = getattr(p, "credential_type", None)
        out.append((p, ctype is None or ctype in account.credential_types))
    return tuple(out)


def enrol_begin(
    principal: Principal,
    provider_id: str,
    req: dict[str, Any],
    client: ClientContext,
) -> EnrolChallenge:
    """Begin credential enrolment for a local user principal."""
    registry.ensure_builtins_loaded()
    if principal.type != "user" or principal.source != "local":
        raise FactorError(
            "only local user accounts may enrol local factors",
            code="factor_not_applicable",
            http_status=403,
        )
    try:
        provider = registry.get(provider_id)
    except KeyError:
        raise FactorError(
            f"unknown provider: {provider_id}",
            code="provider_unknown",
            http_status=400,
        ) from None
    if provider.credential_type is None:
        raise FactorError(
            "provider does not support enrolment",
            code="factor_not_applicable",
            http_status=400,
        )
    if RESTRICTION_ENROL_PHR in principal.restrictions and not provider.phishing_resistant:
        raise FactorError(
            "a phishing-resistant factor must be enrolled first",
            code="phr_enroll_required",
            http_status=403,
        )

    pol = _fd._load_policy()
    st = _fd._store()

    with st.write.task("signin") as tx:
        found = _fd._lookup_account(tx, user_id=principal.id)
        if found is None:
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        account, _sf = found
        if not account.active or account.source != "local":
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
            raise FactorError("admin IP denied", code="admin_ip_denied", http_status=403)

    if not provider.applicable(account, pol, client):
        raise FactorError(
            "provider is not applicable to this account or client",
            code="factor_not_applicable",
            http_status=400,
        )

    req_map = req if isinstance(req, dict) else {}
    step_up_proof = req_map.get("step_up_proof")
    if step_up_proof is None and req_map.get("current_code"):
        step_up_proof = {"current_code": str(req_map.get("current_code") or "")}
    ctx = {
        "name": str(req_map.get("name") or "")[:64],
        "enrol_code": str(req_map.get("enrol_code") or "").strip(),
        "step_up_proof": step_up_proof if isinstance(step_up_proof, dict) else None,
        "enterprise_session": str(req_map.get("enterprise_session") or ""),
        "client_ip": client.client_ip,
    }
    return provider.enrol_begin(account, ctx, pol)


def enrol_finish(
    principal: Principal,
    provider_id: str,
    proof: dict[str, Any],
    client: ClientContext,
) -> CredentialMeta:
    """Complete credential enrolment, revoke sibling sessions on state change, and audit."""
    registry.ensure_builtins_loaded()
    if principal.type != "user" or principal.source != "local":
        raise FactorError(
            "only local user accounts may enrol local factors",
            code="factor_not_applicable",
            http_status=403,
        )
    try:
        provider = registry.get(provider_id)
    except KeyError:
        raise FactorError(
            f"unknown provider: {provider_id}",
            code="provider_unknown",
            http_status=400,
        ) from None
    if provider.credential_type is None:
        raise FactorError(
            "provider does not support enrolment",
            code="factor_not_applicable",
            http_status=400,
        )
    if RESTRICTION_ENROL_PHR in principal.restrictions and not provider.phishing_resistant:
        raise FactorError(
            "a phishing-resistant factor must be enrolled first",
            code="phr_enroll_required",
            http_status=403,
        )

    pol = _fd._load_policy()
    st = _fd._store()
    from ...store.repos import sessions as sessions_repo

    with st.write.task("signin") as tx:
        found = _fd._lookup_account(tx, user_id=principal.id)
        if found is None:
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        account, _sf = found
        if not account.active or account.source != "local":
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
            raise FactorError("admin IP denied", code="admin_ip_denied", http_status=403)

    if not provider.applicable(account, pol, client):
        raise FactorError(
            "provider is not applicable to this account or client",
            code="factor_not_applicable",
            http_status=400,
        )

    proof_map = proof if isinstance(proof, dict) else {}
    ctx = {
        "name": str(proof_map.get("name") or "")[:64],
        "enrol_code": str(proof_map.get("enrol_code") or "").strip(),
        "step_up_proof": proof_map.get("step_up_proof") if isinstance(proof_map.get("step_up_proof"), dict) else None,
        "credential_id": str(proof_map.get("credential_id") or "").strip(),
        "session_id": principal.session_id or "",
        "enterprise_session": str(proof_map.get("enterprise_session") or ""),
        "client_ip": client.client_ip,
    }
    meta = provider.enrol_finish(account, ctx, proof_map, pol)
    if ctx.get("recovery_codes") and not hasattr(meta, "recovery_codes"):
        object.__setattr__(meta, "recovery_codes", tuple(ctx["recovery_codes"]))
    if provider.verifier == "helper":
        return meta

    with st.write.task("maintenance") as tx:
        sessions_repo.revoke_user(tx, principal.id, except_session_id=principal.session_id)
        _emit_tx_event(
            tx,
            provider.events.enrol_kind,
            {"type": "user", "id": principal.id, "name": principal.username},
            {"type": "user", "id": principal.id, "name": principal.username},
            {
                "provider": provider.id,
                "credential_id": meta.id,
                "ip": client.client_ip,
                "surface": _event_surface(client),
            },
        )
    return meta


def revoke_credential(
    principal: Principal,
    target_user_id: str,
    credential_id: str,
    proof: dict[str, Any],
    client: ClientContext,
) -> None:
    """Revoke a user credential, enforcing ownership/RBAC, last-factor rules, session revocation, and audit."""
    registry.ensure_builtins_loaded()
    is_self = principal.type == "user" and principal.id == target_user_id
    is_user_admin = int(principal.permissions.get("enterprise.users", 0)) >= 2
    if not is_self and not is_user_admin:
        raise FactorError("forbidden", code="forbidden", http_status=403)

    proof_map = proof if isinstance(proof, dict) else {}
    enterprise_session = str(proof_map.get("enterprise_session") or "")
    step_up_proof = (
        dict(proof_map["step_up_proof"])
        if isinstance(proof_map.get("step_up_proof"), dict)
        else None
    )
    if step_up_proof is None:
        candidate = {
            k: v
            for k, v in proof_map.items()
            if k not in ("enterprise_session", "step_up_proof", "user_id")
            and v is not None
            and v != ""
        }
        if candidate:
            step_up_proof = candidate

    pol = _fd._load_policy()
    st = _fd._store()
    from ...store.repos import credentials as cred_repo

    with st.write.task("signin") as tx:
        found = _fd._lookup_account_with_creds(tx, user_id=target_user_id)
        if found is None:
            raise FactorError("account not found", code="not_found", http_status=404)
        account, sf_required, lookup_creds = found
        if (account.admin_class or principal.admin_class) and not _ip_in_allowlist(client.client_ip, pol):
            raise FactorError("admin IP denied", code="admin_ip_denied", http_status=403)
        creds = lookup_creds if lookup_creds is not None else cred_repo.list_meta(tx, target_user_id, state="active")

    if not creds and enterprise_session and hasattr(st.read, "user"):
        tok_hash = hashlib.sha256(enterprise_session.encode("utf-8")).digest()
        with st.read.user(tok_hash) as (utx, urow):
            if urow is not None:
                creds = cred_repo.list_meta(utx, target_user_id, state="active")

    target_cred = next((c for c in creds if c.id == credential_id), None)
    if target_cred is None:
        raise FactorError("credential not found", code="not_found", http_status=404)

    providers = registry.all_providers()
    provider = next((p for p in providers if p.credential_type == target_cred.type), None)
    if provider is None:
        raise FactorError("unknown credential provider", code="provider_unknown", http_status=400)

    if is_self and "second" in provider.roles and sf_required:
        second_types = {
            p.credential_type
            for p in providers
            if "second" in p.roles
            and p.credential_type is not None
            and p.credential_type != "recovery_codes"
        }
        remaining_second = [
            c for c in creds if c.id != credential_id and c.type in second_types
        ]
        if not remaining_second:
            raise FactorError(
                "cannot remove the last required second factor",
                code="last_factor_required",
                http_status=409,
            )

    from .. import providers as ent_providers

    reservation = None
    admin_delay_s, delay_key = 0, ""
    if step_up_proof is not None and is_self:
        with st.write.task("signin") as tx:
            allowed, reservation, admin_delay_s, delay_key = _lockout._reserve_attempt(
                tx,
                account=account,
                username=account.username,
                client=client,
                pol=pol,
            )
        if not allowed:
            raise FactorError("account locked", code="account_locked", http_status=429, retry_after_s=admin_delay_s)

    try:
        with ent_providers.revoke_context(
            enterprise_session=enterprise_session,
            step_up_proof=step_up_proof,
            client_ip=client.client_ip,
        ):
            provider.revoke(account, credential_id, pol)
    except HelperRefused:
        if reservation is not None:
            with st.write.task("signin") as tx:
                _record_admin_delay(tx, delay_key, admin_delay_s)
        raise

    if reservation is not None:
        with st.write.task("signin") as tx:
            _refund_attempt(tx, reservation, clear_key=True)
            _clear_admin_delay(tx, account.id, client)

    with st.write.task("signin") as tx:
        _emit_tx_event(
            tx,
            provider.events.revoke_kind,
            {"type": "user", "id": target_user_id, "name": account.username},
            {"type": principal.type, "id": principal.id, "name": principal.username},
            {
                "provider": provider.id,
                "credential_id": credential_id,
                "ip": client.client_ip,
                "surface": _event_surface(client),
            },
        )
