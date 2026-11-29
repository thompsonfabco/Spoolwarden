"""Enterprise browser and client sessions plus single-use S256 PKCE codes (`state/enterprise/sessions.xml`)."""
from __future__ import annotations

import base64
import collections
import copy
import hashlib
import hmac
import ipaddress
import math
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import config, demo
from . import rbac
from .policy import DEFAULTS, _locked_file, _read_nofollow, _write_atomic, load_policy

SESSION_COOKIE = "__Host-fk_session"   # __Host-: Secure, Path=/, no Domain, so no sibling host or plain-http page can set it
PKCE_TTL_S = 120
MFA_CHALLENGE_TTL_S = 180
_DEFAULT_CLIENT_ABS_S = 7776000
_DEFAULT_MAX_SESSIONS_PER_USER = 10
# Sign-in methods whose client tokens take the `sso_client_*` lifetimes of the policy.
_SSO_AUTH_METHODS = frozenset({"saml", "oidc", "ldap"})

_SSO_AUTH_METHODS = frozenset({"ldap", "saml", "oidc"})

_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_BUCKETS: dict[tuple[str, str], collections.deque[float]] = {}


class SessionError(ValueError):
    """Raised on invalid session or PKCE operations."""


def _sessions_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "sessions.xml", "enterprise/sessions.xml")


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _strip_ctrl(val: str | None) -> str:
    """Strip XML-illegal ASCII control characters (ord < 0x20)."""
    return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20)


def _parse_bool_attr(val: str | None) -> bool:
    return str(val or "").strip().lower() in ("1", "true", "yes")


def _public_session(s: dict) -> dict:
    out = copy.deepcopy(s)
    out.pop("token_hash", None)
    return out


def _is_expired(s: dict, now: float) -> bool:
    if now >= s["expires_at"]:
        return True
    if s.get("abs_expires_at", 0.0) > 0 and now >= s["abs_expires_at"]:
        return True
    if s["kind"] == "browser" and s["idle_expires_at"] > 0 and now >= s["idle_expires_at"]:
        return True
    return False


def _parse_sessions_xml(raw: bytes) -> tuple[list[dict], list[dict], list[dict]]:
    if not raw.strip():
        return [], [], []
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise SessionError(f"Malformed sessions XML: {exc}") from exc
    if root.tag != "enterprise-sessions":
        raise SessionError("Invalid sessions root element")

    sessions: list[dict] = []
    for el in root.findall("session"):
        sessions.append(
            {
                "id": el.attrib.get("id", ""),
                "token_hash": el.attrib.get("token_hash", ""),
                "user_id": el.attrib.get("user_id", ""),
                "username": el.attrib.get("username", ""),
                "role": el.attrib.get("role", "viewer"),
                "kind": el.attrib.get("kind", "browser"),
                "auth_method": el.attrib.get("auth_method", "local"),
                "client_ip": el.attrib.get("client_ip", ""),
                "user_agent": el.attrib.get("user_agent", ""),
                "created_at": float(el.attrib.get("created_at", "0")),
                "last_seen_at": float(el.attrib.get("last_seen_at", "0")),
                "expires_at": float(el.attrib.get("expires_at", "0")),
                "abs_expires_at": float(el.attrib.get("abs_expires_at", "0")),
                "idle_expires_at": float(el.attrib.get("idle_expires_at", "0")),
                "idle_s": int(el.attrib.get("idle_s", str(DEFAULTS["sessions"]["browser_idle_s"]))),
                "sliding_s": int(el.attrib.get("sliding_s", str(DEFAULTS["sessions"]["client_sliding_s"]))),
                "saml_name_id": el.attrib.get("saml_name_id", ""),
                "saml_session_index": el.attrib.get("saml_session_index", ""),
                "oidc_sid": el.attrib.get("oidc_sid", ""),
                "must_change_password": _parse_bool_attr(el.attrib.get("must_change_password", "0")),
                "mfa_enrolled": _parse_bool_attr(el.attrib.get("mfa_enrolled", "0")),
                "mfa_enroll_required": _parse_bool_attr(el.attrib.get("mfa_enroll_required", "false")),
                "mfa_satisfied": _parse_bool_attr(el.attrib.get("mfa_satisfied", "0")),
            }
        )

    pkce_codes: list[dict] = []
    for el in root.findall("pkce"):
        pkce_codes.append(
            {
                "code_hash": el.attrib.get("code_hash", ""),
                "user_id": el.attrib.get("user_id", ""),
                "username": el.attrib.get("username", ""),
                "role": el.attrib.get("role", "viewer"),
                "client_type": el.attrib.get("client_type", ""),
                "code_challenge": el.attrib.get("code_challenge", ""),
                "redirect_uri": el.attrib.get("redirect_uri", ""),
                "expires_at": float(el.attrib.get("expires_at", "0")),
                "auth_method": el.attrib.get("auth_method", ""),
                "saml_name_id": el.attrib.get("saml_name_id", ""),
                "saml_session_index": el.attrib.get("saml_session_index", ""),
                "oidc_sid": el.attrib.get("oidc_sid", ""),
                "mfa_satisfied": _parse_bool_attr(el.attrib.get("mfa_satisfied", "0")),
            }
        )

    mfa_challenges: list[dict] = []
    for el in root.findall("mfa_challenge"):
        mfa_challenges.append(
            {
                "token_hash": el.attrib.get("token_hash", ""),
                "user_id": el.attrib.get("user_id", ""),
                "username": el.attrib.get("username", ""),
                "role": el.attrib.get("role", "viewer"),
                "auth_method": el.attrib.get("auth_method", "local"),
                "client_type": el.attrib.get("client_type", ""),
                "redirect_uri": el.attrib.get("redirect_uri", ""),
                "code_challenge": el.attrib.get("code_challenge", ""),
                "state": el.attrib.get("state", ""),
                "expires_at": float(el.attrib.get("expires_at", "0")),
            }
        )

    return sessions, pkce_codes, mfa_challenges


