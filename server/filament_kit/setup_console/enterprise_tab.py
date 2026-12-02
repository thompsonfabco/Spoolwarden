"""Enterprise authentication, RBAC, SSO (LDAP / SAML), certificate management, and activity routes.

Setup Console routes (mounted under /setup/api by setup_console/__init__.py):
    GET  /enterprise/overview                 module state, toggles, policy, counts, cert summary, RBAC schema
    POST /enterprise/toggles                  update feature toggles & session/password policy
    GET  /enterprise/users                    list local/enterprise users
    POST /enterprise/users                    create user
    POST /enterprise/users/{user_id}          update user
    POST /enterprise/users/{user_id}/password set user password
    POST /enterprise/users/{user_id}/delete   delete user
    POST /enterprise/users/{user_id}/mfa-enrol-code  issue a single-use MFA enrolment code
    GET  /enterprise/roles                    list custom & built-in roles
    POST /enterprise/roles                    create or update custom role
    POST /enterprise/roles/{role_id}/delete   delete custom role
    GET  /enterprise/sessions                 list active sessions
    POST /enterprise/sessions/{session_id}/revoke  revoke an active session
    GET  /enterprise/sso                      redacted LDAP & SAML configuration
    POST /enterprise/ldap                     save LDAP configuration
    POST /enterprise/ldap/test                test LDAP connection
    POST /enterprise/ldap/claim               re-key the LDAP accounts of a renamed directory host (F-120)
    POST /enterprise/ldap/sync                run one LDAP sync pass; confirm=true applies a stopped pass (F-070)
    POST /enterprise/saml                     save SAML configuration
    POST /enterprise/saml/idp-metadata        import SAML IdP metadata
    POST /enterprise/saml/sp-key              generate SAML SP keypair
    GET  /enterprise/certs                    inspect Hub TLS certificate
    POST /enterprise/certs/renew              renew self-signed Hub TLS certificate
    POST /enterprise/certs/csr                generate CSR
    POST /enterprise/certs/upload             upload PEM cert / key / chain
    POST /enterprise/certs/ca                 install or remove Enterprise CA bundle
    GET  /enterprise/activity                 filtered enterprise/auth activity events

Root auth routes (mounted at app root by setup_page.py via auth_routes(page)):
    GET  /auth/login                          minimal CSP-safe login page
    POST /auth/login                          local or LDAP login (sets __Host-fk_session cookie)
    POST /auth/logout                         clear __Host-fk_session cookie and revoke session
    GET  /auth/me                             current authenticated session user
    GET  /auth/client-login                   PKCE interactive login for Android / PC-Sync (signed-in browser)
    GET  /auth/client-login/consent           "allow this sign-in?" page every client sign-in passes through
    POST /auth/client-login/consent           the user allowed it: issue the PKCE code and redirect to the client
    GET  /auth/saml/metadata.xml              SP SAML metadata
    GET  /auth/saml/login                     initiate SAML SSO redirect
    POST /auth/saml/acs                       SAML Assertion Consumer Service
    POST /auth/saml/logout                    SAML logout
    POST /auth/oidc/backchannel-logout        OpenID Connect back-channel logout (the provider's signed logout_token)
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import html
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from urllib.parse import parse_qs, urlencode, urlparse

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .. import alerts_api, config, demo, event_sink, events, http_body, modules, pairing, redact
from ..enterprise import certs, ldap_auth, login_gate, pending_cap, policy, rbac, saml_auth, sessions, users

log = logging.getLogger(__name__)

SESSION_COOKIE = sessions.SESSION_COOKIE
_SSO_NONCE_COOKIE = "__Host-fk_sso_nonce"   # __Host-: Secure, Path=/, no Domain (no sibling host can plant one)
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
_CONSENT_COOKIE = "__Host-fk_consent"   # binds an "allow this sign-in" page to the browser that signed in
_CONSENT_LOCK = threading.Lock()
_CONSENT: dict[str, dict] = {}   # id -> one pending client sign-in waiting for the user's Allow (single use)
# The one answer every refused console login gets (wrong password, unknown name, locked, refused address), byte for
# byte the root helper's, so the answer never tells which of them it was.
_LOGIN_REFUSED = "Invalid username or password"

_SSO_UI_LOCK = threading.Lock()
_SSO_UI_META: dict[str, dict] = {}


def _admins_local_only_text() -> str:
    from ..station.page import catalogue_text
    return catalogue_text(
        "ent_auth_admins_local_only_denied",
        "Administrator accounts must sign in with a local account.",
    )


def _db_unavailable_text() -> str:
    from ..station.page import catalogue_text
    return catalogue_text(
        "ent_db_unavailable_banner",
        "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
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


def _oidc_refused(status: int, message: str, err: Exception):
    """A fixed reply with a reference for anonymous OIDC callers; the IdP's or the policy's detail goes to the log."""
    from ..setup_page import Refused
    ref = secrets.token_hex(6)
    log.warning("OIDC sign-in refused (ref %s): %s", ref, err)
    return Refused(status, message, ref=ref)


def _effective_candidate_perms(sections: dict, functions: dict | None) -> dict[str, int]:
    """Expand role section + function permissions into a flat `{fn_key: level}` map."""
    perms: dict[str, int] = {fn: rbac.NA for fn in rbac.ALL_FUNCTIONS}
    for sec, fns in rbac.SECTIONS.items():
        if sec in sections:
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
    """Return RBAC sections and built-in roles."""
    return {
        "sections": rbac.SECTIONS,
        "builtin_roles": rbac.BUILTIN_ROLES,
    }


def _emit(kind: str, subject: dict, data: dict | None = None, *, actor: dict | None = None) -> None:
    """Emit an event safely; never raise into a route handler."""
    try:
        event_sink.emit(kind, subject, data, actor=actor)
    except Exception:  # noqa: BLE001
        log.debug("enterprise event %s skipped", kind, exc_info=True)


_AUDIT_TOGGLES = ("siem_forwarding", "activity_audit")


async def _before_audit_change(before: dict, req: dict) -> None:
    """Before a change that switches SIEM forwarding or activity audit off, or moves forwarding to another target, the
    change is recorded and sent now to the target set now (the change itself stops or moves forwarding, so this is
    the only moment that target can hear of it). Switching forwarding on for the first time starts its cursor. What
    the change does is read from the policy the helper will save (the same merge, normalized), so no spelling or
    order of the request gets past it."""
    from ..enterprise import siem
    try:
        after = siem.effective_policy(before, req)
        siem.check_target(after.get("siem") or {})
    except (siem.SectionError, ValueError, TypeError):
        return                                  # the helper refuses it (and records the attempt): nothing changes
    cur, new = before.get("toggles") or {}, after.get("toggles") or {}
    if new.get("siem_forwarding") and not cur.get("siem_forwarding"):
        await anyio.to_thread.run_sync(siem.mark_start)
    off = [k for k in _AUDIT_TOGGLES if cur.get(k) and not new.get(k)]
    moved = bool(cur.get("siem_forwarding")) and bool(siem.delivery_changes(before, after))   # target, proxy, ...
    if not off and not moved:
        return
    changes = siem.policy_changes(before, after)
    if not cur.get("siem_forwarding"):          # nothing forwards now: the notice is only recorded
        event_sink.emit("enterprise.policy_changed", {"type": "hub", "id": "enterprise"},
                        {"setting": ",".join(off), "state": "disabling", "changes": changes})
        return
    await anyio.to_thread.run_sync(lambda: siem.notice(",".join(off) or "siem_target",
                                                       "disabling" if off else "retargeting", changes,
                                                       subject_id="siem" if not off else "enterprise"))


def _str_field(body: dict, key: str, *, required: bool = False, max_len: int = 256) -> str | None:
    from ..setup_page import Refused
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
    from ..setup_page import Refused
    if key not in body or body[key] is None:
        return None
    val = body[key]
    if not isinstance(val, bool):
        raise Refused(400, f"{key} must be true or false", field=key)
    return val


def _int_field(raw, name: str, *, minimum: int | None = None) -> int | None:
    from ..setup_page import Refused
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
    from ..setup_page import Refused
    if not isinstance(raw, str) or not _ID_RE.fullmatch(raw):
        raise Refused(400, f"invalid {label}", field=label)
    return raw


def _valid_perm_map(raw, field: str) -> dict | None:
    from ..setup_page import Refused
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
    """The device marker of a full sign-in (users.DEVICE_COOKIE, P9): set when the browser had none (or another)."""
    if marker and marker != had:
        resp.set_cookie(users.DEVICE_COOKIE, marker, max_age=400 * 86400, httponly=True, secure=True,
                        samesite="lax", path="/")


def _clear_session_cookie(resp: Response) -> None:
    resp.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=True, samesite="lax")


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


def _ldap_retargeted(saved: dict, changes: dict) -> bool:
    """ldap_auth.retargets: the one re-target rule (ldap_test, ldap_save and the helper's enterprise_policy_set)."""
    return ldap_auth.retargets(saved, changes)


def _safe_relay_state(relay_state: object) -> str:
    """Validate SAML RelayState as a strict same-origin relative path."""
    if isinstance(relay_state, str):
        rs = relay_state.strip()
        if rs.startswith("/") and not rs.startswith("//") and not rs.startswith("/\\"):
            return rs
    return "/setup"


def _reauth_aal(value: object) -> int:
    """The `reauth` query value of an SSO sign-in start (`reauthenticate_at_idp`): 0, 1 or 2, larger values 2, anything
    else 0 (an ordinary sign-in). It only sets how strong a sign-in the provider is asked for; whether that sign-in
    is enough is still decided on every request."""
    try:
        aal = int(str(value).strip()) if value is not None else 0
    except ValueError:
        return 0
    return min(max(aal, 0), 2)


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
            "default_role": str(oidc_cfg.get("default_role") or "viewer"),
            "jit_provision": bool(oidc_cfg.get("jit_provision", True)),
        },
        "scim": {
            "enabled": bool(toggles.get("scim_enabled", False)),
            "token_set": scim_token_set,
        },
    }


def _db_panel_summary() -> dict | None:
    try:
        from ..enterprise.store import health as db_health
        return db_health.db_panel_summary()
    except ImportError:
        return None
    except Exception as exc:  # noqa: BLE001
        from ..setup_page import _is_store_unavailable
        if _is_store_unavailable(exc):
            from ..enterprise.store import break_glass
            return {
                "mode": "local",
                "connected": False,
                "pg_major": None,
                "schema_version": None,
                "pool_used": 0,
                "pool_max": 0,
                "last_drill": None,
                "spool_backlog": 0,
                "restore_incomplete": None,
                "break_glass": break_glass.is_active(),
            }
        log.debug("enterprise db_panel_summary skipped", exc_info=True)
        return None


