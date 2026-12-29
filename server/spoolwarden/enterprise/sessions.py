"""Enterprise browser and client sessions backed by PostgreSQL (`auth.session`, `auth.session_seal`,
`auth.session_revocation`, `auth.pkce_code`) plus in-memory per-address rate limiting."""
from __future__ import annotations

import collections
import hashlib
import ipaddress
import math
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any, Literal

from .. import newnames

SESSION_COOKIE = newnames.SESSION_COOKIE   # __Host-: Secure, Path=/, no Domain
LEGACY_SESSION_COOKIE = "__Host-fk_session"   # the name before the rename: read only when the new one is missing, never set
SESSION_TOKEN_PREFIX = "fks_"
PKCE_TTL_S = 120
MFA_CHALLENGE_TTL_S = 180

_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_BUCKETS: dict[tuple[str, str], collections.deque[float]] = {}

# Starting an SSO sign-in guesses nothing (its pending store is capped per /64 in PG), and a back-channel logout
# carries a provider-signed token (only refused tokens are counted), so those buckets count each address; every bucket
# that guards a secret counts an IPv6 client by its /64.
_PER_ADDRESS_BUCKETS = frozenset({"saml_login", "oidc_login", "oidc_backchannel_logout"})


class SessionError(ValueError):
    """Raised on invalid session or PKCE operations."""


def session_token(cookies: Any) -> str | None:
    """The session cookie's value from a request's cookies: the new name's value, else the old name's, else None.
    The one place that reads either name."""
    return cookies.get(SESSION_COOKIE) or cookies.get(LEGACY_SESSION_COOKIE) or None


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _sha256_bytes(raw: str) -> bytes:
    return hashlib.sha256(raw.encode("utf-8")).digest()


def new_session_token() -> str:
    """The one rule for a session token's text, whoever mints it (kit, engine or root helper): `fks_` + 256 random
    bits. Only its SHA-256 is stored."""
    return f"{SESSION_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def _strip_ctrl(val: str | None) -> str:
    """Strip ASCII control characters (ord < 0x20)."""
    return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20)


def _clean_ip(raw: str | None) -> str | None:
    from .auth.types import inet_or_none

    return inet_or_none(raw)


def _utc(dt_val: datetime) -> datetime:
    if dt_val.tzinfo is None:
        raise ValueError("UTC-aware datetime required")
    return dt_val.astimezone(timezone.utc)


def user_row_to_session_dict(row: Any) -> dict[str, Any]:
    """Convert a 19-column `UserRow` returned by `ctx.begin_user` into the frozen §3 `SessionDict` shape."""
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
        "must_change_password": "change_password" in restrictions,
        "mfa_enroll_required": "enrol_factor" in restrictions,
        "mfa_enrolled": bool(row.has_second_factor),
        "mfa_satisfied": int(row.aal) >= 2,
        "sealed": bool(row.sealed),
        "expires_at": row.expires_at.timestamp(),
        "abs_expires_at": row.abs_expires_at.timestamp(),
        "policy_version": int(row.policy_version),
    }


def _session_record_to_dict(rec: Any) -> dict[str, Any]:
    return {
        "id": rec.id,
        "user_id": rec.user_id,
        "kind": rec.kind,
        "client_type": rec.client_type,
        "auth_method": rec.auth_method,
        "amr": list(rec.amr or ()),
        "aal": int(rec.aal),
        "phishing_resistant": bool(rec.phishing_resistant),
        "auth_time": rec.auth_time.timestamp(),
        "idp_acr": rec.idp_acr or "",
        "client_ip": rec.client_ip or "",
        "user_agent": rec.user_agent or "",
        "created_at": rec.created_at.timestamp(),
        "last_seen_at": rec.last_seen_at.timestamp(),
        "expires_at": rec.expires_at.timestamp(),
        "abs_expires_at": rec.abs_expires_at.timestamp(),
        "idle_s": int(rec.idle_s),
        "sliding_s": int(rec.sliding_s),
        "saml_name_id": rec.saml_name_id or "",
        "saml_session_index": rec.saml_session_index or "",
        "oidc_sid": rec.oidc_sid or "",
    }