def _render_sessions_xml(
    sessions: list[dict],
    pkce_codes: list[dict],
    mfa_challenges: list[dict] | tuple[dict, ...] = (),
) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-sessions version="1">']
    for s in sessions:
        lines.append(
            "  <session "
            f"id={quoteattr(s['id'])} "
            f"token_hash={quoteattr(s['token_hash'])} "
            f"user_id={quoteattr(s['user_id'])} "
            f"username={quoteattr(_strip_ctrl(s['username']))} "
            f"role={quoteattr(_strip_ctrl(s['role']))} "
            f"kind={quoteattr(s['kind'])} "
            f"auth_method={quoteattr(s['auth_method'])} "
            f"client_ip={quoteattr(_strip_ctrl(s['client_ip']))} "
            f"user_agent={quoteattr(_strip_ctrl(s['user_agent']))} "
            f"created_at={quoteattr(repr(float(s['created_at'])))} "
            f"last_seen_at={quoteattr(repr(float(s['last_seen_at'])))} "
            f"expires_at={quoteattr(repr(float(s['expires_at'])))} "
            f"abs_expires_at={quoteattr(repr(float(s.get('abs_expires_at', 0.0))))} "
            f"idle_expires_at={quoteattr(repr(float(s['idle_expires_at'])))} "
            f"idle_s={quoteattr(str(int(s['idle_s'])))} "
            f"sliding_s={quoteattr(str(int(s['sliding_s'])))} "
            f"saml_name_id={quoteattr(_strip_ctrl(s.get('saml_name_id', '')))} "
            f"saml_session_index={quoteattr(_strip_ctrl(s.get('saml_session_index', '')))} "
            f"oidc_sid={quoteattr(_strip_ctrl(s.get('oidc_sid', '')))} "
            f"must_change_password={quoteattr('1' if s.get('must_change_password') else '0')} "
            f"mfa_enrolled={quoteattr('1' if s.get('mfa_enrolled') else '0')} "
            f"mfa_enroll_required={quoteattr('true' if s.get('mfa_enroll_required') else 'false')} "
            f"mfa_satisfied={quoteattr('1' if s.get('mfa_satisfied') else '0')}/>"
        )
    for p in pkce_codes:
        lines.append(
            "  <pkce "
            f"code_hash={quoteattr(p['code_hash'])} "
            f"user_id={quoteattr(p['user_id'])} "
            f"username={quoteattr(_strip_ctrl(p['username']))} "
            f"role={quoteattr(_strip_ctrl(p['role']))} "
            f"client_type={quoteattr(_strip_ctrl(p['client_type']))} "
            f"code_challenge={quoteattr(_strip_ctrl(p['code_challenge']))} "
            f"redirect_uri={quoteattr(_strip_ctrl(p['redirect_uri']))} "
            f"expires_at={quoteattr(repr(float(p['expires_at'])))} "
            f"auth_method={quoteattr(_strip_ctrl(p.get('auth_method', '')))} "
            f"saml_name_id={quoteattr(_strip_ctrl(p.get('saml_name_id', '')))} "
            f"saml_session_index={quoteattr(_strip_ctrl(p.get('saml_session_index', '')))} "
            f"oidc_sid={quoteattr(_strip_ctrl(p.get('oidc_sid', '')))} "
            f"mfa_satisfied={quoteattr('1' if p.get('mfa_satisfied') else '0')}/>"
        )
    for c in mfa_challenges:
        lines.append(
            "  <mfa_challenge "
            f"token_hash={quoteattr(c['token_hash'])} "
            f"user_id={quoteattr(c['user_id'])} "
            f"username={quoteattr(_strip_ctrl(c['username']))} "
            f"role={quoteattr(_strip_ctrl(c['role']))} "
            f"auth_method={quoteattr(_strip_ctrl(c['auth_method']))} "
            f"client_type={quoteattr(_strip_ctrl(c.get('client_type', '')))} "
            f"redirect_uri={quoteattr(_strip_ctrl(c.get('redirect_uri', '')))} "
            f"code_challenge={quoteattr(_strip_ctrl(c.get('code_challenge', '')))} "
            f"state={quoteattr(_strip_ctrl(c.get('state', '')))} "
            f"expires_at={quoteattr(repr(float(c['expires_at'])))}/>"
        )
    lines.append("</enterprise-sessions>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def create_session(
    user: dict,
    kind: str = "browser",
    auth_method: str = "local",
    client_ip: str = "",
    user_agent: str = "",
    policy: dict | None = None,
    *,
    saml_name_id: str = "",
    saml_session_index: str = "",
    oidc_sid: str = "",
    must_change_password: bool | None = None,
    mfa_enrolled: bool | None = None,
    mfa_enroll_required: bool = False,
    sso_lifetime: bool | None = None,
    mfa_satisfied: bool = False,
) -> tuple[str, dict]:
    """Create a new browser or client session and return `(raw_token, session_dict)`.

    A client session of an SSO sign-in (`auth_method` saml/oidc/ldap, or `sso_lifetime=True`) takes the policy's
    `sso_client_sliding_s`/`sso_client_abs_s` lifetimes. `oidc_sid` is the OpenID provider's session id (the ID
    token's `sid`), so a back-channel logout for that session ends this one (`revoke_sessions_by_oidc`).
    `mfa_satisfied` records that this sign-in passed the local second factor; a session without it is refused once
    its local account has one (F-064, `validate_session`).
    """
    if kind not in ("browser", "client"):
        raise SessionError(f"Invalid session kind: {kind!r}")
    pol = policy if policy is not None else load_policy()
    scfg = pol.get("sessions", DEFAULTS["sessions"])
    idle_s = int(scfg.get("browser_idle_s", DEFAULTS["sessions"]["browser_idle_s"]))
    abs_s = int(scfg.get("browser_abs_s", DEFAULTS["sessions"]["browser_abs_s"]))
    sliding_s = int(scfg.get("client_sliding_s", DEFAULTS["sessions"]["client_sliding_s"]))
    client_abs_s = int(scfg.get("client_abs_s", _DEFAULT_CLIENT_ABS_S))
    if sso_lifetime is None:
        sso_lifetime = str(auth_method or "") in _SSO_AUTH_METHODS
    if kind == "client" and sso_lifetime:
        sliding_s = int(scfg.get("sso_client_sliding_s", DEFAULTS["sessions"]["sso_client_sliding_s"]))
        client_abs_s = int(scfg.get("sso_client_abs_s", DEFAULTS["sessions"]["sso_client_abs_s"]))
    max_sessions = int(scfg.get("max_sessions_per_user", _DEFAULT_MAX_SESSIONS_PER_USER))

    now = time.time()
    raw_token = f"fks_{secrets.token_urlsafe(32)}"
    if kind == "browser":
        expires_at = now + abs_s
        abs_expires_at = expires_at
        idle_expires_at = min(expires_at, now + idle_s)
    else:
        abs_expires_at = now + client_abs_s
        expires_at = min(abs_expires_at, now + sliding_s)
        idle_expires_at = 0.0

    user_id = str(user.get("id") or user.get("user_id") or "")
    must_chg = bool(user.get("must_change_password", False)) if must_change_password is None else bool(must_change_password)
    mfa_enr = bool(user.get("mfa_enabled", False)) if mfa_enrolled is None else bool(mfa_enrolled)
    session = {
        "id": f"ses_{secrets.token_hex(8)}",
        "token_hash": _sha256_hex(raw_token),
        "user_id": user_id,
        "username": _strip_ctrl(user.get("username", "")),
        "role": _strip_ctrl(user.get("role", "viewer")),
        "kind": kind,
        "auth_method": str(auth_method or "local"),
        "client_ip": _strip_ctrl(client_ip)[:64],
        "user_agent": _strip_ctrl(user_agent)[:256],
        "created_at": now,
        "last_seen_at": now,
        "expires_at": expires_at,
        "abs_expires_at": abs_expires_at,
        "idle_expires_at": idle_expires_at,
        "idle_s": idle_s,
        "sliding_s": sliding_s,
        "saml_name_id": _strip_ctrl(saml_name_id),
        "saml_session_index": _strip_ctrl(saml_session_index),
        "oidc_sid": _strip_ctrl(oidc_sid),
        "must_change_password": must_chg,
        "mfa_enrolled": mfa_enr,
        "mfa_enroll_required": bool(mfa_enroll_required),
        "mfa_satisfied": bool(mfa_satisfied),
    }

    path = _sessions_path()
    gone: list[str] = []
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        gone = [s["id"] for s in sessions if _is_expired(s, now)]
        sessions = [s for s in sessions if not _is_expired(s, now)]
        pkce_codes = [p for p in pkce_codes if now < p["expires_at"]]
        mfa_challenges = [c for c in mfa_challenges if now < c["expires_at"]]
        if max_sessions > 0 and user_id:
            user_sessions = [s for s in sessions if s["user_id"] == user_id]
            if len(user_sessions) >= max_sessions:
                user_sessions.sort(key=lambda s: (s["created_at"], s["last_seen_at"]))
                evict_ids = {s["id"] for s in user_sessions[: len(user_sessions) - max_sessions + 1]}
                gone += sorted(evict_ids)
                sessions = [s for s in sessions if s["id"] not in evict_ids]
        sessions.append(session)
        _write_atomic(path, _render_sessions_xml(sessions, pkce_codes, mfa_challenges), 0o640)
    _forget_seals(gone)

    if kind == "browser" and session["auth_method"] == "local":
        _request_root_seal(raw_token)
    return raw_token, _public_session(session)


