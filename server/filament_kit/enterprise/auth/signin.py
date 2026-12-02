"""Single factor-agnostic sign-in, enrolment, revocation, PKCE, and step-up engine."""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import math
import re
import secrets
import threading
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

log = logging.getLogger(__name__)

# Uniform security control defaults (Invariant 4 & I9).
DEFAULT_IP_RATE_MAX = 20
DEFAULT_IP_RATE_WINDOW_S = 300
DEFAULT_LOCK_MAX = 5
DEFAULT_LOCK_WINDOW_S = 600
ADMIN_BACKOFF_BASE_S = 2
ADMIN_BACKOFF_CAP_S = 300
ADMIN_ACCOUNT_WINDOW_S = 3 * 3600
ADMIN_ACCOUNT_MAX_FAILS = 64
# api.attempt_reserve takes p_max 1..10000; the administrators' failure count only feeds the delay, so a count at
# the cap gets no reservation but still reports `recent` and the delay stays at its ceiling (never a hard lock)
ADMIN_FAIL_COUNT_CAP = 10_000

_CHALLENGE_PROOF_KEYS = frozenset({"callback", "assertion", "response", "code", "proof"})
_REDIRECT_PROOF_KEYS = _CHALLENGE_PROOF_KEYS | {"SAMLResponse", "saml_response"}
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_ADMIN_PERM_PREFIXES = ("enterprise.", "system.")
_ADMIN_PERM_EXACT = frozenset({"devices.paired"})
# the functions whose reads of other accounts' rows are manager-level and whose writes change another account (the
# manifest's manager scopes, policy.function.manager_scope)
_MANAGER_SCOPE_FNS = frozenset({"enterprise.users"})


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
    error_ref: str = ""      # a refused federated step: the log line with the provider's detail carries this reference


def _federated_refusal_ref(provider: Any, exc: BaseException) -> str:
    """Log a federated provider's refusal detail (the identity provider's or the policy's words) under a fresh
    reference and return it; the caller's answer carries only the reference and a fixed message."""
    if getattr(provider, "kind", None) != Kind.FEDERATED:
        return ""
    ref = secrets.token_hex(6)
    log.warning("%s sign-in refused (ref %s): %s", str(provider.id).upper(), ref, exc)
    return ref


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


_STORE_STATE_LOCK = threading.Lock()
_STORE_STATE = {"down": False}      # this process's last finding: one db_state event per change, never per request


