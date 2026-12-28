"""Shared sign-in types, store/account/event helpers, and declarative state-transition dispatch."""
from __future__ import annotations

import logging
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Literal

from .. import helper_client, pending as pending_mod, registry
from ..helper_client import HelperRefused
from ..pending import PendingSignIn
from ..policy_eval import EvalOutcome
from ..restrictions import RESTRICTION_CHANGE_PASSWORD, RESTRICTION_ENROL_FACTOR
from ..types import (
    AccountRef,
    AuthenticatorProvider,
    Challenge,
    ClientContext,
    CredentialMeta,
    FactorResult,
    Kind,
)

log = logging.getLogger(__name__)

_CHALLENGE_PROOF_KEYS = frozenset({"callback", "assertion", "response", "code", "proof"})
_REDIRECT_PROOF_KEYS = _CHALLENGE_PROOF_KEYS | {"SAMLResponse", "saml_response"}

_STORE_STATE_LOCK = threading.Lock()
_STORE_STATE = {"down": False}  # this process's last finding: one db_state event per change, never per request


@dataclass(frozen=True)
class SignInOutcome:
    """Unified return object for sign-in, PKCE exchange, and step-up verification."""

    state: Literal["CHALLENGE", "NEED", "COMPLETE", "RESTRICTED", "REFUSED"]
    pending_ref: str = ""
    challenge: Challenge | None = None
    options: tuple[dict[str, Any], ...] = ()
    session_token: str = ""
    session: dict[str, Any] | None = None
    principal: Any = None
    restrictions: tuple[str, ...] = ()
    error_code: str = ""
    http_status: int = 200
    retry_after_s: int = 0
    device_marker: str = ""
    error_ref: str = ""  # a refused federated step: the log line with the provider's detail carries this reference
    datastore_refusal: dict[str, str] | None = None  # public reason and recovery fields from the helper
    busy_reason: str = ""  # why a busy database refused (errors.BUSY_REASONS): answered as busy, not as down
    rights_refused: bool = False  # the database answers and a rights check refused: answered as that, not as down
    unanswered: bool = False  # the database gave no answer: the refusal may name its start


def _federated_refusal_ref(provider: Any, exc: BaseException) -> str:
    """Log a federated provider's refusal detail (the identity provider's or the policy's words) under a fresh
    reference and return it; the caller's answer carries only the reference and a fixed message."""
    if getattr(provider, "kind", None) != Kind.FEDERATED:
        return ""
    ref = secrets.token_hex(6)
    log.warning("%s sign-in refused (ref %s): %s", str(provider.id).upper(), ref, exc)
    return ref


def _store():
    from ... import store as ent_store

    return ent_store.get("service")


def _store_unavailable_exc():
    from ...store import errors as store_errors

    return store_errors.StoreUnavailable


def _lost_store_excs() -> tuple[type[BaseException], ...]:
    """What a sign-in step answers as a 503, never as a wrong try: the store is down or busy, or the transaction
    lost to another one."""
    from ...store import errors as store_errors

    return _store_unavailable_exc(), store_errors.TransactionConflict


def _store_refusal(exc: BaseException) -> SignInOutcome:
    """The 503 answer to a sign-in the store could not serve; a busy store's reason goes with it."""
    from .... import database_ask
    from ...store import errors as store_errors

    return SignInOutcome(state="REFUSED", error_code="ent_db_unavailable", http_status=503,
                         busy_reason=store_errors.busy_reason(exc) or "",
                         rights_refused=store_errors.rights_refused(exc),
                         unanswered=database_ask.unanswered(exc))


def _permission_denied_exc():
    from ...store import errors as store_errors

    return store_errors.PermissionDenied


def _constraint_violation_exc():
    from ...store import errors as store_errors

    return getattr(store_errors, "ConstraintViolation", ValueError)


def _load_policy() -> dict[str, Any]:
    from ... import policy as ent_policy

    return ent_policy.load_policy()


def _effective_permissions(role_id: str) -> dict[str, int]:
    from ... import rbac

    return dict(rbac.effective_permissions(role_id))


def _spool_store_state(down: bool, reason: str) -> None:
    """Write this process's `enterprise.db_state` change (unreachable or reachable) to its audit spool; it drains
    into the store when the store answers. Never raises: the refusal or the answer stands either way."""
    import os

    try:
        from .... import events
        from ...store import audit_spool

        try:
            if not events.enterprise_log():
                return  # with the module off nothing is written
        except events.EventStoreUnknown:
            pass  # damaged settings: the event waits in the spool like every other one

        root = getattr(os, "geteuid", lambda: -1)() == 0
        audit_spool.spool_event(
            kind="enterprise.db_state",
            severity="bad" if down else "ok",
            subject={"type": "hub", "id": "enterprise_db", "name": "Enterprise database"},
            actor={"type": "service", "id": "signin", "name": "signin"},
            data={"state": "unreachable" if down else "reachable", **({"reason": reason} if reason else {})},
            source="root" if root else "service",
        )
    except Exception as exc:  # noqa: BLE001
        log.error("enterprise.db_state could not be spooled: %s", exc)