def local_mfa_required(toggles: dict, user: dict) -> bool:
    """Whether the policy demands a local second factor of `user`: local accounts only, as an SSO, LDAP or SCIM
    account's second factor belongs to its identity provider."""
    if str(user.get("source") or "local") != "local":
        return False
    return bool(
        toggles.get("mfa_enabled")
        or toggles.get("mfa_require_all_local")
        or (toggles.get("mfa_require_admins") and rbac.is_admin_role(user.get("role", "")))
    )


def second_factor_missing(credential: dict, *, enrolled: bool, source: str | None) -> bool:
    """P7 (F-064): a credential of a local account that has a second factor counts only if it was issued after that
    factor was checked (`mfa_satisfied`). A password-only session issued before the account enrolled (or while it
    needed to) is refused from the moment it enrols, whichever path enrolled it. SSO, LDAP and SCIM accounts have no
    local second factor (ruling 1)."""
    return str(source or "local") == "local" and bool(enrolled) and not credential.get("mfa_satisfied")


def validate_session(token: str, *, touch: bool = True) -> dict | None:
    """Validate a raw session token, optionally renewing idle/sliding expiry. The session is re-checked against the
    account's state now (active, role, second factor, MFA policy, password age), never only its state at issue."""
    if not isinstance(token, str) or not token:
        return None
    target_hash = _sha256_hex(token)
    now = time.time()
    path = _sessions_path()

    with _locked_file(path, readonly=not touch):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        before_count = len(sessions)
        active: list[dict] = []
        matched: dict | None = None
        expired_mine: list[str] = []
        pruned = [s["id"] for s in sessions if _is_expired(s, now)]
        for s in sessions:
            if _is_expired(s, now):
                if hmac.compare_digest(s["token_hash"], target_hash):
                    expired_mine.append(s["id"])
                continue
            if hmac.compare_digest(s["token_hash"], target_hash):
                matched = s
            active.append(s)

        changed = len(active) != before_count
        if matched is not None and touch and (now - matched["last_seen_at"] >= 60):
            matched["last_seen_at"] = now
            if matched["kind"] == "browser":
                matched["idle_expires_at"] = min(matched["expires_at"], now + matched["idle_s"])
            else:
                new_exp = now + matched["sliding_s"]
                if matched.get("abs_expires_at", 0.0) > 0:
                    new_exp = min(matched["abs_expires_at"], new_exp)
                matched["expires_at"] = new_exp
            changed = True

        if touch and changed:
            pkce_codes = [p for p in pkce_codes if now < p["expires_at"]]
            mfa_challenges = [c for c in mfa_challenges if now < c["expires_at"]]
            _write_atomic(path, _render_sessions_xml(active, pkce_codes, mfa_challenges), 0o640)
        else:
            pruned = []
    _forget_seals(expired_mine + pruned)

    if matched is None:
        return None
    out = _public_session(matched)
    u = None
    users_mod = None
    user_store_unreadable = False
    try:
        from . import users as users_mod

        u = users_mod.get_user(out["user_id"])
    except (PermissionError, OSError):
        user_store_unreadable = True
        u = None
    except Exception:
        u = None
    if not user_store_unreadable and u is None:
        return None
    if u is not None:
        if not u.get("active", True):
            return None
        if second_factor_missing(matched, enrolled=bool(u.get("mfa_enabled", False)), source=u.get("source")):
            return None
        out["role"] = u["role"]
        out["mfa_enrolled"] = bool(u.get("mfa_enabled", False))
        out["must_change_password"] = bool(u.get("must_change_password", False))
    elif user_store_unreadable:
        if second_factor_missing(
            matched, enrolled=bool(matched.get("mfa_enrolled", False)),
            source="local" if matched.get("auth_method") not in _SSO_AUTH_METHODS else matched.get("auth_method"),
        ):
            return None
        out["user_unverified"] = True       # role and `active` are the session's cached copy: callers refuse (F-060)
        out["mfa_enrolled"] = bool(matched.get("mfa_enrolled", False))
        if matched.get("must_change_password"):
            out["must_change_password"] = True

    try:
        pol = load_policy()
    except Exception:
        pol = None
    if pol is not None:
        toggles = pol.get("toggles", {})
        if u is not None:
            mfa_required = local_mfa_required(toggles, u)
            out["mfa_enroll_required"] = (not bool(u.get("mfa_enabled", False))) and mfa_required
            max_age_days = int(pol.get("password", {}).get("max_age_days", 0) or 0)
            if u.get("source") == "local" and users_mod.is_password_expired(u, max_age_days):
                out["must_change_password"] = True
        elif user_store_unreadable:
            mfa_enrolled = bool(matched.get("mfa_enrolled", False))
            if not mfa_enrolled and matched.get("auth_method") not in _SSO_AUTH_METHODS and (
                toggles.get("mfa_enabled")
                or toggles.get("mfa_require_all_local")
                or (toggles.get("mfa_require_admins") and rbac.is_admin_role(matched.get("role", "")))
            ):
                out["mfa_enroll_required"] = True
            elif mfa_enrolled:
                out["mfa_enroll_required"] = False
    return out