def _spool_store_state(down: bool, reason: str) -> None:
    """Write this process's `enterprise.db_state` change (unreachable or reachable) to its audit spool; it drains
    into the store when the store answers. Never raises: the refusal or the answer stands either way."""
    import os

    try:
        from ... import config, modules
        from ..store import audit_spool

        if "enterprise" not in modules.enabled(config.load()):
            return      # with the module off nothing is written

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

    True when the store answered. With the store unreachable or a restore pending, StoreUnavailable (the surface
    answers 503 `ent_db_unavailable`) unless break-glass `login="off"` is on, which overlays multi-user login off:
    then False, and the surface answers as it does with multi-user login off. The first finding of the store down in
    this process, and its return, each spool one `enterprise.db_state` event; every refusal writes a journal line."""
    from ..store import break_glass

    try:
        _store().read.public_policy()
    except _store_unavailable_exc() as exc:
        _note_store_state(True, str(getattr(exc, "reason", "") or ""))
        if break_glass.is_active():
            return False
        log.warning("Enterprise sign-in refused: the Enterprise database is unavailable (%s)", exc)
        raise
    _note_store_state(False)
    return True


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


@dataclass(frozen=True)
class _Reservation:
    """One sign-in attempt's reservations: the lockout tiers' (`users.reserve_attempt`) and, for an administrator,
    the engine's own per-account-and-network failure count that drives the growing delay. `held`: the provider's
    reservations on other keys for the same proof (`FactorResult.held_reservations`), given back with these."""

    tiers: Any
    admin: UUID | None = None
    held: tuple[tuple[str, Any], ...] = ()


def _hold(reservation: Any, result: FactorResult) -> Any:
    """The sign-in's reservation carrying the provider's own (a directory entry's tries) for the same proof."""
    held = tuple(result.held_reservations or ())
    if not held:
        return reservation
    if isinstance(reservation, _Reservation):
        return _Reservation(tiers=reservation.tiers, admin=reservation.admin, held=(*reservation.held, *held))
    return _Reservation(tiers=reservation, held=held)


def _reserve_attempt(
    tx: Any,
    *,
    account: AccountRef | None,
    username: str,
    client: ClientContext,
    pol: dict[str, Any],
) -> tuple[bool, Any, int, str]:
    """Atomically reserve an authentication attempt slot via `users.reserve_attempt`.

    Returns `(allowed, reservation, retry_after_s, delay_key)`.
    """
    from .. import policy as ent_policy, users
    from ..store.repos import lockout as lockout_repo

    lock_max, lock_window_s = _lock_params(pol)
    eff_pol = dict(pol) if isinstance(pol, dict) else {}
    pw_section = next(
        (k for k, v in getattr(ent_policy, "DEFAULTS", {}).items() if isinstance(v, dict) and "lock_max" in v),
        "",
    )
    if pw_section and not isinstance(eff_pol.get(pw_section), dict):
        eff_pol[pw_section] = {"lock_max": lock_max, "lock_window_s": lock_window_s}
    elif pw_section and isinstance(eff_pol.get(pw_section), dict):
        sec_cfg = dict(eff_pol[pw_section])
        sec_cfg.setdefault("lock_max", lock_max)
        sec_cfg.setdefault("lock_window_s", lock_window_s)
        eff_pol[pw_section] = sec_cfg

    is_admin = bool(account is not None and account.admin_class)
    # the engine's own administrator delay is per address: a host on the admin's /24 or /64 never holds the admin's
    # other addresses there (F-068); the network-wide tiers, with their larger limits, are users.reserve_attempt's
    net = client.address or str(client.client_ip or "")
    delay_key = _admin_delay_key(account.id, client) if (is_admin and account is not None) else ""
    admin_res: UUID | None = None
    admin_delay_s = 0
    if is_admin and account is not None:
        now = datetime.now(timezone.utc)
        until = lockout_repo.marker_live(tx, delay_key)
        if until is not None and until > now:
            wait_s = max(1, int(math.ceil((until - now).total_seconds())))
            return False, None, wait_s, delay_key
        # administrators are never hard-locked: each attempt past lock_max in the window grows the delay the next
        # failure arms (the `adm_delay:` marker); a success refunds and clears the count
        counted = lockout_repo.attempt_reserve(
            tx, f"adm_fail:{account.id}:{net}", lock_window_s, ADMIN_FAIL_COUNT_CAP
        )
        admin_res = counted.reservation
        admin_delay_s = _admin_delay_seconds(int(counted.recent or 0), lock_max)

    key = (
        account.id
        if (account is not None and is_admin)
        else (users.lockout_key_for_account(account.id) if account is not None else users.lockout_key_for_name(username))
    )
    acct_id = account.id if account is not None else key
    gate_name = (account.username if account is not None else username) or acct_id
    try:
        with users.account_lock(gate_name):
            reservation = users.reserve_attempt(
                key,
                admin=is_admin,
                policy=eff_pol,
                client=client.client_ip,
                sleep=False,
                device=client.device_marker,
                count_account=True,
                acct=acct_id,
                tx=tx,
            )
    except users.AuthError as exc:
        wait_s = int(getattr(exc, "wait_s", 60) or 60)
        _record_admin_delay(tx, delay_key, admin_delay_s)       # a refused attempt is a failed one
        return False, None, max(wait_s, admin_delay_s), ""
    if reservation == ():
        _record_admin_delay(tx, delay_key, admin_delay_s)
        return False, None, max(60, admin_delay_s), ""
    return True, _Reservation(tiers=reservation, admin=admin_res), admin_delay_s, delay_key


def _holds_credential(provider: Any, account: AccountRef) -> bool:
    """A second factor with a credential of its own is verified only for an account that holds one (`applicable`
    says whether the account may have it at all, which is what enrolment asks). A first factor keeps its own rule:
    its refusal must read like any wrong name or password."""
    ctype = getattr(provider, "credential_type", None)
    if ctype is None or "first" in provider.roles:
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


def _record_admin_delay(tx: Any, delay_key: str, delay_s: int) -> None:
    if not delay_key or delay_s <= 0:
        return
    from ..store.repos import lockout as lockout_repo

    lockout_repo.marker_set(tx, delay_key, datetime.now(timezone.utc) + timedelta(seconds=delay_s))


def _refund_attempt(tx: Any, reservation: Any, *, clear_key: bool = False) -> None:
    if reservation is None:
        return
    from .. import users

    if isinstance(reservation, _Reservation):
        users.refund_attempt("", reservation.tiers, clear=clear_key, tx=tx)
        if reservation.admin is not None:
            from ..store.repos import lockout as lockout_repo

            lockout_repo.attempt_refund(tx, reservation.admin, clear_key=clear_key)
        for held_key, held_res in reservation.held:
            users.refund_attempt(held_key, held_res, clear=clear_key, tx=tx)
        return
    users.refund_attempt("", reservation, clear=clear_key, tx=tx)


def _clear_admin_markers(tx: Any, user_id: str) -> None:
    if not user_id:
        return
    from ..store.repos import lockout as lockout_repo

    lockout_repo.marker_delete_prefix(tx, f"adm_delay:{user_id}:")


def _admin_delay_address(client: ClientContext) -> str:
    return client.address or str(client.client_ip or "")


def _admin_delay_key(user_id: str, client: ClientContext) -> str:
    """The marker of an administrator's growing delay on one address. The closing `|` makes the key its own exact
    prefix, so clearing one address's marker never clears another's that only starts like it (10.0.0.1, 10.0.0.10)."""
    return f"adm_delay:{user_id}:{_admin_delay_address(client)}|"


def _clear_admin_delay(tx: Any, user_id: str, client: ClientContext) -> None:
    """A success lifts the administrator's delay on the address that succeeded, never on the others: a guesser's
    delay on its own network stays when the administrator signs in elsewhere (its failure counts stay as well)."""
    if not user_id:
        return
    from ..store.repos import lockout as lockout_repo

    # the narrow database call for this one marker (api.signin_admin_delay_clear builds the same key)
    lockout_repo.signin_admin_delay_clear(tx, user_id, _admin_delay_address(client))


def _proof_refusal(exc: HelperRefused) -> SignInOutcome:
    """The answer to a sign-in proof the root helper refused. Its failure gate (429, the root-held backstop behind the
    engine's per-account lockout) answers as the engine's own lockout does: the wrong-secret refusal, 401
    `invalid_credentials`, with the wait as Retry-After, so a caller never learns which gate held the try."""
    out = helper_client.map_refusal_to_outcome(exc)
    if out.http_status == 429:
        return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401,
                             retry_after_s=out.retry_after_s)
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
        from ... import event_kinds, event_sink

        # the event store takes only the kind's own value names (a `provider` or `surface` the kind lacks would have
        # it refused whole, and the username and address lost with it)
        meta = event_kinds.get(kind)
        if meta is not None:
            clean_data = {k: v for k, v in clean_data.items() if k in meta.values}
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

    return bool(cred_repo.second_factor_required(tx, account.id))


def _lookup_account_with_creds(
    tx: Any,
    *,
    user_id: str | None = None,
    username: str | None = None,
) -> tuple[AccountRef, bool, list[CredentialMeta] | None] | None:
    """Look up account, `second_factor_required`, and optional active credentials under `task('signin')`."""
    from ..store.repos import signin as signin_repo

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