def routes(page) -> list[tuple]:
    from ..setup_page import Refused

    g = lambda fn: page.guard(fn, write=False)  # noqa: E731
    w = lambda fn: page.guard(fn, write=True)  # noqa: E731

    # ---------- overview & toggles ----------
    async def overview(request, body):
        if demo.is_on():
            cfg = config.load()
            on = modules.enabled(cfg)
            pol = copy.deepcopy(policy.DEFAULTS)
            toggles = dict(pol["toggles"])
            cert_summary = {"configured": False, "demo": True} if toggles.get("cert_management") else None
            return {
                "enabled": "enterprise" in on,
                "toggles": toggles,
                "policy": pol,
                "counts": {"users": 0, "roles": 0, "sessions": 0},
                "cert_summary": cert_summary,
                "rbac": _rbac_schema(),
                "database": None,
            }
        cfg = config.load()
        on = modules.enabled(cfg)
        try:
            toggles = await anyio.to_thread.run_sync(lambda: policy.get_toggles(apply_break_glass=False))
            pol = copy.deepcopy(await anyio.to_thread.run_sync(lambda: policy.load_policy(apply_break_glass=False)))
            eff_toggles = await anyio.to_thread.run_sync(policy.get_toggles)
        except Exception as exc:
            from ..enterprise.store import break_glass, network_lkg
            from ..setup_page import _is_store_unavailable
            if not (_is_store_unavailable(exc) and break_glass.is_active()):
                raise
            pol = copy.deepcopy(policy.DEFAULTS)
            try:
                lkg = await anyio.to_thread.run_sync(network_lkg.fallback)
            except Exception:
                lkg = {}
            if isinstance(lkg, dict):
                pol["toggles"]["mtls_enabled"] = bool(lkg.get("mtls_enabled", pol["toggles"].get("mtls_enabled", False)))
                net = pol.setdefault("network", {})
                if lkg.get("trusted_proxies") is not None:
                    net["trusted_proxies"] = list(lkg["trusted_proxies"])
                if lkg.get("admin_allowlist") is not None:
                    net["admin_allowlist"] = list(lkg["admin_allowlist"])
            toggles = dict(pol["toggles"])
            database = await anyio.to_thread.run_sync(_db_panel_summary)
            return {
                "enabled": "enterprise" in on,
                "toggles": toggles,
                "policy": pol,
                "counts": {"users": 0, "roles": 0, "sessions": 0},
                "cert_summary": None,
                "rbac": _rbac_schema(),
                "database": database,
                "db_unavailable": True,
            }
        known = redact.known_values()
        for sec_name, url_keys in (
            ("ldap", ("url",)),
            ("saml", ("sp_base_url", "idp_sso_url", "idp_slo_url")),
            ("oidc", ("issuer_url", "redirect_uri")),
            ("siem", ("webhook_url",)),
            ("acme", ("directory_url",)),
        ):
            sec = pol.get(sec_name)
            if isinstance(sec, dict):
                for key in url_keys:
                    if sec.get(key):
                        sec[key] = redact.text(str(sec[key]), known)
        if not eff_toggles.get("multiuser_login") and not await page._is_unlocked(request):
            for sec_name, mask_keys in (
                ("ldap", ("url", "bind_dn", "base_dn", "user_filter", "group_attr", "group_map", "group_rules")),
                ("saml", ("sp_base_url", "idp_entity_id", "idp_sso_url", "idp_slo_url", "idp_cert_pem", "idp_certs_pem", "group_map", "group_rules")),
                ("oidc", ("issuer_url", "client_id", "redirect_uri", "group_map", "group_rules")),
                ("siem", ("syslog_host", "webhook_url")),
                ("network", ("trusted_proxies", "admin_allowlist")),
            ):
                sec = pol.get(sec_name)
                if isinstance(sec, dict):
                    for key in mask_keys:
                        val = sec.get(key)
                        if isinstance(val, dict):
                            sec[key] = {}
                        elif isinstance(val, list):
                            sec[key] = []
                        elif isinstance(val, str):
                            sec[key] = ""
        counts = {"users": 0, "roles": 0, "sessions": 0}
        counts_locked = False
        cert_summary = None
        if not demo.is_on():
            try:
                st = await page._helper({"op": "enterprise_get"})
                counts = {
                    "users": len(st.get("users") or []),
                    "roles": len(st.get("roles") or []),
                    "sessions": len(st.get("sessions") or []),
                }
                if toggles.get("cert_management"):
                    cert_summary = st.get("cert_info") or {"configured": False}
            except Refused as e:
                explicit = (request.headers.get("x-setup-code") or "").strip()
                if explicit and e.status in (403, 429) and e.extra.get("field") == "code":
                    raise
                if e.extra.get("field") == "code":
                    counts_locked = True
                if toggles.get("cert_management"):
                    cert_summary = {"configured": False}
        elif toggles.get("cert_management"):
            cert_summary = {"configured": False, "demo": True}
        database = await anyio.to_thread.run_sync(_db_panel_summary)
        out = {
            "enabled": "enterprise" in on,
            "toggles": toggles,
            "policy": pol,
            "counts": counts,
            "cert_summary": cert_summary,
            "rbac": _rbac_schema(),
            "database": database,
        }
        if counts_locked:
            out["counts_locked"] = True
        return out

    async def set_toggles(request, body):
        demo.stop()
        toggles = body.get("toggles")
        pol_arg = body.get("policy")
        sections_arg = {
            k: body[k]
            for k in ("sessions", "password", "ldap", "saml", "oidc", "siem", "acme", "network", "devices", "step_up",
                      "sso", "service_accounts")
            if k in body and body[k] is not None
        }
        if toggles is None and pol_arg is None and not sections_arg:
            raise Refused(400, "toggles or policy object required")
        if toggles is not None:
            if not isinstance(toggles, dict) or not all(
                isinstance(k, str) and isinstance(v, bool) for k, v in toggles.items()
            ):
                raise Refused(400, "toggles must map names to true or false", field="toggles")
        if pol_arg is not None and not isinstance(pol_arg, dict):
            raise Refused(400, "policy must be an object", field="policy")
        for k, v in sections_arg.items():
            if not isinstance(v, dict):
                raise Refused(400, f"{k} must be an object", field=k)
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            eff_toggles = dict(toggles or {})
            if isinstance(pol_arg, dict) and isinstance(pol_arg.get("toggles"), dict):
                eff_toggles.update(pol_arg["toggles"])
            sec_toggles = frozenset({
                "multiuser_login", "setup_code_fallback", "rbac", "local_accounts",
                "ldap_sso", "saml_sso", "oidc_sso", "scim_enabled",
                "mfa_enabled", "mfa_require_admins", "mfa_require_all_local",
                "require_phishing_resistant_admins", "require_phishing_resistant_all_local",
                "siem_forwarding", "activity_audit", "allow_legacy_device_tokens",
                "mtls_enabled", "cert_management", "acme_enabled",
                "admins_local_only",
            })
            if eff_toggles:
                cur_toggles = (await anyio.to_thread.run_sync(lambda: policy.load_policy(apply_break_glass=False))).get("toggles") or {}
                if (
                    eff_toggles.get("rbac") is False
                    or eff_toggles.get("setup_code_fallback") is True
                    or any(
                        k in sec_toggles and v != bool(cur_toggles.get(k))
                        for k, v in eff_toggles.items()
                    )
                ):
                    raise Refused(403, "only administrators may change security-critical toggles")
            restricted_sections = {
                "password", "sessions", "ldap", "saml", "oidc", "network", "siem", "acme", "devices",
                "step_up", "sso", "service_accounts",
            }
            if any(k in restricted_sections for k in sections_arg) or (
                isinstance(pol_arg, dict) and any(k in restricted_sections and pol_arg[k] is not None for k in pol_arg)
            ):
                raise Refused(403, "only administrators may modify authentication, SIEM, ACME, or network policy sections")
        req: dict = {"op": "enterprise_policy_set", "code": body.get("code", "")}
        if toggles is not None:
            req["toggles"] = toggles
        if pol_arg is not None:
            req["policy"] = pol_arg
        req.update(sections_arg)
        before = await anyio.to_thread.run_sync(lambda: policy.load_policy(apply_break_glass=False))
        await _before_audit_change(before, req)
        r = await page._helper(req)
        saved_pol = r.get("policy") or {}
        from ..enterprise import siem
        _emit("enterprise.policy_changed", {"type": "hub", "id": "enterprise"},
              {"setting": "policy", "state": "updated", "changes": siem.policy_changes(before, saved_pol) or None})
        page.audit(request, "enterprise policy updated")
        return {"ok": True, "toggles": saved_pol.get("toggles", toggles or {}), "policy": saved_pol}

    async def _check_target_user_subset(request, uid: str) -> None:
        caller = getattr(request.state, "enterprise_user", None)
        if caller is None:
            return
        # the kit server reads the target through the caller's own session (RLS), never the helper's role
        tok = request.cookies.get(SESSION_COOKIE) or ""
        target = await anyio.to_thread.run_sync(lambda: users.get_user(uid, session_token=tok))
        if target is None:
            # not visible to this session (RLS: an AAL-1 administrator sees only itself): the helper decides, with
            # its own subset rule, when the change reaches it
            return
        if not await anyio.to_thread.run_sync(rbac.is_subset_of, target.get("role", ""), caller.get("role", "")):
            raise Refused(403, "cannot modify a user with higher permissions than your own")
        # the helper's rule (ctx.may_manage): an account holding the built-in administrator role is the built-in
        # administrator's; any other account whose role is a subset of the caller's may be managed
        if caller.get("role") != "administrator" and (target.get("role") or "").strip().lower() == "administrator":
            raise Refused(403, "only the built-in administrator may manage an account holding the administrator role")

    # ---------- users ----------
    async def users_list(request, body):
        if demo.is_on():
            return {"users": []}
        r = await page._helper({"op": "enterprise_user_op", "action": "list"})
        return {"users": r.get("users", [])}

    async def users_create(request, body):
        demo.stop()
        username = _str_field(body, "username", required=True, max_len=64)
        display_name = _str_field(body, "display_name", max_len=128)
        role = _str_field(body, "role", max_len=64)
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None:
            target_role = role or "viewer"
            if not await anyio.to_thread.run_sync(rbac.is_subset_of, target_role, caller.get("role", "")):
                raise Refused(403, "cannot assign a role with higher permissions than your own")
            if caller.get("role") != "administrator" and target_role == "administrator":
                raise Refused(403, "only an administrator may assign an administrator-class role")
        email = _str_field(body, "email", max_len=256)
        active = _bool_field(body, "active")
        if active is None:
            active = _bool_field(body, "enabled")
        password = _str_field(body, "password", max_len=256)
        r = await page._helper({
            "op": "enterprise_user_op",
            "action": "create",
            "code": body.get("code", ""),
            "username": username,
            "display_name": display_name,
            "role": role,
            "email": email,
            "active": True if active is None else active,
            "password": password,
        })
        # the helper op wrote the account and its event in one transaction
        page.audit(request, f"enterprise user {username} created")
        return {"ok": True, "user": r.get("user")}

    async def users_update(request, body):
        demo.stop()
        uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
        await _check_target_user_subset(request, uid)
        display_name = _str_field(body, "display_name", max_len=128)
        role = _str_field(body, "role", max_len=64)
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and role is not None:
            if not await anyio.to_thread.run_sync(rbac.is_subset_of, role, caller.get("role", "")):
                raise Refused(403, "cannot assign a role with higher permissions than your own")
            if caller.get("role") != "administrator" and role == "administrator":
                raise Refused(403, "only an administrator may assign an administrator-class role")
        email = _str_field(body, "email", max_len=256)
        active = _bool_field(body, "active")
        if active is None:
            active = _bool_field(body, "enabled")
        if active is False or role is not None:
            await page.code_grant(request)          # checked before the helper changes anything
        r = await page._helper({
            "op": "enterprise_user_op",
            "action": "update",
            "code": body.get("code", ""),
            "user_id": uid,
            "display_name": display_name,
            "role": role,
            "email": email,
            "active": active,
        })
        # the helper op revoked the account's sessions (disabled or role changed) and wrote the event in its one
        # transaction
        page.audit(request, f"enterprise user {uid} updated")
        return {"ok": True, "user": r.get("user")}

    async def users_password(request, body):
        demo.stop()
        uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
        await _check_target_user_subset(request, uid)
        password = _str_field(body, "password", required=True, max_len=256)
        await page.code_grant(request)              # checked before the helper changes anything
        await page._helper({
            "op": "enterprise_user_op",
            "action": "set_password",
            "code": body.get("code", ""),
            "user_id": uid,
            "password": password,
        })
        # one helper op, one transaction: the password set, the account unlocked (attempts, markers, delays), its
        # sessions revoked and one event; refused before any of it when the caller may not manage the account
        page.audit(request, f"enterprise user {uid} password changed")
        return {"ok": True}

    async def users_delete(request, body):
        demo.stop()
        uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
        await _check_target_user_subset(request, uid)
        await page.code_grant(request)              # checked before the helper changes anything
        await page._helper({
            "op": "enterprise_user_op",
            "action": "delete",
            "code": body.get("code", ""),
            "user_id": uid,
        })
        # the helper op revoked the account's sessions, deleted it and wrote the event in one transaction
        page.audit(request, f"enterprise user {uid} deleted")
        return {"ok": True}

    # ---------- roles ----------
    async def roles_list(request, body):
        schema = _rbac_schema()
        if demo.is_on():
            return {"roles": [], "builtin_roles": schema["builtin_roles"], "sections": schema["sections"]}
        r = await page._helper({"op": "enterprise_role_op", "action": "list"})
        return {
            "roles": r.get("roles", []),
            "builtin_roles": schema["builtin_roles"],
            "sections": schema["sections"],
        }

    async def _check_sso_roles_subset(request, default_role: str | None, group_map: dict | None, group_rules) -> None:
        caller = getattr(request.state, "enterprise_user", None)
        if caller is None:
            return
        caller_role = caller.get("role", "")
        roles_to_check: list[str] = []
        if default_role:
            roles_to_check.append(default_role)
        if isinstance(group_map, dict):
            roles_to_check.extend(v for v in group_map.values() if isinstance(v, str) and v)
        if isinstance(group_rules, list):
            for rule in group_rules:
                if isinstance(rule, dict) and isinstance(rule.get("role"), str) and rule["role"]:
                    roles_to_check.append(rule["role"])
        for target_role in roles_to_check:
            if not await anyio.to_thread.run_sync(rbac.is_subset_of, target_role, caller_role):
                raise Refused(403, f"cannot map SSO users to role {target_role!r} exceeding your own permissions")

    async def roles_upsert(request, body):
        demo.stop()
        name = _str_field(body, "name", required=True, max_len=64)
        role_id = _str_field(body, "id", max_len=64) or _str_field(body, "role_id", max_len=64)
        if not role_id:
            role_id = re.sub(r"[^a-z0-9_-]+", "_", name.lower()).strip("_-")[:64]
            if not role_id:
                raise Refused(400, "id or name is required", field="id")
        sections = _valid_perm_map(body.get("sections"), "sections")
        if sections is None:
            raise Refused(400, "sections must map section ids to NA, RO, or RW", field="sections")
        raw_fns = body.get("functions") if "functions" in body else body.get("overrides")
        functions = _valid_perm_map(raw_fns, "functions")
        existing = await anyio.to_thread.run_sync(rbac.get_role, role_id)
        action = "update" if existing is not None and not existing.get("builtin") else "create"
        merged_sections = (
            {**dict(existing.get("sections") or {}), **sections}
            if action == "update" and existing is not None
            else sections
        )
        merged_functions = (
            dict(existing.get("functions") or {})
            if action == "update" and existing is not None and raw_fns is None
            else (functions or {})
        )
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None:
            if existing is not None:
                if not await anyio.to_thread.run_sync(rbac.is_subset_of, existing["id"], caller.get("role", "")):
                    raise Refused(403, "cannot modify a role with higher permissions than your own")
            cand_perms = _effective_candidate_perms(merged_sections, merged_functions)
            if not await anyio.to_thread.run_sync(rbac.is_subset_of, cand_perms, caller.get("role", "")):
                raise Refused(403, "cannot grant permissions exceeding your own role")
            if caller.get("role") != "administrator" and (
                role_id == "administrator"
                or (existing is not None and existing["id"] == "administrator")
            ):
                raise Refused(403, "only an administrator may create or change an administrator-class role")
        r = await page._helper({
            "op": "enterprise_role_op",
            "action": action,
            "code": body.get("code", ""),
            "id": role_id,
            "name": name,
            "sections": merged_sections,
            "functions": merged_functions,
        })
        _emit("enterprise.role_changed", {"type": "hub", "id": role_id}, {"role": role_id, "action": action})
        page.audit(request, f"enterprise role {name} saved")
        return {"ok": True, "role": r.get("role")}

    async def roles_delete(request, body):
        demo.stop()
        rid = _valid_id(request.path_params.get("role_id", ""), "role_id")
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None:
            existing = await anyio.to_thread.run_sync(rbac.get_role, rid)
            if existing is not None and not await anyio.to_thread.run_sync(
                rbac.is_subset_of, existing["id"], caller.get("role", "")
            ):
                raise Refused(403, "cannot delete a role with higher permissions than your own")
            if existing is not None and caller.get("role") != "administrator" and existing["id"] == "administrator":
                raise Refused(403, "only an administrator may delete an administrator-class role")
        await page._helper({
            "op": "enterprise_role_op",
            "action": "delete",
            "code": body.get("code", ""),
            "id": rid,
        })
        _emit("enterprise.role_changed", {"type": "hub", "id": rid}, {"role": rid, "action": "deleted"})
        page.audit(request, f"enterprise role {rid} deleted")
        return {"ok": True}

    # ---------- sessions ----------
    async def sessions_list(request, body):
        if demo.is_on():
            return {"sessions": []}
        # the code's grant transaction (service role under the setup-code context), or for a signed-in caller the
        # service role under its own session (RLS): never the helper's role
        tok = request.cookies.get(SESSION_COOKIE) or ""
        try:
            sess_list = await page.code_tx(
                request, lambda tx: sessions.list_sessions(tx=tx, session_token=tok), write=False
            )
        except Exception as exc:
            from ..enterprise.store import break_glass
            from ..setup_page import _db_unavailable_banner, _is_store_unavailable
            if break_glass.is_active() and (
                _is_store_unavailable(exc) or (isinstance(exc, Refused) and exc.status == 401)
            ):
                raise Refused(503, _db_unavailable_banner(), code="ent_db_unavailable") from exc
            raise
        return {"sessions": sess_list}

    async def sessions_revoke(request, body):
        demo.stop()
        sid = _valid_id(request.path_params.get("session_id", ""), "session_id")
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None:
            tok = request.cookies.get(SESSION_COOKIE) or ""
            all_sess = await anyio.to_thread.run_sync(lambda: sessions.list_sessions(session_token=tok))
            target_sess = next((s for s in all_sess if s.get("id") == sid), None)
            if target_sess is not None and target_sess.get("user_id"):
                await _check_target_user_subset(request, target_sess["user_id"])
        await page.code_grant(request)              # checked before the helper changes anything
        # one helper op, one transaction: the root seal (F-002), the session and its event
        await page._helper({"op": "session_seals_drop", "session_ids": [sid], "code": body.get("code", "")})
        page.audit(request, f"enterprise session {sid} revoked")
        return {"ok": True}

    async def sessions_revoke_all(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "only administrators may revoke all sessions")
        # seals (F-002) and sessions together, in the helper: deleting every session is the helper role's
        r = await page._helper({"op": "enterprise_sessions_revoke_all", "code": body.get("code", "")})
        count = int(r.get("revoked") or 0)
        _emit(
            "enterprise.session_revoked",
            {"type": "hub", "id": "all"},
            {"target": "all", "session_id": "all", "reason": "admin_revoke_all"},
        )
        page.audit(request, f"all enterprise sessions revoked ({count})")
        return {"ok": True, "revoked": count}

    async def users_reset_mfa(request, body):
        demo.stop()
        uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
        await _check_target_user_subset(request, uid)
        await page.code_grant(request)              # checked before the helper changes anything
        # one helper op, one transaction: the factors cleared, the account unlocked, its sessions revoked, one event
        r = await page._helper({"op": "enterprise_mfa_reset", "code": body.get("code", ""), "user_id": uid})
        tok = request.cookies.get(SESSION_COOKIE) or ""
        pub_user = r.get("user") or await page.code_tx(
            request, lambda tx: users.get_user(uid, tx=tx, session_token=tok), write=False
        )
        page.audit(request, f"enterprise user {uid} MFA reset")
        return {"ok": True, "user": pub_user}

    async def users_mfa_enrol_code(request, body):
        """Issue a local account's single-use MFA enrolment code (shown once; only its hash is kept)."""
        demo.stop()
        uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
        await _check_target_user_subset(request, uid)
        r = await page._helper({"op": "enterprise_enrol_code_issue", "code": body.get("code", ""), "user_id": uid})
        code = r.get("enrol_code")
        expires_at = r.get("expires_at")
        ttl_s = int(r.get("ttl_s") or 900)
        if not code:
            raise Refused(503, "enrolment code could not be issued")
        page.audit(request, f"enterprise user {uid} MFA enrolment code issued")      # the helper wrote the event
        exp_val = int(expires_at) if isinstance(expires_at, (int, float)) else expires_at
        return {"ok": True, "enrol_code": code, "expires_at": exp_val, "ttl_s": ttl_s}

    # ---------- SSO (LDAP & SAML) ----------
    async def sso_get(request, body):
        if demo.is_on():
            return _redacted_sso(copy.deepcopy(policy.DEFAULTS), scim_token_set=None, include_secrets=False)
        # one boolean, asked without the code: no lockout count and no code_used event per page load
        from ..enterprise.auth import helper_client
        from ..enterprise.store import break_glass
        from ..setup_page import _is_store_unavailable
        try:
            try:
                r = await anyio.to_thread.run_sync(lambda: helper_client.call("enterprise_sso_status"))
                token_set = bool(r.get("scim_token_set"))
            except helper_client.HelperRefused as e:
                if e.status >= 500:
                    raise
                token_set = None    # e.g. a demo: shown as unknown
            return await anyio.to_thread.run_sync(lambda: _redacted_sso(scim_token_set=token_set))
        except Exception as exc:
            is_unavailable = _is_store_unavailable(exc) or (
                isinstance(exc, helper_client.HelperRefused) and exc.status == 503
            )
            if not (is_unavailable and break_glass.is_active()):
                raise
            out = _redacted_sso(copy.deepcopy(policy.DEFAULTS), scim_token_set=None, include_secrets=False)
            out["db_unavailable"] = True
            out["break_glass"] = True
            return out

    async def ldap_save(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and (caller.get("role") or "").strip().lower() != "administrator":
            raise Refused(403, "Administrator role required")
        enabled = _bool_field(body, "enabled")
        url = _str_field(body, "url", max_len=512)
        starttls = _bool_field(body, "starttls")
        bind_dn = _str_field(body, "bind_dn", max_len=512)
        bind_password = _str_field(body, "bind_password", max_len=512)
        base_dn = _str_field(body, "base_dn", max_len=512)
        user_filter = _str_field(body, "user_filter", max_len=512)
        group_attr = _str_field(body, "group_attr", max_len=128)
        default_role = _str_field(body, "default_role", max_len=64)
        jit_provision = _bool_field(body, "jit_provision")
        verify_tls = _bool_field(body, "verify_tls")
        group_map = body.get("group_map")
        if group_map is not None and (
            not isinstance(group_map, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in group_map.items())
        ):
            raise Refused(400, "group_map must map group names to role ids", field="group_map")
        await _check_sso_roles_subset(request, default_role, group_map, body.get("group_rules"))
        if enabled is True and not url:
            raise Refused(400, "url is required when LDAP is enabled", field="url")
        if bind_password is None:
            saved_ldap = dict((await anyio.to_thread.run_sync(policy.load_policy)).get("ldap") or {})
            changes = {"url": url, "verify_tls": verify_tls, "starttls": starttls, "bind_dn": bind_dn}
            if _ldap_retargeted(saved_ldap, changes) and await anyio.to_thread.run_sync(users.get_secret, "ldap_bind_pw"):
                raise Refused(
                    400,
                    "bind_password is required when changing the directory URL, TLS settings or bind DN",
                    field="bind_password",
                )
        ldap_patch: dict = {}
        for k, v in (
            ("url", url), ("starttls", starttls), ("bind_dn", bind_dn),
            ("base_dn", base_dn), ("user_filter", user_filter), ("group_attr", group_attr),
            ("default_role", default_role), ("jit_provision", jit_provision),
            ("verify_tls", verify_tls), ("group_map", group_map),
        ):
            if v is not None:
                ldap_patch[k] = v
        req: dict = {"op": "enterprise_policy_set", "code": body.get("code", "")}
        if ldap_patch:
            req["ldap"] = ldap_patch
        if enabled is not None:
            req["toggles"] = {"ldap_sso": enabled}
        secret_req: dict = {"op": "enterprise_secret_set", "code": body.get("code", ""), "name": "ldap_bind_pw"}
        if bind_password == "":
            # removing the password first: a re-target with no stored password needs none (helper rule, F-071)
            await page._helper({**secret_req, "delete": True})
        if bind_password and (ldap_patch or enabled is not None):
            # the helper checks the re-target rule itself and stores the fresh password with the change (F-071)
            req["ldap_bind_password"] = bind_password
        if ldap_patch or enabled is not None:
            await page._helper(req)
        if bind_password and not req.get("ldap_bind_password"):
            await page._helper({**secret_req, "value": bind_password})
        _emit("enterprise.sso_changed", {"type": "hub", "id": "ldap"}, {"provider": "ldap", "action": "saved"})
        page.audit(request, "enterprise LDAP configuration saved")
        return {"ok": True}

    async def ldap_test(request, body):
        demo.stop()
        url = _str_field(body, "url", max_len=512)
        starttls = _bool_field(body, "starttls")
        bind_dn = _str_field(body, "bind_dn", max_len=512)
        bind_password = _str_field(body, "bind_password", max_len=512)
        base_dn = _str_field(body, "base_dn", max_len=512)
        user_filter = _str_field(body, "user_filter", max_len=512)
        verify_tls = _bool_field(body, "verify_tls")
        sample_user = _str_field(body, "sample_user", max_len=128) or ""
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            if url is not None or verify_tls is not None or starttls is not None:
                raise Refused(403, "only administrators may override LDAP server URL or TLS settings")

        def _run_test():
            pol = policy.load_policy()
            cfg = dict(pol.get("ldap") or {})
            # The stored bind password goes only to the stored server with the stored TLS settings and bind DN;
            # pointing the test anywhere else needs the password typed again.
            redirected = _ldap_retargeted(
                cfg, {"url": url, "verify_tls": verify_tls, "starttls": starttls, "bind_dn": bind_dn})
            if redirected and bind_password is None:
                raise Refused(
                    400,
                    "bind_password is required when testing a server URL, TLS setting or bind DN other than the saved ones",
                    field="bind_password",
                )
            if url is not None:
                cfg["url"] = url
            if starttls is not None:
                cfg["starttls"] = starttls
            if bind_dn is not None:
                cfg["bind_dn"] = bind_dn
            if base_dn is not None:
                cfg["base_dn"] = base_dn
            if user_filter is not None:
                cfg["user_filter"] = user_filter
            if verify_tls is not None:
                cfg["verify_tls"] = verify_tls
            pw = bind_password if bind_password is not None else (users.get_secret("ldap_bind_pw") or "")
            ca_pem = users.get_secret("ca_bundle") or ""
            return ldap_auth.test_connection(cfg, bind_pw=pw, sample_user=sample_user, ca_pem=ca_pem)

        try:
            details = await anyio.to_thread.run_sync(_run_test)
        except (ldap_auth.LdapError, Refused) as e:
            _emit("enterprise.sso_changed", {"type": "hub", "id": "ldap"}, {"provider": "ldap", "action": "test_failed"})
            page.audit(request, "enterprise LDAP connection test failed")
            if isinstance(e, Refused):
                raise
            raise Refused(400, str(e)) from e
        _emit("enterprise.sso_changed", {"type": "hub", "id": "ldap"}, {"provider": "ldap", "action": "tested"})
        page.audit(request, "enterprise LDAP connection tested")
        return {"ok": True, "reachable": True, "details": details}

    async def ldap_claim(request, body):
        """The page's form of `spoolwarden enterprise ldap-claim OLD_HOST`: the directory once reached as `from_host`
        is the one configured now, so its accounts are re-keyed to it (sync and sign-in find them again)."""
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and (caller.get("role") or "").strip().lower() != "administrator":
            raise Refused(403, "Administrator role required")
        from_host = _str_field(body, "from_host", required=True, max_len=512) or ""
        r = await page._helper({"op": "enterprise_ldap_claim", "code": body.get("code", ""), "old_host": from_host})
        claimed_ids = [str(uid) for uid in (r.get("claimed_ids") or [])]
        token = request.cookies.get(SESSION_COOKIE) or ""

        def _names() -> list[str]:
            # the page has always named the claimed accounts by username, as the command line does
            out = []
            for uid in claimed_ids:
                try:
                    rec = users.get_user(uid, session_token=token)
                except Exception:  # noqa: BLE001 - an account this session cannot read keeps its id
                    rec = None
                out.append(str((rec or {}).get("username") or uid))
            return out

        claimed = await anyio.to_thread.run_sync(_names) if claimed_ids else []
        # the helper op wrote one ldap_claimed event per account in its transaction
        page.audit(request, f"enterprise LDAP accounts of {from_host} claimed for the configured directory")
        return {"ok": True, "claimed": claimed}

    async def ldap_sync(request, body):
        """The page's form of `spoolwarden enterprise ldap-sync [--confirm]`: one pass now; `confirm` applies the
        removals the share guard stopped."""
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None:
            rbac_on = (await anyio.to_thread.run_sync(policy.get_toggles)).get("rbac")
            if rbac_on:
                allowed = await anyio.to_thread.run_sync(
                    lambda: rbac.allows(caller.get("role", ""), "enterprise.sso", rbac.RW)
                )
                if not allowed:
                    raise Refused(403, "enterprise.sso RW permission required")
            elif (caller.get("role") or "").strip().lower() != "administrator":
                raise Refused(403, "Administrator role required")
        confirm = _bool_field(body, "confirm") is True
        from ..enterprise import scheduler
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        # the directory checks first, outside any transaction; then one short transaction under the request's grant
        # (checked again there: checks that outlast the 60 s grant end in a 401) for the changes they call for
        # the accounts and their changes are the helper's: it takes this request's code or administrator session
        cred = {
            "code": body.get("code", ""),
            "enterprise_session": request.cookies.get(SESSION_COOKIE) or "",
            "client": page._client_key(request),
        }
        grant_ref = getattr(request.state, "setup_code_grant_ref", None)
        if grant_ref:
            cred["grant_ref"] = grant_ref
        checked = await anyio.to_thread.run_sync(lambda: scheduler.ldap_sync_check(pol, credential=cred))
        expected_gone = (
            await anyio.to_thread.run_sync(scheduler._load_gone_snapshot)
            if confirm
            else None
        )
        res = await page.code_tx(
            request,
            lambda tx: scheduler.ldap_sync_apply(
                pol, checked, confirm=confirm, expected_gone=expected_gone, tx=tx, credential=cred
            ),
        )
        _emit("enterprise.sso_changed", {"type": "hub", "id": "ldap"},
              {"provider": "ldap", "action": f"{'sync_confirmed' if confirm else 'sync_run'}:{res['gone']}/{res['checked']}"})
        page.audit(request, "enterprise LDAP sync " + ("confirmed" if confirm else "run"))
        return {"ok": True, **res}

    async def saml_save(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and (caller.get("role") or "").strip().lower() != "administrator":
            raise Refused(403, "Administrator role required")
        enabled = _bool_field(body, "enabled")
        sp_base_url = _str_field(body, "sp_base_url", max_len=512) or _str_field(body, "entity_id", max_len=512)
        idp_entity_id = _str_field(body, "idp_entity_id", max_len=512)
        idp_sso_url = _str_field(body, "idp_sso_url", max_len=512)
        idp_slo_url = _str_field(body, "idp_slo_url", max_len=512)
        raw_cert_pem = _str_field(body, "idp_cert_pem", max_len=_MAX_PEM_BYTES)
        raw_cert_alt = _str_field(body, "idp_cert", max_len=_MAX_PEM_BYTES)
        idp_cert_pem = raw_cert_pem if raw_cert_pem is not None else raw_cert_alt
        idp_certs_pem = body.get("idp_certs_pem")
        cleaned_certs: list[str] = []
        if idp_certs_pem is not None:
            if not isinstance(idp_certs_pem, list) or not all(isinstance(c, str) for c in idp_certs_pem):
                raise Refused(400, "idp_certs_pem must be a list of strings", field="idp_certs_pem")
            cleaned_certs = [str(c).strip() for c in idp_certs_pem if str(c).strip()]
        role_attr = _str_field(body, "role_attr", max_len=128)
        default_role = _str_field(body, "default_role", max_len=64)
        jit_provision = _bool_field(body, "jit_provision")
        group_map = body.get("group_map")
        if group_map is not None and (
            not isinstance(group_map, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in group_map.items())
        ):
            raise Refused(400, "group_map must map group names to role ids", field="group_map")
        await _check_sso_roles_subset(request, default_role, group_map, body.get("group_rules"))
        if enabled is True and not idp_sso_url:
            raise Refused(400, "idp_sso_url is required when SAML is enabled", field="idp_sso_url")
        if enabled is True and not idp_entity_id:
            raise Refused(400, "idp_entity_id is required when SAML is enabled", field="idp_entity_id")
        for url_field, url_val in (("idp_sso_url", idp_sso_url), ("idp_slo_url", idp_slo_url)):
            if url_val:
                try:
                    saml_auth._require_https_url(url_val, url_field)
                except saml_auth.SamlError as e:
                    raise Refused(400, str(e), field=url_field) from e
        saml_patch: dict = {}
        for k, v in (
            ("sp_base_url", sp_base_url), ("idp_entity_id", idp_entity_id),
            ("idp_sso_url", idp_sso_url), ("idp_slo_url", idp_slo_url),
            ("role_attr", role_attr),
            ("default_role", default_role), ("jit_provision", jit_provision),
            ("group_map", group_map),
            ("group_rules", body.get("group_rules")),
        ):
            if v is not None:
                saml_patch[k] = v
        if "idp_certs_pem" in body and body["idp_certs_pem"] is not None:
            saml_patch["idp_certs_pem"] = cleaned_certs
            if idp_cert_pem is not None:
                saml_patch["idp_cert_pem"] = idp_cert_pem
        elif "idp_cert_pem" in body or idp_cert_pem is not None:
            cert_val = idp_cert_pem or ""
            saml_patch["idp_cert_pem"] = cert_val
            saml_patch["idp_certs_pem"] = [cert_val] if cert_val else []
        req: dict = {"op": "enterprise_policy_set", "code": body.get("code", "")}
        if saml_patch:
            req["saml"] = saml_patch
        if enabled is not None:
            req["toggles"] = {"saml_sso": enabled}
        if saml_patch or enabled is not None:
            await page._helper(req)
        _emit("enterprise.sso_changed", {"type": "hub", "id": "saml"}, {"provider": "saml", "action": "saved"})
        page.audit(request, "enterprise SAML configuration saved")
        return {"ok": True}

    async def saml_idp_metadata(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "only administrators may import SAML IdP metadata")
        metadata_xml = _str_field(body, "metadata_xml", max_len=_MAX_SAML_BYTES)
        if not metadata_xml:
            raise Refused(400, "metadata_xml is required", field="metadata_xml")
        try:
            parsed = await anyio.to_thread.run_sync(saml_auth.parse_idp_metadata, metadata_xml)
        except saml_auth.SamlError as e:
            raise Refused(400, str(e), field="metadata_xml") from e
        await page._helper({
            "op": "enterprise_policy_set",
            "code": body.get("code", ""),
            "saml": parsed,
        })
        _emit("enterprise.sso_changed", {"type": "hub", "id": "saml"}, {"provider": "saml", "action": "idp_metadata_imported"})
        page.audit(request, "enterprise SAML IdP metadata imported")
        return {"ok": True, "idp_entity_id": parsed.get("idp_entity_id"), "idp_sso_url": parsed.get("idp_sso_url")}

    async def saml_sp_key(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "Administrator role required")
        await page._helper({"op": "enterprise_saml_sp_key", "code": body.get("code", "")})
        _emit("enterprise.sso_changed", {"type": "hub", "id": "saml"}, {"provider": "saml", "action": "sp_key_generated"})
        page.audit(request, "enterprise SAML SP key generated")
        return {"ok": True, "sp_key_set": True}

    # ---------- certs ----------
    async def certs_get(request, body):
        if demo.is_on():
            pol = copy.deepcopy(policy.DEFAULTS)
            toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
            acme_cfg = dict(pol.get("acme") or {})
            acme_out = {**acme_cfg, "enabled": bool(toggles.get("acme_enabled", False))}
            return {"cert": None, "ca_installed": False, "acme": acme_out, "demo": True}
        try:
            pol = await anyio.to_thread.run_sync(policy.load_policy)
            toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
            acme_cfg = dict(pol.get("acme") or {})
            acme_out = {**acme_cfg, "enabled": bool(toggles.get("acme_enabled", False))}
            r = await page._helper({"op": "cert_info"})
            ca_installed = await anyio.to_thread.run_sync(lambda: bool(users.get_secret("ca_bundle")))
            return {"cert": r.get("cert"), "ca_installed": ca_installed, "acme": acme_out}
        except Exception as exc:
            from ..enterprise.store import break_glass
            from ..setup_page import _is_store_unavailable
            if not (_is_store_unavailable(exc) and break_glass.is_active()):
                raise
            pol = copy.deepcopy(policy.DEFAULTS)
            toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
            acme_cfg = dict(pol.get("acme") or {})
            acme_out = {**acme_cfg, "enabled": bool(toggles.get("acme_enabled", False))}
            cert_info = None
            try:
                r = await page._helper({"op": "cert_info"})
                cert_info = r.get("cert")
            except Refused:
                pass
            return {"cert": cert_info, "ca_installed": False, "acme": acme_out, "db_unavailable": True, "break_glass": True}

    async def certs_renew(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "only administrators may renew Hub TLS certificates")
        days = _int_field(body.get("days"), "days", minimum=1)
        extra_dns = body.get("extra_dns") if body.get("extra_dns") is not None else body.get("hosts")
        if extra_dns is not None and (
            not isinstance(extra_dns, list) or not all(isinstance(x, str) for x in extra_dns)
        ):
            raise Refused(400, "extra_dns must be a list of hostnames", field="extra_dns")
        r = await page._helper({
            "op": "cert_renew_self",
            "code": body.get("code", ""),
            "extra_dns": extra_dns or [],
            "days": days,
        })
        cert_info = r.get("cert") or {}
        _emit(
            "cert.changed",
            {"type": "hub", "id": "tls"},
            {
                "action": "renewed",
                "subject": str(cert_info.get("subject") or ""),
                "expires": str(cert_info.get("not_after") or ""),
                "fingerprint": str(cert_info.get("sha256_fingerprint") or cert_info.get("fingerprint") or ""),
            },
        )
        page.audit(request, "Hub TLS certificate renewed")
        return {"ok": True, "cert": r.get("cert")}

    async def certs_csr(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "only administrators may generate Hub TLS CSRs")
        cn = _str_field(body, "cn", required=True, max_len=253)
        sans = body.get("sans")
        if sans is not None and (
            not isinstance(sans, list) or not all(isinstance(x, str) for x in sans)
        ):
            raise Refused(400, "sans must be a list of hostnames", field="sans")
        key_type = _str_field(body, "key_type", max_len=16) or "ec256"
        r = await page._helper({
            "op": "cert_csr",
            "code": body.get("code", ""),
            "cn": cn,
            "sans": sans or [],
            "key_type": key_type,
        })
        _emit(
            "cert.changed",
            {"type": "hub", "id": "tls"},
            {"action": "csr_generated", "subject": cn, "expires": "", "fingerprint": ""},
        )
        page.audit(request, "Hub TLS CSR generated")
        return {"ok": True, "csr": r.get("csr", "")}

    async def certs_upload(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "only administrators may upload Hub TLS certificates")
        cert_pem = _str_field(body, "cert", required=True, max_len=_MAX_PEM_BYTES)
        key_pem = _str_field(body, "key", max_len=_MAX_PEM_BYTES)
        chain_pem = _str_field(body, "chain", max_len=_MAX_PEM_BYTES)
        r = await page._helper({
            "op": "cert_upload",
            "code": body.get("code", ""),
            "cert": cert_pem,
            "key": key_pem,
            "chain": chain_pem,
        })
        cert_info = r.get("cert") or {}
        _emit(
            "cert.changed",
            {"type": "hub", "id": "tls"},
            {
                "action": "uploaded",
                "subject": str(cert_info.get("subject") or ""),
                "expires": str(cert_info.get("not_after") or ""),
                "fingerprint": str(cert_info.get("sha256_fingerprint") or cert_info.get("fingerprint") or ""),
            },
        )
        page.audit(request, "Hub TLS certificate uploaded")
        return {"ok": True, "cert": r.get("cert")}

    async def certs_ca(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "only administrators may update the enterprise CA bundle")
        remove = _bool_field(body, "remove") is True
        ca_pem = _str_field(body, "ca_pem", max_len=_MAX_PEM_BYTES) or _str_field(body, "ca", max_len=_MAX_PEM_BYTES)
        if not remove and not ca_pem:
            raise Refused(400, "ca_pem is required", field="ca_pem")
        from ..enterprise import siem
        await anyio.to_thread.run_sync(siem.notice_secret_change, "ca_bundle")    # the SIEM's TLS trust changes
        r = await page._helper({
            "op": "cert_ca_bundle",
            **({"ldap_bind_password": body["ldap_bind_password"]}
               if isinstance(body.get("ldap_bind_password"), str) and body["ldap_bind_password"] else {}),
            "code": body.get("code", ""),
            "delete": remove,
            "bundle": None if remove else ca_pem,
        })
        _emit(
            "cert.changed",
            {"type": "hub", "id": "ca"},
            {"action": "ca_removed" if remove else "ca_installed", "subject": "", "expires": "", "fingerprint": ""},
        )
        page.audit(request, "Enterprise CA bundle updated")
        # a CA change with a stored LDAP bind password removes it unless a fresh one came along (F-071)
        return {"ok": True, "ca_installed": not remove,
                "ldap_bind_password_cleared": bool((r or {}).get("ldap_bind_password_cleared"))}

    # ---------- activity ----------
    async def activity(request, body):
        from .. import audit_read
        caller = getattr(request.state, "enterprise_user", None)
        decision = (await anyio.to_thread.run_sync(
                        lambda: audit_read.decide(caller, caller=audit_read.hub_caller(request)))
                    if caller is not None
                    else audit_read.decide(None, unlocked=await page._is_unlocked(request),
                                           caller=audit_read.hub_caller(request)))
        if not decision.allowed:                # F-076: the audit right, whatever the toggles
            raise Refused(403, "insufficient permission")
        q = request.query_params
        since = _int_field(q.get("since"), "since", minimum=0)
        newest = _int_field(q.get("newest"), "newest", minimum=1)
        if newest is not None and since is not None:
            raise Refused(400, "give since or newest, not both", field="newest")
        limit = newest or _int_field(q.get("limit"), "limit", minimum=1) or events.LIMIT_DEFAULT
        user = (q.get("user") or "").strip() or None
        actor = f"user:{user}" if user and ":" not in user else user
        category = (q.get("category") or "").strip() or None
        kinds = category[:-1] if category and category.endswith(".*") else category
        window = {"since": since, "limit": limit} if since is not None else {"newest": limit}
        return await anyio.to_thread.run_sync(
            lambda: alerts_api.events_answer(**window, kinds=kinds, activity=True, actor=actor, audit=decision)
        )

    # ---------- SIEM ----------
    async def siem_get(request, body):
        if demo.is_on():
            pol = copy.deepcopy(policy.DEFAULTS)
            toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
            siem_cfg = dict(pol.get("siem") or {})
            return {
                "enabled": bool(toggles.get("siem_forwarding", False)),
                "siem": siem_cfg,
                "webhook_secret_set": False,
                "status": {
                    "forwarding": False,
                    "waiting": 0,
                    "not_delivered": 0,
                    "failures": 0,
                    "failing": False,
                    "last_error": "",
                    "cursor_error": "",
                    "warnings": [],
                },
            }
        try:
            pol = await anyio.to_thread.run_sync(policy.load_policy)
            toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
            siem_cfg = dict(pol.get("siem") or {})
            known = redact.known_values()
            if siem_cfg.get("webhook_url"):
                siem_cfg["webhook_url"] = redact.text(str(siem_cfg["webhook_url"]), known)
            webhook_secret_set = await anyio.to_thread.run_sync(lambda: bool(users.get_secret("siem_webhook_secret")))
            from ..enterprise import siem
            return {
                "enabled": bool(toggles.get("siem_forwarding", False)),
                "siem": siem_cfg,
                "webhook_secret_set": webhook_secret_set,
                "status": await anyio.to_thread.run_sync(siem.status),
            }
        except Exception as exc:
            from ..enterprise.store import break_glass
            from ..setup_page import _is_store_unavailable
            if not (_is_store_unavailable(exc) and break_glass.is_active()):
                raise
            pol = copy.deepcopy(policy.DEFAULTS)
            siem_cfg = dict(pol.get("siem") or {})
            return {
                "enabled": False,
                "siem": siem_cfg,
                "webhook_secret_set": False,
                "status": {
                    "forwarding": False,
                    "waiting": 0,
                    "not_delivered": 0,
                    "failures": 0,
                    "failing": False,
                    "last_error": "",
                    "cursor_error": "",
                    "warnings": [],
                },
                "db_unavailable": True,
                "break_glass": True,
            }
    async def siem_save(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "Administrator role required")
        enabled = _bool_field(body, "enabled")
        syslog_host = _str_field(body, "syslog_host", max_len=256)
        syslog_port = _int_field(body.get("syslog_port"), "syslog_port", minimum=1)
        syslog_tls = _bool_field(body, "syslog_tls")
        webhook_url = _str_field(body, "webhook_url", max_len=512)
        webhook_secret = _str_field(body, "webhook_secret", max_len=512)
        fmt = _str_field(body, "format", max_len=32)
        retention_days = _int_field(body.get("retention_days"), "retention_days", minimum=0)
        siem_patch: dict = {}
        for k, v in (
            ("syslog_host", syslog_host),
            ("syslog_port", syslog_port),
            ("syslog_tls", syslog_tls),
            ("webhook_url", webhook_url),
            ("format", fmt),
            ("retention_days", retention_days),
        ):
            if v is not None:
                siem_patch[k] = v
        req: dict = {"op": "enterprise_policy_set", "code": body.get("code", "")}
        if siem_patch:
            req["siem"] = siem_patch
        if enabled is not None:
            req["toggles"] = {"siem_forwarding": enabled}
        from ..enterprise import siem
        before = await anyio.to_thread.run_sync(lambda: policy.load_policy(apply_break_glass=False))
        saved_pol = before
        if siem_patch or enabled is not None:
            await _before_audit_change(before, req)
            saved_pol = (await page._helper(req)).get("policy") or before
        if webhook_secret is not None:
            await anyio.to_thread.run_sync(siem.notice_secret_change, "siem_webhook_secret")
            s_req: dict = {"op": "enterprise_secret_set", "code": body.get("code", ""), "name": "siem_webhook_secret"}
            if webhook_secret == "":
                s_req["delete"] = True
            else:
                s_req["value"] = webhook_secret
            await page._helper(s_req)
        _emit("enterprise.policy_changed", {"type": "hub", "id": "siem"},
              {"setting": "siem", "state": "saved", "changes": siem.policy_changes(before, saved_pol) or None})
        page.audit(request, "enterprise SIEM configuration saved")
        return {"ok": True}

    async def siem_test(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and not await anyio.to_thread.run_sync(rbac.is_admin_role, caller.get("role", "")):
            raise Refused(403, "Administrator role required")
        from ..enterprise import siem
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        saved_webhook = str((pol.get("siem") or {}).get("webhook_url") or "").strip()
        cfg = dict(pol.get("siem") or {})
        req_webhook = _str_field(body, "webhook_url", max_len=512)
        for k in ("syslog_host", "webhook_url", "format"):
            v = _str_field(body, k, max_len=512)
            if v is not None:
                cfg[k] = v
        if "syslog_port" in body and body["syslog_port"] is not None:
            cfg["syslog_port"] = _int_field(body.get("syslog_port"), "syslog_port", minimum=1)
        if "syslog_tls" in body and body["syslog_tls"] is not None:
            cfg["syslog_tls"] = _bool_field(body, "syslog_tls")
        caller = getattr(request.state, "enterprise_user", None)
        saved_siem = pol.get("siem") or {}
        if caller is not None and caller.get("role") != "administrator":
            if (
                ("syslog_host" in body and body["syslog_host"] is not None and cfg.get("syslog_host") != saved_siem.get("syslog_host"))
                or ("syslog_port" in body and body["syslog_port"] is not None and cfg.get("syslog_port") != saved_siem.get("syslog_port"))
                or ("syslog_tls" in body and body["syslog_tls"] is not None and cfg.get("syslog_tls") != saved_siem.get("syslog_tls"))
            ):
                raise Refused(403, "administrator role required to override syslog settings")
        unsigned_webhook = (
            caller is not None
            and caller.get("role") != "administrator"
            and req_webhook is not None
            and req_webhook.strip() != saved_webhook
            and bool(req_webhook.strip())
        )
        try:
            if unsigned_webhook:
                def _run_unsigned():
                    import urllib.request
                    from datetime import datetime, timezone
                    targets: list[str] = []
                    if str(cfg.get("syslog_host") or "").strip():
                        res = siem.test_siem({**cfg, "webhook_url": ""})
                        targets.extend(res.get("targets") or [])
                    url = req_webhook.strip()
                    pinned_ip = siem._validate_webhook_url(url)
                    test_event = {
                        "kind": "siem.test",
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "actor": {"type": "system", "name": "spoolwarden"},
                        "subject": {"type": "siem", "id": "test"},
                        "data": {"message": "Spoolwarden SIEM connectivity test"},
                    }
                    payload = json.dumps(test_event, separators=(",", ":"), default=str).encode("utf-8")
                    ctx = siem._ssl_context()
                    opener = siem._build_https_opener(ctx, pinned_ip=pinned_ip) if urllib.request.urlopen is siem._ORIG_URLOPEN else None
                    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
                    resp_ctx = opener.open(req, timeout=siem._TIMEOUT_S) if opener is not None else urllib.request.urlopen(req, timeout=siem._TIMEOUT_S, context=ctx)
                    with resp_ctx as resp:
                        resp.read(64 * 1024)
                    targets.append("webhook")
                    return {"ok": True, "targets": targets}
                details = await anyio.to_thread.run_sync(_run_unsigned)
            else:
                details = await anyio.to_thread.run_sync(lambda: siem.test_siem(cfg))
        except Exception as e:  # noqa: BLE001
            raise Refused(400, str(e)) from e
        return {"ok": True, "details": details}

    # ---------- service accounts ----------
    async def service_accounts_list(request, body):
        if demo.is_on():
            return {"service_accounts": []}
        r = await page._helper({"op": "enterprise_service_account_op", "action": "list"})
        return {"service_accounts": r.get("service_accounts", [])}

    async def service_accounts_create(request, body):
        demo.stop()
        name = _str_field(body, "name", required=True, max_len=128)
        role = _str_field(body, "role", max_len=64) or "viewer"
        expires_days = _int_field(
            body.get("expires_in_days") if "expires_in_days" in body else body.get("expires_days"),
            "expires_in_days",
            minimum=1,
        )
        raw_cidrs = body.get("allowed_cidrs") if "allowed_cidrs" in body else body.get("cidr_allowlist")
        if raw_cidrs is not None and (not isinstance(raw_cidrs, list) or not all(isinstance(x, str) for x in raw_cidrs)):
            raise Refused(400, "allowed_cidrs must be a list of IP/CIDR strings", field="allowed_cidrs")
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None:
            if not await anyio.to_thread.run_sync(rbac.is_subset_of, role, caller.get("role", "")):
                raise Refused(403, "cannot assign a role with higher permissions than your own")
            if caller.get("role") != "administrator" and role == "administrator":
                raise Refused(403, "only an administrator may give a service account an administrator-class role")
        req: dict = {
            "op": "enterprise_service_account_op",
            "action": "create",
            "code": body.get("code", ""),
            "name": name,
            "role": role,
            "created_by": caller.get("username", "") if caller else "",
            "owner_id": caller.get("id", "") if caller else "",
        }
        if expires_days is not None:
            req["expires_in_days"] = expires_days
        if raw_cidrs is not None:
            req["allowed_cidrs"] = raw_cidrs
        r = await page._helper(req)                 # the helper wrote the key and its event in one transaction
        page.audit(request, f"service account {name} created")
        return {"ok": True, **r}

    async def service_accounts_revoke(request, body):
        demo.stop()
        sa_id = _valid_id(request.path_params.get("sa_id", ""), "sa_id")
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None:
            from ..enterprise import service_accounts
            tok = request.cookies.get(SESSION_COOKIE) or ""
            all_sa = await anyio.to_thread.run_sync(lambda: service_accounts.list_service_accounts(session_token=tok))
            target_sa = next((s for s in all_sa if s.get("id") == sa_id), None)
            # not visible to this session (RLS; an owner-less key): the helper's subset rule decides
            if target_sa is not None and not await anyio.to_thread.run_sync(
                rbac.is_subset_of, target_sa.get("role", ""), caller.get("role", "")
            ):
                raise Refused(403, "cannot revoke a service account with higher permissions than your own")
        await page._helper({
            "op": "enterprise_service_account_op",
            "action": "revoke",
            "code": body.get("code", ""),
            "sa_id": sa_id,
        })                                          # the helper revoked the key and wrote its event
        page.audit(request, f"service account {sa_id} revoked")
        return {"ok": True}

    # ---------- OIDC ----------
    async def oidc_save(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and (caller.get("role") or "").strip().lower() != "administrator":
            raise Refused(403, "Administrator role required")
        enabled = _bool_field(body, "enabled")
        issuer_url = _str_field(body, "issuer_url", max_len=512)
        client_id = _str_field(body, "client_id", max_len=256)
        client_secret = _str_field(body, "client_secret", max_len=512)
        redirect_uri = _str_field(body, "redirect_uri", max_len=512)
        scopes = _str_field(body, "scopes", max_len=256)
        groups_claim = _str_field(body, "groups_claim", max_len=128)
        default_role = _str_field(body, "default_role", max_len=64)
        jit_provision = _bool_field(body, "jit_provision")
        group_map = body.get("group_map")
        if group_map is not None and (
            not isinstance(group_map, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in group_map.items())
        ):
            raise Refused(400, "group_map must map group names to role ids", field="group_map")
        await _check_sso_roles_subset(request, default_role, group_map, body.get("group_rules"))
        if enabled is True and not issuer_url:
            raise Refused(400, "issuer_url is required when OIDC is enabled", field="issuer_url")
        oidc_patch: dict = {}
        for k, v in (
            ("issuer_url", issuer_url),
            ("client_id", client_id),
            ("redirect_uri", redirect_uri),
            ("scopes", scopes),
            ("groups_claim", groups_claim),
            ("default_role", default_role),
            ("jit_provision", jit_provision),
            ("group_map", group_map),
            ("group_rules", body.get("group_rules")),
        ):
            if v is not None:
                oidc_patch[k] = v
        req: dict = {"op": "enterprise_policy_set", "code": body.get("code", "")}
        if oidc_patch:
            req["oidc"] = oidc_patch
        if enabled is not None:
            req["toggles"] = {"oidc_sso": enabled}
        if oidc_patch or enabled is not None:
            await page._helper(req)
        if client_secret is not None:
            s_req: dict = {"op": "enterprise_secret_set", "code": body.get("code", ""), "name": "oidc_client_secret"}
            if client_secret == "":
                s_req["delete"] = True
            else:
                s_req["value"] = client_secret
            await page._helper(s_req)
        _emit("enterprise.sso_changed", {"type": "hub", "id": "oidc"}, {"provider": "oidc", "action": "saved"})
        page.audit(request, "enterprise OIDC configuration saved")
        return {"ok": True}

    # ---------- SCIM ----------
    async def scim_save(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "only administrators may configure SCIM")
        enabled = _bool_field(body, "enabled")
        if enabled is not None:
            await page._helper({
                "op": "enterprise_policy_set",
                "code": body.get("code", ""),
                "toggles": {"scim_enabled": enabled},
            })
        _emit("enterprise.policy_changed", {"type": "hub", "id": "scim"}, {"setting": "scim_enabled", "state": str(bool(enabled))})
        page.audit(request, "enterprise SCIM configuration saved")
        return {"ok": True}

    async def scim_token(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "only administrators may rotate the SCIM token")
        raw_token = f"fkscim_{secrets.token_urlsafe(32)}"
        await page._helper({
            "op": "enterprise_secret_set",
            "code": body.get("code", ""),
            "name": "scim_token",
            "value": raw_token,
        })
        _emit("enterprise.policy_changed", {"type": "hub", "id": "scim"}, {"setting": "scim_token", "state": "rotated"})
        page.audit(request, "enterprise SCIM bearer token rotated")
        return {"ok": True, "token": raw_token}

    # ---------- ACME ----------
    async def acme_save(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "Administrator role required")
        enabled = _bool_field(body, "enabled")
        directory_url = _str_field(body, "directory_url", max_len=512)
        email = _str_field(body, "email", max_len=256)
        domains = body.get("domains")
        if domains is not None and (not isinstance(domains, list) or not all(isinstance(d, str) for d in domains)):
            raise Refused(400, "domains must be a list of hostnames", field="domains")
        renew_days = _int_field(body.get("renew_days_before"), "renew_days_before", minimum=1)
        acme_patch: dict = {}
        for k, v in (
            ("directory_url", directory_url),
            ("email", email),
            ("domains", domains),
            ("renew_days_before", renew_days),
        ):
            if v is not None:
                acme_patch[k] = v
        req: dict = {"op": "enterprise_policy_set", "code": body.get("code", "")}
        if acme_patch:
            req["acme"] = acme_patch
        if enabled is not None:
            req["toggles"] = {"acme_enabled": enabled}
        from ..enterprise import siem
        before = await anyio.to_thread.run_sync(lambda: policy.load_policy(apply_break_glass=False))
        saved_pol = before
        if acme_patch or enabled is not None:
            saved_pol = (await page._helper(req)).get("policy") or before
        _emit("enterprise.policy_changed", {"type": "hub", "id": "acme"},
              {"setting": "acme", "state": "saved", "changes": siem.policy_changes(before, saved_pol) or None})
        page.audit(request, "enterprise ACME configuration saved")
        return {"ok": True}

    async def acme_renew(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "only administrators may renew Hub TLS certificates via ACME")
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        cfg = dict(pol.get("acme") or {})
        directory_url = str(body.get("directory_url") or cfg.get("directory_url") or "").strip()
        domains = body.get("domains") if body.get("domains") is not None else cfg.get("domains") or []
        if not isinstance(domains, (list, tuple)) or not all(isinstance(d, str) for d in domains):
            raise Refused(400, "domains must be a list of hostnames", field="domains")
        email = str(body.get("email") if body.get("email") is not None else cfg.get("email") or "").strip()
        ca_pem = str(body.get("ca_pem") or "")
        from ..enterprise import acme_client
        try:
            res = await anyio.to_thread.run_sync(
                lambda: acme_client.obtain_certificate(
                    directory_url,
                    list(domains),
                    email=email,
                    ca_pem=ca_pem,
                    install=False,
                    allow_private_ip=bool((pol.get("acme") or {}).get("allow_private_ip", False)),
                )
            )
        except (acme_client.AcmeError, ValueError) as e:
            raise Refused(400, str(e)) from e
        r = await page._helper({
            "op": "cert_upload",
            "code": body.get("code", ""),
            "cert": res["cert_pem"],
            "key": res["key_pem"],
        })
        info = r.get("cert") or {}
        _emit(
            "cert.changed",
            {"type": "hub", "id": "tls"},
            {
                "action": "acme_renewed",
                "subject": str(info.get("subject") or ""),
                "expires": str(info.get("not_after") or ""),
                "fingerprint": str(info.get("sha256_fingerprint") or info.get("fingerprint") or ""),
            },
        )
        page.audit(request, "Hub TLS certificate renewed via ACME")
        return {"ok": True, "cert": info}

    # ---------- network ----------
    async def network_get(request, body):
        if demo.is_on():
            pol = copy.deepcopy(policy.DEFAULTS)
            net_cfg = dict(pol.get("network") or {})
            return {
                "network": net_cfg,
                "trusted_proxies": list(net_cfg.get("trusted_proxies") or []),
                "admin_allowlist": list(net_cfg.get("admin_allowlist") or []),
            }
        try:
            pol = await anyio.to_thread.run_sync(policy.load_policy)
        except Exception as exc:
            from ..enterprise.store import break_glass, network_lkg
            from ..setup_page import _is_store_unavailable
            if not (_is_store_unavailable(exc) and break_glass.is_active()):
                raise
            try:
                lkg = await anyio.to_thread.run_sync(network_lkg.fallback)
            except Exception:
                lkg = {}
            proxies = list(lkg.get("trusted_proxies") or []) if isinstance(lkg, dict) else []
            allowlist = list(lkg.get("admin_allowlist") or []) if isinstance(lkg, dict) else []
            net_cfg = dict(copy.deepcopy(policy.DEFAULTS).get("network") or {})
            net_cfg["trusted_proxies"] = proxies
            net_cfg["admin_allowlist"] = allowlist
            return {
                "network": net_cfg,
                "trusted_proxies": proxies,
                "admin_allowlist": allowlist,
                "db_unavailable": True,
                "break_glass": True,
            }
        net_cfg = dict(pol.get("network") or {})
        return {
            "network": net_cfg,
            "trusted_proxies": list(net_cfg.get("trusted_proxies") or []),
            "admin_allowlist": list(net_cfg.get("admin_allowlist") or []),
        }
    async def network_save(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "Administrator role required")
        trusted_proxies = body.get("trusted_proxies")
        admin_allowlist = body.get("admin_allowlist")
        for fname, val in (("trusted_proxies", trusted_proxies), ("admin_allowlist", admin_allowlist)):
            if val is not None:
                if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                    raise Refused(400, f"{fname} must be a list of IP/CIDR strings", field=fname)
                for item in val:
                    cidr = item.strip()
                    if not cidr:
                        raise Refused(400, f"{fname} contains an empty CIDR entry", field=fname)
                    try:
                        net = ipaddress.ip_network(cidr, strict=False)
                    except ValueError:
                        raise Refused(400, f"invalid CIDR {item!r} in {fname}", field=fname) from None
                    if fname == "trusted_proxies" and net.prefixlen == 0:
                        raise Refused(400, "wildcard CIDR (0.0.0.0/0 or ::/0) is not allowed in trusted_proxies", field=fname)
        net_patch: dict = {}
        if trusted_proxies is not None:
            net_patch["trusted_proxies"] = trusted_proxies
        if admin_allowlist is not None:
            net_patch["admin_allowlist"] = admin_allowlist
        if not net_patch:
            raise Refused(400, "trusted_proxies or admin_allowlist is required")
        await page._helper({
            "op": "enterprise_policy_set",
            "code": body.get("code", ""),
            "network": net_patch,
        })
        _emit("enterprise.policy_changed", {"type": "hub", "id": "network"}, {"setting": "network", "state": "saved"})
        page.audit(request, "enterprise network policy saved")
        return {"ok": True}

    return [
        ("/enterprise/overview", g(overview), "GET"),
        ("/enterprise/toggles", w(set_toggles), "POST"),
        ("/enterprise/users", g(users_list), "GET"),
        ("/enterprise/users", w(users_create), "POST"),
        ("/enterprise/users/{user_id}", w(users_update), "POST"),
        ("/enterprise/users/{user_id}/password", w(users_password), "POST"),
        ("/enterprise/users/{user_id}/reset-mfa", w(users_reset_mfa), "POST"),
        ("/enterprise/users/{user_id}/mfa-enrol-code", w(users_mfa_enrol_code), "POST"),
        ("/enterprise/users/{user_id}/delete", w(users_delete), "POST"),
        ("/enterprise/roles", g(roles_list), "GET"),
        ("/enterprise/roles", w(roles_upsert), "POST"),
        ("/enterprise/roles/{role_id}/delete", w(roles_delete), "POST"),
        ("/enterprise/sessions", g(sessions_list), "GET"),
        ("/enterprise/sessions/revoke-all", w(sessions_revoke_all), "POST"),
        ("/enterprise/sessions/{session_id}/revoke", w(sessions_revoke), "POST"),
        ("/enterprise/sso", g(sso_get), "GET"),
        ("/enterprise/ldap", w(ldap_save), "POST"),
        ("/enterprise/ldap/test", w(ldap_test), "POST"),
        ("/enterprise/ldap/claim", w(ldap_claim), "POST"),
        ("/enterprise/ldap/sync", w(ldap_sync), "POST"),
        ("/enterprise/saml", w(saml_save), "POST"),
        ("/enterprise/saml/idp-metadata", w(saml_idp_metadata), "POST"),
        ("/enterprise/saml/sp-key", w(saml_sp_key), "POST"),
        ("/enterprise/oidc", w(oidc_save), "POST"),
        ("/enterprise/scim", w(scim_save), "POST"),
        ("/enterprise/scim/token", w(scim_token), "POST"),
        ("/enterprise/siem", g(siem_get), "GET"),
        ("/enterprise/siem", w(siem_save), "POST"),
        ("/enterprise/siem/test", w(siem_test), "POST"),
        ("/enterprise/service-accounts", g(service_accounts_list), "GET"),
        ("/enterprise/service-accounts", w(service_accounts_create), "POST"),
        ("/enterprise/service-accounts/{sa_id}/revoke", w(service_accounts_revoke), "POST"),
        ("/enterprise/certs", g(certs_get), "GET"),
        ("/enterprise/certs/renew", w(certs_renew), "POST"),
        ("/enterprise/certs/csr", w(certs_csr), "POST"),
        ("/enterprise/certs/upload", w(certs_upload), "POST"),
        ("/enterprise/certs/ca", w(certs_ca), "POST"),
        ("/enterprise/acme", w(acme_save), "POST"),
        ("/enterprise/acme/renew", w(acme_renew), "POST"),
        ("/enterprise/network", g(network_get), "GET"),
        ("/enterprise/network", w(network_save), "POST"),
        ("/enterprise/activity", g(activity), "GET"),
    ] + _auth_endpoints(page)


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


def _auth_endpoints(page) -> list[tuple]:
    """Auth endpoints mounted both at root (`/auth/*`) and under `/setup/api/auth/*`."""
    from ..setup_page import (
        BAD_HOST,
        DB_UNAVAILABLE_HEADERS,
        HEADERS,
        HOME_ONLY,
        MAX_BODY,
        Refused,
        _principal_from_session_dict,
        _store_error_json,
        db_unavailable_reply,
        trusted_proxy_nets,
    )

    def guard_auth(fn, *, check_origin: bool = False, sign_in: bool = False, page_route: bool = False):
        """`sign_in`: a sign-in surface, which checks the store (`signin.store_check`) before it answers and answers
        503 `ent_db_unavailable` while the store is down; `page_route`: a browser opens it, so a browser gets the
        503 as a plain page."""
        async def route(request: Request):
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
                if not page._lan(request):
                    return JSONResponse({"error": HOME_ONLY}, 403)
                if not page._host_ok(request):
                    return JSONResponse({"error": BAD_HOST}, 403)
                if check_origin and request.method in ("POST", "DELETE") and not page._origin_ok(request):
                    return JSONResponse({"error": "bad origin"}, 403)
                cfg = await anyio.to_thread.run_sync(config.load)
                if "enterprise" not in modules.enabled(cfg):
                    return JSONResponse({"error": "enterprise_disabled"}, 404)
                request.state.store_break_glass = False
                if sign_in:
                    from ..enterprise.auth import signin as ent_signin
                    from ..enterprise.store.errors import SchemaIncompatibleError, StoreUnavailable
                    try:
                        store_up = await anyio.to_thread.run_sync(ent_signin.store_check)
                    except StoreUnavailable as exc:
                        if isinstance(exc, SchemaIncompatibleError):
                            raise
                        return db_unavailable_reply(request, page=page_route)
                    # break-glass login="off" with the store down: multi-user login is overlaid off, so the route
                    # answers as it does then and reads no session
                    request.state.store_break_glass = not store_up
                raw_sess = request.cookies.get(SESSION_COOKIE)
                if isinstance(raw_sess, str) and raw_sess and not request.state.store_break_glass:
                    sess = await anyio.to_thread.run_sync(sessions.validate_session, raw_sess)
                    if sess is not None:
                        pol = await anyio.to_thread.run_sync(policy.load_policy)
                        denied = await anyio.to_thread.run_sync(
                            _admin_login_denied, request, pol, sess, sess.get("auth_method") or "session"
                        )
                        if denied is not None:
                            return denied
                        sess_restrictions = tuple(sess.get("restrictions") or ())
                        if sess_restrictions:
                            from ..enterprise.auth import restrictions as ent_restrictions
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
                return await fn(request)
            except Refused as e:
                if e.status == 503 and e.extra.get("code") == "ent_db_unavailable":
                    return JSONResponse(
                        {"error": "ent_db_unavailable", "code": "ent_db_unavailable", "message": e.message or _db_unavailable_text()},
                        503,
                        headers=DB_UNAVAILABLE_HEADERS,
                    )
                return JSONResponse({"error": e.message, **e.extra}, e.status, headers={"Cache-Control": "no-store"})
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
        return route

    def _hub_client_ctx(request: Request, *, kind: str = "browser", surface: str = "hub", client_type: str = "hub"):
        from ..enterprise.auth.types import ClientContext
        client_ip = page._effective_client_ip(request)
        device_marker = users.clean_device_marker(request.cookies.get(users.DEVICE_COOKIE))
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

    def _session_principal(request: Request) -> tuple[str, dict, object]:
        token = request.cookies.get(SESSION_COOKIE)
        if not isinstance(token, str) or not token:
            raise Refused(401, "authentication required")
        sess = sessions.validate_session(token)
        if not sess:
            raise Refused(401, "authentication required")
        role_id = str(sess.get("role") or "")
        perms = rbac.effective_permissions(role_id) if role_id else {}
        principal = _principal_from_session_dict(sess, perms)
        return token, sess, principal

    def _admin_login_denied(request: Request, pol: dict, user: dict, method: str) -> JSONResponse | None:
        if not rbac.is_admin_role(user.get("role", "")):
            return None
        allowlist = (pol.get("network") or {}).get("admin_allowlist") or []
        if allowlist and not page._admin_ip_allowed(request, allowlist):
            username = str(user.get("username") or "")
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": username or method},
                {"username": username, "method": method, "ip": page._client_key(request), "reason": "admin_ip_denied"},
            )
            return JSONResponse({"error": "admin_ip_denied"}, 403)
        return None

    def _extract_pkce_from_body_or_query(request: Request, body: dict | None = None) -> dict | None:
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

    def _outcome_user_dict(outcome) -> dict:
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

    def _format_hub_outcome(
        request: Request,
        outcome,
        *,
        pkce_params: dict | None = None,
        json_response: bool = True,
        redirect_to: str = "/setup",
        delete_sso_cookie: str | None = None,
        mfa_error: bool = False,
    ) -> Response:
        had_device = users.clean_device_marker(request.cookies.get(users.DEVICE_COOKIE))
        state = outcome.state
        if state == "REFUSED":
            status = int(outcome.http_status or 401)
            code = outcome.error_code or ("ent_db_unavailable" if status == 503 else "invalid_credentials")
            if status == 503 or code == "ent_db_unavailable":
                return JSONResponse(
                    {"error": "ent_db_unavailable", "code": "ent_db_unavailable", "message": _db_unavailable_text()},
                    503,
                    headers={"Cache-Control": "no-store"},
                )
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
                    resp.delete_cookie(_SSO_NONCE_COOKIE, path="/", secure=True, httponly=True, samesite=delete_sso_cookie)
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

        user_dict = _outcome_user_dict(outcome)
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
                resp.delete_cookie(_SSO_NONCE_COOKIE, path="/", secure=True, httponly=True, samesite=delete_sso_cookie)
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
            resp.delete_cookie(_SSO_NONCE_COOKIE, path="/", secure=True, httponly=True, samesite=delete_sso_cookie)
        return resp

    async def login_page(request: Request):
        q = request.query_params
        preserved = {
            k: v
            for k in ("mfa_token", "redirect_uri", "code_challenge", "code_challenge_method", "state", "client_type")
            if (v := q.get(k))
        }
        qs = f"?{urlencode(preserved)}" if preserved else ""
        target = f"/setup{qs}#login"
        body = (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Sign in</title></head>"
            "<body><main><h1>Sign in</h1>"
            f"<p><a href='{target}'>Continue to Setup Console sign in</a></p>"
            "</main></body></html>"
        )
        return HTMLResponse(body, headers=HEADERS)

    async def login_post(request: Request):
        demo.stop()
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        username = _str_field(body, "username", required=True, max_len=64)
        password = _str_field(body, "password", required=True, max_len=256)
        provider = _str_field(body, "provider", max_len=32) or "local"
        if provider not in _VALID_PROVIDERS and provider != "password":
            raise Refused(400, "provider must be local or ldap", field="provider")
        pkce_params = _extract_pkce_from_body_or_query(request, body)
        pid = "password" if provider == "local" else provider

        from ..enterprise.auth import signin
        ctx = await anyio.to_thread.run_sync(lambda: _hub_client_ctx(
            request,
            kind="browser",
            surface="hub",
            client_type=(pkce_params["client_type"] if pkce_params else "hub"),
        ))

        def _run():
            return signin.begin(
                pid,
                {"username": username, "password": password},
                ctx,
                pkce_challenge=(pkce_params["code_challenge"] if pkce_params else ""),
                redirect_uri=(pkce_params["redirect_uri"] if pkce_params else ""),
            )

        try:
            place = await anyio.to_thread.run_sync(lambda: signin.gate_place(ctx, username=username))
            outcome = await _in_account_gate(place, _run)
        except login_gate.GateFull:
            return _gate_full_reply(_LOGIN_REFUSED)
        if outcome.state == "NEED" and pkce_params is not None and outcome.pending_ref:
            _store_sso_ui_meta(outcome.pending_ref, {"pkce": pkce_params})
        if outcome.state in ("COMPLETE", "RESTRICTED"):
            page.audit(request, f"user {username} signed in")
        return _format_hub_outcome(request, outcome, pkce_params=pkce_params, json_response=True)

    async def logout_post(request: Request):
        token = request.cookies.get(SESSION_COOKIE)
        if not demo.is_on() and isinstance(token, str) and token:
            sess = await anyio.to_thread.run_sync(lambda: sessions.validate_session(token, touch=False))
            if sess:
                await anyio.to_thread.run_sync(sessions.revoke_session, sess["id"])
                await anyio.to_thread.run_sync(sessions.request_root_unseal, token)     # F-002: the root seal goes too
                _emit("auth.logout", {"type": "hub", "id": sess.get("username") or ""}, {"surface": "setup"})
        resp = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
        _clear_session_cookie(resp)
        return resp

    async def me_get(request: Request):
        token = request.cookies.get(SESSION_COOKIE)
        if demo.is_on() or not isinstance(token, str) or not token:
            return JSONResponse({"authenticated": False, "user": None}, headers={"Cache-Control": "no-store"})
        sess = await anyio.to_thread.run_sync(sessions.validate_session, token)
        if not sess:
            return JSONResponse({"authenticated": False, "user": None}, headers={"Cache-Control": "no-store"})
        restrictions = list(sess.get("restrictions") or ())
        return JSONResponse(
            {
                "authenticated": True,
                # the answer's shape is the one the page and its clients have always read
                "user": {
                    "id": sess["user_id"],
                    "username": sess["username"],
                    "role": sess["role"],
                    "mfa_enroll_required": ("enrol_factor" in restrictions) or bool(sess.get("mfa_enroll_required")),
                    "must_change_password": ("change_password" in restrictions) or bool(sess.get("must_change_password")),
                },
            },
            headers={"Cache-Control": "no-store"},
        )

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
        bind = request.cookies.get(_CONSENT_COOKIE) or ""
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
        from ..station.page import catalogue_text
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

    async def consent_get(request: Request):
        demo.stop()
        rec_id = request.query_params.get("id") or ""
        return _consent_page(rec_id, _consent_record(request, rec_id, pop=False))

    async def consent_post(request: Request):
        demo.stop()
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            raise Refused(403, "cross-site PKCE request refused")
        try:
            raw_form = (await http_body.read_bytes(request, MAX_BODY)).decode("utf-8")
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except UnicodeDecodeError:
            raise Refused(400, "malformed form body") from None
        form = {k: v[0] for k, v in parse_qs(raw_form, keep_blank_values=True).items() if v}
        rec = _consent_record(request, form.get("id") or "", pop=True)
        user = rec["user"]
        source = str(rec.get("source_session") or "")
        source_token = str(rec.get("source_token") or request.cookies.get(SESSION_COOKIE) or "")
        if source:
            # Verify the source browser session is still alive via ctx.begin_user
            if source_token:
                live_sess = await anyio.to_thread.run_sync(sessions.validate_session, source_token)
                if live_sess is None or str(live_sess.get("id") or "") != source:
                    raise Refused(401, "not authenticated")
            else:
                # no token to check it with: the kit server cannot list sessions without one (fails closed)
                raise Refused(401, "not authenticated")
        from ..enterprise.auth import signin
        try:
            code = await anyio.to_thread.run_sync(
                lambda: signin.create_pkce_handoff(
                    user,
                    code_challenge=rec["code_challenge"],
                    redirect_uri=rec["redirect_uri"],
                    client_type=rec["client_type"],
                    client_ip=page._client_key(request),
                    source_token=source_token,
                    pkce_kw=rec.get("pkce_kw"),
                )
            )
        except signin.FactorError as exc:
            raise Refused(exc.http_status, str(exc), code=exc.code) from exc
        redirect_uri, state = rec["redirect_uri"], rec["state"]
        sep = "&" if "?" in redirect_uri else "?"
        params = urlencode({"code": code, **({"state": state} if state else {})})
        resp = RedirectResponse(f"{redirect_uri}{sep}{params}", status_code=302)
        resp.delete_cookie(_CONSENT_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return resp

    async def client_login(request: Request):
        demo.stop()
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            raise Refused(403, "cross-site PKCE request refused")
        q = request.query_params
        redirect_uri = q.get("redirect_uri")
        code_challenge = q.get("code_challenge")
        state = q.get("state") or ""
        client_type = (q.get("client_type") or "client").strip()
        challenge_method = q.get("code_challenge_method")
        if not _safe_redirect_uri(redirect_uri, challenge_method):
            raise Refused(400, "invalid redirect_uri", field="redirect_uri")
        if not isinstance(code_challenge, str) or not code_challenge.strip():
            raise Refused(400, "code_challenge is required", field="code_challenge")
        token = request.cookies.get(SESSION_COOKIE)
        if getattr(request.state, "store_break_glass", False):
            token = None
        sess = await anyio.to_thread.run_sync(sessions.validate_session, token) if isinstance(token, str) and token else None
        if not sess:
            next_qs = urlencode({k: v for k, v in q.items() if isinstance(v, str)})
            return RedirectResponse(f"/auth/login?{next_qs}" if next_qs else "/auth/login", status_code=302)
        restrictions = tuple(sess.get("restrictions") or ())
        if "change_password" in restrictions or bool(sess.get("must_change_password")):
            raise Refused(403, "password_change_required")
        if "enrol_factor" in restrictions or bool(sess.get("mfa_enroll_required")):
            raise Refused(403, "mfa_enroll_required")
        if "enrol_phr" in restrictions:
            raise Refused(403, "phr_enroll_required")
        from ..setup_page import _public_policy
        pub = await anyio.to_thread.run_sync(_public_policy)
        if pub.admins_local_only and bool(sess.get("role_admin_class")) and str(sess.get("source") or "local") != "local":
            return JSONResponse(
                {"error": "admins_local_only", "code": "admins_local_only", "message": _admins_local_only_text()},
                403,
                headers={"Cache-Control": "no-store"},
            )
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        user_view = {
            "id": sess["user_id"],
            "username": sess["username"],
            "role": sess["role"],
            "source": sess.get("source") or "local",
        }
        denied = _admin_login_denied(request, pol, user_view, sess.get("auth_method") or "session")
        if denied is not None:
            return denied
        # the validated view leaves out the IdP logout binding: take it from the stored session, so the client's
        # session ends with the browser's at a SAML or OIDC logout
        binding = {"saml_name_id": "", "saml_session_index": "", "oidc_sid": ""}
        if str(sess.get("source") or "local") != "local":
            stored = await anyio.to_thread.run_sync(
                lambda: sessions.list_sessions(sess["user_id"], session_token=token)
            )
            own = next((r for r in stored if str(r.get("id") or "") == str(sess.get("id") or "")), None) or {}
            binding = {k: str(own.get(k) or sess.get(k) or "") for k in binding}
        return _pkce_consent_reply(
            user_view,
            client_type,
            code_challenge,
            redirect_uri,
            state,
            auth_method=str(sess.get("auth_method") or "local"),
            amr=tuple(sess.get("amr") or ()),
            aal=int(sess.get("aal") or 1),
            phishing_resistant=bool(sess.get("phishing_resistant")),
            auth_time=sess.get("auth_time"),
            idp_acr=str(sess.get("idp_acr") or ""),
            saml_name_id=binding["saml_name_id"],
            saml_session_index=binding["saml_session_index"],
            oidc_sid=binding["oidc_sid"],
            source_session=str(sess.get("id") or ""),
            source_token=token if isinstance(token, str) else "",
            mfa_satisfied=bool(sess.get("mfa_satisfied")),
        )

    async def saml_metadata(request: Request):
        demo.stop()
        try:
            pol = await anyio.to_thread.run_sync(policy.load_policy)
            sp_cert = await anyio.to_thread.run_sync(users.get_secret, "saml_sp_cert")
            if not sp_cert:
                raise Refused(400, "SAML SP keypair not configured")
            xml = saml_auth.sp_metadata_xml(pol["saml"], sp_cert)
        except saml_auth.SamlError as e:
            raise Refused(400, str(e)) from e
        return Response(xml, media_type="application/samlmetadata+xml", headers={"Cache-Control": "no-store"})

    async def saml_login(request: Request):
        demo.stop()
        q = request.query_params
        redirect_uri = q.get("redirect_uri")
        code_challenge = q.get("code_challenge")
        state = q.get("state") or ""
        client_type = (q.get("client_type") or "client").strip()
        if (
            (redirect_uri is not None or code_challenge is not None or q.get("state") is not None)
            and (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site"
        ):
            raise Refused(403, "cross-site PKCE login request rejected")
        pkce_params = None
        if redirect_uri is not None or code_challenge is not None:
            if not _safe_redirect_uri(redirect_uri, q.get("code_challenge_method")):
                raise Refused(400, "invalid redirect_uri", field="redirect_uri")
            if not isinstance(code_challenge, str) or not code_challenge.strip():
                raise Refused(400, "code_challenge is required", field="code_challenge")
            pkce_params = {
                "redirect_uri": redirect_uri.strip(),
                "code_challenge": code_challenge.strip(),
                "state": state,
                "client_type": client_type,
            }
        next_path = _safe_relay_state((q.get("next") or "")[:256]) if q.get("next") else "/setup"

        def _run():
            from ..enterprise.auth import signin
            ctx = _hub_client_ctx(request, kind="browser", surface="hub", client_type=client_type)
            return signin.begin(
                "saml",
                {"relay_state": next_path, "state": state},
                ctx,
                pkce_challenge=(pkce_params["code_challenge"] if pkce_params else ""),
                redirect_uri=(pkce_params["redirect_uri"] if pkce_params else ""),
                reauth_aal=_reauth_aal(q.get("reauth")),
            )

        outcome = await anyio.to_thread.run_sync(_run)
        if outcome.state == "REFUSED":
            return _format_hub_outcome(request, outcome)
        ch_data = dict(outcome.challenge.data) if outcome.challenge is not None else {}
        url = str(ch_data.get("redirect_url") or ch_data.get("url") or "")
        if not url:
            raise Refused(400, "SAML sign-in could not start")
        cookie_val = outcome.pending_ref or str(ch_data.get("request_id") or "")
        _store_sso_ui_meta(cookie_val, {"next_path": next_path, "pkce": pkce_params, "request_id": ch_data.get("request_id", "")},
                           client=page._client_key(request))
        resp = RedirectResponse(url, status_code=302)
        resp.set_cookie(
            _SSO_NONCE_COOKIE,
            cookie_val,
            max_age=int(saml_auth.REQUEST_TTL_S),
            path="/",
            secure=True,
            httponly=True,
            samesite="none",
        )
        return resp

    async def saml_acs(request: Request):
        demo.stop()
        try:
            raw_body = await http_body.read_bytes(request, _MAX_SAML_BYTES)
        except http_body.BodyTooLarge:
            raise Refused(413, "SAML response too large") from None
        try:
            form_text = raw_body.decode("utf-8")
            form = parse_qs(form_text, keep_blank_values=True)
        except (UnicodeDecodeError, ValueError):
            raise Refused(400, "malformed form body") from None

        saml_vals = form.get("SAMLResponse") or []
        saml_response = saml_vals[0] if saml_vals else ""
        relay_vals = form.get("RelayState") or []
        relay_state = relay_vals[0] if relay_vals else ""
        if not isinstance(saml_response, str) or not saml_response.strip():
            raise Refused(400, "SAMLResponse is required", field="SAMLResponse")
        cookie_nonce = request.cookies.get(_SSO_NONCE_COOKIE) or ""
        if not cookie_nonce:
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": "saml"},
                {"username": "", "method": "saml", "ip": page._client_key(request), "reason": "nonce_missing"},
            )
            raise Refused(401, "SAML authentication failed")
        # the RelayState answers only the browser that began the sign-in: it must be the one worked out from this
        # browser's cookie (a response posted with another sign-in's RelayState is not this browser's)
        if not isinstance(relay_state, str) or not secrets.compare_digest(
            relay_state.encode("utf-8"), saml_auth.relay_state_for(cookie_nonce).encode("utf-8")
        ):
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": "saml"},
                {"username": "", "method": "saml", "ip": page._client_key(request), "reason": "nonce_mismatch"},
            )
            raise Refused(401, "SAML authentication failed")
        ui_meta = _pop_sso_ui_meta(cookie_nonce)

        def _run():
            from ..enterprise.auth import signin
            pkce_meta = ui_meta.get("pkce") or {}
            ctx = _hub_client_ctx(request, kind="browser", surface="hub", client_type=pkce_meta.get("client_type") or "hub")
            return signin.continue_step(
                cookie_nonce,
                "saml",
                {"saml_response": saml_response.strip(), "relay_state": relay_state},
                ctx,
            )

        outcome = await anyio.to_thread.run_sync(_run)
        if outcome.state in ("COMPLETE", "RESTRICTED"):
            u = _outcome_user_dict(outcome)
            page.audit(request, f"user {u.get('username') or 'saml'} signed in via SAML")
        # the RelayState is opaque: the page to return to is the one this browser's sign-in started from
        target = _safe_relay_state(ui_meta.get("next_path"))
        return _format_hub_outcome(
            request,
            outcome,
            pkce_params=ui_meta.get("pkce"),
            json_response=False,
            redirect_to=target,
            delete_sso_cookie="none",
        )

    async def saml_logout(request: Request):
        demo.stop()
        limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "saml_logout")
        if limited is not None:
            return limited
        saml_req = request.query_params.get("SAMLRequest")
        if not saml_req and request.method == "POST":
            try:
                raw_body = await http_body.read_bytes(request, _MAX_SAML_BYTES)
                form = parse_qs(raw_body.decode("utf-8"), keep_blank_values=True)
                vals = form.get("SAMLRequest") or []
                saml_req = vals[0] if vals else ""
            except (http_body.BodyTooLarge, UnicodeDecodeError, ValueError):
                saml_req = ""
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        saml_cfg = pol.get("saml") or {}
        if isinstance(saml_req, str) and saml_req.strip():
            try:
                info = await anyio.to_thread.run_sync(
                    saml_auth.process_logout_request, saml_req.strip(), saml_cfg
                )
            except saml_auth.SamlError as e:
                raise Refused(400, str(e)) from e
            revoked = await anyio.to_thread.run_sync(
                sessions.revoke_sessions_by_saml,
                info["name_id"],
                info.get("session_index", ""),
            )
            _emit(
                "enterprise.session_revoked",
                {"type": "hub", "id": info["name_id"]},
                {"target": info["name_id"], "session_id": info.get("session_index", ""), "reason": "saml_slo"},
            )
            resp = JSONResponse({"ok": True, "revoked": revoked}, headers={"Cache-Control": "no-store"})
            _clear_session_cookie(resp)
            return resp

        if request.method == "GET":
            raise Refused(405, "POST is required for user-initiated logout")

        token = request.cookies.get(SESSION_COOKIE)
        sess = None
        if isinstance(token, str) and token:
            sess = await anyio.to_thread.run_sync(lambda: sessions.validate_session(token, touch=False))
            if sess:
                await anyio.to_thread.run_sync(sessions.revoke_session, sess["id"])
                _emit(
                    "auth.logout",
                    {"type": "hub", "id": sess.get("username") or ""},
                    {"surface": "saml_slo"},
                )
        idp_slo_url = str(saml_cfg.get("idp_slo_url") or "").strip()
        if idp_slo_url and sess and sess.get("saml_name_id"):
            try:
                slo_url, _ = await anyio.to_thread.run_sync(
                    saml_auth.build_logout_request,
                    saml_cfg,
                    sess["saml_name_id"],
                    sess.get("saml_session_index", ""),
                )
                resp = RedirectResponse(slo_url, status_code=302)
                _clear_session_cookie(resp)
                return resp
            except saml_auth.SamlError as e:
                raise Refused(400, str(e)) from e

        resp = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
        _clear_session_cookie(resp)
        return resp

    async def change_password_post(request: Request):
        demo.stop()
        token, sess, principal = await anyio.to_thread.run_sync(_session_principal, request)
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        denied = _admin_login_denied(request, pol, sess, sess.get("auth_method") or "session")
        if denied is not None:
            return denied
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        current_pw = _str_field(body, "current_password", required=True, max_len=256)
        new_pw = _str_field(body, "new_password", required=True, max_len=256)
        from ..enterprise.auth import helper_client
        await anyio.to_thread.run_sync(
            lambda: helper_client.call(
                "enterprise_change_password",
                {
                    "user_id": principal.id,
                    "current_password": current_pw,
                    "new_password": new_pw,
                    "keep_session_id": principal.session_id,
                },
                client=page._client_key(request),
                enterprise_session=token,
            )
        )
        page.audit(request, f"user {principal.username} changed password")
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    async def mfa_enroll_post(request: Request):
        demo.stop()
        token, sess, principal = await anyio.to_thread.run_sync(_session_principal, request)
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        denied = _admin_login_denied(request, pol, sess, sess.get("auth_method") or "session")
        if denied is not None:
            return denied
        if getattr(principal, "source", "local") != "local":
            # the legacy MFA routes' answer for a directory or SSO account, as they have always given it
            raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        enrol_code = _str_field(body, "enrol_code", max_len=64) or ""
        current_code = _str_field(body, "current_code", max_len=64) or ""

        def _run():
            from ..enterprise.auth import signin
            ctx = _hub_client_ctx(request, kind="browser", surface="hub")
            return signin.enrol_begin(
                principal,
                "totp",
                {"enrol_code": enrol_code, "current_code": current_code, "enterprise_session": token},
                ctx,
            )

        ch = await anyio.to_thread.run_sync(_run)
        data = dict(ch.data or {})
        out: dict = {"ok": True, **data}
        if ch.credential_id:
            out["credential_id"] = ch.credential_id
        if data.get("uri") and not data.get("qr_svg"):
            from ..enterprise import mfa
            out["qr_svg"] = mfa.qr_svg(data["uri"])
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    async def mfa_confirm_post(request: Request):
        demo.stop()
        token, sess, principal = await anyio.to_thread.run_sync(_session_principal, request)
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        denied = _admin_login_denied(request, pol, sess, sess.get("auth_method") or "session")
        if denied is not None:
            return denied
        if getattr(principal, "source", "local") != "local":
            # the legacy MFA routes' answer for a directory or SSO account, as they have always given it
            raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        if body.get("secret") is not None:
            raise Refused(400, "secret must not be supplied by client", field="secret")
        code = _str_field(body, "code", required=True, max_len=32)
        cred_id = _str_field(body, "credential_id", max_len=64) or ""

        def _run():
            from ..enterprise.auth import signin
            ctx = _hub_client_ctx(request, kind="browser", surface="hub")
            proof = {"code": code, "enterprise_session": token, "session_id": principal.session_id or ""}
            if cred_id:
                proof["credential_id"] = cred_id
            return signin.enrol_finish(principal, "totp", proof, ctx)

        cred = await anyio.to_thread.run_sync(_run)
        page.audit(request, f"user {principal.username} enrolled in MFA")
        return JSONResponse({"ok": True, "credential": _serialize_credential(cred)}, headers={"Cache-Control": "no-store"})

    async def mfa_verify_post(request: Request):
        demo.stop()
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        mfa_token = _str_field(body, "mfa_token", max_len=256) or _str_field(body, "pending_ref", max_len=256)
        if not mfa_token:
            raise Refused(400, "mfa_token is required", field="mfa_token")
        code = _str_field(body, "code", max_len=32)
        recovery_code = _str_field(body, "recovery_code", max_len=64)
        if not code and not recovery_code:
            raise Refused(400, "code or recovery_code is required", field="code")
        pkce_params = _extract_pkce_from_body_or_query(request, body) or _pop_sso_ui_meta(mfa_token).get("pkce")

        from ..enterprise.auth import signin
        ctx = await anyio.to_thread.run_sync(lambda: _hub_client_ctx(
            request,
            kind="browser",
            surface="hub",
            client_type=(pkce_params["client_type"] if pkce_params else "hub"),
        ))

        def _run():
            provider_id, proof = signin.legacy_mfa_step(code, recovery_code)
            return signin.continue_step(mfa_token, provider_id, proof, ctx)

        try:
            place = await anyio.to_thread.run_sync(lambda: signin.gate_place(ctx, pending_ref=mfa_token))
            outcome = await _in_account_gate(place, _run)
        except login_gate.GateFull:
            return _gate_full_reply("invalid MFA code")
        if outcome.state in ("COMPLETE", "RESTRICTED"):
            u = _outcome_user_dict(outcome)
            page.audit(request, f"user {u.get('username') or ''} signed in (MFA)")
        want_json = True
        if pkce_params is not None or ((outcome.session or {}).get("redirect_uri") and (outcome.session or {}).get("code_challenge")):
            want_json = "application/json" in (request.headers.get("accept") or "").lower()
        return _format_hub_outcome(
            request,
            outcome,
            pkce_params=pkce_params,
            json_response=want_json,
            mfa_error=True,
        )

    async def mfa_disable_post(request: Request):
        """Disable MFA via helper factor revocation (fixes B-02; never writes users.set_user_mfa directly)."""
        demo.stop()
        token, sess, principal = await anyio.to_thread.run_sync(_session_principal, request)
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        denied = _admin_login_denied(request, pol, sess, sess.get("auth_method") or "session")
        if denied is not None:
            return denied
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        code = _str_field(body, "code", required=True, max_len=64)
        password = _str_field(body, "password", max_len=256) or ""
        credential_id = _str_field(body, "credential_id", max_len=64) or ""

        def _run():
            from ..enterprise.auth import signin
            ctx = _hub_client_ctx(request, kind="browser", surface="hub")
            proof = {"code": code, "enterprise_session": token}
            if password:
                proof["password"] = password
            target_cred_id = credential_id
            if not target_cred_id:
                try:
                    creds = users.list_credentials(principal.id, session_token=token, cred_type="totp", state="active")
                except AttributeError:
                    creds = []
                if creds:
                    first = creds[0]
                    target_cred_id = str(first.get("id") if isinstance(first, dict) else getattr(first, "id", ""))
            signin.revoke_credential(principal, principal.id, target_cred_id, proof, ctx)

        await anyio.to_thread.run_sync(_run)
        page.audit(request, f"user {principal.username} disabled MFA")
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    async def oidc_login(request: Request):
        demo.stop()
        q = request.query_params
        next_path = _safe_relay_state(q.get("next"))
        redirect_uri = q.get("redirect_uri") or ""
        code_challenge = q.get("code_challenge") or ""
        pkce_state = q.get("state") or ""
        client_type = (q.get("client_type") or "client").strip()
        if (
            (q.get("redirect_uri") is not None or q.get("code_challenge") is not None or q.get("state") is not None)
            and (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site"
        ):
            raise Refused(403, "cross-site PKCE login request rejected")
        pkce_params = None
        if redirect_uri or code_challenge:
            if not _safe_redirect_uri(redirect_uri, q.get("code_challenge_method")):
                raise Refused(400, "invalid redirect_uri", field="redirect_uri")
            if not isinstance(code_challenge, str) or not code_challenge.strip():
                raise Refused(400, "code_challenge is required", field="code_challenge")
            pkce_params = {
                "redirect_uri": redirect_uri.strip(),
                "code_challenge": code_challenge.strip(),
                "state": pkce_state,
                "client_type": client_type,
            }
        default_oidc_redirect = f"{request.url.scheme}://{request.url.netloc}/auth/oidc/callback"

        def _run():
            from ..enterprise.auth import signin
            ctx = _hub_client_ctx(request, kind="browser", surface="hub", client_type=client_type)
            return signin.begin(
                "oidc",
                {"next": next_path, "state": pkce_state, "default_redirect_uri": default_oidc_redirect},
                ctx,
                pkce_challenge=(pkce_params["code_challenge"] if pkce_params else ""),
                redirect_uri=(pkce_params["redirect_uri"] if pkce_params else ""),
                reauth_aal=_reauth_aal(q.get("reauth")),
            )

        outcome = await anyio.to_thread.run_sync(_run)
        if outcome.state == "REFUSED" and outcome.error_ref and int(outcome.http_status or 0) not in (429, 503):
            # F-057: a fixed message and the reference of the log line that holds the provider's detail
            raise Refused(400, "OIDC sign-in could not start", ref=outcome.error_ref)
        if outcome.state == "REFUSED":
            return _format_hub_outcome(request, outcome)
        ch_data = dict(outcome.challenge.data) if outcome.challenge is not None else {}
        url = str(ch_data.get("redirect_url") or ch_data.get("url") or "")
        if not url:
            raise Refused(400, "OIDC sign-in could not start")
        oidc_state = str(ch_data.get("state") or outcome.pending_ref)
        _store_sso_ui_meta(oidc_state, {
            "pending_ref": outcome.pending_ref or oidc_state,
            "next_path": next_path,
            "pkce": pkce_params,
            "oidc_redirect": str(ch_data.get("redirect_uri") or default_oidc_redirect),
        }, client=page._client_key(request))
        resp = RedirectResponse(url, status_code=302)
        resp.set_cookie(
            _SSO_NONCE_COOKIE,
            oidc_state,
            max_age=600,
            path="/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return resp

    async def oidc_callback(request: Request):
        demo.stop()
        q = request.query_params
        code = q.get("code") or ""
        oidc_state = q.get("state") or ""
        if not code or not oidc_state:
            raise Refused(400, "code and state are required")
        cookie_nonce = request.cookies.get(_SSO_NONCE_COOKIE) or ""
        if not cookie_nonce or not secrets.compare_digest(cookie_nonce, oidc_state):
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": "oidc"},
                {"username": "", "method": "oidc", "ip": page._client_key(request), "reason": "nonce_mismatch"},
            )
            raise Refused(400, "invalid OIDC state cookie")
        ui_meta = _pop_sso_ui_meta(oidc_state)
        pending_ref = str(ui_meta.get("pending_ref") or oidc_state)
        oidc_redirect = str(ui_meta.get("oidc_redirect") or f"{request.url.scheme}://{request.url.netloc}/auth/oidc/callback")

        def _run():
            from ..enterprise.auth import signin
            pkce_meta = ui_meta.get("pkce") or {}
            ctx = _hub_client_ctx(request, kind="browser", surface="hub", client_type=pkce_meta.get("client_type") or "hub")
            return signin.continue_step(
                pending_ref,
                "oidc",
                {"code": code, "state": oidc_state, "redirect_uri": oidc_redirect},
                ctx,
            )

        outcome = await anyio.to_thread.run_sync(_run)
        if outcome.state == "REFUSED" and outcome.error_ref and int(outcome.http_status or 0) not in (429, 503):
            raise Refused(401, "OIDC authentication failed", ref=outcome.error_ref)      # F-057, as at the start
        if outcome.state in ("COMPLETE", "RESTRICTED"):
            u = _outcome_user_dict(outcome)
            page.audit(request, f"user {u.get('username') or 'oidc'} signed in via OIDC")
        return _format_hub_outcome(
            request,
            outcome,
            pkce_params=ui_meta.get("pkce"),
            json_response=False,
            redirect_to=str(ui_meta.get("next_path") or "/setup"),
            delete_sso_cookie="lax",
        )

    async def oidc_backchannel_logout(request: Request):
        """OpenID Connect Back-Channel Logout 1.0: the provider POSTs a signed `logout_token` (form encoded); the
        sessions and client tokens it names end. No cookie, no Origin: the caller is the provider's server, and the
        token's signature, issuer, audience, age, event and one-time jti are the whole check."""
        demo.stop()
        no_store = {"Cache-Control": "no-store"}
        bucket = "oidc_backchannel_logout"      # per exact address; only refused tokens count against it
        limited = await anyio.to_thread.run_sync(lambda: _rate_limit_reply(page, request, bucket, record=False))
        if limited is not None:
            return limited
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        if not (pol.get("toggles") or {}).get("oidc_sso"):
            raise Refused(403, "OIDC SSO is disabled")
        from ..enterprise import oidc_auth

        def _refuse(err: Exception) -> JSONResponse:
            _rate_limit_reply(page, request, bucket, record=True)
            ref = secrets.token_hex(6)
            log.warning("OIDC back-channel logout refused (ref %s): %s", ref, err)
            _emit(
                "auth.denied",
                {"type": "hub", "id": "oidc"},
                {"method": "oidc", "path": request.url.path, "required": "logout_token", "ip": page._client_key(request)},
            )
            return JSONResponse({"error": "invalid_request", "ref": ref}, 400, headers=no_store)

        try:
            raw_form = (await http_body.read_bytes(request, MAX_BODY)).decode("utf-8")
            form = parse_qs(raw_form, keep_blank_values=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except (UnicodeDecodeError, ValueError) as e:
            return _refuse(e)
        tokens = form.get("logout_token") or []
        if len(tokens) != 1:
            return _refuse(oidc_auth.OidcError("exactly one logout_token is required"))
        oidc_cfg = pol.get("oidc") or {}
        ca_pem = await anyio.to_thread.run_sync(users.get_secret, "ca_bundle") or ""
        try:
            # the kit's own pinned key fetch verifies the token; the jti claim and the revocation (by sid, or every
            # session of the subject at the configured issuer) run in one signin transaction
            claims = await anyio.to_thread.run_sync(
                lambda: oidc_auth.process_backchannel_logout(tokens[0], oidc_cfg, ca_pem=ca_pem)
            )
        except oidc_auth.OidcError as e:
            return _refuse(e)
        except Exception as e:  # noqa: BLE001 - only a store outage is answered here
            from ..setup_page import _is_store_unavailable
            if not _is_store_unavailable(e):
                raise
            # nothing ended (the transaction rolled back): the provider retries
            ref = secrets.token_hex(6)
            log.warning("OIDC back-channel logout not completed (ref %s): %s", ref, e)
            _emit(
                "auth.denied",
                {"type": "hub", "id": "oidc"},
                {"method": "oidc", "path": request.url.path, "required": "logout_store",
                 "ip": page._client_key(request)},
            )
            return JSONResponse({"error": "temporarily_unavailable", "ref": ref}, 503, headers=no_store)
        revoked = int(claims.get("revoked") or 0)
        _drop_consents(claims["iss"], claims["sub"], claims["sid"])
        name = str(claims["sub"] or claims["sid"])
        _emit(
            "enterprise.session_revoked",
            {"type": "hub", "id": name[:200]},
            {"target": name[:200], "session_id": claims["sid"], "reason": "oidc_backchannel_logout"},
            actor={"type": "service", "id": "oidc", "name": "OIDC provider"},
        )
        page.audit(request, f"OIDC back-channel logout ended {revoked} session(s) of {name[:200]}")
        return Response(status_code=200, headers=no_store)

    # ---------- generic factor & step-up routes (Invariant 9) ----------
    # anonymous: the policy's first factors only (the `/api/info` methods), whatever role or name is asked for;
    # a valid user session, restricted ones included, gets its own account's list in role first, second or all
    async def factors_available_get(request: Request):
        def _run():
            from ..enterprise.auth import signin
            principal = None
            raw_sess = request.cookies.get(SESSION_COOKIE)
            if isinstance(raw_sess, str) and raw_sess:
                sess = sessions.validate_session(raw_sess)
                if sess:
                    role_id = str(sess.get("role") or "")
                    perms = rbac.effective_permissions(role_id) if role_id else {}
                    principal = _principal_from_session_dict(sess, perms)
            role_filter = None
            if principal is not None:
                role_filter = request.query_params.get("role") or None
                if role_filter == "all":
                    role_filter = None
                if role_filter not in (None, "first", "second"):
                    raise Refused(400, "role must be first, second or all", field="role")
            ctx = _hub_client_ctx(request, kind="browser", surface="hub")
            pairs = signin.available_factors(principal, ctx, role=role_filter)
            return {"providers": [_serialize_provider(p, enrolled=e) for p, e in pairs]}

        return JSONResponse(await anyio.to_thread.run_sync(_run), headers={"Cache-Control": "no-store"})

    async def _gated(request: Request, pkce_params, fn, *, username: str = "", pending_ref: str = ""):
        """`fn` inside the account's login gate, as the login and MFA routes run; None when the gate is full."""
        from ..enterprise.auth import signin
        if not username and not pending_ref:
            return await anyio.to_thread.run_sync(fn)
        ctx = await anyio.to_thread.run_sync(lambda: _hub_client_ctx(
            request, kind="browser", surface="hub", client_type=(pkce_params["client_type"] if pkce_params else "hub"),
        ))
        place = await anyio.to_thread.run_sync(
            lambda: signin.gate_place(ctx, username=username, pending_ref=pending_ref)
        )
        try:
            return await _in_account_gate(place, fn)
        except login_gate.GateFull:
            return None

    async def factor_begin_post(request: Request):
        demo.stop()
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        provider_id = _str_field(body, "provider", required=True, max_len=64)
        pkce_params = _extract_pkce_from_body_or_query(request, body)
        raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
            k: v for k, v in body.items()
            if k not in ("provider", "redirect_uri", "code_challenge", "code_challenge_method", "state", "client_type")
        }
        proof_or_init = _sanitize_proof(raw_proof)

        def _run():
            from ..enterprise.auth import registry, signin
            registry.ensure_builtins_loaded()
            registry.get(provider_id)
            ctx = _hub_client_ctx(
                request,
                kind="browser",
                surface="hub",
                client_type=(pkce_params["client_type"] if pkce_params else "hub"),
            )
            return signin.begin(
                provider_id,
                proof_or_init,
                ctx,
                pkce_challenge=(pkce_params["code_challenge"] if pkce_params else ""),
                redirect_uri=(pkce_params["redirect_uri"] if pkce_params else ""),
            )

        outcome = await _gated(request, pkce_params, _run, username=str(proof_or_init.get("username") or "").strip())
        if outcome is None:
            return _gate_full_reply(_LOGIN_REFUSED)
        if outcome.state in ("CHALLENGE", "NEED") and pkce_params is not None and outcome.pending_ref:
            _store_sso_ui_meta(outcome.pending_ref, {"pkce": pkce_params})
        return _format_hub_outcome(request, outcome, pkce_params=pkce_params, json_response=True)

    async def factor_verify_post(request: Request):
        demo.stop()
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        pending_ref = _str_field(body, "pending_ref", max_len=256) or _str_field(body, "mfa_token", max_len=256)
        if not pending_ref:
            raise Refused(400, "pending_ref is required", field="pending_ref")
        provider_id = _str_field(body, "provider", required=True, max_len=64)

        def _redirect_federated() -> bool:
            from ..enterprise.auth import registry
            from ..enterprise.auth.types import Kind
            registry.ensure_builtins_loaded()
            try:
                prov = registry.get(provider_id)
            except KeyError:
                return False
            return prov.kind == Kind.FEDERATED and prov.ui.input_kind == "redirect"

        # a redirect sign-in (SAML, OIDC) completes only on its own return route, bound to the browser's cookie: a
        # reference and a provider's answer sent here complete nothing
        if await anyio.to_thread.run_sync(_redirect_federated):
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": provider_id},
                {"username": "", "method": provider_id, "ip": page._client_key(request), "reason": "factor_not_applicable"},
            )
            raise Refused(400, "this sign-in completes on the provider's return page", code="factor_not_applicable")
        pkce_params = _extract_pkce_from_body_or_query(request, body) or _pop_sso_ui_meta(pending_ref).get("pkce")
        raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
            k: v for k, v in body.items()
            if k not in ("pending_ref", "mfa_token", "provider", "redirect_uri", "code_challenge", "code_challenge_method", "state", "client_type")
        }
        proof = _sanitize_proof(raw_proof)

        def _run():
            from ..enterprise.auth import registry, signin
            registry.ensure_builtins_loaded()
            registry.get(provider_id)
            ctx = _hub_client_ctx(
                request,
                kind="browser",
                surface="hub",
                client_type=(pkce_params["client_type"] if pkce_params else "hub"),
            )
            return signin.continue_step(pending_ref, provider_id, proof, ctx)

        # a first factor on a sign-in begun without a name waits in the gate of the account its proof names
        typed = str(proof.get("username") or "").strip() if isinstance(proof, dict) else ""
        outcome = await _gated(request, pkce_params, _run, username=typed, pending_ref=pending_ref)
        if outcome is None:
            return _gate_full_reply(_LOGIN_REFUSED)
        return _format_hub_outcome(request, outcome, pkce_params=pkce_params, json_response=True)

    async def factors_list_get(request: Request):
        _token, _sess, principal = await anyio.to_thread.run_sync(_session_principal, request)

        def _run():
            from ..enterprise.auth import registry
            registry.ensure_builtins_loaded()
            pol = policy.load_policy()
            ctx = _hub_client_ctx(request, kind="browser", surface="hub")
            provs = registry.available(None, pol, ctx)
            creds = users.list_credentials(principal.id, session_token=_token or "")
            return {
                "credentials": [_serialize_credential(c) if not isinstance(c, dict) else c for c in creds],
                "providers": [_serialize_provider(p) for p in provs],
            }

        return JSONResponse(await anyio.to_thread.run_sync(_run), headers={"Cache-Control": "no-store"})

    async def factor_enrol_begin_post(request: Request):
        demo.stop()
        token, _sess, principal = await anyio.to_thread.run_sync(_session_principal, request)
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        provider_id = _str_field(body, "provider", required=True, max_len=64)
        req_data = _sanitize_proof({k: v for k, v in body.items() if k != "provider"})
        req_data["enterprise_session"] = token

        def _run():
            from ..enterprise.auth import registry, signin
            registry.ensure_builtins_loaded()
            registry.get(provider_id)
            ctx = _hub_client_ctx(request, kind="browser", surface="hub")
            return signin.enrol_begin(principal, provider_id, req_data, ctx)

        ch = await anyio.to_thread.run_sync(_run)
        return JSONResponse(
            {
                "ok": True,
                "provider": ch.provider_id,
                "credential_id": ch.credential_id,
                "data": dict(ch.data or {}),
                "expires_at": ch.expires_at.isoformat() if isinstance(ch.expires_at, datetime) else ch.expires_at,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def factor_enrol_confirm_post(request: Request):
        demo.stop()
        token, _sess, principal = await anyio.to_thread.run_sync(_session_principal, request)
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        provider_id = _str_field(body, "provider", required=True, max_len=64)
        raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
            k: v for k, v in body.items() if k != "provider"
        }
        proof = _sanitize_proof(raw_proof)
        proof["enterprise_session"] = token
        proof["session_id"] = principal.session_id or ""

        def _run():
            from ..enterprise.auth import registry, signin
            registry.ensure_builtins_loaded()
            registry.get(provider_id)
            ctx = _hub_client_ctx(request, kind="browser", surface="hub")
            return signin.enrol_finish(principal, provider_id, proof, ctx)

        cred = await anyio.to_thread.run_sync(_run)
        return JSONResponse({"ok": True, "credential": _serialize_credential(cred)}, headers={"Cache-Control": "no-store"})

    async def factor_revoke_post(request: Request):
        demo.stop()
        token, _sess, principal = await anyio.to_thread.run_sync(_session_principal, request)
        cred_id = _valid_id(request.path_params.get("credential_id", ""), "credential_id")
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        target_user_id = _str_field(body, "user_id", max_len=64) or principal.id
        proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
            k: v for k, v in body.items() if k != "user_id"
        }
        proof = {**_sanitize_proof(proof), "enterprise_session": token}

        def _run():
            from ..enterprise.auth import signin
            ctx = _hub_client_ctx(request, kind="browser", surface="hub")
            signin.revoke_credential(principal, target_user_id, cred_id, proof, ctx)

        await anyio.to_thread.run_sync(_run)
        return JSONResponse({"ok": True, "revoked": True}, headers={"Cache-Control": "no-store"})

    async def step_up_begin_post(request: Request):
        demo.stop()
        _token, _sess, principal = await anyio.to_thread.run_sync(_session_principal, request)
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        provider_id = _str_field(body, "provider", required=True, max_len=64)

        def _run():
            from ..enterprise.auth import registry, signin
            registry.ensure_builtins_loaded()
            registry.get(provider_id)
            ctx = _hub_client_ctx(request, kind="browser", surface="hub")
            return signin.step_up_begin(principal, provider_id, ctx)

        ch = await anyio.to_thread.run_sync(_run)
        return JSONResponse(
            {
                "ok": True,
                "challenge": {
                    "provider_id": ch.provider_id,
                    "input_kind": ch.input_kind,
                    "data": dict(ch.data or {}),
                    "expires_at": ch.expires_at.isoformat() if isinstance(ch.expires_at, datetime) else ch.expires_at,
                },
            },
            headers={"Cache-Control": "no-store"},
        )

    async def step_up_verify_post(request: Request):
        demo.stop()
        token, _sess, principal = await anyio.to_thread.run_sync(_session_principal, request)
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        provider_id = _str_field(body, "provider", required=True, max_len=64)
        proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
            k: v for k, v in body.items() if k != "provider"
        }
        proof = {**_sanitize_proof(proof), "enterprise_session": token}

        def _run():
            from ..enterprise.auth import registry, signin
            registry.ensure_builtins_loaded()
            registry.get(provider_id)
            ctx = _hub_client_ctx(request, kind="browser", surface="hub")
            return signin.step_up_verify(principal, provider_id, proof, ctx)

        outcome = await anyio.to_thread.run_sync(_run)
        return _format_hub_outcome(request, outcome, json_response=True)

    return [
        ("/auth/login", guard_auth(login_page, sign_in=True, page_route=True), "GET"),
        ("/auth/login", guard_auth(login_post, check_origin=True, sign_in=True), "POST"),
        ("/auth/logout", guard_auth(logout_post, check_origin=True), "POST"),
        ("/auth/me", guard_auth(me_get), "GET"),
        ("/auth/change-password", guard_auth(change_password_post, check_origin=True), "POST"),
        ("/auth/mfa/enroll", guard_auth(mfa_enroll_post, check_origin=True), "POST"),
        ("/auth/mfa/confirm", guard_auth(mfa_confirm_post, check_origin=True), "POST"),
        ("/auth/mfa/verify", guard_auth(mfa_verify_post, check_origin=True, sign_in=True, page_route=True), "POST"),
        ("/auth/mfa/disable", guard_auth(mfa_disable_post, check_origin=True), "POST"),
        ("/auth/factors/available", guard_auth(factors_available_get, sign_in=True), "GET"),
        ("/auth/factor/begin", guard_auth(factor_begin_post, check_origin=True, sign_in=True), "POST"),
        ("/auth/factor/verify", guard_auth(factor_verify_post, check_origin=True, sign_in=True), "POST"),
        ("/auth/factors", guard_auth(factors_list_get), "GET"),
        ("/auth/factors/enrol/begin", guard_auth(factor_enrol_begin_post, check_origin=True), "POST"),
        ("/auth/factors/enrol/confirm", guard_auth(factor_enrol_confirm_post, check_origin=True), "POST"),
        ("/auth/factors/{credential_id}", guard_auth(factor_revoke_post, check_origin=True), "DELETE"),
        ("/auth/factors/{credential_id}/revoke", guard_auth(factor_revoke_post, check_origin=True), "POST"),
        ("/auth/step-up/begin", guard_auth(step_up_begin_post, check_origin=True), "POST"),
        ("/auth/step-up/verify", guard_auth(step_up_verify_post, check_origin=True), "POST"),
        ("/auth/client-login", guard_auth(client_login, sign_in=True, page_route=True), "GET"),
        ("/auth/client-login/consent", guard_auth(consent_get, sign_in=True, page_route=True), "GET"),
        ("/auth/client-login/consent", guard_auth(consent_post, check_origin=True, sign_in=True, page_route=True), "POST"),
        ("/auth/oidc/login", guard_auth(oidc_login, sign_in=True, page_route=True), "GET"),
        ("/auth/oidc/callback", guard_auth(oidc_callback, sign_in=True, page_route=True), "GET"),
        ("/auth/oidc/backchannel-logout", guard_auth(oidc_backchannel_logout), "POST"),
        ("/auth/saml/metadata.xml", guard_auth(saml_metadata), "GET"),
        ("/auth/saml/login", guard_auth(saml_login, sign_in=True, page_route=True), "GET"),
        ("/auth/saml/acs", guard_auth(saml_acs, check_origin=False, sign_in=True, page_route=True), "POST"),
        ("/auth/saml/logout", guard_auth(saml_logout, check_origin=False), "GET"),
        ("/auth/saml/logout", guard_auth(saml_logout, check_origin=True), "POST"),
    ]