def revoke_session(session_id: str) -> bool:
    """Revoke a single session by its `id`."""
    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        kept = [s for s in sessions if s["id"] != session_id]
        if len(kept) != len(sessions):
            _write_atomic(path, _render_sessions_xml(kept, pkce_codes, mfa_challenges), 0o640)
    _forget_seals([session_id])
    return len(kept) != len(sessions)


def _revocations_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "session_revocations.xml",
                      "enterprise/session_revocations.xml")


def _parse_revocations(raw: bytes) -> dict[str, float]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise SessionError(f"Malformed session revocations XML: {exc}") from exc
    out: dict[str, float] = {}
    for el in root.findall("revoked"):
        try:
            out[el.attrib.get("user_id", "")] = float(el.attrib.get("at", "0"))
        except ValueError as exc:
            raise SessionError(f"Malformed session revocations XML: {exc}") from exc
    return out


def note_sessions_revoked(user_id: str) -> None:
    """Record when the Hub revoked every session of `user_id` ("*": everyone's), for the credentials that stand on
    that account without a session of their own (an MCP connector grant's approver, E14)."""
    path = _revocations_path()
    with _locked_file(path):
        marks = _parse_revocations(_read_nofollow(path))
        marks[str(user_id)] = time.time()
        lines = ['<?xml version="1.0" encoding="utf-8"?>', '<session-revocations version="1">']
        lines += [f"  <revoked user_id={quoteattr(_strip_ctrl(uid))} at={quoteattr(repr(float(at)))}/>"
                  for uid, at in marks.items() if uid]
        lines.append("</session-revocations>")
        _write_atomic(path, ("\n".join(lines) + "\n").encode("utf-8"), 0o640)


def sessions_revoked_at(user_id: str) -> float:
    """When the Hub last revoked every session of `user_id` (or everyone's); an unreadable record counts as now
    (fail closed)."""
    path = _revocations_path()
    try:
        with _locked_file(path, readonly=True):
            marks = _parse_revocations(_read_nofollow(path))
    except FileNotFoundError:
        return 0.0
    except (OSError, SessionError):
        return time.time()
    return max(marks.get(str(user_id), 0.0), marks.get("*", 0.0))


def revoke_user_sessions(user_id: str, *, except_session_id: str | None = None) -> int:
    """Revoke all sessions belonging to `user_id` (optionally sparing `except_session_id`) and return the count removed."""
    if except_session_id is None and user_id:
        note_sessions_revoked(user_id)
    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        kept = [
            s
            for s in sessions
            if s["user_id"] != user_id or (except_session_id is not None and s["id"] == except_session_id)
        ]
        kept_pkce = [p for p in pkce_codes if p["user_id"] != user_id]
        kept_mfa = [c for c in mfa_challenges if c["user_id"] != user_id]
        removed = len(sessions) - len(kept)
        if removed or len(kept_pkce) != len(pkce_codes) or len(kept_mfa) != len(mfa_challenges):
            _write_atomic(path, _render_sessions_xml(kept, kept_pkce, kept_mfa), 0o640)
        kept_ids = {s["id"] for s in kept}
        gone = [s["id"] for s in sessions if s["id"] not in kept_ids]
    _forget_seals(gone)
    return removed


def revoke_sessions_by_saml(name_id: str, session_index: str = "") -> int:
    """Revoke active sessions matching SAML `name_id` (and `session_index` if provided)."""
    if not name_id:
        return 0
    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        kept: list[dict] = []
        gone: list[str] = []
        for s in sessions:
            if s.get("saml_name_id") == name_id and (not session_index or s.get("saml_session_index") == session_index):
                gone.append(s["id"])
            else:
                kept.append(s)
        if gone:
            _write_atomic(path, _render_sessions_xml(kept, pkce_codes, mfa_challenges), 0o640)
    _forget_seals(gone)
    return len(gone)


def revoke_sessions_by_oidc(user_id: str = "", sid: str = "") -> int:
    """Revoke what an OpenID Connect back-channel logout names: with `sid` the sessions (browser and client) and
    pending PKCE codes of that provider session, limited to `user_id` when the token also named its subject, plus
    that user's sessions stored without any provider sid (they cannot be told apart, so they end too); with only
    `user_id` every session of that user. Returns the count of sessions removed."""
    if not sid:
        return revoke_user_sessions(user_id) if user_id else 0
    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))

        def _named(rec: dict) -> bool:
            if user_id and rec.get("user_id") != user_id:
                return False
            return rec.get("oidc_sid") == sid or (bool(user_id) and not rec.get("oidc_sid"))

        kept = [s for s in sessions if not _named(s)]
        kept_pkce = [p for p in pkce_codes if not _named(p)]
        gone = [s["id"] for s in sessions if _named(s)]
        if gone or len(kept_pkce) != len(pkce_codes):
            _write_atomic(path, _render_sessions_xml(kept, kept_pkce, mfa_challenges), 0o640)
    _forget_seals(gone)
    return len(gone)