def _resolve_verified_account(
    tx: Any,
    provider: AuthenticatorProvider,
    result: FactorResult,
    existing: AccountRef | None,
) -> tuple[AccountRef, bool] | None:
    from ..store.repos import users as users_repo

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


def _constraint_violation_exc():
    from ..store import errors as store_errors

    return getattr(store_errors, "ConstraintViolation", ValueError)


@dataclass(frozen=True)
class GatePlace:
    """Where a sign-in try waits in `login_gate.account_gate` before the engine verifies it (see `gate_place`)."""

    name: str = ""            # the account the gate is keyed on; "" = the try waits in no gate
    network: str = ""
    lane: str = "unknown"     # proven, known or unknown (`users.login_precheck`)
    refuse: bool = False      # the cheap refusal holds: the engine answers at once, the try never queues
    slow_down_s: float = 0.0  # outside the proven lane, the administrator's account-wide slow-down


def gate_place(client: ClientContext, *, username: str = "", pending_ref: str = "") -> GatePlace:
    """The account, network and lane a login (`username`) or an MFA verification (`pending_ref`) waits in; a pending
    sign-in that names no account yet waits in the account of its proof's `username`. The
    surfaces hold `login_gate.account_gate` around the engine call on the event loop, so one verification at a time
    runs per account and a queue at one account never holds the thread pool. Read-only: what it decides, the engine
    decides again when the try is counted."""
    from .. import users
    from ..store.repos import lockout as lockout_repo

    name = str(username or "").strip()
    network = client.network or _client_network(client.client_ip)
    pol = _load_policy()
    # a directory resolves the typed name to its entry before the gate: every alias of one entry waits in the gate
    # of the account keyed on that entry's stable id, with its account-wide slow-down
    entry = _gate_entry(name, pol) if name else None
    entry_gate = ""
    with _store().write.task("signin") as tx:
        if pending_ref:
            pend = pending_mod.get(tx, pending_ref)
            if pend is None:
                return GatePlace()
            if pend.user_id:
                found = _lookup_account(tx, user_id=pend.user_id)
                if found is None:
                    return GatePlace()
                entry = None
            elif name:
                # a sign-in begun with no account takes its first factor's typed name, as a login does: the try
                # waits in that account's gate, with its lane and an administrator's slow-down
                found = _lookup_account(tx, username=name)
            else:
                return GatePlace()
        elif name:
            found = _lookup_account(tx, username=name)
        else:
            return GatePlace()
        if entry is not None and (found is None or found[0].source == entry[0]):
            from ..store.repos import signin as signin_repo

            by_entry = signin_repo.lookup_account_by_subject(tx, *entry)
            if by_entry is not None:
                found = _lookup_account(tx, user_id=by_entry["id"])
            else:
                found = None
                entry_gate = f"{entry[0]}-entry:{entry[2]}"     # no account yet: its aliases still share one gate
        user_id, admin = "", False
        if found is not None:
            acct = found[0]
            name, user_id, admin = acct.username, acct.id, bool(acct.admin_class)
        refuse, lane = users.login_precheck(
            name=name, user_id=user_id, client=client.client_ip, policy=pol, device=client.device_marker,
            admin=admin if user_id else None, tx=tx,
        )
        slow_down_s = 0.0
        if admin and lane != "proven":
            lock_max, lock_window_s = _lock_params(pol)
            slow_down_s = float(users._tarpit_s(lockout_repo.attempt_count(tx, user_id, lock_window_s), lock_max))
    return GatePlace(name=(entry_gate or name).lower(), network=network, lane=lane, refuse=bool(refuse),
                     slow_down_s=slow_down_s)


def _gate_entry(name: str, pol: dict[str, Any]) -> tuple[str, str, str] | None:
    """The directory entry a provider resolves the typed name to before the gate (its `gate_entry`), as
    `(source, issuer, subject)`, or None. Run outside any database transaction."""
    for provider in registry.all_providers():
        resolve = getattr(provider, "gate_entry", None)
        if resolve is None:
            continue
        try:
            got = resolve(name, pol)
        except Exception:  # noqa: BLE001 - no answer: the gate keys on the typed name
            got = None
        if got:
            return (provider.id, str(got[0]), str(got[1]))
    return None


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
    from .. import oidc_auth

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
    from .. import oidc_auth

    raw_at = session.get("auth_time")
    at = datetime.fromtimestamp(float(raw_at), tz=timezone.utc) if isinstance(raw_at, (int, float)) else None
    return not oidc_auth.reauth_time_ok(at, reauth)