def _note_store_state(down: bool, reason: str = "") -> None:
    with _STORE_STATE_LOCK:
        if _STORE_STATE["down"] == down:
            return
        _STORE_STATE["down"] = down
    _spool_store_state(down, reason)


def store_check() -> bool:
    """The store check every Enterprise sign-in surface makes before it answers: one `ctx.public_policy()` read.

    True when the store answered. An unreachable store or pending restore raises StoreUnavailable
    (HTTP 503 `ent_db_unavailable`). Legacy files cannot disable sign-in. This process spools one
    `enterprise.db_state` event at each outage and recovery and logs every refusal."""
    from ...store import audit_spool, break_glass

    try:
        _store().read.public_policy()
    except _store_unavailable_exc() as exc:
        # The audit event is emitted only once per transition. Report an unusable buffer on every outage reply.
        if type(exc) is _store_unavailable_exc():
            audit_spool.check_service_spool_parent()
        _note_store_state(True, str(getattr(exc, "reason", "") or ""))
        if break_glass.is_active():
            return False
        log.warning("Enterprise sign-in refused: the Enterprise database is unavailable (%s)", exc)
        raise
    _note_store_state(False)
    return True


def _proof_refusal(exc: HelperRefused) -> SignInOutcome:
    """The answer to a sign-in proof the root helper refused. Its failure gate (429, the root-held backstop behind the
    engine's per-account lockout) answers as the engine's own lockout does: the wrong-secret refusal, 401
    `invalid_credentials`, with the wait as Retry-After, so a caller never learns which gate held the try."""
    out = helper_client.map_refusal_to_outcome(exc)
    if out.http_status == 429:
        return SignInOutcome(
            state="REFUSED",
            error_code="invalid_credentials",
            http_status=401,
            retry_after_s=out.retry_after_s,
        )
    return out


def _event_surface(client: ClientContext, client_type: str = "") -> str:
    """The `surface` an auth event names, as both surfaces have always written it: `setup` for the Hub page, and the
    client type (api, pc-sync, android, ...) for the kit API; `client_type` is the one a pending sign-in began with."""
    if client.surface == "hub":
        return "setup"
    return str(client_type or client.client_type or client.surface)


def _event_method(provider_id: str) -> str:
    """The `method` an auth event names for a provider (`registry.sign_in_method`); an unknown id is its own name."""
    try:
        return registry.sign_in_method(registry.get(provider_id))
    except KeyError:
        return str(provider_id)


def _helper_refusal_reason(provider: Any, client: ClientContext, exc: HelperRefused) -> str:
    """The reason a failure event records for a helper refusal. A refused proof (401 with no code of its own or the
    generic one) is the provider's `events.wrong_proof_reason` (`bad_password`, `bad_code`), as the routes always
    recorded it; the Hub page has always recorded a refused first factor as `bad_credentials`."""
    code = str(getattr(exc, "code", "") or "")
    if int(getattr(exc, "status", 0)) == 401 and code in ("", "invalid_credentials"):
        if client.surface == "hub" and "first" in provider.roles:
            return "bad_credentials"
        return str(getattr(provider.events, "wrong_proof_reason", "") or "bad_credentials")
    return code or "bad_credentials"


def _emit_tx_event(
    tx: Any | None,
    kind: str,
    subject: dict[str, str],
    actor: dict[str, str],
    data: dict[str, Any],
) -> None:
    data = dict(data)
    if data.get("provider") and "method" not in data:
        # every auth event names its method, as the routes always did (`local`, `ldap`, `totp`, `recovery`, ...)
        data["method"] = _event_method(str(data["provider"]))
    clean_data = {str(k): str(v) for k, v in data.items() if v is not None}
    if tx is not None and hasattr(tx, "event"):
        tx.event(kind, subject, actor, clean_data)
        return
    try:
        from .... import event_kinds, event_sink

        # the event store takes only the kind's own value names (a `provider` or `surface` the kind lacks would have
        # it refused whole, and the username and address lost with it)
        meta = event_kinds.get(kind)
        if meta is not None:
            clean_data = {k: v for k, v in clean_data.items() if k in meta.values}
        event_sink.emit(kind, subject, clean_data, actor=actor)
    except Exception:  # noqa: BLE001
        pass