def clear_must_change_password(user_id: str) -> None:
    """Clear `must_change_password` on all active sessions for `user_id`."""
    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        changed = False
        for s in sessions:
            if s["user_id"] == user_id and s.get("must_change_password"):
                s["must_change_password"] = False
                changed = True
        if changed:
            _write_atomic(path, _render_sessions_xml(sessions, pkce_codes, mfa_challenges), 0o640)


def confirm_mfa_enrolment(user_id: str, session_id: str | None, *, revoke_others: bool = True) -> int:
    """An enrolment of `user_id` was confirmed in session `session_id` (its new factor's code checked there): that
    session now counts as having passed the second factor, and every other session of the account, its pending PKCE
    codes and MFA challenges are revoked (F-064: a password-only token taken before enrolment never survives it).
    `revoke_others=False` only marks the session (called before the account is stored as enrolled, so the session
    stays valid for the steps that follow). Returns the count of sessions revoked."""
    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        kept: list[dict] = []
        gone: list[str] = []
        for s in sessions:
            if s["user_id"] != user_id or not revoke_others and s["id"] != session_id:
                kept.append(s)
            elif session_id and s["id"] == session_id:
                s["mfa_satisfied"] = True
                s["mfa_enrolled"] = True
                s["mfa_enroll_required"] = False
                kept.append(s)
            else:
                gone.append(s["id"])
        kept_pkce = [p for p in pkce_codes if p["user_id"] != user_id] if revoke_others else pkce_codes
        kept_mfa = [c for c in mfa_challenges if c["user_id"] != user_id] if revoke_others else mfa_challenges
        _write_atomic(path, _render_sessions_xml(kept, kept_pkce, kept_mfa), 0o640)
    _forget_seals(gone)
    return len(gone)


def clear_mfa_enroll_required(user_id: str) -> None:
    """Clear `mfa_enroll_required` on all active sessions for `user_id`."""
    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        changed = False
        for s in sessions:
            if s["user_id"] == user_id and s.get("mfa_enroll_required"):
                s["mfa_enroll_required"] = False
                changed = True
        if changed:
            _write_atomic(path, _render_sessions_xml(sessions, pkce_codes, mfa_challenges), 0o640)


def sync_user_sessions(
    user_id: str,
    *,
    role: str | None = None,
    mfa_enrolled: bool | None = None,
    must_change_password: bool | None = None,
) -> int:
    """Update cached attributes on active sessions for `user_id` and return the count updated."""
    if role is None and mfa_enrolled is None and must_change_password is None:
        return 0
    now = time.time()
    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        updated = 0
        for s in sessions:
            if s["user_id"] != user_id or _is_expired(s, now):
                continue
            changed = False
            if role is not None and s.get("role") != _strip_ctrl(role):
                s["role"] = _strip_ctrl(role)
                changed = True
            if mfa_enrolled is not None and bool(s.get("mfa_enrolled", False)) != bool(mfa_enrolled):
                s["mfa_enrolled"] = bool(mfa_enrolled)
                if bool(mfa_enrolled):
                    s["mfa_enroll_required"] = False
                changed = True
            if must_change_password is not None and bool(s.get("must_change_password", False)) != bool(must_change_password):
                s["must_change_password"] = bool(must_change_password)
                changed = True
            if changed:
                updated += 1
        if updated:
            _write_atomic(path, _render_sessions_xml(sessions, pkce_codes, mfa_challenges), 0o640)
        return updated


def revoke_all_sessions() -> int:
    """Revoke all active sessions atomically and return the count removed."""
    note_sessions_revoked("*")
    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        removed = len(sessions)
        if removed or pkce_codes or mfa_challenges:
            _write_atomic(path, _render_sessions_xml([], [], []), 0o640)
    _forget_seals(everything=True)
    return removed


def list_sessions(user_id: str | None = None) -> list[dict]:
    """Return active (non-expired) sessions, optionally filtered by `user_id`."""
    now = time.time()
    path = _sessions_path()
    with _locked_file(path, readonly=True):
        sessions, _, _ = _parse_sessions_xml(_read_nofollow(path))
    return [
        _public_session(s)
        for s in sessions
        if not _is_expired(s, now) and (user_id is None or s["user_id"] == user_id)
    ]


def create_pkce_code(
    user: dict,
    client_type: str,
    code_challenge: str,
    redirect_uri: str,
    *,
    auth_method: str = "",
    saml_name_id: str = "",
    saml_session_index: str = "",
    oidc_sid: str = "",
    mfa_satisfied: bool = False,
) -> str:
    """Create a 120-second single-use PKCE authorization code bound to `code_challenge` (S256).

    `auth_method` is how the user signed in; with a SAML sign-in the NameID and SessionIndex are carried into the
    client session the code is exchanged for, so SAML single logout also ends it; with an OIDC sign-in the provider's
    session id (`oidc_sid`) is carried the same way, for back-channel logout. `mfa_satisfied` (the sign-in behind
    the code passed the local second factor) is carried into that session too.
    """
    if not code_challenge or not isinstance(code_challenge, str):
        raise SessionError("code_challenge is required")
    if not redirect_uri or not isinstance(redirect_uri, str):
        raise SessionError("redirect_uri is required")

    raw_code = secrets.token_urlsafe(32)
    now = time.time()
    entry = {
        "code_hash": _sha256_hex(raw_code),
        "user_id": str(user.get("id") or user.get("user_id") or ""),
        "username": _strip_ctrl(user.get("username", "")),
        "role": _strip_ctrl(user.get("role", "viewer")),
        "client_type": _strip_ctrl(client_type),
        "code_challenge": _strip_ctrl(code_challenge.strip()),
        "redirect_uri": _strip_ctrl(redirect_uri),
        "expires_at": now + PKCE_TTL_S,
        "auth_method": _strip_ctrl(auth_method),
        "saml_name_id": _strip_ctrl(saml_name_id),
        "saml_session_index": _strip_ctrl(saml_session_index),
        "oidc_sid": _strip_ctrl(oidc_sid),
        "mfa_satisfied": bool(mfa_satisfied),
    }

    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        pkce_codes = [p for p in pkce_codes if now < p["expires_at"]]
        mfa_challenges = [c for c in mfa_challenges if now < c["expires_at"]]
        pkce_codes.append(entry)
        _write_atomic(path, _render_sessions_xml(sessions, pkce_codes, mfa_challenges), 0o640)

    return raw_code