def begin(
    provider_id: str,
    proof_or_init: dict[str, Any],
    client: ClientContext,
    *,
    pkce_challenge: str = "",
    redirect_uri: str = "",
    reauth_aal: int = 0,
) -> SignInOutcome:
    """Start an interactive sign-in with a registered first-factor provider.

    `reauth_aal`: a federated session short of a floor (2) or of freshness (1) signs in again at its identity
    provider (the `reauthenticate_at_idp` option of `step_up_requirement`): the request forces a new sign-in there and,
    for 2, asks for one of policy `sso.mfa_contexts`. 0 is an ordinary sign-in."""
    registry.ensure_builtins_loaded()
    try:
        provider = registry.get(provider_id)
    except KeyError:
        return SignInOutcome(state="REFUSED", error_code="provider_unknown", http_status=400)

    if "first" not in provider.roles:
        return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

    store_unavail = _store_unavailable_exc()
    perm_denied = _permission_denied_exc()
    constraint_viol = _constraint_violation_exc()
    # starting an SSO sign-in guesses nothing: it has its own per-address bucket (`saml_login`, `oidc_login`) and
    # the database's pending caps, so a flood of starts never uses up the password guessers' bucket of a /64
    rate_bucket = (
        f"{provider.id}_login"
        if provider.kind == Kind.FEDERATED and _is_init_only(provider, proof_or_init)
        else "login"
    )
    try:
        pol = _load_policy()
        retry_after = _check_ip_rate_limit(client.client_ip, rate_bucket, pol)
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

        st = _store()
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
            from .. import oidc_auth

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
                found = _lookup_account(tx, username=username)
                if found is not None:
                    cand_acct, _sf = found
                    # Never match a helper-verified local provider onto a non-local account, or vice versa.
                    if provider.verifier == "helper" and cand_acct.source != "local":
                        cand_acct = None
                    elif provider.verifier == "kit" and cand_acct.source == "local":
                        cand_acct = None
                    account = cand_acct

            # an unknown or disabled name takes the path a known one does (its try counted on the name, a pending
            # sign-in, the verifier's own round trip and its dummy work), so neither the answer nor the time tells
            # them apart; the reason is kept for the failure event only. Whether a directory administrator may
            # sign in at all (`admins_local_only`) is decided after the proof, by policy_eval, never before it.
            known_reason = _pre_proof_reason(account, username, provider)
            if account is not None and not account.active:
                account = None

            admin_ip_denied = account is not None and account.admin_class and not _ip_in_allowlist(client.client_ip, pol)

            if account is not None or username:
                reserved_for = account.id if account is not None else ""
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
            # Mirror unknown/non-admin credential work (including password helper IPC for password or dummy Argon2id,
            # or LDAP bind without side effects), discarding any success and never minting a session or clearing
            # attempts, then record delay and emit event.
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
                        "surface": _event_surface(client),
                        "reason": known_reason or _helper_refusal_reason(provider, client, exc),
                    },
                )
            return _proof_refusal(exc)
        except (FactorError, ValueError) as exc:
            reason = str(getattr(exc, "reason", None) or getattr(exc, "code", None) or "bad_credentials")
            code = str(getattr(exc, "code", None) or "invalid_credentials")
            status = int(getattr(exc, "http_status", 401))
            wait_s = int(getattr(exc, "retry_after_s", 0))
            if known_reason:
                # an unknown or disabled name answers as any wrong password does, whatever the verifier said
                reason, code, status, wait_s = known_reason, "invalid_credentials", 401, 0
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
                        "surface": _event_surface(client),
                        "reason": reason,
                    },
                )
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
                        "surface": _event_surface(client),
                        "reason": known_reason or "verify_error",
                    },
                )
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
                # the attempt was counted on a name, not on this account: it succeeded, so give that back and count
                # it on the account the factor resolved to (its lock, its tiers, its delay)
                _refund_attempt(tx, reservation, clear_key=False)
                reservation = None
            if reservation is None:
                reserved_for = account.id
                allowed, reservation, admin_delay_s, delay_key = _reserve_attempt(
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

            if eval_outcome.state == "NEED":
                _refund_attempt(tx, reservation, clear_key=False)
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
            _reservation=reservation,
        )
    except store_unavail:
        return SignInOutcome(state="REFUSED", error_code="ent_db_unavailable", http_status=503)
    except pending_mod.PendingCapFull:
        # the client (or its IPv6 /64) holds its cap of sign-ins in progress: refused, never another's evicted
        return SignInOutcome(state="REFUSED", error_code="pending_limit", http_status=429, retry_after_s=60)


_TOTP_CODE_RE = re.compile(r"^[0-9]{6}$")


def _second_factor_for_field(field: str) -> str:
    """The registered second factor whose one proof field is `field`: a legacy MFA body names fields, not providers,
    so the engine finds the provider by what it asks for (no provider id is written in core)."""
    for prov in registry.all_providers():
        if "second" in prov.roles and tuple(prov.ui.fields) == (field,):
            return prov.id
    raise FactorError("no second factor takes this code", code="factor_not_applicable", http_status=400)


def legacy_mfa_step(code: str, recovery_code: str) -> tuple[str, dict[str, str]]:
    """The provider and proof of a legacy MFA-verify body (`code` and/or `recovery_code`). A `code` that is not six
    ASCII digits is a recovery code typed into the code field, which has always been accepted there."""
    code = str(code or "").strip()
    if code and _TOTP_CODE_RE.fullmatch(code):
        return _second_factor_for_field("code"), {"code": code}
    return _second_factor_for_field("recovery_code"), {"recovery_code": code or str(recovery_code or "").strip()}