def _load_account_ref(tx: Any, user_rec: Any) -> AccountRef:
    from ...store.repos import credentials as cred_repo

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
    from ...store.repos import credentials as cred_repo

    return bool(cred_repo.second_factor_required(tx, account.id))


def _lookup_account_with_creds(
    tx: Any,
    *,
    user_id: str | None = None,
    username: str | None = None,
) -> tuple[AccountRef, bool, list[CredentialMeta] | None] | None:
    """Look up account, `second_factor_required`, and optional active credentials under `task('signin')`."""
    from ...store.repos import signin as signin_repo

    # the one account lookup (api.signin_account_lookup): no other path loads an account for the engine, so a test
    # store has to answer it with what production answers
    data = signin_repo.lookup_account(tx, user_id=user_id, username=username)
    if data is None:
        return None
    acct = AccountRef(
        id=str(data.get("id") or data.get("user_id") or ""),
        username=str(data.get("username") or ""),
        display_name=str(data.get("display_name") or ""),
        email=str(data.get("email") or ""),
        source=str(data.get("source") or "local"),
        issuer=data.get("issuer"),
        subject=data.get("subject"),
        role_id=str(data.get("role_id") or ""),
        active=bool(data.get("active", True)),
        must_change_password=bool(data.get("must_change_password", False)),
        admin_class=bool(data.get("admin_class", False)),
        credential_types=frozenset(str(c) for c in (data.get("credential_types") or ())),
    )
    sf_req = bool(data.get("second_factor_required", False))
    raw_creds = data.get("credentials")
    creds: list[CredentialMeta] | None = None
    if isinstance(raw_creds, (list, tuple)):
        now = datetime.now(timezone.utc)
        creds = []
        for item in raw_creds:
            if isinstance(item, CredentialMeta):
                creds.append(item)
            elif isinstance(item, dict):
                creds.append(
                    CredentialMeta(
                        id=str(item["id"]),
                        user_id=str(item.get("user_id") or acct.id),
                        type=str(item["type"]),
                        state=item.get("state", "active"),
                        name=str(item.get("name") or ""),
                        created_at=item.get("created_at") or now,
                        changed_at=item.get("changed_at") or now,
                        last_used_at=item.get("last_used_at"),
                        expires_at=item.get("expires_at"),
                    )
                )
    return acct, sf_req, creds


def _lookup_account(
    tx: Any,
    *,
    user_id: str | None = None,
    username: str | None = None,
) -> tuple[AccountRef, bool] | None:
    found = _lookup_account_with_creds(tx, user_id=user_id, username=username)
    if found is None:
        return None
    return found[0], found[1]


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
    if provider.ui.input_kind == "redirect" or provider.ui.challenge_first:
        # a proof in the first call (an OIDC code, a SAML response under its form names) is verified by the
        # provider like any other, never dropped for a new challenge; a bare `state` is the client's own echo value
        return not any(k in proof_or_init for k in _REDIRECT_PROOF_KEYS)
    if provider.ui.fields:
        if not any(f in proof_or_init for f in provider.ui.fields) and "proof" not in proof_or_init:
            return True
    return False


def _holds_credential(provider: Any, account: AccountRef | None) -> bool:
    """A second factor with a credential of its own is verified only for an account that holds one (`applicable`
    says whether the account may have it at all, which is what enrolment asks). A first factor keeps its own rule:
    its refusal must read like any wrong name or password."""
    ctype = getattr(provider, "credential_type", None)
    if ctype is None or account is None or ("first" in provider.roles and "second" not in provider.roles):
        return True
    return ctype in account.credential_types


def _pre_proof_reason(account: AccountRef | None, username: str, provider: Any) -> str:
    """Why a first factor's typed name can never sign in, known before its proof (a disabled account, or no account
    the helper could verify): only the failure event records it. The try still runs the whole path a known name
    runs, and answers as a wrong secret does."""
    if account is not None and not account.active:
        return "account_disabled"
    if account is None and username and provider.verifier == "helper":
        return "not_found"
    return ""


def _resolve_verified_account(
    tx: Any,
    provider: AuthenticatorProvider,
    result: FactorResult,
    existing: AccountRef | None,
) -> tuple[AccountRef, bool] | None:
    from ...store.repos import users as users_repo

    if result.account_id:
        found = _lookup_account(tx, user_id=result.account_id)
        if found is not None:
            return found

    if provider.kind == Kind.FEDERATED or (
        provider.verifier == "kit" and result.external_issuer and result.external_subject
    ):
        source = provider.id
        username = str(result.username or result.external_subject or "").strip()
        display_name = str(result.display_name or username)
        email = str(result.email or "")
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
        return _lookup_account(tx, user_id=upserted.user_id)

    if existing is not None:
        return existing, _query_second_factor_required(tx, existing)
    return None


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