def _mint_session(
    *,
    account: Any,
    kind: Literal["browser", "client"],
    client_type: str,
    auth_method: Literal["local", "ldap", "saml", "oidc"],
    amr: tuple[str, ...],
    aal: Literal[1, 2, 3],
    phishing_resistant: bool,
    auth_time: datetime,
    client_ip: str,
    user_agent: str,
    pending_ref: str = "",
    idp_acr: str = "",
    saml_name_id: str = "",
    saml_session_index: str = "",
    oidc_sid: str = "",
    seal: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Sole Python session mint boundary (CONTRACT.md §2.4, Invariant 2).

    Callable SOLELY by `enterprise.auth.signin`.
    - Local accounts mint via `helper_client.call("enterprise_session_create_local", ...)` (root helper runs
      `auth.session_mint` and seals browser sessions at `aal >= 2` only).
    - Federated accounts (`ldap`, `saml`, `oidc`, `scim`) mint via `repos.sessions.mint_federated`
      (`api.session_from_federated`, which sets the aal by `policy.federated_aal`: 2 only for an asserted
      multi-factor sign-in, that is amr `mfa`, or amr methods from two distinct factor classes, or an acr listed in
      policy `sso.mfa_contexts`; otherwise 1, and LDAP always 1. It forces `phishing_resistant = False` and bounds
      `auth_time`).
    """
    _ = aal, phishing_resistant, seal  # DB/helper enforces exact assurance & browser-only AAL-2 sealing
    if kind not in ("browser", "client"):
        raise SessionError(f"Invalid session kind: {kind!r}")
    if auth_method not in ("local", "ldap", "saml", "oidc"):
        raise SessionError(f"Invalid auth_method: {auth_method!r}")

    from . import store
    from .auth import helper_client
    from .store.repos import sessions as sessions_repo

    clean_ua = _strip_ctrl(user_agent)[:256]
    clean_ip = _clean_ip(client_ip)
    auth_dt = _utc(auth_time)

    if getattr(account, "source", "local") == "local":
        reply = helper_client.call(
            "enterprise_session_create_local",
            {
                "pending_ref": str(pending_ref or ""),
                "kind": kind,
                "client_type": _strip_ctrl(client_type),
                "client_ip": clean_ip or "",
                "user_agent": clean_ua,
            },
            client=clean_ip or "",
        )
        raw_token = str(reply.get("token") or "")
        if not raw_token:
            raise SessionError("Helper returned no session token")
    else:
        raw_token = new_session_token()
        token_hash = _sha256_bytes(raw_token)
        with store.get("service").write.task("signin") as wtx:
            sessions_repo.mint_federated(
                wtx,
                token_hash=token_hash,
                user_id=str(account.id),
                kind=kind,
                client_type=_strip_ctrl(client_type),
                auth_method=auth_method,  # type: ignore[arg-type]
                amr=tuple(amr),
                idp_acr=_strip_ctrl(idp_acr)[:256],
                auth_time=auth_dt,
                client_ip=clean_ip,
                user_agent=clean_ua,
                saml_name_id=_strip_ctrl(saml_name_id),
                saml_session_index=_strip_ctrl(saml_session_index),
                oidc_sid=_strip_ctrl(oidc_sid),
            )

    sess = validate_session(raw_token, touch=False)
    if sess is None:
        raise SessionError("Minted session could not be validated")
    return raw_token, sess


def create_federated_pkce_code(
    user: dict[str, Any] | Any,
    client_type: str,
    code_challenge: str,
    redirect_uri: str,
    *,
    auth_method: str = "",
    amr: tuple[str, ...] | list[str] = (),
    idp_acr: str = "",
    auth_time: datetime | float | None = None,
    saml_name_id: str = "",
    saml_session_index: str = "",
    oidc_sid: str = "",
    ttl_s: int = 120,
    tx: Any = None,
) -> str:
    """Create a single-use federated PKCE authorization code in PostgreSQL (`api.pkce_put_federated`)."""
    user_id = str(user.get("id") if isinstance(user, dict) else getattr(user, "id", ""))
    src = str(user.get("source") if isinstance(user, dict) else getattr(user, "source", ""))
    method = str(auth_method or src or "").strip().lower()
    if method not in ("ldap", "saml", "oidc"):
        raise SessionError(f"Unsupported federated PKCE auth method: {method!r}")
    if not user_id or not code_challenge or not redirect_uri:
        raise SessionError("Invalid PKCE parameters")
    if isinstance(auth_time, datetime):
        auth_dt = _utc(auth_time)
    elif isinstance(auth_time, (int, float)):
        auth_dt = datetime.fromtimestamp(float(auth_time), tz=timezone.utc)
    else:
        from .oidc_auth import no_auth_time       # a sign-in without a time never counts as a fresh one
        auth_dt = no_auth_time()
    raw_code = secrets.token_urlsafe(32)
    code_hash = _sha256_bytes(raw_code)
    norm_amr = tuple(str(a) for a in (amr or (("pwd",) if method == "ldap" else ("fed",))) if str(a))

    from . import store
    from .store.repos import sessions as sessions_repo

    def _put(wtx: Any) -> None:
        sessions_repo.pkce_put_federated(
            wtx,
            code_hash=code_hash,
            user_id=user_id,
            client_type=_strip_ctrl(client_type) or "client",
            code_challenge=str(code_challenge).strip(),
            redirect_uri=str(redirect_uri).strip(),
            auth_method=method,  # type: ignore[arg-type]
            amr=norm_amr,
            idp_acr=_strip_ctrl(idp_acr)[:256],
            auth_time=auth_dt,
            saml_name_id=_strip_ctrl(saml_name_id),
            saml_session_index=_strip_ctrl(saml_session_index),
            oidc_sid=_strip_ctrl(oidc_sid),
            ttl_s=max(1, int(ttl_s)),
        )

    if tx is not None:
        _put(tx)
    else:
        with store.get("service").write.task("signin") as wtx:
            _put(wtx)
    return raw_code


def validate_session(
    token: str,
    *,
    touch: bool = True,
    process: str | None = None,
    tx: Any = None,
) -> dict[str, Any] | None:
    """Validate a raw session token via PostgreSQL `ctx.begin_user`, optionally renewing `last_seen_at`."""
    if not isinstance(token, str) or not token:
        return None
    token_hash = _sha256_bytes(token)
    from . import store
    from .store.errors import PermissionDenied
    from .store.repos import sessions as sessions_repo

    if tx is not None:
        row = sessions_repo.validate(tx, token_hash)
        return user_row_to_session_dict(row) if row is not None else None

    proc = process or ("helper" if _is_root() else "service")
    st = store.get(proc)  # type: ignore[arg-type]
    with st.read.user(token_hash, consistency="fresh") as (_rtx, row):
        if row is None:
            return None
        sess_dict = user_row_to_session_dict(row)

    if touch and proc == "service" and st.write is not None:
        try:
            with st.write.user(
                token_hash,
                expected_session_id=sess_dict["id"],
                expected_user_id=sess_dict["user_id"],
            ) as (wtx, wrow):
                sessions_repo.touch(wtx, wrow.session_id)
                sess_dict = user_row_to_session_dict(wrow)
        except PermissionDenied as exc:
            if getattr(exc, "rights_refused", False):    # not the session's fault: said as the database's
                raise
            return None

    return sess_dict


def revoke_session(session_id: str, *, tx: Any = None) -> bool:
    """Revoke a single session by its `id` in PostgreSQL."""
    if not session_id:
        return False
    from . import store
    from .store.repos import sessions as sessions_repo

    if tx is not None:
        return sessions_repo.revoke(tx, session_id)
    with store.get("service").write.task("maintenance") as wtx:
        return sessions_repo.revoke(wtx, session_id)


def note_sessions_revoked(user_id: str, *, tx: Any = None) -> float:
    """Record when the Hub revoked every session of `user_id` (`"*"`: everyone's) in `auth.session_revocation`
    (closes F-069 for MCP connector approver checks)."""
    from . import store
    from .store.repos import sessions as sessions_repo

    subject = str(user_id)
    if tx is not None:
        return sessions_repo.revocation_note(tx, subject).timestamp()
    with store.get("service").write.task("maintenance") as wtx:
        return sessions_repo.revocation_note(wtx, subject).timestamp()


def sessions_revoked_at(user_id: str, *, tx: Any = None) -> float:
    """When the Hub last revoked every session of `user_id` (or `"*"` everyone's) via `api.revoked_at` on the
    write role (`sw_service_w` only per Plan Review 2 change 3), without a commit. Fails closed to `time.time()` on error (F-069)."""
    from . import store
    from .store.errors import StoreError
    from .store.repos import sessions as sessions_repo

    subject = str(user_id)
    try:
        if tx is not None:
            u_at = sessions_repo.revoked_at(tx, subject)
            all_at = sessions_repo.revoked_at(tx, "*") if subject != "*" else None
        else:
            with store.get("service").write.look("maintenance") as wtx:
                u_at = sessions_repo.revoked_at(wtx, subject)
                all_at = sessions_repo.revoked_at(wtx, "*") if subject != "*" else None
    except (StoreError, OSError, SessionError):
        return time.time()
    u_ts = u_at.timestamp() if u_at is not None else 0.0
    all_ts = all_at.timestamp() if all_at is not None else 0.0
    return max(u_ts, all_ts)


def revoke_user_sessions(
    user_id: str,
    *,
    except_session_id: str | None = None,
    tx: Any = None,
) -> int:
    """Revoke all sessions belonging to `user_id` (optionally sparing `except_session_id`), noting full revocation
    for F-069 and revoking server-signed device markers for F-067 (E22a)."""
    if not user_id:
        return 0
    from . import store
    from .auth import helper_client
    from .store.repos import lockout as lockout_repo
    from .store.repos import sessions as sessions_repo

    def _run(wtx: Any) -> int:
        if except_session_id is None:
            sessions_repo.revocation_note(wtx, user_id)
            # another account's markers, under the same rule as the note (a caller that may manage it, or maintenance);
            # a caller's own markers stay: managing one's own account is refused (ctx.may_manage)
            if str(getattr(wtx, "context_kind", "") or "") != "user" or lockout_repo.caller_context(wtx)[2] != user_id:
                lockout_repo.account_markers_clear(wtx, user_id)
        return sessions_repo.revoke_user(wtx, user_id, except_session_id=except_session_id)

    if tx is not None:
        return _run(tx)
    if helper_client.root_process():
        with store.get("helper").write.helper() as wtx:
            if except_session_id is None:
                sessions_repo.clear_seals(wtx, user_id=user_id)
                lockout_repo.marker_delete_prefix(wtx, f"known:{user_id}|")
            else:
                drop_ids = [
                    s.id for s in sessions_repo.list_sessions(wtx, user_id=user_id)
                    if s.id != except_session_id
                ]
                if drop_ids:
                    sessions_repo.clear_seals(wtx, session_ids=drop_ids)
            return sessions_repo.delete_user_sessions(wtx, user_id, except_session_id=except_session_id)
    with store.get("service").write.task("maintenance") as wtx:
        return _run(wtx)


def revoke_sessions_by_saml(name_id: str, session_index: str = "", *, tx: Any = None) -> int:
    """Revoke active sessions matching SAML `name_id` (and `session_index` if provided)."""
    if not name_id:
        return 0
    from . import store
    from .store.repos import sessions as sessions_repo

    if tx is not None:
        return sessions_repo.revoke_by_sid(tx, "saml", name_id, session_index)
    with store.get("service").write.task("maintenance") as wtx:
        return sessions_repo.revoke_by_sid(wtx, "saml", name_id, session_index)


def revoke_sessions_by_oidc(user_id: str = "", sid: str = "", *, tx: Any = None) -> int:
    """Revoke sessions named by an OIDC back-channel logout (`sid` or all sessions of `user_id`)."""
    if not sid:
        return revoke_user_sessions(user_id, tx=tx) if user_id else 0
    from . import store
    from .store.repos import sessions as sessions_repo

    if tx is not None:
        return sessions_repo.revoke_by_sid(tx, "oidc", sid, "")
    # task signin, as the back-channel logout runs it (`oidc_auth`): the sid is matched only for accounts at the
    # policy's OIDC issuer, and that task reads the account and source rows the match needs
    with store.get("service").write.task("signin") as wtx:
        return sessions_repo.revoke_by_sid(wtx, "oidc", sid, "")


def revoke_all_sessions(*, tx: Any = None) -> int:
    """Revoke all active sessions in PostgreSQL (helper write) and record wildcard revocation."""
    from . import store
    from .store.repos import sessions as sessions_repo

    if tx is not None:
        return sessions_repo.revoke_all(tx)
    from .auth import helper_client

    helper_client.require_root("revoking every session")    # the kit server: helper op enterprise_sessions_revoke_all
    with store.get("helper").write.helper() as wtx:
        return sessions_repo.revoke_all(wtx)


def clear_seals(
    user_id: str | None = None,
    *,
    session_ids: list[str] | None = None,
    all_seals: bool = False,
    tx: Any = None,
) -> int:
    """Root helper: drop seals in PostgreSQL (`auth.session_seal`)."""
    from . import store
    from .store.repos import sessions as sessions_repo

    drop_all = bool(all_seals or (user_id is None and session_ids is None))
    if tx is not None:
        return sessions_repo.clear_seals(tx, user_id=user_id, session_ids=session_ids, all_seals=drop_all)
    from .auth import helper_client

    helper_client.require_root("dropping seals")
    with store.get("helper").write.helper() as wtx:
        return sessions_repo.clear_seals(wtx, user_id=user_id, session_ids=session_ids, all_seals=drop_all)


def list_sessions(user_id: str | None = None, *, session_token: str = "", tx: Any = None) -> list[dict[str, Any]]:
    """Return active sessions from PostgreSQL, optionally filtered by `user_id`. In the kit server only those the
    caller's session sees (`session_token`, RLS self/manager/admin); without one it fails closed."""
    from .store.repos import sessions as sessions_repo
    from .users import open_account_read

    if tx is not None:
        rows = sessions_repo.list_sessions(tx, user_id=user_id)
    else:
        with open_account_read(session_token, what="listing sessions") as rtx:
            rows = sessions_repo.list_sessions(rtx, user_id=user_id)
    return [_session_record_to_dict(r) for r in rows]


def request_root_unseal(raw_token: str) -> None:
    """Kit server sign-out: ask the root helper via `helper_client.call` to drop the seal of `raw_token`."""
    if not isinstance(raw_token, str) or not raw_token:
        return
    from .auth import helper_client

    try:
        helper_client.call("session_unseal", {}, enterprise_session=raw_token)
    except helper_client.HelperRefused:
        return


def _rate_limit_client(ip: str, bucket: str = "") -> str:
    """The rate-limit bucket of a client: its IPv4 address, or its IPv6 /64 (one host holds a whole /64)."""
    raw = str(ip or "unknown")
    if bucket in _PER_ADDRESS_BUCKETS:
        return raw
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return raw
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return raw


def check_ip_rate_limit(ip: str, bucket: str, max_hits: int, window_s: int) -> int:
    """In-memory sliding-window per-IP rate limiter; returns 0 if allowed or retry-after seconds >= 1."""
    if max_hits <= 0 or window_s <= 0:
        return max(1, int(window_s or 1))
    now = time.monotonic()
    cutoff = now - window_s
    key = (str(bucket), _rate_limit_client(ip, str(bucket)))
    with _RATE_LIMIT_LOCK:
        dq = _RATE_LIMIT_BUCKETS.get(key)
        if dq is None:
            dq = collections.deque()
            _RATE_LIMIT_BUCKETS[key] = dq
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= max_hits:
            return max(1, int(math.ceil(dq[0] + window_s - now)))
        dq.append(now)
        if len(_RATE_LIMIT_BUCKETS) > 4096:
            stale_keys = [k for k, v in _RATE_LIMIT_BUCKETS.items() if not v or v[-1] <= cutoff]
            for k in stale_keys:
                del _RATE_LIMIT_BUCKETS[k]
            if len(_RATE_LIMIT_BUCKETS) > 4096:
                overflow = len(_RATE_LIMIT_BUCKETS) - 4096
                oldest_keys = sorted(
                    _RATE_LIMIT_BUCKETS.keys(),
                    key=lambda k: _RATE_LIMIT_BUCKETS[k][-1] if _RATE_LIMIT_BUCKETS[k] else 0.0,
                )[:overflow]
                for k in oldest_keys:
                    del _RATE_LIMIT_BUCKETS[k]
        return 0


def peek_ip_rate_limit(ip: str, bucket: str, max_hits: int, window_s: int) -> int:
    """Like `check_ip_rate_limit` but records nothing: retry-after seconds when full, else 0."""
    if max_hits <= 0 or window_s <= 0:
        return max(1, int(window_s or 1))
    now = time.monotonic()
    key = (str(bucket), _rate_limit_client(ip, str(bucket)))
    with _RATE_LIMIT_LOCK:
        live = [t for t in _RATE_LIMIT_BUCKETS.get(key, ()) if t > now - window_s]
    if len(live) >= max_hits:
        return max(1, int(math.ceil(live[0] + window_s - now)))
    return 0


def clear_rate_limits() -> None:
    """Clear all in-memory per-IP rate-limit buckets."""
    with _RATE_LIMIT_LOCK:
        _RATE_LIMIT_BUCKETS.clear()