def begin_identify(proof: dict[str, Any], client: ClientContext) -> SignInOutcome:
    """Start a sign-in that names no provider (a username and a knowledge secret, e.g. /api/auth/login).

    The engine looks up the account and picks, from the registry, a first-factor knowledge provider that applies:
    helper-verified for a local account; kit-verified for a directory account, or for a name it does not know.
    When nothing applies to the account, the choice an unknown name would get is used, so the answer never tells a
    known name apart. The chosen provider then runs through `begin` like any other."""
    registry.ensure_builtins_loaded()
    proof_map = proof if isinstance(proof, dict) else {}
    username = str(proof_map.get("username") or "").strip()
    store_unavail = _store_unavailable_exc()
    try:
        pol = _load_policy()
        account: AccountRef | None = None
        if username:
            with _store().write.task("signin") as tx:
                found = _lookup_account(tx, username=username)
            account = found[0] if found is not None else None
    except store_unavail:
        return SignInOutcome(state="REFUSED", error_code="ent_db_unavailable", http_status=503)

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
        # nothing applies at all: the helper-verified one refuses it the way it refuses any name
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
        # a refusal that stops at a local account spends the directory round trip a name it does not know costs, so
        # the time taken never tells a local name apart
        from .. import users

        try:
            users.directory_lookup_only(username, pol)
        except Exception:  # noqa: BLE001 - timing filler only
            pass
    return outcome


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
    perm_denied = _permission_denied_exc()
    constraint_viol = _constraint_violation_exc()
    try:
        pol = _load_policy()
        # a typed first factor (a name and its secret) is a login guess wherever it is sent: it counts in the `login`
        # bucket `begin` counts it in, never in a bucket of its own beside it. An SSO answer guesses nothing.
        guess_bucket = "login" if ("first" in provider.roles and provider.kind != Kind.FEDERATED) else "factor_verify"
        retry_after = _check_ip_rate_limit(
            client.client_ip, "factor_verify" if "second" in provider.roles else guess_bucket, pol
        )
        if retry_after > 0:
            return SignInOutcome(
                state="REFUSED",
                error_code="rate_limited",
                http_status=429,
                retry_after_s=retry_after,
            )

        st = _store()
        account: AccountRef | None = None
        reservation: Any = None
        reserved_for = ""
        admin_delay_s = 0
        delay_key = ""

        with st.write.task("signin") as tx:
            pend = pending_mod.get(tx, pending_ref)
            if (
                pend is not None and not pend.satisfied and guess_bucket == "login" and "second" in provider.roles
                and (retry_after := _check_ip_rate_limit(client.client_ip, "login", pol)) > 0
            ):
                # a factor that serves as either: used as the first one here, it counts as a login guess too
                return SignInOutcome(
                    state="REFUSED", error_code="rate_limited", http_status=429, retry_after_s=retry_after,
                )
            if pend is None:
                if "first" not in provider.roles:
                    # a spent or unknown challenge for a second factor is recorded, as the MFA routes always did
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
                found = _lookup_account(tx, user_id=pend.user_id)
                if found is None:
                    pending_mod.take(tx, pend.ref)
                    return SignInOutcome(state="REFUSED", error_code="invalid_pending_ref", http_status=401)
                account = found[0]
                if not account.active:
                    pending_mod.take(tx, pend.ref)
                    return SignInOutcome(state="REFUSED", error_code="account_disabled", http_status=401)
            elif proof_username and provider.kind != Kind.FEDERATED:
                # a pending sign-in begun without a proof names no account: resolve it from the proof exactly as
                # `begin` does, so its lockout key, administrator tiers, delay and allow-list all apply before verify
                found = _lookup_account(tx, username=proof_username)
                if found is not None:
                    cand_acct = found[0]
                    if provider.verifier == "helper" and cand_acct.source != "local":
                        cand_acct = None
                    elif provider.verifier == "kit" and cand_acct.source == "local":
                        cand_acct = None
                    account = cand_acct
                # as in `begin`: an unknown or disabled name runs the known name's path and answers as it does
                known_reason = _pre_proof_reason(account, proof_username, provider)
                if account is not None and not account.active:
                    account = None
            if account is not None and not pend.user_id:
                # a sign-in begun with no name: an administrator's name from outside the admin allow-list gets the
                # wrong-secret treatment below (its try counted, the pending sign-in kept), so the next try's answer
                # tells no administrator apart; a valid proof from outside is refused after it
                ip_denied = bool(account.admin_class and not _ip_in_allowlist(client.client_ip, pol))
            elif account is not None:
                # `admins_local_only` is decided after the proof (policy_eval), so it never names an administrator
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
                allowed, reservation, admin_delay_s, delay_key = _reserve_attempt(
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
                        # a locked first factor answers as `begin` answers it: the wrong-secret refusal, after the
                        # same verification work, so the lock state is never learned before a proof
                        password_hash.dummy_verify()
                        return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)
                    return SignInOutcome(
                        state="REFUSED",
                        error_code="account_locked",
                        http_status=429,
                        retry_after_s=admin_delay_s,
                    )

        if ip_denied:
            # exactly a wrong secret's answer: the same verification work, the failure recorded, the pending kept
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

        # the answer to a reauthentication must have signed in after the request (oidc_auth.reauth_time_ok)
        reauth = _reauth_of(pend, pol) if provider.kind == Kind.FEDERATED else None
        from .. import oidc_auth

        try:
            with oidc_auth.reauth_scope(reauth):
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
                        "surface": _event_surface(client),
                        "reason": known_reason or _helper_refusal_reason(provider, client, exc),
                    },
                )
            return _proof_refusal(exc)
        except (FactorError, ValueError) as exc:
            reason = str(getattr(exc, "reason", None) or getattr(exc, "code", None) or "bad_code")
            code = str(getattr(exc, "code", None) or "invalid_credentials")
            status = int(getattr(exc, "http_status", 401))
            wait_s = int(getattr(exc, "retry_after_s", 0))
            if known_reason:
                # an unknown or disabled name answers as any wrong password does, whatever the verifier said
                reason, code, status, wait_s = known_reason, "invalid_credentials", 401, 0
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
                        "reason": reason,
                    },
                )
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
                        "reason": known_reason or "verify_error",
                    },
                )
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
                # the attempt was counted on a name, not on this account: it succeeded, so give that back and count
                # it on the account the factor resolved to (its lock, its tiers, its delay)
                _refund_attempt(tx, reservation, clear_key=False)
                reservation = None
            if reservation is None:
                reserved_for = account.id
                allowed, reservation, admin_delay_s, delay_key = _reserve_attempt(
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
                # a sign-in begun with no name decides the allow-list after the proof: a valid one is told why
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

            if eval_outcome.state == "REFUSED":
                pending_mod.take(tx, pend.ref)
                refusal_status = 403 if eval_outcome.refusal_code == "admins_local_only" else 401
                return SignInOutcome(
                    state="REFUSED",
                    error_code=eval_outcome.refusal_code or "invalid_credentials",
                    http_status=refusal_status,
                )

            if eval_outcome.state == "NEED":
                _refund_attempt(tx, reservation, clear_key=False)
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
            _reservation=reservation,
            _reauth=reauth,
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
    _reservation: Any = None,
    _reauth: Any = None,
) -> SignInOutcome:
    """Finalize sign-in: single-use pending consume and sole Python call to `sessions._mint_session`.

    `_reauth`: the `oidc_auth.Reauth` the sign-in was begun for. A reauthentication whose session still falls short
    (the database gave it a lower aal, or it signed in before the request) is answered 403 `step_up_unavailable` and
    its session ended at once, never sent back to the provider for another round."""
    if outcome.state not in ("COMPLETE", "RESTRICTED") or outcome.assurance is None:
        return SignInOutcome(
            state="REFUSED",
            error_code=outcome.refusal_code or "invalid_credentials",
            http_status=403 if outcome.refusal_code == "admins_local_only" else 401,
        )

    store_unavail = _store_unavailable_exc()
    try:
        pol = _load_policy()
        st = _store()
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
        from .. import sessions as ent_sessions

        try:
            raw_token, session_dict = ent_sessions._mint_session(
                account=account,
                kind=client.kind,
                # the session is the client's that began the sign-in (its login named it), not the later step's route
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
            return helper_client.map_refusal_to_outcome(exc)

        if account.source != "local" and _reauth_short(session_dict, _reauth):
            from ..store.repos import sessions as sessions_repo

            # the session's own context ends it (api.session_revoke: a user context may end its own session)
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

        perms = _effective_permissions(account.role_id)
        principal = Principal.from_session(session_dict, perms)

        from .. import users
        from ..store.repos import users as users_repo

        device_marker_out = ""
        with st.write.task("signin") as tx:
            if final_state == "COMPLETE":
                _refund_attempt(tx, _reservation, clear_key=True)
                _clear_admin_delay(tx, account.id, client)
                if users.device_marker_known(tx, account.id, client.device_marker):
                    users.remember_network(account.id, client.client_ip, client.device_marker, tx=tx)
                    device_marker_out = ""
                else:
                    # the server issues every marker; the one handed back is the one `remember_network` stored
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
                    "aal": str(session_dict.get("aal", outcome.assurance.aal)),     # the minted session's own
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
    if not _PKCE_VERIFIER_RE.fullmatch(code_verifier):
        # RFC 7636 §4.1: 43 to 128 unreserved characters, for local and federated codes alike (the root helper
        # holds local codes to the same rule)
        return SignInOutcome(state="REFUSED", error_code="invalid_code", http_status=401)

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
        from .. import sessions as ent_sessions

        raw_token = ent_sessions.new_session_token()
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
    except store_unavail:
        return SignInOutcome(state="REFUSED", error_code="ent_db_unavailable", http_status=503)


_FEDERATED_PKCE_KEYS = frozenset(
    {"auth_method", "amr", "idp_acr", "auth_time", "saml_name_id", "saml_session_index", "oidc_sid"}
)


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
            raise FactorError(
                str(exc),
                code=exc.code or "bad_request",
                http_status=int(exc.status or 400),
            ) from exc
        code = str(reply.get("code") or "")
        if not code:
            raise FactorError("ent_db_unavailable", code="ent_db_unavailable", http_status=503)
        return code

    from .. import sessions as ent_sessions

    # the federated code carries what the sign-in proved (method, amr, the provider's acr, time, logout binding);
    # api.pkce_put_federated sets its assurance itself (policy.federated_aal: aal 2 only for an asserted multi-factor
    # sign-in, i.e. amr holds `mfa`, or methods of two factor classes, or the acr is in `sso.mfa_contexts`; else 1),
    # so a caller's aal or mfa flag never reaches it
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
    """The factor list both surfaces serve, as `(provider, enrolled)` pairs.

    No session (`principal` None): the policy's first factors (`registry.first_factors`), whatever `role` asks for,
    with `enrolled` None. A user session, restricted ones included: the providers for its own account in `role`
    (`first`, `second`, or None for all), with whether the account holds each one's credential. An account's
    second-factor choices during a sign-in come only from the NEED outcome, never from this list."""
    registry.ensure_builtins_loaded()
    pol = _load_policy()
    if principal is None:
        return tuple((p, None) for p in registry.first_factors(pol, client))
    if principal.type != "user" or not principal.id:
        raise FactorError("user session required", code="forbidden", http_status=403)
    if role not in (None, "first", "second"):
        raise FactorError("role must be first, second or all", code="bad_request", http_status=400)
    with _store().write.task("signin") as tx:
        found = _lookup_account(tx, user_id=principal.id)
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

    pol = _load_policy()
    st = _store()

    with st.write.task("signin") as tx:
        found = _lookup_account(tx, user_id=principal.id)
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

    pol = _load_policy()
    st = _store()
    from ..store.repos import sessions as sessions_repo

    with st.write.task("signin") as tx:
        found = _lookup_account(tx, user_id=principal.id)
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
    if provider.verifier == "helper":
        # the root helper wrote the credential, ended the other sessions and recorded the enrolment in that same
        # transaction: a second event here would record it twice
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

    pol = _load_policy()
    st = _store()
    from ..store.repos import credentials as cred_repo

    with st.write.task("signin") as tx:
        found = _lookup_account_with_creds(tx, user_id=target_user_id)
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

    from . import providers as ent_providers

    reservation = None
    admin_delay_s, delay_key = 0, ""
    # the helper checks a secret only on the account's own revoke: the try is reserved before it (F-105). Another
    # account's revoke checks none of its secrets, so it never counts on that account's lockout
    if step_up_proof is not None and is_self:
        with st.write.task("signin") as tx:
            allowed, reservation, admin_delay_s, delay_key = _reserve_attempt(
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
        if reservation is not None:     # the try stays counted
            with st.write.task("signin") as tx:
                _record_admin_delay(tx, delay_key, admin_delay_s)
        raise

    if reservation is not None:
        with st.write.task("signin") as tx:
            _refund_attempt(tx, reservation, clear_key=True)
            _clear_admin_delay(tx, account.id, client)

    # the helper's revoke ends the account's sessions in its own transaction; the kit ends none afterwards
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
    # assurance on a session rises only through the root helper: a factor verified in the kit cannot step up
    if provider.verifier != "helper":
        raise FactorError("provider not applicable", code="factor_not_applicable", http_status=400)

    if int(principal.assurance.aal) >= 2 and provider.kind == Kind.KNOWLEDGE:
        raise FactorError(
            "knowledge factor cannot refresh an AAL-2 session",
            code="factor_not_applicable",
            http_status=400,
        )

    pol = _load_policy()
    st = _store()

    with st.write.task("signin") as tx:
        found = _lookup_account(tx, user_id=principal.id)
        if found is None:
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        account, _sf = found
        if not account.active:
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
            raise FactorError("admin IP denied", code="admin_ip_denied", http_status=403)
        if not provider.applicable(account, pol, client):
            raise FactorError("provider not applicable", code="factor_not_applicable", http_status=400)
        if provider.credential_type is not None and provider.credential_type not in account.credential_types:
            raise FactorError("factor not enrolled", code="factor_not_applicable", http_status=400)
        try:
            pend = pending_mod.create(
                tx,
                user_id=account.id,
                client=client,
                first_method=principal.auth_method or "local",
                amr=principal.assurance.amr,
                phishing_resistant=principal.assurance.phishing_resistant,
            )
        except pending_mod.PendingCapFull as exc:
            raise FactorError(
                "too many sign-ins are in progress; try again in a few minutes",
                code="pending_limit",
                http_status=429,
            ) from exc
    ch = provider.begin(pend, account, pol, client)
    ch_data = dict(ch.data or {})
    ch_data["pending_ref"] = pend.ref
    return Challenge(
        provider_id=ch.provider_id,
        input_kind=ch.input_kind,
        data=ch_data,
        expires_at=ch.expires_at or pend.expires_at,
    )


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
    # assurance on a session rises only through the root helper: a factor verified in the kit cannot step up
    if provider.verifier != "helper":
        return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

    if int(principal.assurance.aal) >= 2 and provider.kind == Kind.KNOWLEDGE:
        return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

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

        proof_map = proof if isinstance(proof, dict) else {}
        raw_pref = str(proof_map.get("pending_ref") or "").strip()

        st = _store()
        with st.write.task("signin") as tx:
            found = _lookup_account(tx, user_id=principal.id)
            if found is None:
                return SignInOutcome(state="REFUSED", error_code="account_disabled", http_status=401)
            account, _sf = found
            if not account.active:
                return SignInOutcome(state="REFUSED", error_code="account_disabled", http_status=401)
            if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": account.username},
                    {"type": "user", "id": principal.id, "name": principal.username},
                    {
                        "username": account.username,
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": "admin_ip_denied",
                    },
                )
                return SignInOutcome(state="REFUSED", error_code="admin_ip_denied", http_status=403)
            if not provider.applicable(account, pol, client) or not _holds_credential(provider, account):
                return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)
            if raw_pref:
                pend = pending_mod.get(tx, raw_pref)
                if pend is None or (pend.user_id and pend.user_id != principal.id):
                    return SignInOutcome(state="REFUSED", error_code="invalid_pending_ref", http_status=401)
                if pend.fails >= pending_mod.MAX_PENDING_FAILS:
                    pending_mod.take(tx, raw_pref)
                    return SignInOutcome(state="REFUSED", error_code="too_many_attempts", http_status=401)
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

        def _record_step_up_failure(reason_str: str) -> None:
            with st.write.task("signin") as tx:
                _record_admin_delay(tx, delay_key, admin_delay_s)
                if raw_pref:
                    fails = pending_mod.record_fail(tx, raw_pref)
                    if fails is not None and fails >= pending_mod.MAX_PENDING_FAILS:
                        pending_mod.take(tx, raw_pref)
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": account.username},
                    {"type": "user", "id": principal.id, "name": principal.username},
                    {
                        "username": account.username,
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": reason_str,
                    },
                )

        # the helper gets only the fields the provider declares (its UI fields), never any other client key
        declared = frozenset(getattr(provider.ui, "fields", ()) or ()) - {"enterprise_session", "pending_ref"}
        clean_proof = {k: v for k, v in proof_map.items() if k in declared}
        try:
            reply = helper_client.call(
                "enterprise_factor_step_up",
                {
                    "provider": provider.id,
                    "proof": clean_proof,
                    "client_ip": client.client_ip,
                },
                client=client.client_ip,
                enterprise_session=str(proof_map.get("enterprise_session") or ""),
            )
        except HelperRefused as exc:
            _record_step_up_failure(exc.code or "step_up_failed")
            return helper_client.map_refusal_to_outcome(exc)
        except store_unavail:
            raise
        except Exception:  # noqa: BLE001
            _record_step_up_failure("step_up_failed")
            return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)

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

        with st.write.task("signin") as tx:
            if raw_pref:
                consumed = pending_mod.take(tx, raw_pref)
                if consumed is None:
                    return SignInOutcome(state="REFUSED", error_code="invalid_pending_ref", http_status=401)
            _refund_attempt(tx, reservation, clear_key=True)
            _clear_admin_delay(tx, account.id, client)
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
                    "surface": _event_surface(client),
                },
            )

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
        return SignInOutcome(state="COMPLETE", principal=updated, http_status=200)
    except store_unavail:
        return SignInOutcome(state="REFUSED", error_code="ent_db_unavailable", http_status=503)