def _reauth_aal_of(pend: PendingSignIn) -> int:
    """The aal a reauthentication begun as `pend` needs (1: freshness only), or 0 for an ordinary sign-in. Read from
    the pending row (`auth.signin_pending.reauth*`), never from this process, so a restart between the request and
    the answer never turns a reauthentication into an ordinary sign-in."""
    if not pend.reauth:
        return 0
    return 2 if int(pend.reauth_min_aal or 2) >= 2 else 1


def _reauth_of(pend: PendingSignIn, pol: dict[str, Any]) -> Any:
    """The provider step's `oidc_auth.Reauth` for `pend`, or None for an ordinary sign-in."""
    required = _reauth_aal_of(pend)
    if not required:
        return None
    from ... import oidc_auth

    sso_cfg = pol.get("sso") if isinstance(pol.get("sso"), dict) else {}
    contexts = tuple(str(c) for c in (sso_cfg.get("mfa_contexts") or ()) if str(c).strip())
    requested_at = pend.reauth_requested_at or pend.created_at
    return oidc_auth.Reauth(required_aal=required, requested_at=requested_at.timestamp(), mfa_contexts=contexts)


def _reauth_short(session: dict[str, Any], reauth: Any) -> bool:
    """Whether a session minted by a reauthentication still falls short of what it was begun for: below the aal it
    asked for, or signed in before the request."""
    if reauth is None:
        return False
    if reauth.required_aal >= 2 and int(session.get("aal") or 1) < reauth.required_aal:
        return True
    from ... import oidc_auth

    raw_at = session.get("auth_time")
    at = datetime.fromtimestamp(float(raw_at), tz=timezone.utc) if isinstance(raw_at, (int, float)) else None
    return not oidc_auth.reauth_time_ok(at, reauth)


def _handle_eval_refused(
    tx: Any,
    pend: PendingSignIn,
    account: AccountRef,
    provider: AuthenticatorProvider,
    eval_outcome: EvalOutcome,
    client: ClientContext,
    *,
    emit_event: bool,
) -> SignInOutcome:
    pending_mod.take(tx, pend.ref)
    if emit_event:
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
                "reason": eval_outcome.refusal_code or "refused",
            },
        )
    refusal_status = 403 if eval_outcome.refusal_code == "admins_local_only" else 401
    return SignInOutcome(
        state="REFUSED",
        error_code=eval_outcome.refusal_code or "invalid_credentials",
        http_status=refusal_status,
    )


def _handle_eval_need(
    tx: Any,
    updated_pend: PendingSignIn,
    reservation: Any,
) -> SignInOutcome:
    from .lockout import _refund_attempt

    _refund_attempt(tx, reservation, clear_key=False)
    return SignInOutcome(
        state="NEED",
        pending_ref=updated_pend.ref,
        options=(),
        http_status=200,
    )


# Declarative state-transition table mapping `EvalOutcome.state` -> handler.
# Terminal states ("COMPLETE", "RESTRICTED") return None from dispatch so the caller
# proceeds to `complete(...)` outside the transaction.
EVAL_TRANSITIONS: dict[str, Callable[..., SignInOutcome | None]] = {
    "REFUSED": lambda tx, updated_pend, account, provider, eval_outcome, client, reservation, emit_refusal_event: (
        _handle_eval_refused(
            tx,
            updated_pend,
            account,
            provider,
            eval_outcome,
            client,
            emit_event=emit_refusal_event,
        )
    ),
    "NEED": lambda tx, updated_pend, account, provider, eval_outcome, client, reservation, emit_refusal_event: (
        SignInOutcome(
            state="NEED",
            pending_ref=updated_pend.ref,
            options=_format_options(eval_outcome.needed_providers),
            http_status=200,
        )
        if _handle_eval_need(tx, updated_pend, reservation) is not None
        else None
    ),
}


def _dispatch_eval_outcome(
    tx: Any,
    updated_pend: PendingSignIn,
    account: AccountRef,
    provider: AuthenticatorProvider,
    eval_outcome: EvalOutcome,
    client: ClientContext,
    reservation: Any,
    *,
    emit_refusal_event: bool,
) -> SignInOutcome | None:
    """Dispatch non-terminal `EvalOutcome` states via `EVAL_TRANSITIONS`; return None for COMPLETE/RESTRICTED."""
    handler = EVAL_TRANSITIONS.get(eval_outcome.state)
    if handler is None:
        return None
    return handler(
        tx,
        updated_pend,
        account,
        provider,
        eval_outcome,
        client,
        reservation,
        emit_refusal_event,
    )
