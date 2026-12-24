"""Shared route context, request/auth/audit/body-guard/JSON helpers for Setup Console Enterprise routes."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import html
import logging
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from ... import datastore_mode, demo, event_sink, newnames, pairing, redact
from ...enterprise import ldap_auth, login_gate, pending_cap, policy, rbac, sessions, users

log = logging.getLogger(__name__)

SESSION_COOKIE = sessions.SESSION_COOKIE
_SSO_NONCE_COOKIE = newnames.SSO_NONCE_COOKIE   # __Host-: Secure, Path=/, no Domain (no sibling host can plant one)
_LEGACY_SSO_NONCE_COOKIE = "__Host-fk_sso_nonce"   # the name before the rename: read when the new one is missing; cleared
_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_ACCESS_LEVELS = frozenset({"NA", "RO", "RW"})
_VALID_PROVIDERS = frozenset({"local", "ldap"})
_MAX_PEM_BYTES = 256 * 1024
_MAX_SAML_BYTES = 512 * 1024
_MAX_PENDING_STATES = 1000
_MAX_PENDING_PER_CLIENT = pending_cap.MAX_PENDING_PER_CLIENT
_APP_REDIRECT_URI = "spoolwarden://auth/callback"   # the Android app's PKCE callback (only with S256)
_CLIENT_LOGIN_TTL_S = 300        # how long the "allow this sign-in" page stays valid
# The loopback clients the consent page names. Any other client_type is shown as an unknown client: the caller never
# chooses the words the page shows. A sign-in through the app link (custom scheme) is never named: any phone app can
# register that scheme, so the page says only that an app on the phone asks (there are no App Links yet).
_KNOWN_CLIENTS = frozenset({"pc-sync"})
_CONSENT_COOKIE = newnames.CONSENT_COOKIE   # binds an "allow this sign-in" page to the browser that signed in
_LEGACY_CONSENT_COOKIE = "__Host-fk_consent"   # the name before the rename: read when the new one is missing; cleared
_CONSENT_LOCK = threading.Lock()
_CONSENT: dict[str, dict] = {}   # id -> one pending client sign-in waiting for the user's Allow (single use)
# The one answer every refused console login gets (wrong password, unknown name, locked, refused address), byte for
# byte the root helper's, so the answer never tells which of them it was.
_LOGIN_REFUSED = "Invalid username or password"

_SSO_UI_LOCK = threading.Lock()
_SSO_UI_META: dict[str, dict] = {}

_FORBIDDEN_PROOF_KEYS = frozenset({
    "jwks_override", "ca_pem", "client_secret", "bind_pw", "opener", "before_bind", "enterprise_session",
    "cookie_nonce",
})


def _sanitize_proof(raw: dict) -> dict:
    """Drop internal override and underscore-prefixed keys from client-supplied factor proofs."""
    return {
        k: v
        for k, v in raw.items()
        if isinstance(k, str) and not k.startswith("_") and k not in _FORBIDDEN_PROOF_KEYS
    }


def _admins_local_only_text() -> str:
    from ...station.page import catalogue_text
    return catalogue_text(
        "ent_auth_admins_local_only_denied",
        "Administrator accounts must sign in with a local account.",
    )


def _store_sso_ui_meta(key: str, meta: dict, ttl_s: float = 600.0, *, client: str = "") -> None:
    """Keep a pending SSO sign-in's page state. A full table drops the oldest entry of the client holding the most
    (`pending_cap.pending_victim`), so a flood from many addresses costs the flooders their own, never a newcomer's."""
    now = time.time()
    with _SSO_UI_LOCK:
        for k in [k for k, v in _SSO_UI_META.items() if v.get("exp", 0) <= now]:
            del _SSO_UI_META[k]
        while len(_SSO_UI_META) >= _MAX_PENDING_STATES:
            aged = [(float(v.get("exp", 0)), k, str(v.get("_client") or "")) for k, v in _SSO_UI_META.items()]
            victim = pending_cap.pending_victim(aged, client)
            if victim is None:      # the caller alone holds the most: it pays with its own oldest
                victim = min((a for a in aged if a[2] == client), default=min(aged))[1]
            del _SSO_UI_META[victim]
        _SSO_UI_META[key] = {**meta, "exp": now + ttl_s, "_client": client}


def _pop_sso_ui_meta(key: str) -> dict:
    if not key:
        return {}
    now = time.time()
    with _SSO_UI_LOCK:
        entry = _SSO_UI_META.pop(key, None)
    if not entry or entry.get("exp", 0) <= now:
        return {}
    return entry


async def _in_account_gate(place, fn):
    """Run the engine call `fn` in a worker thread inside the account's `login_gate.account_gate` (waited for on the
    event loop, in the try's lane), sleeping an administrator's slow-down there first; a try the cheap refusal
    already answers, or one that names no account, runs at once. `login_gate.GateFull` is the caller's to answer."""
    if not place.name or place.refuse:
        return await anyio.to_thread.run_sync(fn)
    async with login_gate.account_gate(place.name, place.network, lane=place.lane):
        if place.lane != "proven":   # a network that signed in before carries no account-wide slow-down
            await login_gate.slow_down(place.name, place.slow_down_s)
        return await anyio.to_thread.run_sync(fn)