REAUTHENTICATE_AT_IDP = "reauthenticate_at_idp"     # the step-up option of an SSO session: sign in again at the IdP


def _session_step_up_kind(method: str) -> tuple[bool, bool]:
    """(reauthenticate at the identity provider, directory password) for a non-local session signed in with the
    registered provider `method`: a federated provider steps up by signing in there again; a kit-verified first
    factor of another kind (a directory password) cannot step up and is what `step_up.directory_exempt` exempts. An
    unknown provider is neither (refused, never exempt)."""
    registry.ensure_builtins_loaded()
    try:
        prov = registry.get(method)
    except KeyError:
        return False, False
    if prov.kind == Kind.FEDERATED:
        return True, False
    return False, prov.verifier == "kit" and "first" in prov.roles


def _step_up_floors(fn_key: str, level: int) -> list[str]:
    """The assurance floors (policy_eval.FLOORS) a request for `fn_key` at `level` is measured against."""
    floors: list[str] = []
    if (fn_key in _ADMIN_PERM_EXACT or fn_key.startswith(_ADMIN_PERM_PREFIXES)) and int(level) >= 2:
        floors.append("admin_function")
    if fn_key == "enterprise.audit" and int(level) >= 1:
        # the auditor tier's floor, which ctx._at_least_p applies to the security events in the database
        floors.append("auditor")
    return floors