def exchange_pkce_code(
    code: str,
    code_verifier: str,
    client_type: str | None = None,
    redirect_uri: str | None = None,
) -> tuple[str, dict]:
    """Consume a single-use PKCE code, verify S256 `code_verifier`, and issue a client session."""
    if not code or not code_verifier:
        raise SessionError("code and code_verifier are required")
    try:
        target_hash = _sha256_hex(code)
    except (UnicodeEncodeError, AttributeError, TypeError) as exc:
        raise SessionError("invalid PKCE code or verifier") from exc
    now = time.time()
    path = _sessions_path()

    matched: dict | None = None
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        remaining: list[dict] = []
        for p in pkce_codes:
            if now >= p["expires_at"]:
                continue
            if matched is None and hmac.compare_digest(p["code_hash"], target_hash):
                matched = p
                continue  # single-use: always consume on lookup
            remaining.append(p)
        mfa_challenges = [c for c in mfa_challenges if now < c["expires_at"]]
        _write_atomic(path, _render_sessions_xml(sessions, remaining, mfa_challenges), 0o640)

    if matched is None:
        raise SessionError("Invalid or expired authorization code")
    if client_type is not None and matched["client_type"] != client_type:
        raise SessionError("client_type mismatch")
    if redirect_uri is not None and redirect_uri != matched["redirect_uri"]:
        raise SessionError("redirect_uri mismatch")

    try:
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    except (UnicodeEncodeError, AttributeError, TypeError) as exc:
        raise SessionError("invalid PKCE code or verifier") from exc
    if not hmac.compare_digest(expected, matched["code_challenge"]):
        raise SessionError("Invalid code_verifier")

    from . import users

    u = users.get_user(matched["user_id"])
    if u is None or u.get("active") is not True:
        raise SessionError("Account is disabled or missing")
    if second_factor_missing(matched, enrolled=bool(u.get("mfa_enabled", False)), source=u.get("source")):
        raise SessionError("Invalid or expired authorization code")
    pol = load_policy()
    max_age_days = int(pol.get("password", {}).get("max_age_days", 0) or 0)
    expired = users.is_password_expired(u, max_age_days)
    user_stub = {
        "id": u["id"],
        "username": u["username"],
        "role": u["role"],
        "mfa_enabled": bool(u.get("mfa_enabled", False)),
    }
    return create_session(
        user_stub,
        kind="client",
        auth_method="pkce",
        policy=pol,
        must_change_password=bool(u.get("must_change_password")) or expired,
        mfa_enrolled=bool(u.get("mfa_enabled", False)),
        saml_name_id=matched.get("saml_name_id", ""),
        saml_session_index=matched.get("saml_session_index", ""),
        oidc_sid=matched.get("oidc_sid", ""),
        sso_lifetime=matched.get("auth_method", "") in _SSO_AUTH_METHODS or u.get("source", "local") != "local",
        mfa_satisfied=bool(matched.get("mfa_satisfied")),
    )


def create_mfa_challenge(
    user: dict,
    auth_method: str,
    client_type: str = "",
    redirect_uri: str = "",
    code_challenge: str = "",
    state: str = "",
) -> str:
    """Create a 180-second single-use MFA pending challenge token in `sessions.xml`."""
    raw_token = f"mfa_{secrets.token_urlsafe(32)}"
    now = time.time()
    entry = {
        "token_hash": _sha256_hex(raw_token),
        "user_id": str(user.get("id") or user.get("user_id") or ""),
        "username": _strip_ctrl(user.get("username", "")),
        "role": _strip_ctrl(user.get("role", "viewer")),
        "auth_method": _strip_ctrl(auth_method or "local"),
        "client_type": _strip_ctrl(client_type),
        "redirect_uri": _strip_ctrl(redirect_uri),
        "code_challenge": _strip_ctrl(code_challenge),
        "state": _strip_ctrl(state),
        "expires_at": now + MFA_CHALLENGE_TTL_S,
    }
    path = _sessions_path()
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        pkce_codes = [p for p in pkce_codes if now < p["expires_at"]]
        mfa_challenges = [c for c in mfa_challenges if now < c["expires_at"]]
        mfa_challenges.append(entry)
        _write_atomic(path, _render_sessions_xml(sessions, pkce_codes, mfa_challenges), 0o640)
    return raw_token


def peek_mfa_challenge(token: str) -> dict | None:
    """Validate an MFA challenge token without consuming it, returning its payload or None if invalid/expired."""
    if not isinstance(token, str) or not token:
        return None
    target_hash = _sha256_hex(token)
    now = time.time()
    path = _sessions_path()

    matched: dict | None = None
    with _locked_file(path, readonly=True):
        _, _, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        for c in mfa_challenges:
            if now >= c["expires_at"]:
                continue
            if hmac.compare_digest(c["token_hash"], target_hash):
                matched = c
                break

    if matched is None:
        return None
    out = copy.deepcopy(matched)
    out.pop("token_hash", None)
    return out


def consume_mfa_challenge(token: str) -> dict | None:
    """Consume a single-use MFA challenge token, returning its payload or None if invalid/expired."""
    if not isinstance(token, str) or not token:
        return None
    target_hash = _sha256_hex(token)
    now = time.time()
    path = _sessions_path()

    matched: dict | None = None
    with _locked_file(path):
        sessions, pkce_codes, mfa_challenges = _parse_sessions_xml(_read_nofollow(path))
        remaining: list[dict] = []
        for c in mfa_challenges:
            if now >= c["expires_at"]:
                continue
            if matched is None and hmac.compare_digest(c["token_hash"], target_hash):
                matched = c
                continue
            remaining.append(c)
        if matched is not None or len(remaining) != len(mfa_challenges):
            pkce_codes = [p for p in pkce_codes if now < p["expires_at"]]
            _write_atomic(path, _render_sessions_xml(sessions, pkce_codes, remaining), 0o640)

    if matched is None:
        return None
    out = copy.deepcopy(matched)
    out.pop("token_hash", None)
    return out


