"""Single factor-agnostic sign-in, enrolment, revocation, PKCE, and step-up engine."""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import math
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import UUID

from . import helper_client, password_hash, pending as pending_mod, policy_eval, registry
from .helper_client import HelperRefused
from .pending import PendingSignIn
from .policy_eval import EvalOutcome
from .restrictions import RESTRICTION_CHANGE_PASSWORD, RESTRICTION_ENROL_FACTOR
from .types import (
    AccountRef,
    Assurance,
    AuthenticatorProvider,
    Challenge,
    ClientContext,
    CredentialMeta,
    EnrolChallenge,
    FactorError,
    FactorResult,
    Kind,
    Principal,
)

# Uniform security control defaults (Invariant 4 & I9).
DEFAULT_IP_RATE_MAX = 20
DEFAULT_IP_RATE_WINDOW_S = 300
DEFAULT_LOCK_MAX = 5
DEFAULT_LOCK_WINDOW_S = 600
ADMIN_BACKOFF_BASE_S = 2
ADMIN_BACKOFF_CAP_S = 300
ADMIN_ACCOUNT_WINDOW_S = 3 * 3600
ADMIN_ACCOUNT_MAX_FAILS = 64

_CHALLENGE_PROOF_KEYS = frozenset({"callback", "assertion", "response", "code", "proof"})
_ADMIN_PERM_PREFIXES = ("enterprise.", "system.")
_ADMIN_PERM_EXACT = frozenset({"devices.paired"})


@dataclass(frozen=True)
class SignInOutcome:
    """Unified return object for sign-in, PKCE exchange, and step-up verification."""

    state: Literal["CHALLENGE", "NEED", "COMPLETE", "RESTRICTED", "REFUSED"]
    pending_ref: str = ""
    challenge: Challenge | None = None
    options: tuple[dict[str, Any], ...] = ()
    session_token: str = ""
    session: dict[str, Any] | None = None
    principal: Principal | None = None
    restrictions: tuple[str, ...] = ()
    error_code: str = ""
    http_status: int = 200
    retry_after_s: int = 0
    device_marker: str = ""


def _store():
    from .. import store as ent_store

    return ent_store.get("service")


def _store_unavailable_exc():
    from ..store import errors as store_errors

    return store_errors.StoreUnavailable


def _permission_denied_exc():
    from ..store import errors as store_errors

    return store_errors.PermissionDenied


def _load_policy() -> dict[str, Any]:
    from .. import policy as ent_policy

    return ent_policy.load_policy()


def _rate_and_lock_cfg(pol: dict[str, Any]) -> dict[str, Any]:
    """Extract rate-limit and lockout settings from policy without naming any provider section."""
    if not isinstance(pol, dict):
        return {}
    if any(k in pol for k in ("lock_max", "lock_window_s", "ip_rate_max", "ip_rate_window_s")):
        return pol
    for val in pol.values():
        if isinstance(val, dict) and any(
            k in val for k in ("lock_max", "lock_window_s", "ip_rate_max", "ip_rate_window_s")
        ):
            return val
    return {}


def _check_ip_rate_limit(client_ip: str, bucket: str, pol: dict[str, Any]) -> int:
    from .. import sessions as ent_sessions

    cfg = _rate_and_lock_cfg(pol)
    max_hits = int(cfg.get("ip_rate_max", DEFAULT_IP_RATE_MAX) or DEFAULT_IP_RATE_MAX)
    window_s = int(cfg.get("ip_rate_window_s", DEFAULT_IP_RATE_WINDOW_S) or DEFAULT_IP_RATE_WINDOW_S)
    return int(ent_sessions.check_ip_rate_limit(client_ip, bucket, max_hits, window_s) or 0)


def _client_network(ip_str: str) -> str:
    raw = str(ip_str or "").strip()
    if not raw:
        return "unknown"
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return raw
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        else:
            return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(ipaddress.ip_network(f"{addr}/24", strict=False))


def _ip_in_allowlist(client_ip: str, pol: dict[str, Any]) -> bool:
    net_cfg = pol.get("network") if isinstance(pol.get("network"), dict) else {}
    allowlist = net_cfg.get("admin_allowlist") or []
    if not allowlist:
        return True
    try:
        addr = ipaddress.ip_address(str(client_ip or "").strip())
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for entry in allowlist:
        try:
            net = ipaddress.ip_network(str(entry).strip(), strict=False)
        except ValueError:
            continue
        if addr in net:
            return True
    return False


def _admins_local_only_enabled(pol: dict[str, Any]) -> bool:
    if not isinstance(pol, dict):
        return False
    if "admins_local_only" in pol:
        return bool(pol.get("admins_local_only"))
    toggles = pol.get("toggles")
    if isinstance(toggles, dict) and "admins_local_only" in toggles:
        return bool(toggles.get("admins_local_only"))
    return False


def _lock_params(pol: dict[str, Any]) -> tuple[int, int]:
    cfg = _rate_and_lock_cfg(pol)
    lock_max = max(1, int(cfg.get("lock_max", DEFAULT_LOCK_MAX) or DEFAULT_LOCK_MAX))
    lock_window_s = max(1, int(cfg.get("lock_window_s", DEFAULT_LOCK_WINDOW_S) or DEFAULT_LOCK_WINDOW_S))
    return lock_max, lock_window_s


