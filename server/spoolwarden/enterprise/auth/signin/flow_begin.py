"""Sign-in initiation (`begin`, `begin_identify`) and legacy MFA field routing."""
from __future__ import annotations

import re
from typing import Any

from .. import helper_client, password_hash, pending as pending_mod, policy_eval, registry
from ..helper_client import HelperRefused
from ..pending import PendingSignIn
from ..types import AccountRef, AuthenticatorProvider, ClientContext, FactorError, Kind
from . import factor_dispatch as _fd
from . import flow_continue as _fc
from . import lockout as _lockout
from .factor_dispatch import (
    SignInOutcome,
    _dispatch_eval_outcome,
    _emit_tx_event,
    _event_surface,
    _federated_refusal_ref,
    _helper_refusal_reason,
    _is_init_only,
    _pre_proof_reason,
    _proof_refusal,
    _reauth_of,
    _resolve_verified_account,
)
from .lockout import (
    _hold,
    _ip_in_allowlist,
    _record_admin_delay,
    _refund_attempt,
    _reserve_attempt,
)

_TOTP_CODE_RE = re.compile(r"^[0-9]{6}$")


def begin(
    provider_id: str,
    proof_or_init: dict[str, Any],
    client: ClientContext,
    *,
    pkce_challenge: str = "",
    redirect_uri: str = "",
    reauth_aal: int = 0,
) -> SignInOutcome:
    """Start an interactive sign-in with a registered first-factor provider."""
    registry.ensure_builtins_loaded()
    try:
        provider = registry.get(provider_id)
    except KeyError:
        return SignInOutcome(state="REFUSED", error_code="provider_unknown", http_status=400)

    if "first" not in provider.roles:
        return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

    store_unavail = _fd._lost_store_excs()
    perm_denied = _fd._permission_denied_exc()
    constraint_viol = _fd._constraint_violation_exc()
    # starting an SSO sign-in guesses nothing: it has its own per-address bucket (`saml_login`, `oidc_login`) and
    # the database's pending caps, so a flood of starts never uses up the password guessers' bucket of a /64
    rate_bucket = (
        f"{provider.id}_login"
        if provider.kind == Kind.FEDERATED and _is_init_only(provider, proof_or_init)
        else "login"
    )
    try:
        pol = _fd._load_policy()
        retry_after = _lockout._check_ip_rate_limit(client.client_ip, rate_bucket, pol)
        if retry_after > 0:
            _emit_tx_event(
                None,
                provider.events.fail_kind,
                {"type": "hub", "id": str(proof_or_init.get("username") or client.client_ip or "login")},
                {"type": "hub", "id": "", "name": ""},
                {
                    "username": str(proof_or_init.get("username") or ""),
                    "provider": provider.id,
                    "ip": client.client_ip,
                    "surface": _event_surface(client),
                    "reason": "rate_limited",
                },
            )
            return SignInOutcome(
                state="REFUSED",
                error_code="rate_limited",
                http_status=429,
                retry_after_s=retry_after,
            )

        if not provider.applicable(None, pol, client):
            return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

        st = _fd._store()
        if _is_init_only(provider, proof_or_init):
            reauth_min_aal = None
            if int(reauth_aal or 0) > 0 and provider.kind == Kind.FEDERATED:
                reauth_min_aal = 2 if int(reauth_aal) >= 2 else 1
            with st.write.task("signin") as tx:
                pend = pending_mod.create(
                    tx,
                    user_id=None,
                    client=client,
                    pkce_challenge=pkce_challenge,
                    redirect_uri=redirect_uri,
                    reauth_min_aal=reauth_min_aal,
                )
            reauth = _reauth_of(pend, pol)
            from ... import oidc_auth

            try:
                with oidc_auth.reauth_scope(reauth):
                    challenge = provider.begin(pend, None, pol, client)
            except HelperRefused as exc:
                with st.write.task("signin") as tx:
                    pending_mod.take(tx, pend.ref)
                return helper_client.map_refusal_to_outcome(exc)
            except (FactorError, ValueError) as exc:
                code = str(getattr(exc, "code", None) or "bad_request")
                status = int(getattr(exc, "http_status", 400))
                wait_s = int(getattr(exc, "retry_after_s", 0))
                with st.write.task("signin") as tx:
                    pending_mod.take(tx, pend.ref)
                return SignInOutcome(
                    state="REFUSED",
                    error_code=code,
                    http_status=status,
                    retry_after_s=wait_s,
                    error_ref=_federated_refusal_ref(provider, exc),
                )
            return SignInOutcome(
                state="CHALLENGE",
                pending_ref=pend.ref,
                challenge=challenge,
                http_status=200,
            )

        username = str(proof_or_init.get("username") or "").strip()
        account: AccountRef | None = None
        reservation: Any = None
        reserved_for = ""
        admin_delay_s = 0
        delay_key = ""

        with st.write.task("signin") as tx:
            if username and provider.kind != Kind.FEDERATED:
                found = _fd._lookup_account(tx, username=username)
                if found is not None:
                    cand_acct, _sf = found
                    # Never match a helper-verified local provider onto a non-local account, or vice versa.
                    if provider.verifier == "helper" and cand_acct.source != "local":
                        cand_acct = None
                    elif provider.verifier == "kit" and cand_acct.source == "local":
                        cand_acct = None
                    account = cand_acct

            known_reason = _pre_proof_reason(account, username, provider)
            if account is not None and not account.active:
                account = None

            admin_ip_denied = account is not None and account.admin_class and not _ip_in_allowlist(client.client_ip, pol)

            if account is not None or username:
                reserved_for = account.id if account is not None else ""
                allowed, reservation, admin_delay_s, delay_key = _lockout._reserve_attempt(
                    tx,
                    account=account,
                    username=username,
                    client=client,
                    pol=pol,
                )
                if not allowed:
                    password_hash.dummy_verify()
                    _emit_tx_event(
                        tx,
                        provider.events.fail_kind,
                        {"type": "hub", "id": username or (account.username if account else "unknown")},
                        {"type": "hub", "id": "", "name": ""},
                        {
                            "username": username or (account.username if account else ""),
                            "provider": provider.id,
                            "ip": client.client_ip,
                            "surface": _event_surface(client),
                            "reason": "locked",
                        },
                    )
                    if provider.kind == Kind.FEDERATED:
                        return SignInOutcome(
                            state="REFUSED",
                            error_code="account_locked",
                            http_status=429,
                            retry_after_s=admin_delay_s,
                        )
                    return SignInOutcome(
                        state="REFUSED",
                        error_code="invalid_credentials",
                        http_status=401,
                    )

            pend = pending_mod.create(
                tx,
                user_id=account.id if account is not None else None,
                client=client,
                pkce_challenge=pkce_challenge,
                redirect_uri=redirect_uri,
            )

        if admin_ip_denied:
            dummy_fn = getattr(provider, "verify_ip_denied_dummy", None)
            if callable(dummy_fn):
                dummy_fn(pend, proof_or_init, pol, client)
            else:
                password_hash.dummy_verify()
            with st.write.task("signin") as tx:
                _record_admin_delay(tx, delay_key, admin_delay_s)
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

        def _record_begin_fail(reason_str: str) -> None:
            with st.write.task("signin") as ftx:
                _record_admin_delay(ftx, delay_key, admin_delay_s)
                pending_mod.take(ftx, pend.ref)
                _emit_tx_event(
                    ftx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": username or (account.username if account else "unknown")},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": username or (account.username if account else ""),
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": reason_str,
                    },
                )

        try:
            result = provider.verify(pend, account, proof_or_init, pol, client)
        except HelperRefused as exc:
            if exc.never_reached:    # nothing was checked
                with st.write.task("signin") as tx:
                    _refund_attempt(tx, reservation, clear_key=False)
                    pending_mod.take(tx, pend.ref)
                return helper_client.map_refusal_to_outcome(exc)
            _record_begin_fail(known_reason or _helper_refusal_reason(provider, client, exc))
            return _proof_refusal(exc)
        except (FactorError, ValueError) as exc:
            reason = str(getattr(exc, "reason", None) or getattr(exc, "code", None) or "bad_credentials")
            code = str(getattr(exc, "code", None) or "invalid_credentials")
            status = int(getattr(exc, "http_status", 401))
            wait_s = int(getattr(exc, "retry_after_s", 0))
            if known_reason:
                reason, code, status, wait_s = known_reason, "invalid_credentials", 401, 0
            _record_begin_fail(reason)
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
            _record_begin_fail(known_reason or "verify_error")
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
                    {"type": "hub", "id": username or "unknown"},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": username,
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
                    return SignInOutcome(
                        state="REFUSED",
                        error_code="account_locked" if provider.kind == Kind.FEDERATED else "invalid_credentials",
                        http_status=429 if provider.kind == Kind.FEDERATED else 401,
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
                status = 403 if provider.kind == Kind.FEDERATED else 401
                err_code = "admin_ip_denied" if provider.kind == Kind.FEDERATED else "invalid_credentials"
                return SignInOutcome(state="REFUSED", error_code=err_code, http_status=status)

            first_method = (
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
                amr=result.amr,
                phishing_resistant=result.phishing_resistant,
                satisfied=(provider.id,),
                fails=pend.fails,
                created_at=pend.created_at,
                expires_at=pend.expires_at,
            )
            eval_outcome = policy_eval.evaluate(
                account,
                (result,),
                pol,
                client,
                registry.all_providers(),
                second_factor_required_flag=sf_flag,
            )
            non_terminal = _dispatch_eval_outcome(
                tx,
                updated_pend,
                account,
                provider,
                eval_outcome,
                client,
                reservation,
                emit_refusal_event=True,
            )
            if non_terminal is not None:
                return non_terminal

        return _fc.complete(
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
        )
    except store_unavail as exc:
        return _fd._store_refusal(exc)
    except pending_mod.PendingCapFull:
        return SignInOutcome(state="REFUSED", error_code="pending_limit", http_status=429, retry_after_s=60)


def _second_factor_for_field(field: str) -> str:
    """The registered second factor whose one proof field is `field`: a legacy MFA body names fields, not providers,
    so the engine finds the provider by what it asks for (no provider id is written in core)."""
    for prov in registry.all_providers():
        if "second" in prov.roles and tuple(prov.ui.fields) == (field,):
            return prov.id
    raise FactorError("no second factor takes this code", code="factor_not_applicable", http_status=400)


def legacy_mfa_step(code: str, recovery_code: str) -> tuple[str, dict[str, str]]:
    """The provider and proof of a legacy MFA-verify body (`code` and/or `recovery_code`)."""
    code = str(code or "").strip()
    if code and _TOTP_CODE_RE.fullmatch(code):
        return _second_factor_for_field("code"), {"code": code}
    return _second_factor_for_field("recovery_code"), {"recovery_code": code or str(recovery_code or "").strip()}


def begin_identify(proof: dict[str, Any], client: ClientContext) -> SignInOutcome:
    """Start a sign-in that names no provider (a username and a knowledge secret, e.g. /api/auth/login)."""
    registry.ensure_builtins_loaded()
    proof_map = proof if isinstance(proof, dict) else {}
    username = str(proof_map.get("username") or "").strip()
    store_unavail = _fd._lost_store_excs()
    try:
        pol = _fd._load_policy()
        account: AccountRef | None = None
        if username:
            with _fd._store().write.task("signin") as tx:
                found = _fd._lookup_account(tx, username=username)
            account = found[0] if found is not None else None
    except store_unavail as exc:
        return _fd._store_refusal(exc)

    candidates = [p for p in registry.all_providers() if p.kind == Kind.KNOWLEDGE and "first" in p.roles]

    def _pick(acct: AccountRef | None) -> AuthenticatorProvider | None:
        if acct is None:
            order: tuple[str, ...] = ("kit", "helper")
        elif acct.source == "local":
            order = ("helper",)
        else:
            order = ("kit",)
        for verifier in order:
            for prov in candidates:
                if prov.verifier == verifier and prov.applicable(acct, pol, client):
                    return prov
        return None

    chosen = (_pick(account) if account is not None else None) or _pick(None)
    if chosen is None:
        chosen = next((prov for prov in candidates if prov.verifier == "helper"), None)
    if chosen is None:
        return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)
    outcome = begin(chosen.id, proof_map, client)
    if (
        outcome.state == "REFUSED"
        and username
        and chosen.verifier == "helper"
        and any(prov.verifier == "kit" and prov.applicable(None, pol, client) for prov in candidates)
    ):
        from ... import users

        try:
            users.directory_lookup_only(username, pol)
        except Exception:  # noqa: BLE001 - timing filler only
            pass
    return outcome