# Starting an SSO sign-in guesses nothing (its pending store is capped per /64 on its own), and a back-channel logout
# carries a provider-signed token (only refused tokens are counted), so those buckets count each address; every bucket
# that guards a secret counts an IPv6 client by its /64.
_PER_ADDRESS_BUCKETS = frozenset({"saml_login", "oidc_login", "oidc_backchannel_logout"})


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
    """Sliding-window per-IP rate limiter; returns 0 if allowed or retry-after seconds >= 1."""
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
    """Like `check_ip_rate_limit` but records nothing: the retry-after seconds when the bucket is already full, else 0.
    For a route that counts only its failures (it records each one with `check_ip_rate_limit`)."""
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


# ---------- root seals (F-002) ----------
# sessions.xml is the kit server's own file, so the root helper never takes a record there as proof of a sign-in. It
# takes only a session it sealed itself: when the helper checks a local account's password (op enterprise_auth_local)
# it leaves a short-lived grant for that account in a file only root can read or write; the kit server's
# create_session then asks the helper (op session_seal) to turn one grant into a seal on the new token. A record the
# service user writes into sessions.xml has no seal, and a seal needs a password the helper checked. A seal carries the
# account's password stamp (a new password ends it) and goes with every root revocation (clear_seals) and with
# the kit server's sign-out (op session_unseal). The file and its lock are root's alone: no demo folder, no chown.
ROOT_GRANT_TTL_S = MFA_CHALLENGE_TTL_S + 120      # the password step, then the second factor, then the session
_MAX_ROOT_GRANTS_PER_USER = 5
_SEALS_LOCK = threading.RLock()


def _seals_path() -> Path:
    return config.paths().etc / "enterprise" / "session_seals.xml"


class _SealsLock:
    """flock on a root-only lock file beside the seals (policy._locked_file would give its lock to the service user)."""

    def __init__(self, readonly: bool):
        self.readonly = readonly
        self.fd: int | None = None

    def __enter__(self):
        import os
        _SEALS_LOCK.acquire()
        try:
            path = _seals_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            if hasattr(os, "geteuid") and os.fstat(self.fd).st_uid != os.geteuid():
                raise SessionError("the session seals lock is not this process's own")
            try:
                import fcntl
            except ImportError:  # Windows dev PCs: the thread lock only
                fcntl = None
            if fcntl is not None:
                fcntl.flock(self.fd, fcntl.LOCK_SH if self.readonly else fcntl.LOCK_EX)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        import os
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        _SEALS_LOCK.release()
        return False


def _parse_seals_xml(raw: bytes) -> tuple[list[dict], list[dict]]:
    if not raw.strip():
        return [], []
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise SessionError(f"Malformed session seals XML: {exc}") from exc
    if root.tag != "enterprise-session-seals":
        raise SessionError("Invalid session seals root element")
    try:
        grants = [{"user_id": el.attrib.get("user_id", ""), "expires_at": float(el.attrib.get("expires_at", "0")),
                   "factor": el.attrib.get("factor", "done")}
                  for el in root.findall("grant")]
        seals = [{"token_hash": el.attrib.get("token_hash", ""), "user_id": el.attrib.get("user_id", ""),
                  "session_id": el.attrib.get("session_id", ""), "pw_stamp": el.attrib.get("pw_stamp", ""),
                  "expires_at": float(el.attrib.get("expires_at", "0")),
                  "idle_s": float(el.attrib.get("idle_s", "0")),
                  "last_used": float(el.attrib.get("last_used", "0"))} for el in root.findall("seal")]
    except ValueError as exc:
        raise SessionError(f"Malformed session seals XML: {exc}") from exc
    return grants, seals