def _admin_delay_seconds(recent: int, lock_max: int) -> int:
    if recent <= lock_max:
        return 0
    exponent = min(16, recent - lock_max - 1)
    return min(ADMIN_BACKOFF_CAP_S, int(ADMIN_BACKOFF_BASE_S * (2 ** exponent)))


def _reserve_attempt(
    tx: Any,
    *,
    account: AccountRef | None,
    username: str,
    client: ClientContext,
    pol: dict[str, Any],
) -> tuple[bool, UUID | None, int, str]:
    """Atomically reserve an authentication attempt slot.

    Returns `(allowed, reservation_uuid, retry_after_s, delay_key)`.
    Non-admin accounts hard-lock at `lock_max`; admin accounts get a growing delay (I9).
    """
    from ..store.repos import lockout as lockout_repo

    lock_max, lock_window_s = _lock_params(pol)
    now = datetime.now(timezone.utc)
    net = client.network or _client_network(client.client_ip)

    if account is not None and account.admin_class:
        delay_key = f"adm_delay:{account.id}:{net}"
        until = lockout_repo.marker_live(tx, delay_key)
        if until is not None and until > now:
            wait_s = max(1, int(math.ceil((until - now).total_seconds())))
            return False, None, wait_s, delay_key
        counter_key = f"adm_net:{account.id}:{net}"
        res = lockout_repo.attempt_reserve(
            tx,
            counter_key,
            ADMIN_ACCOUNT_WINDOW_S,
            ADMIN_ACCOUNT_MAX_FAILS,
        )
        if res.reservation is None:
            return False, None, ADMIN_BACKOFF_CAP_S, delay_key
        return True, res.reservation, _admin_delay_seconds(res.recent, lock_max), delay_key

    key = f"acct:{account.id}" if account is not None else f"name:{(username or '').strip().lower()}"
    res = lockout_repo.attempt_reserve(tx, key, lock_window_s, lock_max)
    if res.reservation is None:
        return False, None, lock_window_s, ""
    return True, res.reservation, 0, ""


def _record_admin_delay(tx: Any, delay_key: str, delay_s: int) -> None:
    if not delay_key or delay_s <= 0:
        return
    from ..store.repos import lockout as lockout_repo

    lockout_repo.marker_set(tx, delay_key, datetime.now(timezone.utc) + timedelta(seconds=delay_s))


def _refund_attempt(tx: Any, reservation: UUID | None, *, clear_key: bool = False) -> None:
    if reservation is None:
        return
    from ..store.repos import lockout as lockout_repo

    lockout_repo.attempt_refund(tx, reservation, clear_key=clear_key)


def _clear_admin_markers(tx: Any, user_id: str) -> None:
    if not user_id:
        return
    from ..store.repos import lockout as lockout_repo

    lockout_repo.marker_delete_prefix(tx, f"adm_delay:{user_id}:")


def _emit_tx_event(
    tx: Any | None,
    kind: str,
    subject: dict[str, str],
    actor: dict[str, str],
    data: dict[str, Any],
) -> None:
    clean_data = {str(k): str(v) for k, v in data.items() if v is not None}
    if tx is not None and hasattr(tx, "event"):
        tx.event(kind, subject, actor, clean_data)
        return
    try:
        from ... import event_sink

        event_sink.emit(kind, subject, clean_data, actor=actor)
    except Exception:  # noqa: BLE001
        pass


def _load_account_ref(tx: Any, user_rec: Any) -> AccountRef:
    from ..store.repos import credentials as cred_repo

    creds = cred_repo.list_meta(tx, user_rec.id, state="active") if user_rec.source == "local" else []
    cred_types = frozenset(c.type for c in creds)
    return AccountRef(
        id=user_rec.id,
        username=user_rec.username,
        display_name=user_rec.display_name,
        email=user_rec.email,
        source=user_rec.source,
        issuer=user_rec.issuer,
        subject=user_rec.subject,
        role_id=user_rec.role_id,
        active=bool(user_rec.active),
        must_change_password=bool(user_rec.must_change_password),
        admin_class=bool(user_rec.admin_class),
        credential_types=cred_types,
    )


def _query_second_factor_required(tx: Any, account: AccountRef) -> bool:
    """Query `auth.second_factor_required(account.id)` in PostgreSQL (zero Python rule copies)."""
    if account.source != "local":
        return False
    from ..store.repos import credentials as cred_repo

    perm_denied = _permission_denied_exc()
    try:
        return bool(cred_repo.second_factor_required(tx, account.id))
    except perm_denied:
        # On service handles lacking direct EXECUTE on auth.second_factor_required,
        # ctx.begin_user still enforces the authoritative enrol_factor restriction at mint.
        return False


def _format_options(provider_ids: tuple[str, ...]) -> tuple[dict[str, Any], ...]:
    opts: list[dict[str, Any]] = []
    for pid in provider_ids:
        try:
            prov = registry.get(pid)
        except KeyError:
            continue
        opts.append(
            {
                "provider_id": prov.id,
                "kind": prov.kind.value,
                "phishing_resistant": bool(prov.phishing_resistant),
                "label_key": prov.ui.label_key,
                "prompt_key": prov.ui.prompt_key,
                "input_kind": prov.ui.input_kind,
                "fields": list(prov.ui.fields),
            }
        )
    return tuple(opts)