def _key_step_up(fn_key: str, level: int, policy: dict[str, Any]) -> dict[str, Any] | None:
    """A service-account key's answer: None while it meets every floor of the request (always, while
    `step_up.service_accounts_exempt` is on), else `step_up_unavailable`, since a key has no sign-in to step up."""
    floors = _step_up_floors(fn_key, level)
    who = {"kind": "service_account"}
    short = [floor for floor in floors if not policy_eval.floor_ok(who, floor, policy)]
    if not short:
        return None
    return {
        "error": "step_up_unavailable",
        "required_aal": max(policy_eval.floor_aal(floor, policy) for floor in short),
        "max_age_s": 0,
        "pending_ref": "",
        "options": [],
    }


def step_up_requirement(
    fn_key: str,
    level: int,
    principal: Principal,
    policy: dict[str, Any],
) -> dict[str, Any] | None:
    """Return a 403 `step_up_required` challenge dict if `principal` lacks required AAL or freshness, else None.

    A directory or SSO session cannot step up at the Hub; its assurance is what its sign-in carried (the database's
    `policy.federated_aal`: a SAML or OIDC session is aal 2 only on an asserted multi-factor sign-in, that is amr
    `mfa`, or amr methods from two distinct factor classes, or an acr / AuthnContextClassRef listed in policy
    `sso.mfa_contexts`; otherwise 1, and an LDAP password is always 1). The decision follows the provider the session
    signed in with, never its id: a federated provider's session short of a floor or of freshness gets
    `step_up_required` with the one option `reauthenticate_at_idp` (sign in again at the provider, `begin` with
    `reauth_aal`); a kit-verified directory password's session gets `step_up_unavailable`, unless policy
    `step_up.directory_exempt` exempts it (as `ctx` does for LDAP sessions).

    Freshness (`sessions.manage_step_up_max_age_s`) applies only to writes that change another account and to
    manager-level reads; self, member and everyday functions (spools, printers) never get a freshness prompt. A
    service-account key short of a floor, with `step_up.service_accounts_exempt` off, gets `step_up_unavailable`: a
    key cannot step up."""
    if not isinstance(policy, dict):
        return None
    if principal.type in ("service", "service_account"):
        return _key_step_up(fn_key, level, policy)
    if principal.type != "user":
        return None
    local = principal.source == "local"
    method = str(getattr(principal, "auth_method", "") or principal.source or "")
    reauth_at_idp, directory = _session_step_up_kind(method) if not local else (False, False)
    if directory:
        su_cfg = policy.get("step_up") if isinstance(policy.get("step_up"), dict) else {}
        if su_cfg.get("directory_exempt") is True:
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
    override_aal = required_aal

    # the assurance floors this request is measured against; policy_eval.floor_ok alone decides whether they are met
    floors = _step_up_floors(fn_key, level)
    if "admin_function" in floors:
        admin_max_age = int(
            policy.get("admin_step_up_max_age_s")
            or step_up_cfg.get("admin_max_age_s")
            or 0
        )
        max_age_s = max(max_age_s, admin_max_age)
    if fn_key in _MANAGER_SCOPE_FNS and int(level) >= 1:
        # a write that changes another account, or a manager-level read; a write on an everyday function (spools,
        # printers, ...) has no floor and so no freshness limit
        sess_cfg = policy.get("sessions") if isinstance(policy.get("sessions"), dict) else {}
        manage_max_age = int(
            sess_cfg.get("manage_step_up_max_age_s")
            or policy.get("manage_step_up_max_age_s")
            or step_up_cfg.get("manage_max_age_s")
            or 0
        )
        max_age_s = max(max_age_s, manage_max_age)
    for floor in floors:
        required_aal = max(required_aal, policy_eval.floor_aal(floor, policy))

    if required_aal <= 1 and max_age_s <= 0:
        return None

    now = datetime.now(timezone.utc)
    auth_time = principal.assurance.auth_time
    if auth_time.tzinfo is None:
        auth_time = auth_time.replace(tzinfo=timezone.utc)
    who = {"kind": "user", "aal": int(principal.assurance.aal), "directory": directory}
    aal_ok = (
        int(principal.assurance.aal) >= override_aal
        and all(policy_eval.floor_ok(who, floor, policy) for floor in floors)
    )
    age_ok = max_age_s <= 0 or (now - auth_time).total_seconds() <= max_age_s
    if aal_ok and age_ok:
        return None
    if not local:
        return {
            "error": "step_up_required" if reauth_at_idp else "step_up_unavailable",
            "required_aal": int(required_aal),
            "max_age_s": int(max_age_s),
            "pending_ref": "",
            "options": [REAUTHENTICATE_AT_IDP] if reauth_at_idp else [],
            **({"provider": method} if reauth_at_idp else {}),
        }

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


def step_up_body(step_up: dict[str, Any]) -> dict[str, Any]:
    """The 403 JSON every surface answers for a `step_up_requirement` refusal (Kit API, Hub page, phone web app)."""
    code = str(step_up.get("error") or "step_up_required")
    return {
        "error": code,
        "code": code,
        "required_aal": int(step_up.get("required_aal", 2)),
        "max_age_s": int(step_up.get("max_age_s", 0)),
        "pending_ref": str(step_up.get("pending_ref", "")),
        "options": list(step_up.get("options") or []),
        # an SSO session's provider (`saml` / `oidc`): where the reauthenticate_at_idp option sends the user
        **({"provider": str(step_up["provider"])} if step_up.get("provider") else {}),
    }