def _render_seals_xml(grants: list[dict], seals: list[dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-session-seals version="1">']
    for g in grants:
        lines.append(f"  <grant user_id={quoteattr(g['user_id'])} factor={quoteattr(g.get('factor') or 'done')} "
                     f"expires_at={quoteattr(repr(float(g['expires_at'])))}/>")
    for s in seals:
        lines.append(f"  <seal token_hash={quoteattr(s['token_hash'])} user_id={quoteattr(s['user_id'])} "
                     f"session_id={quoteattr(s.get('session_id', ''))} pw_stamp={quoteattr(s.get('pw_stamp', ''))} "
                     f"idle_s={quoteattr(repr(float(s.get('idle_s', 0.0))))} "
                     f"last_used={quoteattr(repr(float(s.get('last_used', 0.0))))} "
                     f"expires_at={quoteattr(repr(float(s['expires_at'])))}/>")
    lines.append("</enterprise-session-seals>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _seal_live(s: dict, now: float) -> bool:
    """The helper's own lifetime of a seal (absolute and idle, from the session policy at seal time), never the kit's."""
    if now >= s["expires_at"]:
        return False
    idle = float(s.get("idle_s") or 0.0)
    return idle <= 0 or now < float(s.get("last_used") or 0.0) + idle


def _live_seals() -> tuple[list[dict], list[dict]]:
    now = time.time()
    grants, seals = _parse_seals_xml(_read_nofollow(_seals_path()))
    return [g for g in grants if now < g["expires_at"]], [s for s in seals if _seal_live(s, now)]


def grant_root_seal(user_id: str, *, factor_pending: bool = False) -> None:
    """Root helper only, right after it checked this local account's password: one session may be sealed for it.
    `factor_pending`: the account has a second factor, so the grant is spent only once the helper has checked that
    too (complete_root_grant, I15)."""
    if not user_id:
        return
    with _SealsLock(readonly=False):
        grants, seals = _live_seals()
        mine = [g for g in grants if g["user_id"] == user_id]
        if len(mine) >= _MAX_ROOT_GRANTS_PER_USER:
            drop = id(min(mine, key=lambda g: g["expires_at"]))
            grants = [g for g in grants if id(g) != drop]
        grants.append({"user_id": user_id, "expires_at": time.time() + ROOT_GRANT_TTL_S,
                       "factor": "pending" if factor_pending else "done"})
        _write_atomic(_seals_path(), _render_seals_xml(grants, seals), 0o600)


def complete_root_grant(user_id: str) -> bool:
    """Root helper only, right after it checked this account's second factor itself: one grant waiting for it may now
    be spent. False when no password check left one."""
    if not user_id:
        return False
    with _SealsLock(readonly=False):
        grants, seals = _live_seals()
        hit = next((g for g in grants if g["user_id"] == user_id and g.get("factor") == "pending"), None)
        if hit is None:
            return False
        hit["factor"] = "done"
        _write_atomic(_seals_path(), _render_seals_xml(grants, seals), 0o600)
    return True


def seal_session(token: str, user_id: str, *, ttl_s: float, session_id: str = "", pw_stamp: str = "",
                 idle_s: float = 0.0) -> bool:
    """Root helper only: spend one live grant of `user_id` on `token`; False when there is none."""
    if not isinstance(token, str) or not token or not user_id:
        return False
    with _SealsLock(readonly=False):
        grants, seals = _live_seals()
        spend = next((g for g in grants if g["user_id"] == user_id and g.get("factor", "done") == "done"), None)
        if spend is None:
            _write_atomic(_seals_path(), _render_seals_xml(grants, seals), 0o600)
            return False
        grants = [g for g in grants if g is not spend]
        target = _sha256_hex(token)
        seals = [s for s in seals if not hmac.compare_digest(s["token_hash"], target)]
        now = time.time()
        seals.append({"token_hash": target, "user_id": user_id, "session_id": str(session_id or ""),
                      "pw_stamp": str(pw_stamp or ""), "expires_at": now + max(0.0, float(ttl_s)),
                      "idle_s": max(0.0, float(idle_s)), "last_used": now})
        _write_atomic(_seals_path(), _render_seals_xml(grants, seals), 0o600)
    return True


def sealed_session(token: str) -> dict | None:
    """Root helper only: the live seal of `token` ({user_id, session_id, pw_stamp, ...}), or None."""
    if not isinstance(token, str) or not token:
        return None
    target = _sha256_hex(token)
    try:
        with _SealsLock(readonly=True):
            _, seals = _live_seals()
    except (OSError, SessionError):
        return None
    return next((dict(s) for s in seals if hmac.compare_digest(s["token_hash"], target)), None)


def use_seal(token: str) -> dict | None:
    """Root helper only: the live seal of `token`, its idle time renewed (each sealed use of the helper), or None.
    A seal past its own idle or absolute time is dropped here."""
    if not isinstance(token, str) or not token:
        return None
    target = _sha256_hex(token)
    try:
        with _SealsLock(readonly=False):
            grants, seals = _live_seals()
            hit = next((s for s in seals if hmac.compare_digest(s["token_hash"], target)), None)
            if hit is not None:
                hit["last_used"] = time.time()
            _write_atomic(_seals_path(), _render_seals_xml(grants, seals), 0o600)
    except (OSError, SessionError):
        return None
    return dict(hit) if hit is not None else None


def sealed_session_user(token: str) -> str | None:
    """Root helper only: the user id the helper sealed `token` for, or None (no seal, expired, or unreadable)."""
    s = sealed_session(token)
    return (s or {}).get("user_id") or None


def clear_seals(user_id: str | None = None, *, token: str | None = None, keep_session_id: str | None = None,
                pw_stamp: str | None = None, session_ids=None) -> int:
    """Root only: drop seals (and grants): all of them, one account's, one token's, or those of `session_ids` (the
    Hub page's revocations). `keep_session_id` keeps that session's seal of `user_id` and stamps it with the new
    `pw_stamp` (the helper's own password change)."""
    target = _sha256_hex(token) if isinstance(token, str) and token else None
    by_session = {str(i) for i in session_ids} if session_ids is not None else None
    with _SealsLock(readonly=False):
        grants, seals = _live_seals()
        kept: list[dict] = []
        for s in seals:
            if by_session is not None:
                gone = s.get("session_id", "") in by_session
            elif target is not None:
                gone = hmac.compare_digest(s["token_hash"], target)
            elif user_id is None:
                gone = True
            elif s["user_id"] != user_id:
                gone = False
            elif keep_session_id and s.get("session_id") == keep_session_id:
                gone = False
                if pw_stamp is not None:
                    s["pw_stamp"] = pw_stamp
            else:
                gone = True
            if not gone:
                kept.append(s)
        if target is None and by_session is None:
            grants = [] if user_id is None else [g for g in grants if g["user_id"] != user_id]
        removed = len(seals) - len(kept)
        _write_atomic(_seals_path(), _render_seals_xml(grants, kept), 0o600)
    return removed


def _ask_root_helper(req: dict) -> None:
    """Kit server side of the seal: one request to the root helper over its socket. No helper (tests, a dev PC) is
    nothing."""
    import json
    import os
    import socket

    sock_path = os.environ.get("FK_SETUP_SOCKET", "/run/filament-kit-setup/setup.sock")
    if demo.is_on() or not hasattr(socket, "AF_UNIX") or not os.path.exists(sock_path):
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            s.connect(sock_path)
            s.sendall(json.dumps(req).encode("utf-8") + b"\n")
            s.shutdown(socket.SHUT_WR)
            while s.recv(65536):
                pass
    except OSError:
        return


_FORGOTTEN: collections.deque = collections.deque(maxlen=4096)


def _forget_seals(session_ids=(), *, everything: bool = False) -> None:
    """Wherever a session record goes (revoke, revoke-all, a user's sessions, the per-user cap, expiry), its root
    seal goes too. Root (the helper, the command line, a restore) drops it here; the kit server, which cannot write
    root's file, asks the helper (op session_seals_forget). The helper drops only what the request can show it may
    (F-113); a seal it keeps for a record that is gone is refused anyway, as the helper matches each seal to its
    record."""
    ids = [str(i) for i in session_ids if i and str(i) not in _FORGOTTEN]
    if not everything and not ids:
        return
    try:
        if everything:
            clear_seals()
        else:
            clear_seals(session_ids=ids)
    except (OSError, SessionError):
        _ask_root_helper({"op": "session_seals_forget", **({"all": True} if everything else {"session_ids": ids})})
    _FORGOTTEN.extend(ids)


def _request_root_seal(raw_token: str) -> None:
    _ask_root_helper({"op": "session_seal", "token": raw_token})


def request_root_unseal(raw_token: str) -> None:
    """The kit server's sign-out: the helper drops the seal of this token (op session_unseal, the token is its own
    proof)."""
    if isinstance(raw_token, str) and raw_token:
        _ask_root_helper({"op": "session_unseal", "token": raw_token, "enterprise_session": raw_token})