def _is_init_only(provider: AuthenticatorProvider, proof_or_init: dict[str, Any]) -> bool:
    if not isinstance(proof_or_init, dict) or not proof_or_init:
        return True
    if proof_or_init.get("init_only"):
        return True
    if provider.ui.input_kind in ("redirect", "webauthn"):
        if not any(k in proof_or_init for k in _CHALLENGE_PROOF_KEYS):
            return True
    if provider.ui.fields:
        if not any(f in proof_or_init for f in provider.ui.fields) and "proof" not in proof_or_init:
            return True
    return False


def _resolve_verified_account(
    tx: Any,
    provider: AuthenticatorProvider,
    result: FactorResult,
    proof: dict[str, Any],
    existing: AccountRef | None,
) -> AccountRef | None:
    from ..store.repos import users as users_repo

    if provider.kind == Kind.FEDERATED or (
        provider.verifier == "kit" and result.external_issuer and result.external_subject
    ):
        source = provider.id
        username = str(proof.get("username") or result.external_subject or "").strip()
        display_name = str(proof.get("display_name") or username)
        email = str(proof.get("email") or "")
        upserted = users_repo.upsert_federated(
            tx,
            source=source,
            issuer=result.external_issuer,
            subject=result.external_subject,
            username=username,
            display_name=display_name,
            email=email,
            groups=result.groups,
        )
        rec = users_repo.get_by_id(tx, upserted.user_id)
        return _load_account_ref(tx, rec) if rec is not None else None

    if result.account_id:
        rec = users_repo.get_by_id(tx, result.account_id)
        if rec is not None:
            return _load_account_ref(tx, rec)
    return existing


def _effective_permissions(role_id: str) -> dict[str, int]:
    from .. import rbac

    return dict(rbac.effective_permissions(role_id))


def _session_dict_from_user_row(row: Any) -> dict[str, Any]:
    restrictions = list(row.restrictions or ())
    return {
        "id": row.session_id,
        "user_id": row.user_id,
        "username": row.username,
        "source": row.source,
        "role": row.role_id,
        "role_admin_class": bool(row.role_admin_class),
        "kind": row.kind,
        "client_type": row.client_type,
        "auth_method": row.auth_method,
        "amr": list(row.amr or ()),
        "aal": int(row.aal),
        "phishing_resistant": bool(row.phishing_resistant),
        "auth_time": row.auth_time.timestamp(),
        "restrictions": restrictions,
        "must_change_password": RESTRICTION_CHANGE_PASSWORD in restrictions,
        "mfa_enroll_required": RESTRICTION_ENROL_FACTOR in restrictions,
        "mfa_enrolled": bool(row.has_second_factor),
        "mfa_satisfied": int(row.aal) >= 2,
        "sealed": bool(row.sealed),
        "expires_at": row.expires_at.timestamp(),
        "abs_expires_at": row.abs_expires_at.timestamp(),
        "policy_version": int(row.policy_version),
    }


def _reconstruct_prior_results(pend: PendingSignIn) -> list[FactorResult]:
    out: list[FactorResult] = []
    for pid in pend.satisfied:
        try:
            prov = registry.get(pid)
            kind = prov.kind
            verifier = prov.verifier
        except KeyError:
            kind = Kind.KNOWLEDGE
            verifier = "helper"
        out.append(
            FactorResult(
                provider_id=pid,
                kind=kind,
                amr=pend.amr,
                phishing_resistant=pend.phishing_resistant,
                verified_by=verifier,
                auth_time=pend.created_at,
                account_id=pend.user_id,
            )
        )
    return out