def _gate_full_reply(message: str) -> JSONResponse:
    """A try refused because too many already wait for its account: the wrong-secret answer, plus when to retry."""
    return JSONResponse({"error": message}, 401, headers={
        "Retry-After": str(max(1, int(-(-users.ADMIN_TARPIT_CAP_S // 1)))), "Cache-Control": "no-store"})


def _check_rate_limit(page, request: Request, bucket: str) -> JSONResponse | None:
    """Return a 429 JSONResponse with Retry-After header when per-IP rate limit is exceeded."""
    pol = policy.load_policy()
    pw_cfg = pol.get("password") or {}
    max_hits = int(pw_cfg.get("ip_rate_max", 20))
    window_s = int(pw_cfg.get("ip_rate_window_s", 300))
    retry_after = sessions.check_ip_rate_limit(page._client_key(request), bucket, max_hits, window_s)
    if retry_after > 0:
        return JSONResponse(
            {"error": "rate limit exceeded", "retry_after": retry_after},
            429,
            headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )
    return None


def _rate_limit_reply(page, request: Request, bucket: str, *, record: bool) -> JSONResponse | None:
    """`_check_rate_limit` for a route that counts only refusals: `record=False` only looks whether the address is
    already over the limit, `record=True` counts one refusal."""
    pol = policy.load_policy()
    pw_cfg = pol.get("password") or {}
    max_hits = int(pw_cfg.get("ip_rate_max", 20))
    window_s = int(pw_cfg.get("ip_rate_window_s", 300))
    check = sessions.check_ip_rate_limit if record else sessions.peek_ip_rate_limit
    retry_after = check(page._client_key(request), bucket, max_hits, window_s)
    if retry_after > 0:
        return JSONResponse(
            {"error": "rate limit exceeded", "retry_after": retry_after},
            429,
            headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )
    return None


def _drop_consents(issuer: str, subject: str, sid: str) -> int:
    """A back-channel logout also ends the client sign-ins still waiting on their consent page: those of the provider
    session `sid` (of the OIDC account holding `subject` at `issuer` when the token named one, with that account's
    sign-ins that carry no sid), or with no sid every one of that account."""
    if not sid and not subject:
        return 0

    def _holder(user: dict) -> bool:
        return user.get("source") == "oidc" and users.subject_matches(user, subject, issuer)

    with _CONSENT_LOCK:
        gone = [k for k, rec in _CONSENT.items()
                if (not subject or _holder(rec["user"]))
                and (not sid or str((rec.get("pkce_kw") or {}).get("oidc_sid") or "") in ({sid, ""} if subject else {sid}))]
        for k in gone:
            del _CONSENT[k]
    return len(gone)


def _effective_candidate_perms(sections: dict, functions: dict | None) -> dict[str, int]:
    """Expand role section + function permissions into a flat `{fn_key: level}` map."""
    perms: dict[str, int] = {fn: rbac.NA for fn in rbac.ALL_FUNCTIONS}
    for sec, fns in rbac.SECTIONS.items():
        if sec in sections and sec != "production":
            raw = sections[sec]
            lvl = rbac.NAME_LEVELS[raw.upper()] if isinstance(raw, str) else int(raw)
            for fn in fns:
                perms[fn] = lvl
    if functions:
        for fn, raw in functions.items():
            if fn in perms:
                perms[fn] = rbac.NAME_LEVELS[raw.upper()] if isinstance(raw, str) else int(raw)
    return perms


def verify_session(token: str) -> dict | None:
    """Validate a browser session token for `setup_page.py`."""
    if not isinstance(token, str) or not token:
        return None
    return sessions.validate_session(token)


def _rbac_schema() -> dict:
    """Narrow editor choices and templates, never the stored roles used for edits."""
    visible = rbac.visible_production_actions()
    sections = rbac.SECTIONS.copy()
    if visible:
        sections["production"] = tuple(key for key in sections["production"] if key in visible)
    else:
        del sections["production"]
    templates = {}
    for name, role in rbac.BUILTIN_ROLES.items():
        templates[name] = {
            **role,
            "sections": {k: v for k, v in role["sections"].items() if k in sections},
            "functions": {k: v for k, v in role["functions"].items() if not k.startswith("production.") or k in visible},
        }
    return {"sections": sections, "builtin_roles": templates}


def _emit(kind: str, subject: dict, data: dict | None = None, *, actor: dict | None = None) -> None:
    """Emit an event safely; never raise into a route handler."""
    try:
        event_sink.emit(kind, subject, data, actor=actor)
    except Exception:  # noqa: BLE001
        log.debug("enterprise event %s skipped", kind, exc_info=True)


def _str_field(body: dict, key: str, *, required: bool = False, max_len: int = 256) -> str | None:
    from ...setup_page import Refused
    val = body.get(key)
    if val is None:
        if required:
            raise Refused(400, f"{key} is required", field=key)
        return None
    if not isinstance(val, str):
        raise Refused(400, f"{key} must be a string", field=key)
    cleaned = val.strip()
    if required and not cleaned:
        raise Refused(400, f"{key} must not be empty", field=key)
    if len(cleaned) > max_len:
        raise Refused(400, f"{key} is too long", field=key)
    return cleaned


def _bool_field(body: dict, key: str) -> bool | None:
    from ...setup_page import Refused
    if key not in body or body[key] is None:
        return None
    val = body[key]
    if not isinstance(val, bool):
        raise Refused(400, f"{key} must be true or false", field=key)
    return val


def _int_field(raw, name: str, *, minimum: int | None = None) -> int | None:
    from ...setup_page import Refused
    if raw in (None, ""):
        return None
    if isinstance(raw, bool):
        raise Refused(400, f"{name} must be a number", field=name)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        raise Refused(400, f"{name} must be a number", field=name) from None
    if minimum is not None and val < minimum:
        raise Refused(400, f"{name} must be at least {minimum}", field=name)
    return val


def _valid_id(raw: str, label: str = "id") -> str:
    from ...setup_page import Refused
    if not isinstance(raw, str) or not _ID_RE.fullmatch(raw):
        raise Refused(400, f"invalid {label}", field=label)
    return raw


def _valid_perm_map(raw, field: str) -> dict | None:
    from ...setup_page import Refused
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise Refused(400, f"{field} must be an object", field=field)
    for k, v in raw.items():
        ok_val = (isinstance(v, str) and v.upper() in _ACCESS_LEVELS) or (
            isinstance(v, int) and not isinstance(v, bool) and v in (0, 1, 2)
        )
        if not isinstance(k, str) or not ok_val:
            raise Refused(400, f"{field} must map keys to NA, RO, or RW", field=field)
    return raw


def _set_session_cookie(resp: Response, token: str, max_age: int | None = None) -> None:
    kw: dict = {"httponly": True, "secure": True, "samesite": "lax", "path": "/"}
    if isinstance(max_age, int) and max_age > 0:
        kw["max_age"] = max_age
    resp.set_cookie(SESSION_COOKIE, token, **kw)


def _set_device_cookie(resp: Response, marker: str, had: str) -> None:
    """The device marker of a full sign-in (users.DEVICE_COOKIE and its old name, P9): set when the browser had none (or another)."""
    if marker and marker != had:
        # both names: the release before the rename reads the old one
        for name in (users.roles_binding.LEGACY_DEVICE_COOKIE, users.DEVICE_COOKIE):
            resp.set_cookie(name, marker, max_age=400 * 86400, httponly=True, secure=True, samesite="lax", path="/")


def _clear_session_cookie(resp: Response) -> None:
    for name in (SESSION_COOKIE, sessions.LEGACY_SESSION_COOKIE):
        resp.delete_cookie(name, path="/", httponly=True, secure=True, samesite="lax")


def _sso_nonce(cookies) -> str:
    """The sign-in nonce cookie's value, new name first, the old name's only when the new one is missing."""
    return cookies.get(_SSO_NONCE_COOKIE) or cookies.get(_LEGACY_SSO_NONCE_COOKIE) or ""


def _delete_sso_nonce(resp: Response, samesite: str | None) -> None:
    """Clear the sign-in nonce cookie under both names."""
    for name in (_SSO_NONCE_COOKIE, _LEGACY_SSO_NONCE_COOKIE):
        resp.delete_cookie(name, path="/", secure=True, httponly=True, samesite=samesite)


def _consent_bind(cookies) -> str:
    """The consent cookie's value, new name first, the old name's only when the new one is missing."""
    return cookies.get(_CONSENT_COOKIE) or cookies.get(_LEGACY_CONSENT_COOKIE) or ""


def _delete_consent(resp: Response) -> None:
    """Clear the consent cookie under both names."""
    for name in (_CONSENT_COOKIE, _LEGACY_CONSENT_COOKIE):
        resp.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")


def _safe_redirect_uri(uri: str | None, challenge_method: str | None = None) -> bool:
    """Allow only `http://127.0.0.1:<port>/...` or `http://localhost:<port>/...`, or exactly the Android app's
    `spoolwarden://auth/callback` when the client asked for PKCE S256 (`challenge_method`)."""
    if not isinstance(uri, str) or not uri:
        return False
    if uri == _APP_REDIRECT_URI:
        return challenge_method == "S256"
    if "\\" in uri or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in uri):
        return False
    parsed = urlparse(uri)
    if parsed.scheme != "http":
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    if parsed.hostname not in ("127.0.0.1", "localhost"):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is None or not (1 <= port <= 65535):
        return False
    return parsed.netloc.lower() == f"{parsed.hostname}:{port}"


def _with_sso_error(path: str, code: str) -> str:
    """`path` (a same-origin path, `_safe_relay_state`) with `sso_error=<code>` added to its query, before any
    fragment: the page the browser returns to says why the provider sign-in was not taken."""
    base, sep, frag = path.partition("#")
    joiner = "&" if "?" in base else "?"
    return f"{base}{joiner}{urlencode({'sso_error': code})}{sep}{frag}"


def _pending_client(page, request: Request) -> str:
    """Whom a pending SSO sign-in counts against: the exact client address (loopback is one client); the IPv6 /64
    is the second, larger limit `pending_cap` applies on top."""
    return page._client_key(request)


def _admit_pending(store: dict, client: str, now: float, exp_at: int) -> bool:
    """Make room in a pending-SSO store for one more entry of `client` (entry[-1]): expired entries go first, then
    the caps of `pending_cap.drops_for` (the address, its IPv6 /64, the whole store). False only when the caller
    itself would have to pay. Hold the store's lock."""
    for k in [k for k, v in store.items() if v[exp_at] <= now]:
        del store[k]
    aged = [(float(n), k, v[-1]) for n, (k, v) in enumerate(store.items())]   # insertion order: oldest first
    try:
        drops = pending_cap.drops_for(aged, client, _MAX_PENDING_STATES)
    except pending_cap.Full:
        return False
    for k in drops:
        store.pop(k, None)
    return True


def _serialize_provider(prov, *, enrolled: bool | None = None) -> dict:
    # `enrolled` is a session-only field: only a signed-in caller's own list carries it
    ui = prov.ui
    out = {
        "id": prov.id,
        "kind": prov.kind.value if hasattr(prov.kind, "value") else str(prov.kind),
        "roles": sorted(prov.roles),
        "phishing_resistant": bool(prov.phishing_resistant),
        "ui": {
            "label_key": ui.label_key,
            "prompt_key": ui.prompt_key,
            "input_kind": ui.input_kind,
            "fields": list(ui.fields),
            "challenge_first": bool(getattr(ui, "challenge_first", False)),
        },
    }
    if enrolled is not None:
        out["enrolled"] = bool(enrolled)
    return out


def _serialize_credential(cred) -> dict:
    return {
        "id": cred.id,
        "user_id": cred.user_id,
        "type": cred.type,
        "state": cred.state,
        "name": cred.name,
        "created_at": cred.created_at.isoformat() if isinstance(cred.created_at, datetime) else cred.created_at,
        "changed_at": cred.changed_at.isoformat() if isinstance(cred.changed_at, datetime) else cred.changed_at,
        "last_used_at": cred.last_used_at.isoformat() if isinstance(cred.last_used_at, datetime) else cred.last_used_at,
        "expires_at": cred.expires_at.isoformat() if isinstance(cred.expires_at, datetime) else cred.expires_at,
    }


def _group_rules_out(cfg: dict) -> list[dict]:
    """The stored group-to-role rules of one SSO section, so the form posts them back instead of an empty list."""
    return [dict(r) for r in (cfg.get("group_rules") or []) if isinstance(r, dict)]


def _redacted_sso(
    pol: dict | None = None,
    *,
    scim_token_set: bool | None = None,
    include_secrets: bool = True,
) -> dict:
    """`scim_token_set` comes from the helper (`enterprise_sso_status`): the token hash is the helper role's."""
    if pol is None:
        pol = policy.load_policy()
    toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
    ldap_cfg = pol.get("ldap") if isinstance(pol.get("ldap"), dict) else {}
    saml_cfg = pol.get("saml") if isinstance(pol.get("saml"), dict) else {}
    oidc_cfg = pol.get("oidc") if isinstance(pol.get("oidc"), dict) else {}
    known = redact.known_values() if include_secrets else ()
    return {
        "ldap": {
            "enabled": bool(toggles.get("ldap_sso", False)),
            "url": redact.text(str(ldap_cfg.get("url") or ""), known) if known else str(ldap_cfg.get("url") or ""),
            "starttls": bool(ldap_cfg.get("starttls", False)),
            "bind_dn": str(ldap_cfg.get("bind_dn") or ""),
            "bind_password_set": bool(users.get_secret("ldap_bind_pw")) if include_secrets else False,
            "base_dn": str(ldap_cfg.get("base_dn") or ""),
            "user_filter": str(ldap_cfg.get("user_filter") or ""),
            "group_attr": str(ldap_cfg.get("group_attr") or ""),
            "group_map": dict(ldap_cfg.get("group_map") or {}),
            "group_rules": _group_rules_out(ldap_cfg),
            "default_role": str(ldap_cfg.get("default_role") or "viewer"),
            "jit_provision": bool(ldap_cfg.get("jit_provision", True)),
            "verify_tls": bool(ldap_cfg.get("verify_tls", True)),
        },
        "saml": {
            "enabled": bool(toggles.get("saml_sso", False)),
            "sp_base_url": str(saml_cfg.get("sp_base_url") or ""),
            "idp_entity_id": str(saml_cfg.get("idp_entity_id") or ""),
            "idp_sso_url": redact.text(str(saml_cfg.get("idp_sso_url") or ""), known) if known else str(saml_cfg.get("idp_sso_url") or ""),
            "idp_slo_url": redact.text(str(saml_cfg.get("idp_slo_url") or ""), known) if known else str(saml_cfg.get("idp_slo_url") or ""),
            "idp_cert_set": bool(str(saml_cfg.get("idp_cert_pem") or "").strip()),
            "idp_certs_count": len([c for c in (saml_cfg.get("idp_certs_pem") or []) if str(c).strip()]),
            "sp_key_set": bool(users.get_secret("saml_sp_key")) if include_secrets else False,
            "role_attr": str(saml_cfg.get("role_attr") or "groups"),
            "group_map": dict(saml_cfg.get("group_map") or {}),
            "group_rules": _group_rules_out(saml_cfg),
            "default_role": str(saml_cfg.get("default_role") or "viewer"),
            "jit_provision": bool(saml_cfg.get("jit_provision", True)),
        },
        "oidc": {
            "enabled": bool(toggles.get("oidc_sso", False)),
            "issuer_url": redact.text(str(oidc_cfg.get("issuer_url") or ""), known) if known else str(oidc_cfg.get("issuer_url") or ""),
            "client_id": str(oidc_cfg.get("client_id") or ""),
            "client_secret_set": bool(users.get_secret("oidc_client_secret")) if include_secrets else False,
            "redirect_uri": redact.text(str(oidc_cfg.get("redirect_uri") or ""), known) if known else str(oidc_cfg.get("redirect_uri") or ""),
            "scopes": str(oidc_cfg.get("scopes") or "openid profile email groups"),
            "groups_claim": str(oidc_cfg.get("groups_claim") or "groups"),
            "group_map": dict(oidc_cfg.get("group_map") or {}),
            "group_rules": _group_rules_out(oidc_cfg),
            "default_role": str(oidc_cfg.get("default_role") or "viewer"),
            "jit_provision": bool(oidc_cfg.get("jit_provision", True)),
        },
        "scim": {
            "enabled": bool(toggles.get("scim_enabled", False)),
            "token_set": scim_token_set,
        },
    }


def _pkce_consent_reply(user: dict, client_type: str, code_challenge: str, redirect_uri: str, state: str,
                        json_extra: dict | None = None, *, source_session: str = "", source_token: str = "",
                        **pkce_kw) -> Response:
    """The one place a client sign-in (PC sync, Android, any loopback client) gets its PKCE code: never at once,
    only after the user allows it on the consent page (`/auth/client-login/consent`). Every route that signs a
    client in (client-login, the SAML ACS, the OIDC callback, MFA verify) calls this instead of issuing the code.
    The pending record is single use, lives _CLIENT_LOGIN_TTL_S, and is bound to this browser by a cookie.
    `source_session` is the browser session it came from (client-login): Allow needs that session still alive."""
    now = time.time()
    rec_id, bind = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    rec = {"user": dict(user), "client_type": client_type or "client", "code_challenge": code_challenge.strip(),
           "redirect_uri": redirect_uri.strip(), "state": state or "", "bind": bind,
           "exp": now + _CLIENT_LOGIN_TTL_S, "pkce_kw": pkce_kw, "source_session": source_session,
           "source_token": source_token}
    with _CONSENT_LOCK:
        for k in [k for k, v in _CONSENT.items() if v["exp"] <= now]:
            del _CONSENT[k]
        while len(_CONSENT) >= _MAX_PENDING_STATES:   # every entry follows a completed sign-in
            del _CONSENT[next(iter(_CONSENT))]
        _CONSENT[rec_id] = rec
    url = f"/auth/client-login/consent?{urlencode({'id': rec_id})}"
    if json_extra is not None:
        resp: Response = JSONResponse({**json_extra, "redirect_uri": url}, headers={"Cache-Control": "no-store"})
    else:
        resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(_CONSENT_COOKIE, bind, max_age=_CLIENT_LOGIN_TTL_S, path="/", secure=True, httponly=True,
                    samesite="lax")
    return resp


def _consent_record(request: Request, rec_id: str, *, pop: bool) -> dict:
    from ...setup_page import Refused
    bind = _consent_bind(request.cookies)
    with _CONSENT_LOCK:
        rec = _CONSENT.get(rec_id or "")
        if rec is None or not bind or not secrets.compare_digest(rec["bind"], bind):
            rec = None
        elif pop:
            del _CONSENT[rec_id]
    if rec is None or rec["exp"] <= time.time():
        raise Refused(403, "this sign-in request has expired; start it again from the app")
    return rec


def _consent_page(rec_id: str, rec: dict) -> HTMLResponse:
    """The page that names the client and its local port and asks the signed-in user to allow the sign-in; the
    code is issued only by its same-origin POST, so a link alone (from a local program) gets no code."""
    from ...setup_page import HEADERS
    from ...station.page import catalogue_text
    redirect_uri = rec["redirect_uri"]
    parsed = urlparse(redirect_uri)
    app = redirect_uri == _APP_REDIRECT_URI
    username = str(rec["user"].get("username") or "")
    esc = html.escape
    kind = str(rec.get("client_type") or "")
    if app:
        ask = catalogue_text(
            "ent_client_login_ask_app",
            "An app on your phone asks to sign in as {user} through the sign-in link {host}.",
            host=f"{parsed.scheme}://{parsed.netloc}", user=username,
        )
    else:
        if kind in _KNOWN_CLIENTS:
            client_name = catalogue_text("ent_client_kind_pc_sync", "{product} desktop sync")
        else:
            client_name = catalogue_text("ent_client_kind_unknown", "an unknown client")
        ask = catalogue_text(
            "ent_client_login_ask",
            "A program on this computer ({client}, {host} port {port}) asks to sign in as {user}.",
            client=client_name, host=str(parsed.hostname or ""), port=str(parsed.port or ""), user=username,
        )
    title = catalogue_text("ent_client_login_title", "Allow this sign-in?")
    body = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{esc(title)}</title></head>"
        f"<body><main><h1>{esc(title)}</h1><p>{esc(ask)}</p>"
        f"<p>{esc(catalogue_text('ent_client_login_warn', 'Allow it only if you started this sign-in yourself just now.'))}</p>"
        "<form method='post' action='/auth/client-login/consent'>"
        f"<input type='hidden' name='id' value='{esc(rec_id, quote=True)}'>"
        f"<button type='submit'>{esc(catalogue_text('ent_client_login_allow', 'Allow'))}</button></form>"
        f"<p><a href='/setup'>{esc(catalogue_text('ent_client_login_cancel', 'Cancel'))}</a></p>"
        "</main></body></html>"
    )
    target = _APP_REDIRECT_URI.split("//")[0] if app else f"http://{parsed.netloc}"
    csp = HEADERS["Content-Security-Policy"].replace("form-action 'none'", f"form-action 'self' {target}")
    # the form's POST must carry this origin (guard_auth's Origin check): no-referrer would send "null"
    return HTMLResponse(body, headers={**HEADERS, "Content-Security-Policy": csp, "Referrer-Policy": "same-origin"})


@dataclass(frozen=True)
class EnterpriseRouteCtx:
    """Shared route context holding `page` and request/auth/audit/body-guard/JSON helpers."""

    page: Any

    def g(self, fn):
        return self.page.guard(fn, write=False)

    def w(self, fn, body_limit: int | None = None):
        return self.page.guard(fn, write=True, body_limit=body_limit)

    def emit(self, kind: str, subject: dict, data: dict | None = None, *, actor: dict | None = None) -> None:
        _emit(kind, subject, data, actor=actor)

    def check_rate_limit(self, request: Request, bucket: str) -> JSONResponse | None:
        return _check_rate_limit(self.page, request, bucket)

    def rate_limit_reply(self, request: Request, bucket: str, *, record: bool) -> JSONResponse | None:
        return _rate_limit_reply(self.page, request, bucket, record=record)

    def pending_client(self, request: Request) -> str:
        return _pending_client(self.page, request)

    def guard_auth(self, fn, *, check_origin: bool = False, sign_in: bool = False, page_route: bool = False):
        """`sign_in`: a sign-in surface, which checks the store (`signin.store_check`) before it answers and answers
        503 `ent_db_unavailable` while the store is down; `page_route`: a browser opens it, so a browser gets the
        503 as a plain page."""
        from ...setup_page.auth_gate import db_unavailable_body, db_unavailable_headers
        from ...setup_page.proxy import auth_settings, sign_in_gate
        from ...setup_page.refusal_log import log_refusal
        from ...setup_page import (
            BAD_HOST,
            HOME_ONLY,
            Refused,
            _store_error_json,
            db_unavailable_reply,
            trusted_proxy_nets,
        )
        page = self.page

        async def answer(request: Request):
            try:
                if request.url.path.startswith("/api/"):
                    scheme, _, tok = request.headers.get("authorization", "").partition(" ")
                    raw_tok = tok.strip() if scheme.lower() == "bearer" and tok.strip() else None
                    if raw_tok:
                        got = await anyio.to_thread.run_sync(pairing.authorize, raw_tok)
                        if got is not None and got[1] == "web":
                            return JSONResponse(
                                {"error": "forbidden", "message": "the web unit's token is for the web unit's routes only"},
                                403,
                            )
                await anyio.to_thread.run_sync(trusted_proxy_nets)     # any reread off the event loop
                if not await anyio.to_thread.run_sync(page._lan, request):
                    return JSONResponse({"error": HOME_ONLY}, 403)
                if not await anyio.to_thread.run_sync(page._host_ok, request):
                    return JSONResponse({"error": BAD_HOST}, 403)
                if check_origin and request.method in ("POST", "DELETE") and not page._origin_ok(request):
                    return JSONResponse({"error": "bad origin"}, 403)
                ent_on, _damaged = await anyio.to_thread.run_sync(sign_in_gate)
                if not ent_on:
                    return JSONResponse({"error": "enterprise_disabled"}, 404)
                request.state.store_break_glass = False
                if sign_in:
                    from ...enterprise.auth import signin as ent_signin
                    from ...enterprise.store.errors import SchemaIncompatibleError, StoreUnavailable
                    try:
                        store_up = await anyio.to_thread.run_sync(ent_signin.store_check)
                    except StoreUnavailable as exc:
                        if isinstance(exc, SchemaIncompatibleError):
                            raise
                        return db_unavailable_reply(request, page=page_route, exc=exc)
                    # break-glass login="off" with the store down: multi-user login is overlaid off, so the route
                    # answers as it does then and reads no session
                    request.state.store_break_glass = not store_up
                raw_sess = sessions.session_token(request.cookies)
                if isinstance(raw_sess, str) and raw_sess and not request.state.store_break_glass:
                    sess = await anyio.to_thread.run_sync(sessions.validate_session, raw_sess)
                    if sess is not None:
                        pol = await anyio.to_thread.run_sync(policy.load_policy)
                        denied = await anyio.to_thread.run_sync(
                            self.admin_login_denied, request, pol, sess, sess.get("auth_method") or "session"
                        )
                        if denied is not None:
                            return denied
                        sess_restrictions = tuple(sess.get("restrictions") or ())
                        if sess_restrictions:
                            from ...enterprise.auth import restrictions as ent_restrictions
                            if not ent_restrictions.allowed_during_restriction(
                                "hub", request.method, request.url.path, sess_restrictions
                            ):
                                code = ent_restrictions.denial_code(sess_restrictions)
                                if code == "must_change_password":
                                    return JSONResponse(
                                        {"error": "password_change_required", "password_change_required": True},
                                        403,
                                        headers={"Cache-Control": "no-store"},
                                    )
                                if code == "mfa_enroll_required":
                                    return JSONResponse(
                                        {"error": "mfa_enroll_required", "mfa_enroll_required": True},
                                        403,
                                        headers={"Cache-Control": "no-store"},
                                    )
                                return JSONResponse(
                                    {"error": code, code: True},
                                    403,
                                    headers={"Cache-Control": "no-store"},
                                )
                await anyio.to_thread.run_sync(auth_settings)   # the route needs the settings: damaged ones refuse here
                return await fn(request)
            except Refused as e:
                if e.status == 503 and e.extra.get("code") == "ent_db_unavailable":
                    return JSONResponse(db_unavailable_body(e), 503, headers=db_unavailable_headers(e))
                return JSONResponse({"error": e.response_error(), **e.extra}, e.status, headers={"Cache-Control": "no-store"})
            except demo.DemoError as e:
                return JSONResponse({"error": e.message, "code": e.code}, 409)
            except KeyError as e:
                return JSONResponse(
                    {"error": "provider_unknown", "code": "provider_unknown", "message": f"unknown provider: {e}"},
                    400,
                    headers={"Cache-Control": "no-store"},
                )
            except Exception as exc:  # noqa: BLE001
                mapped = _store_error_json(exc)
                if mapped is not None:
                    return mapped
                status = getattr(exc, "status", None)
                code = getattr(exc, "code", None)
                if status is not None or code is not None:
                    return JSONResponse(
                        {"error": str(code or exc), "code": str(code or "bad_request"), "message": str(exc)},
                        int(status or 400),
                        headers={"Cache-Control": "no-store"},
                    )
                log.exception("auth %s", request.url.path)
                return JSONResponse({"error": "internal error"}, 500)

        @datastore_mode.one_settings_reading
        async def route(request: Request):
            response = await answer(request)
            log_refusal(request, response)
            return response
        return route

    def hub_client_ctx(self, request: Request, *, kind: str = "browser", surface: str = "hub", client_type: str = "hub"):
        from ...enterprise.auth.types import ClientContext
        client_ip = self.page._effective_client_ip(request)
        device_marker = users.roles_binding.device_cookie_marker(request.cookies)
        net = users.client_network(client_ip) if client_ip else ""
        return ClientContext(
            kind=kind,
            surface=surface,
            client_type=client_type or "hub",
            client_ip=client_ip,
            user_agent=request.headers.get("user-agent", ""),
            network=net,
            device_marker=device_marker,
            origin=request.headers.get("origin", ""),
        )

    def session_principal(self, request: Request) -> tuple[str, dict, object]:
        from ...setup_page import Refused, _principal_from_session_dict
        token = sessions.session_token(request.cookies)
        if not isinstance(token, str) or not token:
            raise Refused(401, "authentication required")
        sess = sessions.validate_session(token)
        if not sess:
            raise Refused(401, "authentication required")
        role_id = str(sess.get("role") or "")
        perms = rbac.effective_permissions(role_id) if role_id else {}
        principal = _principal_from_session_dict(sess, perms)
        return token, sess, principal

    def admin_login_denied(self, request: Request, pol: dict, user: dict, method: str) -> JSONResponse | None:
        if not rbac.is_admin_role(user.get("role", "")):
            return None
        allowlist = (pol.get("network") or {}).get("admin_allowlist") or []
        if allowlist and not self.page._admin_ip_allowed(request, allowlist):
            username = str(user.get("username") or "")
            self.emit(
                "auth.login_failed",
                {"type": "hub", "id": username or method},
                {"username": username, "method": method, "ip": self.page._client_key(request), "reason": "admin_ip_denied"},
            )
            return JSONResponse({"error": "admin_ip_denied"}, 403)
        return None

    def extract_pkce_from_body_or_query(self, request: Request, body: dict | None = None) -> dict | None:
        from ...setup_page import Refused
        src = body or {}
        q = request.query_params
        redirect_uri = src.get("redirect_uri") if isinstance(src.get("redirect_uri"), str) else (q.get("redirect_uri") or "")
        code_challenge = src.get("code_challenge") if isinstance(src.get("code_challenge"), str) else (q.get("code_challenge") or "")
        if not redirect_uri and not code_challenge:
            return None
        challenge_method = (
            src.get("code_challenge_method")
            if isinstance(src.get("code_challenge_method"), str)
            else q.get("code_challenge_method")
        )
        if not _safe_redirect_uri(redirect_uri, challenge_method):
            raise Refused(400, "invalid redirect_uri", field="redirect_uri")
        if not isinstance(code_challenge, str) or not code_challenge.strip():
            raise Refused(400, "code_challenge is required", field="code_challenge")
        state = src.get("state") if isinstance(src.get("state"), str) else (q.get("state") or "")
        client_type = (
            src.get("client_type")
            if isinstance(src.get("client_type"), str) and src.get("client_type").strip()
            else (q.get("client_type") or "client")
        ).strip()
        return {
            "redirect_uri": redirect_uri.strip(),
            "code_challenge": code_challenge.strip(),
            "state": state,
            "client_type": client_type,
        }

    def outcome_user_dict(self, outcome) -> dict:
        sess = outcome.session or {}
        prin = outcome.principal
        restrictions = list(outcome.restrictions or (prin.restrictions if prin is not None else ()) or sess.get("restrictions") or ())
        return {
            "id": prin.id if prin is not None else str(sess.get("user_id") or ""),
            "username": prin.username if prin is not None else str(sess.get("username") or ""),
            "role": prin.role_id if prin is not None else str(sess.get("role") or ""),
            "source": prin.source if prin is not None else str(sess.get("source") or "local"),
            "auth_method": prin.auth_method if prin is not None else str(sess.get("auth_method") or "local"),
            "aal": prin.assurance.aal if prin is not None else int(sess.get("aal") or 1),
            "amr": list(prin.assurance.amr) if prin is not None else list(sess.get("amr") or ()),
            "restrictions": restrictions,
            "mfa_enroll_required": ("enrol_factor" in restrictions) or bool(sess.get("mfa_enroll_required")),
            "must_change_password": ("change_password" in restrictions) or bool(sess.get("must_change_password")),
        }

    def format_hub_outcome(
        self,
        request: Request,
        outcome,
        *,
        pkce_params: dict | None = None,
        json_response: bool = True,
        redirect_to: str = "/setup",
        delete_sso_cookie: str | None = None,
        mfa_error: bool = False,
    ) -> Response:
        had_device = users.roles_binding.device_cookie_marker(request.cookies)
        state = outcome.state
        if state == "REFUSED":
            status = int(outcome.http_status or 401)
            code = outcome.error_code or ("ent_db_unavailable" if status == 503 else "invalid_credentials")
            if status == 503 and getattr(outcome, "datastore_refusal", None):
                from ...setup_page.auth_gate import _helper_refusal_json
                return _helper_refusal_json(outcome.datastore_refusal)
            if status == 503 or code == "ent_db_unavailable":
                from ...setup_page.auth_gate import db_unavailable_body, db_unavailable_headers
                busy = getattr(outcome, "busy_reason", "")
                headers = db_unavailable_headers(outcome) if busy else {"Cache-Control": "no-store"}
                return JSONResponse(db_unavailable_body(outcome), 503, headers=headers)
            if code == "admins_local_only":
                return JSONResponse(
                    {"error": "admins_local_only", "code": "admins_local_only", "message": _admins_local_only_text()},
                    403,
                    headers={"Cache-Control": "no-store"},
                )
            if code == "admin_ip_denied" and status == 403:
                return JSONResponse({"error": "admin_ip_denied"}, 403, headers={"Cache-Control": "no-store"})
            if code == "step_up_unavailable" and not json_response and not pkce_params:
                # a provider sign-in again that still fell short: the browser goes back to the page it left, which
                # says so; the session it already had stays as it was
                resp = RedirectResponse(_with_sso_error(redirect_to, code), status_code=302)
                if delete_sso_cookie:
                    _delete_sso_nonce(resp, delete_sso_cookie)
                return resp
            if status == 429:
                retry_after = max(1, int(outcome.retry_after_s or 1))
                return JSONResponse(
                    {"error": "account is temporarily locked due to failed attempts" if code == "account_locked" else "rate limit exceeded",
                     "code": code, "retry_after": retry_after},
                    429,
                    headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
                )
            msg = (
                "invalid or expired MFA challenge" if code == "invalid_mfa_token" else
                "invalid MFA code" if mfa_error and status == 401 else
                _LOGIN_REFUSED if status == 401 else
                code
            )
            hdrs = {"Cache-Control": "no-store"}
            if outcome.retry_after_s > 0:
                hdrs["Retry-After"] = str(max(1, int(outcome.retry_after_s)))
            # a 401 is one uniform answer (a wrong name, a wrong password and a locked account read the same): its
            # reason code stays in the audit event, never in the body
            body = {"error": msg} if status == 401 else {"error": msg, "code": code}
            return JSONResponse(body, status, headers=hdrs)

        if state == "CHALLENGE":
            ch = outcome.challenge
            ch_dict = (
                {
                    "provider_id": ch.provider_id,
                    "input_kind": ch.input_kind,
                    "data": dict(ch.data or {}),
                    "expires_at": ch.expires_at.isoformat() if isinstance(ch.expires_at, datetime) else ch.expires_at,
                }
                if ch is not None else None
            )
            return JSONResponse(
                {
                    "ok": True,
                    "state": "CHALLENGE",
                    "pending_ref": outcome.pending_ref,
                    "challenge": ch_dict,
                    "options": list(outcome.options),
                },
                headers={"Cache-Control": "no-store"},
            )

        if state == "NEED":
            return JSONResponse(
                {
                    "ok": True,
                    "state": "NEED",
                    "mfa_required": True,
                    "mfa_token": outcome.pending_ref,
                    "pending_ref": outcome.pending_ref,
                    "options": list(outcome.options),
                },
                headers={"Cache-Control": "no-store"},
            )

        user_dict = self.outcome_user_dict(outcome)
        sess = outcome.session or {}
        restrictions = tuple(user_dict["restrictions"])
        must_change = bool(user_dict["must_change_password"])
        mfa_enroll = bool(user_dict["mfa_enroll_required"])

        eff_pkce = pkce_params
        if eff_pkce is None and sess.get("redirect_uri") and sess.get("code_challenge"):
            eff_pkce = {
                "redirect_uri": str(sess["redirect_uri"]),
                "code_challenge": str(sess["code_challenge"]),
                "state": str(sess.get("state") or ""),
                "client_type": str(sess.get("client_type") or "client"),
            }

        if eff_pkce is not None and not restrictions and not mfa_enroll and not must_change:
            payload = {"ok": True, "user": user_dict}
            use_json = json_response
            resp = _pkce_consent_reply(
                user_dict,
                eff_pkce["client_type"],
                eff_pkce["code_challenge"],
                eff_pkce["redirect_uri"],
                eff_pkce["state"],
                payload if use_json else None,
                source_session=str(sess.get("id") or ""),
                source_token=outcome.session_token,
                auth_method=str(user_dict.get("auth_method") or "local"),
                amr=tuple(user_dict.get("amr") or ()),
                aal=int(user_dict.get("aal") or 1),
                phishing_resistant=bool(sess.get("phishing_resistant")),
                auth_time=sess.get("auth_time"),
                idp_acr=str(sess.get("idp_acr") or ""),
                saml_name_id=str(sess.get("saml_name_id") or ""),
                saml_session_index=str(sess.get("saml_session_index") or ""),
                oidc_sid=str(sess.get("oidc_sid") or ""),
                mfa_satisfied=int(user_dict.get("aal") or 1) >= 2,
            )
            if outcome.session_token:
                _set_session_cookie(resp, outcome.session_token, int(sess.get("idle_s") or 28800))
            if outcome.device_marker:
                _set_device_cookie(resp, outcome.device_marker, had_device)
            if delete_sso_cookie:
                _delete_sso_nonce(resp, delete_sso_cookie)
            return resp

        if json_response:
            payload = {"ok": True, "user": user_dict}
            if mfa_enroll:
                payload["mfa_enroll_required"] = True
            if must_change:
                payload["must_change_password"] = True
            if "enrol_phr" in restrictions:
                payload["phr_enroll_required"] = True
            if restrictions:
                payload["restrictions"] = list(restrictions)
            resp: Response = JSONResponse(payload, headers={"Cache-Control": "no-store"})
        else:
            resp = RedirectResponse(redirect_to, status_code=302)
        if outcome.session_token:
            _set_session_cookie(resp, outcome.session_token, int(sess.get("idle_s") or 28800))
        if outcome.device_marker:
            _set_device_cookie(resp, outcome.device_marker, had_device)
        if delete_sso_cookie:
            _delete_sso_nonce(resp, delete_sso_cookie)
        return resp