def auth_routes(page) -> list[Route]:
    """Root-level `/auth/*`, `/api/auth/saml/*`, ACME challenge, and SCIM v2 routes mounted by setup_page.py."""
    from ..setup_page import MAX_BODY, Refused

    base = [Route(path, fn, methods=[method]) for path, fn, method in _auth_endpoints(page)]
    by_key = {(path, method): fn for path, fn, method in _auth_endpoints(page)}
    aliases = [
        Route("/api/auth/saml/metadata", by_key[("/auth/saml/metadata.xml", "GET")], methods=["GET"]),
        Route("/api/auth/saml/acs", by_key[("/auth/saml/acs", "POST")], methods=["POST"]),
        Route("/api/auth/saml/slo", by_key[("/auth/saml/logout", "GET")], methods=["GET"]),
        Route("/api/auth/saml/slo", by_key[("/auth/saml/logout", "POST")], methods=["POST"]),
    ]

    async def acme_challenge(request: Request):
        from ..enterprise import acme_client
        token = request.path_params.get("token", "")
        key_auth = await anyio.to_thread.run_sync(acme_client.get_challenge, token)
        if key_auth is None:
            return Response("not found", status_code=404, media_type="text/plain")
        return Response(key_auth, status_code=200, media_type="text/plain")

    _SCIM_ACTOR = {"type": "service", "id": "scim", "name": "SCIM"}

    class _ScimHelper:
        """The SCIM bearer token's requests, sent to the root helper (`enterprise_scim_op`): the token hash and the
        account rows are the helper role's (design 4.2), never read or written by the kit server itself."""

        def __init__(self, auth: str, client: str = "") -> None:
            self.auth = auth
            self.client = client

        def ask(self, action: str, **fields) -> dict:
            import json
            from ..enterprise.auth import helper_client
            from ..helper import MAX_REQUEST
            req = {"op": "enterprise_scim_op", "auth": self.auth, "action": action, **fields}
            if self.client:
                req["client"] = self.client     # the address the helper records with the change it makes
            if len(json.dumps(req)) + 64 > MAX_REQUEST:     # helper_client encodes it the same way (ASCII escapes)
                raise helper_client.HelperRefused(413, "request too large")
            return helper_client.call("enterprise_scim_op", {k: v for k, v in req.items() if k != "op"})

    _SCIM_MAX_COUNT = 200       # SCIM maxResults: a page that fits the helper's reply

    def _scim_too_large() -> JSONResponse:
        return JSONResponse({"schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
                             "detail": "request too large", "status": "413"}, 413)

    async def _scim_gate(request: Request):
        from ..enterprise.auth.helper_client import HelperRefused
        from ..setup_page import BAD_HOST, HOME_ONLY, _store_error_json, trusted_proxy_nets
        try:
            await anyio.to_thread.run_sync(trusted_proxy_nets)         # any reread off the event loop
            if not page._lan(request):
                return JSONResponse({"detail": HOME_ONLY}, 403)
            if not page._host_ok(request):
                return JSONResponse({"detail": BAD_HOST}, 403)
            cfg = await anyio.to_thread.run_sync(config.load)
            if "enterprise" not in modules.enabled(cfg):
                return JSONResponse({"error": "enterprise_disabled"}, 404)
            pol = await anyio.to_thread.run_sync(policy.load_policy)
            allowlist = (pol.get("network") or {}).get("admin_allowlist") or []
            if allowlist and not page._admin_ip_allowed(request, allowlist):
                return JSONResponse({"detail": "admin_ip_denied"}, 403)
            if not (pol.get("toggles") or {}).get("scim_enabled"):
                return JSONResponse({"detail": "SCIM is disabled"}, 404)
            helper = _ScimHelper(request.headers.get("authorization", ""), page._client_key(request))
            try:
                await anyio.to_thread.run_sync(lambda: helper.ask("auth"))
            except HelperRefused as e:
                if e.status == 403:
                    return JSONResponse({"detail": "SCIM is disabled"}, 404)
                if e.status != 401:
                    raise
                limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "scim_fail")
                if limited is not None:
                    return limited
                _emit(
                    "auth.denied",
                    {"type": "hub", "id": request.url.path},
                    {"method": request.method, "path": request.url.path, "ip": page._client_key(request)},
                    actor=_SCIM_ACTOR,
                )
                page.audit(request, "SCIM authentication failed")
                return JSONResponse({"detail": "Unauthorized"}, 401, headers={"WWW-Authenticate": "Bearer"})
            if request.method in ("POST", "PUT", "PATCH", "DELETE"):
                demo.stop()     # only after the token checked out: an unauthenticated request never ends a demo
            return helper
        except Exception as exc:  # noqa: BLE001
            mapped = _store_error_json(exc)
            if mapped is not None:
                return mapped
            raise

    async def scim_users(request: Request):
        from ..enterprise.auth.helper_client import HelperRefused
        gate = await _scim_gate(request)
        if isinstance(gate, JSONResponse):
            return gate
        helper = gate
        try:
            if request.method == "GET":
                q = request.query_params
                start = _int_field(q.get("startIndex"), "startIndex", minimum=1) or 1
                count = min(_int_field(q.get("count"), "count", minimum=1) or 100, _SCIM_MAX_COUNT)
                flt = q.get("filter")
                fields = {"start_index": start, "count": count, **({"filter": flt} if flt is not None else {})}
                try:
                    r = await anyio.to_thread.run_sync(lambda: helper.ask("list", **fields))
                except HelperRefused as e:
                    if e.status == 413:
                        return _scim_too_large()
                    if e.status != 400:
                        raise
                    return JSONResponse(
                        {
                            "schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
                            "scimType": "invalidFilter",
                            "detail": e.error,
                            "status": "400",
                        },
                        400,
                    )
                return JSONResponse(r.get("result") or {}, status_code=200)
            try:
                body = await http_body.read_json_object(request, MAX_BODY, allow_empty=False)
            except http_body.BodyTooLarge:
                return JSONResponse({"detail": http_body.too_large_text()}, 413)
            except http_body.BadBody as e:
                return JSONResponse({"detail": str(e)}, 400)
            demo.stop()
            try:
                r = await anyio.to_thread.run_sync(lambda: helper.ask("create", payload=body))
            except HelperRefused as e:
                if e.status == 413:
                    return _scim_too_large()
                if e.status != 400:
                    raise
                return JSONResponse({"detail": e.error}, 400)
            created = r.get("user") or {}
            target = str(created.get("userName") or created.get("id") or "")
            # enterprise.user_changed is the helper's, written with the change (scim._audit_change)
            page.audit(request, f"SCIM created user {target}")
            return JSONResponse(created, status_code=201)
        except Refused as e:
            return JSONResponse({"detail": e.message}, 400)
        except Exception as exc:  # noqa: BLE001
            from ..setup_page import _store_error_json
            mapped = _store_error_json(exc)
            if mapped is not None:
                return mapped
            raise

    async def scim_user_item(request: Request):
        from ..enterprise.auth.helper_client import HelperRefused
        gate = await _scim_gate(request)
        if isinstance(gate, JSONResponse):
            return gate
        helper = gate
        try:
            uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
            if request.method == "GET":
                r = await anyio.to_thread.run_sync(lambda: helper.ask("get", user_id=uid))
                item = r.get("user")
                if item is None:
                    return JSONResponse({"detail": "Not found"}, 404)
                return JSONResponse(item, status_code=200)
            if request.method == "DELETE":
                demo.stop()
                try:
                    r = await anyio.to_thread.run_sync(lambda: helper.ask("delete", user_id=uid))
                except HelperRefused as e:
                    if e.status != 400:
                        raise
                    return JSONResponse({"detail": e.error}, 400)
                if not r.get("deleted"):
                    return JSONResponse({"detail": "Not found"}, 404)
                # the helper's SCIM delete revoked the sessions in its own transaction
                page.audit(request, f"SCIM deleted user {uid}")
                return Response(status_code=204)
            try:
                body = await http_body.read_json_object(request, MAX_BODY, allow_empty=False)
            except http_body.BodyTooLarge:
                return JSONResponse({"detail": http_body.too_large_text()}, 413)
            except http_body.BadBody as e:
                return JSONResponse({"detail": str(e)}, 400)
            demo.stop()
            try:
                r = await anyio.to_thread.run_sync(lambda: helper.ask("patch", user_id=uid, payload=body))
            except HelperRefused as e:
                if e.status == 413:
                    return _scim_too_large()
                if e.status != 400:
                    raise
                return JSONResponse({"detail": e.error}, 400)
            updated = r.get("user")
            if updated is None:
                return JSONResponse({"detail": "Not found"}, 404)
            # a deactivation or a role change revoked the sessions in the helper's SCIM transaction
            page.audit(request, f"SCIM updated user {uid}")
            return JSONResponse(updated, status_code=200)
        except Refused as e:
            return JSONResponse({"detail": e.message}, 400)
        except Exception as exc:  # noqa: BLE001
            from ..setup_page import _store_error_json
            mapped = _store_error_json(exc)
            if mapped is not None:
                return mapped
            raise

    async def scim_groups(request: Request):
        gate = await _scim_gate(request)
        if isinstance(gate, JSONResponse):
            return gate
        helper = gate
        try:
            r = await anyio.to_thread.run_sync(lambda: helper.ask("groups"))
            return JSONResponse(r.get("result") or {}, status_code=200)
        except Exception as exc:  # noqa: BLE001
            from ..setup_page import _store_error_json
            mapped = _store_error_json(exc)
            if mapped is not None:
                return mapped
            raise

    extra = [
        Route("/.well-known/acme-challenge/{token}", acme_challenge, methods=["GET"]),
        Route("/scim/v2/Users", scim_users, methods=["GET", "POST"]),
        Route("/scim/v2/Users/{user_id}", scim_user_item, methods=["GET", "PUT", "PATCH", "DELETE"]),
        Route("/scim/v2/Groups", scim_groups, methods=["GET"]),
    ]
    return base + aliases + extra