def begin(
    provider_id: str,
    proof_or_init: dict[str, Any],
    client: ClientContext,
    *,
    pkce_challenge: str = "",
    redirect_uri: str = "",
) -> SignInOutcome:
    """Start an interactive sign-in with a registered first-factor provider."""
    registry.ensure_builtins_loaded()
    try:
        provider = registry.get(provider_id)
    except KeyError:
        return SignInOutcome(state="REFUSED", error_code="provider_unknown", http_status=400)

    if "first" not in provider.roles:
        return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

    store_unavail = _store_unavailable_exc()
    try:
        pol = _load_policy()
        retry_after = _check_ip_rate_limit(client.client_ip, "login", pol)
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
                    "surface": client.surface,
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

        st = _store()
        if _is_init_only(provider, proof_or_init):
            with st.write.task("signin") as tx:
                pend = pending_mod.create(
                    tx,
                    user_id=None,
                    client=client,
                    pkce_challenge=pkce_challenge,
                    redirect_uri=redirect_uri,
                )
            challenge = provider.begin(pend, None, pol, client)
            return SignInOutcome(
                state="CHALLENGE",
                pending_ref=pend.ref,
                challenge=challenge,
                http_status=200,
            )

        username = str(proof_or_init.get("username") or "").strip()
        account: AccountRef | None = None
        reservation: UUID | None = None
        admin_delay_s = 0
        delay_key = ""

        from ..store.repos import users as users_repo

        with st.write.task("signin") as tx:
            if username and provider.kind != Kind.FEDERATED:
                rec = users_repo.get_by_username(tx, username)
                if rec is not None:
                    # Ruling 1: never land a helper-verified local provider on a non-local account.
                    if provider.verifier == "helper" and rec.source != "local":
                        rec = None
                    elif provider.verifier == "kit" and rec.source == "local":
                        rec = None
                if rec is not None:
                    account = _load_account_ref(tx, rec)

            if account is not None and not account.active:
                password_hash.dummy_verify()
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": username or account.username},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": username or account.username,
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": client.surface,
                        "reason": "account_disabled",
                    },
                )
                return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)

            if (
                account is not None
                and _admins_local_only_enabled(pol)
                and account.source != "local"
                and account.admin_class
            ):
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": account.username},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": account.username,
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": client.surface,
                        "reason": "admins_local_only",
                    },
                )
                return SignInOutcome(state="REFUSED", error_code="admins_local_only", http_status=403)

            if account is not None and account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
                password_hash.dummy_verify()
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": account.username},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": account.username,
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": client.surface,
                        "reason": "admin_ip_denied",
                    },
                )
                return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)

            if provider.kind != Kind.FEDERATED:
                allowed, reservation, admin_delay_s, delay_key = _reserve_attempt(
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
                            "surface": client.surface,
                            "reason": "locked",
                        },
                    )
                    return SignInOutcome(
                        state="REFUSED",
                        error_code="invalid_credentials",
                        http_status=401,
                    )

                if username and account is None and provider.verifier == "helper":
                    # Enumeration resistance: identical timing and response for unknown accounts.
                    password_hash.dummy_verify()
                    _emit_tx_event(
                        tx,
                        provider.events.fail_kind,
                        {"type": "hub", "id": username or "unknown"},
                        {"type": "hub", "id": "", "name": ""},
                        {
                            "username": username,
                            "provider": provider.id,
                            "ip": client.client_ip,
                            "surface": client.surface,
                            "reason": "not_found",
                        },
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

        try:
            result = provider.verify(pend, account, proof_or_init, pol, client)
        except HelperRefused as exc:
            with st.write.task("signin") as tx:
                _record_admin_delay(tx, delay_key, admin_delay_s)
                pending_mod.take(tx, pend.ref)
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": username or (account.username if account else "unknown")},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": username or (account.username if account else ""),
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": client.surface,
                        "reason": exc.code or "bad_credentials",
                    },
                )
            return helper_client.map_refusal_to_outcome(exc)
        except (FactorError, ValueError) as exc:
            reason = str(getattr(exc, "reason", None) or getattr(exc, "code", None) or "bad_credentials")
            code = str(getattr(exc, "code", None) or "invalid_credentials")
            status = int(getattr(exc, "http_status", 401))
            wait_s = int(getattr(exc, "retry_after_s", 0))
            with st.write.task("signin") as tx:
                _record_admin_delay(tx, delay_key, admin_delay_s)
                pending_mod.take(tx, pend.ref)
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": username or (account.username if account else "unknown")},
                    {"type": "hub", "id": "", "name": ""},
                    {
                        "username": username or (account.username if account else ""),
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": client.surface,
                        "reason": reason,
                    },
                )
            return SignInOutcome(
                state="REFUSED",
                error_code=code,
                http_status=status,
                retry_after_s=wait_s,
            )

        with st.write.task("signin") as tx:
            _refund_attempt(tx, reservation, clear_key=False)
            resolved = _resolve_verified_account(tx, provider, result, proof_or_init, account)
            if resolved is None:
                pending_mod.take(tx, pend.ref)
                return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)
            account = resolved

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
                        "surface": client.surface,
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
            sf_flag = _query_second_factor_required(tx, account)
            eval_outcome = policy_eval.evaluate(
                account,
                (result,),
                pol,
                client,
                registry.all_providers(),
                second_factor_required_flag=sf_flag,
            )

            if eval_outcome.state == "REFUSED":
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
                        "surface": client.surface,
                        "reason": eval_outcome.refusal_code or "refused",
                    },
                )
                refusal_status = 403 if eval_outcome.refusal_code == "admins_local_only" else 401
                return SignInOutcome(
                    state="REFUSED",
                    error_code=eval_outcome.refusal_code or "invalid_credentials",
                    http_status=refusal_status,
                )

            if eval_outcome.state == "NEED":
                return SignInOutcome(
                    state="NEED",
                    pending_ref=updated_pend.ref,
                    options=_format_options(eval_outcome.needed_providers),
                    http_status=200,
                )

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
        )
    except store_unavail:
        return SignInOutcome(state="REFUSED", error_code="ent_db_unavailable", http_status=503)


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

    store_unavail = _store_unavailable_exc()
    try:
        pol = _load_policy()
        retry_after = _check_ip_rate_limit(client.client_ip, "factor_verify", pol)
        if retry_after > 0:
            return SignInOutcome(
                state="REFUSED",
                error_code="rate_limited",
                http_status=429,
                retry_after_s=retry_after,
            )

        st = _store()
        from ..store.repos import users as users_repo

        account: AccountRef | None = None
        reservation: UUID | None = None
        admin_delay_s = 0
        delay_key = ""

        with st.write.task("signin") as tx:
            pend = pending_mod.get(tx, pending_ref)
            if pend is None:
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

            if pend.user_id:
                rec = users_repo.get_by_id(tx, pend.user_id)
                if rec is None:
                    pending_mod.take(tx, pend.ref)
                    return SignInOutcome(state="REFUSED", error_code="invalid_pending_ref", http_status=401)
                account = _load_account_ref(tx, rec)
                if not account.active:
                    pending_mod.take(tx, pend.ref)
                    return SignInOutcome(state="REFUSED", error_code="account_disabled", http_status=401)
                if _admins_local_only_enabled(pol) and account.source != "local" and account.admin_class:
                    pending_mod.take(tx, pend.ref)
                    return SignInOutcome(state="REFUSED", error_code="admins_local_only", http_status=403)
                if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
                    pending_mod.take(tx, pend.ref)
                    return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)

            if not provider.applicable(account, pol, client):
                return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

            if isinstance(proof, dict) and proof.get("init_only"):
                challenge = provider.begin(pend, account, pol, client)
                return SignInOutcome(
                    state="CHALLENGE",
                    pending_ref=pend.ref,
                    challenge=challenge,
                    http_status=200,
                )

            if account is not None:
                allowed, reservation, admin_delay_s, delay_key = _reserve_attempt(
                    tx,
                    account=account,
                    username=account.username,
                    client=client,
                    pol=pol,
                )
                if not allowed:
                    _emit_tx_event(
                        tx,
                        provider.events.fail_kind,
                        {"type": "hub", "id": account.username},
                        {"type": "hub", "id": "", "name": ""},
                        {
                            "username": account.username,
                            "provider": provider.id,
                            "ip": client.client_ip,
                            "surface": client.surface,
                            "reason": "locked",
                        },
                    )
                    return SignInOutcome(
                        state="REFUSED",
                        error_code="account_locked",
                        http_status=429,
                        retry_after_s=admin_delay_s,
                    )

        try:
            result = provider.verify(pend, account, proof, pol, client)
        except HelperRefused as exc:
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
                        "surface": client.surface,
                        "reason": exc.code or "bad_code",
                    },
                )
            return helper_client.map_refusal_to_outcome(exc)
        except (FactorError, ValueError) as exc:
            reason = str(getattr(exc, "reason", None) or getattr(exc, "code", None) or "bad_code")
            code = str(getattr(exc, "code", None) or "invalid_credentials")
            status = int(getattr(exc, "http_status", 401))
            wait_s = int(getattr(exc, "retry_after_s", 0))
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
                        "surface": client.surface,
                        "reason": reason,
                    },
                )
            return SignInOutcome(
                state="REFUSED",
                error_code=code,
                http_status=status,
                retry_after_s=wait_s,
            )

        with st.write.task("signin") as tx:
            _refund_attempt(tx, reservation, clear_key=False)
            resolved = _resolve_verified_account(tx, provider, result, proof, account)
            if resolved is None:
                pending_mod.take(tx, pend.ref)
                return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)
            account = resolved

            if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
                pending_mod.take(tx, pend.ref)
                return SignInOutcome(
                    state="REFUSED",
                    error_code="admin_ip_denied" if provider.kind == Kind.FEDERATED else "invalid_credentials",
                    http_status=403 if provider.kind == Kind.FEDERATED else 401,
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
            sf_flag = _query_second_factor_required(tx, account)
            eval_outcome = policy_eval.evaluate(
                account,
                all_results,
                pol,
                client,
                registry.all_providers(),
                second_factor_required_flag=sf_flag,
            )

            if eval_outcome.state == "REFUSED":
                pending_mod.take(tx, pend.ref)
                refusal_status = 403 if eval_outcome.refusal_code == "admins_local_only" else 401
                return SignInOutcome(
                    state="REFUSED",
                    error_code=eval_outcome.refusal_code or "invalid_credentials",
                    http_status=refusal_status,
                )

            if eval_outcome.state == "NEED":
                return SignInOutcome(
                    state="NEED",
                    pending_ref=updated_pend.ref,
                    options=_format_options(eval_outcome.needed_providers),
                    http_status=200,
                )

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
        )
    except store_unavail:
        return SignInOutcome(state="REFUSED", error_code="ent_db_unavailable", http_status=503)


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
) -> SignInOutcome:
    """Finalize sign-in: single-use pending consume and sole Python call to `sessions._mint_session`."""
    if outcome.state not in ("COMPLETE", "RESTRICTED") or outcome.assurance is None:
        return SignInOutcome(
            state="REFUSED",
            error_code=outcome.refusal_code or "invalid_credentials",
            http_status=403 if outcome.refusal_code == "admins_local_only" else 401,
        )

    store_unavail = _store_unavailable_exc()
    try:
        st = _store()
        with st.write.task("signin") as tx:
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
        from .. import sessions as ent_sessions

        try:
            raw_token, session_dict = ent_sessions._mint_session(
                account=account,
                kind=client.kind,
                client_type=client.client_type,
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
            return helper_client.map_refusal_to_outcome(exc)

        session_restrictions = tuple(session_dict.get("restrictions") or ())
        final_restrictions = tuple(dict.fromkeys([*outcome.restrictions, *session_restrictions]))
        final_state: Literal["COMPLETE", "RESTRICTED"] = (
            "RESTRICTED" if final_restrictions else "COMPLETE"
        )

        perms = _effective_permissions(account.role_id)
        principal = Principal.from_session(session_dict, perms)

        from ..store.repos import users as users_repo

        with st.write.task("signin") as tx:
            _clear_admin_markers(tx, account.id)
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
                    "aal": str(outcome.assurance.aal),
                    "ip": client.client_ip,
                    "surface": client.surface,
                },
            )

        return SignInOutcome(
            state=final_state,
            session_token=raw_token,
            session=session_dict,
            principal=principal,
            restrictions=final_restrictions,
            http_status=200,
            device_marker=client.device_marker,
        )
    except store_unavail:
        return SignInOutcome(state="REFUSED", error_code="ent_db_unavailable", http_status=503)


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

    store_unavail = _store_unavailable_exc()
    try:
        pol = _load_policy()
        retry_after = _check_ip_rate_limit(client.client_ip, "pkce_exchange", pol)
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
        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).digest()

        st = _store()
        from ..store.repos import sessions as sessions_repo

        with st.write.task("signin") as tx:
            ex = sessions_repo.pkce_exchange_federated(
                tx,
                code_hash=code_hash,
                verifier_s256=verifier_s256,
                redirect_uri=redirect_uri,
                token_hash=token_hash,
                client_ip=client.client_ip or None,
                user_agent=client.user_agent,
            )

        if ex.status == "invalid":
            with st.write.task("signin") as tx:
                _emit_tx_event(
                    tx,
                    "auth.login_failed",
                    {"type": "hub", "id": "pkce"},
                    {"type": "hub", "id": "", "name": ""},
                    {"ip": client.client_ip, "surface": client.surface, "reason": "invalid_code"},
                )
            return SignInOutcome(state="REFUSED", error_code="invalid_code", http_status=401)

        if ex.status == "helper_required":
            payload: dict[str, Any] = {
                "code": code.strip(),
                "code_verifier": code_verifier,
                "client_ip": client.client_ip,
                "user_agent": client.user_agent,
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
            session_dict = _session_dict_from_user_row(user_row)
            perms = _effective_permissions(user_row.role_id)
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
                        "surface": client.surface,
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
                    "surface": client.surface,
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
    except store_unavail:
        return SignInOutcome(state="REFUSED", error_code="ent_db_unavailable", http_status=503)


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

    pol = _load_policy()
    st = _store()
    from ..store.repos import users as users_repo

    with st.read.task("signin") as tx:
        rec = users_repo.get_by_id(tx, principal.id)
        if rec is None or not rec.active or rec.source != "local":
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        account = _load_account_ref(tx, rec)

    if not provider.applicable(account, pol, client):
        raise FactorError(
            "provider is not applicable to this account or client",
            code="factor_not_applicable",
            http_status=400,
        )

    ctx = {
        "principal": principal,
        "client": client,
        "req": dict(req or {}),
        "session_id": principal.session_id,
        "enterprise_session": str((req or {}).get("enterprise_session") or ""),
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

    pol = _load_policy()
    st = _store()
    from ..store.repos import sessions as sessions_repo, users as users_repo

    with st.read.task("signin") as tx:
        rec = users_repo.get_by_id(tx, principal.id)
        if rec is None or not rec.active or rec.source != "local":
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        account = _load_account_ref(tx, rec)

    if not provider.applicable(account, pol, client):
        raise FactorError(
            "provider is not applicable to this account or client",
            code="factor_not_applicable",
            http_status=400,
        )

    ctx = {
        "principal": principal,
        "client": client,
        "session_id": principal.session_id,
        "enterprise_session": str((proof or {}).get("enterprise_session") or ""),
    }
    meta = provider.enrol_finish(account, ctx, proof, pol)

    with st.write.task("maintenance") as tx:
        if provider.verifier != "helper":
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
                "surface": client.surface,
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
    del proof
    registry.ensure_builtins_loaded()
    is_self = principal.type == "user" and principal.id == target_user_id
    is_user_admin = int(principal.permissions.get("enterprise.users", 0)) >= 2
    if not is_self and not is_user_admin:
        raise FactorError("forbidden", code="forbidden", http_status=403)

    pol = _load_policy()
    st = _store()
    from ..store.repos import credentials as cred_repo, sessions as sessions_repo, users as users_repo

    with st.read.task("signin") as tx:
        rec = users_repo.get_by_id(tx, target_user_id)
        if rec is None:
            raise FactorError("account not found", code="not_found", http_status=404)
        creds = cred_repo.list_meta(tx, target_user_id, state="active")
        target_cred = next((c for c in creds if c.id == credential_id), None)
        if target_cred is None:
            raise FactorError("credential not found", code="not_found", http_status=404)
        account = _load_account_ref(tx, rec)
        sf_required = _query_second_factor_required(tx, account)

    providers = registry.all_providers()
    provider = next((p for p in providers if p.credential_type == target_cred.type), None)
    if provider is None:
        raise FactorError("unknown credential provider", code="provider_unknown", http_status=400)

    if is_self and "second" in provider.roles and sf_required:
        second_types = {
            p.credential_type
            for p in providers
            if "second" in p.roles and p.credential_type is not None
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

    provider.revoke(account, credential_id, pol)

    with st.write.task("maintenance") as tx:
        keep_sid = principal.session_id if is_self else None
        sessions_repo.revoke_user(tx, target_user_id, except_session_id=keep_sid)
        _emit_tx_event(
            tx,
            provider.events.revoke_kind,
            {"type": "user", "id": target_user_id, "name": account.username},
            {"type": principal.type, "id": principal.id, "name": principal.username},
            {
                "provider": provider.id,
                "credential_id": credential_id,
                "ip": client.client_ip,
                "surface": client.surface,
            },
        )


def step_up_begin(
    principal: Principal,
    provider_id: str,
    client: ClientContext,
) -> Challenge:
    """Start a step-up authentication challenge for an existing user session."""
    registry.ensure_builtins_loaded()
    if principal.type != "user" or not principal.session_id:
        raise FactorError("user session required for step-up", code="forbidden", http_status=403)
    try:
        provider = registry.get(provider_id)
    except KeyError:
        raise FactorError(
            f"unknown provider: {provider_id}",
            code="provider_unknown",
            http_status=400,
        ) from None

    pol = _load_policy()
    st = _store()
    from ..store.repos import users as users_repo

    with st.write.task("signin") as tx:
        rec = users_repo.get_by_id(tx, principal.id)
        if rec is None or not rec.active:
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        account = _load_account_ref(tx, rec)
        if not provider.applicable(account, pol, client):
            raise FactorError("provider not applicable", code="factor_not_applicable", http_status=400)
        if provider.credential_type is not None and provider.credential_type not in account.credential_types:
            raise FactorError("factor not enrolled", code="factor_not_applicable", http_status=400)
        pend = pending_mod.create(
            tx,
            user_id=account.id,
            client=client,
            first_method=principal.auth_method or "local",
            amr=principal.assurance.amr,
            phishing_resistant=principal.assurance.phishing_resistant,
        )
    return provider.begin(pend, account, pol, client)


def step_up_verify(
    principal: Principal,
    provider_id: str,
    proof: dict[str, Any],
    client: ClientContext,
) -> SignInOutcome:
    """Verify a step-up factor proof and raise session assurance upward."""
    registry.ensure_builtins_loaded()
    if principal.type != "user" or not principal.session_id:
        return SignInOutcome(state="REFUSED", error_code="forbidden", http_status=403)
    try:
        provider = registry.get(provider_id)
    except KeyError:
        return SignInOutcome(state="REFUSED", error_code="provider_unknown", http_status=400)

    store_unavail = _store_unavailable_exc()
    try:
        pol = _load_policy()
        retry_after = _check_ip_rate_limit(client.client_ip, "step_up", pol)
        if retry_after > 0:
            return SignInOutcome(
                state="REFUSED",
                error_code="rate_limited",
                http_status=429,
                retry_after_s=retry_after,
            )

        st = _store()
        from ..store.repos import users as users_repo

        with st.write.task("signin") as tx:
            rec = users_repo.get_by_id(tx, principal.id)
            if rec is None or not rec.active:
                return SignInOutcome(state="REFUSED", error_code="account_disabled", http_status=401)
            account = _load_account_ref(tx, rec)
            if not provider.applicable(account, pol, client):
                return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)
            allowed, reservation, admin_delay_s, delay_key = _reserve_attempt(
                tx,
                account=account,
                username=account.username,
                client=client,
                pol=pol,
            )
            if not allowed:
                return SignInOutcome(
                    state="REFUSED",
                    error_code="account_locked",
                    http_status=429,
                    retry_after_s=admin_delay_s,
                )

        if provider.verifier == "helper":
            clean_proof = {k: v for k, v in (proof or {}).items() if k != "enterprise_session"}
            try:
                reply = helper_client.call(
                    "enterprise_factor_step_up",
                    {
                        "provider": provider.id,
                        "proof": clean_proof,
                        "client_ip": client.client_ip,
                    },
                    client=client.client_ip,
                    enterprise_session=str((proof or {}).get("enterprise_session") or ""),
                )
            except HelperRefused as exc:
                with st.write.task("signin") as tx:
                    _record_admin_delay(tx, delay_key, admin_delay_s)
                    _emit_tx_event(
                        tx,
                        provider.events.fail_kind,
                        {"type": "hub", "id": account.username},
                        {"type": "user", "id": principal.id, "name": principal.username},
                        {
                            "username": account.username,
                            "provider": provider.id,
                            "ip": client.client_ip,
                            "surface": client.surface,
                            "reason": exc.code or "step_up_failed",
                        },
                    )
                return helper_client.map_refusal_to_outcome(exc)

            new_amr = tuple(str(x) for x in (reply.get("amr") or principal.assurance.amr))
            raw_aal = max(int(principal.assurance.aal), int(reply.get("aal") or 2))
            new_aal: Literal[1, 2, 3] = 3 if raw_aal >= 3 else (2 if raw_aal == 2 else 1)
            new_phr = bool(principal.assurance.phishing_resistant or reply.get("phishing_resistant"))
            raw_at = reply.get("auth_time")
            new_auth_time = (
                datetime.fromtimestamp(float(raw_at), tz=timezone.utc)
                if isinstance(raw_at, (int, float))
                else datetime.now(timezone.utc)
            )
            new_sealed = bool(reply.get("sealed", principal.sealed))
        else:
            now = datetime.now(timezone.utc)
            transient_ref, transient_hash = pending_mod.new_ref()
            transient = PendingSignIn(
                ref=transient_ref,
                ref_hash=transient_hash,
                user_id=account.id,
                client_kind=client.kind,
                client_type=client.client_type,
                client_ip=client.client_ip,
                network=client.network,
                pkce_challenge="",
                redirect_uri="",
                first_method=principal.auth_method or "local",
                amr=principal.assurance.amr,
                phishing_resistant=principal.assurance.phishing_resistant,
                satisfied=(),
                fails=0,
                created_at=now,
                expires_at=now + timedelta(seconds=pending_mod.DEFAULT_PENDING_TTL_S),
            )
            try:
                result = provider.verify(transient, account, proof, pol, client)
            except (FactorError, ValueError) as exc:
                with st.write.task("signin") as tx:
                    _record_admin_delay(tx, delay_key, admin_delay_s)
                    _emit_tx_event(
                        tx,
                        provider.events.fail_kind,
                        {"type": "hub", "id": account.username},
                        {"type": "user", "id": principal.id, "name": principal.username},
                        {
                            "username": account.username,
                            "provider": provider.id,
                            "ip": client.client_ip,
                            "surface": client.surface,
                            "reason": str(getattr(exc, "reason", None) or "step_up_failed"),
                        },
                    )
                return SignInOutcome(
                    state="REFUSED",
                    error_code=str(getattr(exc, "code", None) or "invalid_credentials"),
                    http_status=int(getattr(exc, "http_status", 401)),
                )
            new_amr = tuple(dict.fromkeys([*principal.assurance.amr, *result.amr]))
            raised_aal = 2 if ("second" in provider.roles or result.phishing_resistant) else 1
            raw_aal = max(int(principal.assurance.aal), raised_aal)
            new_aal = 3 if raw_aal >= 3 else (2 if raw_aal == 2 else 1)
            new_phr = bool(principal.assurance.phishing_resistant or result.phishing_resistant)
            new_auth_time = result.auth_time or datetime.now(timezone.utc)
            new_sealed = principal.sealed

        updated = Principal(
            type=principal.type,
            id=principal.id,
            username=principal.username,
            role_id=principal.role_id,
            admin_class=principal.admin_class,
            assurance=Assurance(
                amr=new_amr,
                aal=new_aal,
                phishing_resistant=new_phr,
                auth_time=new_auth_time,
                idp_acr=principal.assurance.idp_acr,
                idp_amr=principal.assurance.idp_amr,
            ),
            session_id=principal.session_id,
            source=principal.source,
            auth_method=principal.auth_method,
            restrictions=principal.restrictions,
            sealed=new_sealed,
            permissions=dict(principal.permissions),
        )

        with st.write.task("signin") as tx:
            _refund_attempt(tx, reservation, clear_key=True)
            _clear_admin_markers(tx, account.id)
            _emit_tx_event(
                tx,
                "auth.step_up",
                {"type": "user", "id": principal.id, "name": principal.username},
                {"type": "user", "id": principal.id, "name": principal.username},
                {
                    "provider": provider.id,
                    "aal": str(new_aal),
                    "amr": " ".join(new_amr),
                    "ip": client.client_ip,
                    "surface": client.surface,
                },
            )

        return SignInOutcome(state="COMPLETE", principal=updated, http_status=200)
    except store_unavail:
        return SignInOutcome(state="REFUSED", error_code="ent_db_unavailable", http_status=503)


def step_up_requirement(
    fn_key: str,
    level: int,
    principal: Principal,
    policy: dict[str, Any],
) -> dict[str, Any] | None:
    """Return a 403 `step_up_required` challenge dict if `principal` lacks required AAL or freshness, else None."""
    if principal.type != "user" or principal.source != "local":
        return None
    if not isinstance(policy, dict):
        return None

    required_aal = 1
    max_age_s = 0

    step_up_cfg = policy.get("step_up") if isinstance(policy.get("step_up"), dict) else {}
    level_label = "RW" if int(level) >= 2 else ("RO" if int(level) == 1 else "NA")
    override = step_up_cfg.get(f"{fn_key}:{level_label}") or step_up_cfg.get(fn_key)
    if isinstance(override, dict):
        min_lvl = int(override.get("min_level", 0) or 0)
        if int(level) >= min_lvl:
            required_aal = max(required_aal, int(override.get("aal", 1) or 1))
            max_age_s = max(max_age_s, int(override.get("max_age_s", 0) or 0))

    sessions_cfg = policy.get("sessions") if isinstance(policy.get("sessions"), dict) else {}
    is_admin_fn = (
        fn_key in _ADMIN_PERM_EXACT or fn_key.startswith(_ADMIN_PERM_PREFIXES)
    ) and int(level) >= 2
    if is_admin_fn:
        admin_min = int(
            policy.get("admin_min_aal")
            or sessions_cfg.get("admin_min_aal")
            or step_up_cfg.get("admin_min_aal")
            or 1
        )
        admin_max_age = int(
            policy.get("admin_step_up_max_age_s")
            or step_up_cfg.get("admin_max_age_s")
            or 0
        )
        required_aal = max(required_aal, admin_min)
        max_age_s = max(max_age_s, admin_max_age)
    elif int(level) >= 2:
        mgr_min = int(
            policy.get("manager_min_aal")
            or sessions_cfg.get("manager_min_aal")
            or step_up_cfg.get("manager_min_aal")
            or 1
        )
        mgr_max_age = int(
            policy.get("manager_step_up_max_age_s")
            or step_up_cfg.get("manager_max_age_s")
            or 0
        )
        required_aal = max(required_aal, mgr_min)
        max_age_s = max(max_age_s, mgr_max_age)

    if required_aal <= 1 and max_age_s <= 0:
        return None

    now = datetime.now(timezone.utc)
    auth_time = principal.assurance.auth_time
    if auth_time.tzinfo is None:
        auth_time = auth_time.replace(tzinfo=timezone.utc)
    aal_ok = int(principal.assurance.aal) >= required_aal
    age_ok = max_age_s <= 0 or (now - auth_time).total_seconds() <= max_age_s
    if aal_ok and age_ok:
        return None

    registry.ensure_builtins_loaded()
    option_ids = tuple(
        p.id for p in registry.all_providers() if "second" in p.roles
    )
    return {
        "error": "step_up_required",
        "required_aal": int(required_aal),
        "max_age_s": int(max_age_s),
        "pending_ref": "",
        "options": list(_format_options(option_ids)),
    }
