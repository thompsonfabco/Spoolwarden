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

import contextlib
import copy
import html
import ipaddress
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
# register that scheme, so the page says only that an app on the phone asks (lead ruling; no App Links this cycle).
_KNOWN_CLIENTS = frozenset({"pc-sync"})
_CONSENT_COOKIE = "__Host-fk_consent"   # binds an "allow this sign-in" page to the browser that signed in
_CONSENT_LOCK = threading.Lock()
_CONSENT: dict[str, dict] = {}   # id -> one pending client sign-in waiting for the user's Allow (single use)
# The one answer every refused console login gets (wrong password, unknown name, locked, refused address), byte for
# byte the root helper's, so the answer never tells which of them it was.
_LOGIN_REFUSED = "Invalid username or password"

_SAML_PKCE_LOCK = threading.Lock()
_SAML_PKCE_STATE: dict[str, tuple[str, str, str, str, float, str]] = {}
_FALLBACK_CHALLENGE_LOCK = threading.RLock()
_OIDC_STATE_LOCK = threading.Lock()
_OIDC_STATE: dict[str, tuple[str, str, str, str, str, str, float, str]] = {}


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


def _drop_consents(user_id: str, sid: str) -> int:
    """A back-channel logout also ends the client sign-ins still waiting on their consent page: those of the provider
    session `sid` (of `user_id` when the token named one, with that user's sign-ins that carry no sid), or with no
    sid every one of `user_id`."""
    if not sid and not user_id:
        return 0
    with _CONSENT_LOCK:
        gone = [k for k, rec in _CONSENT.items()
                if (not user_id or str(rec["user"].get("id") or "") == user_id)
                and (not sid or str((rec.get("pkce_kw") or {}).get("oidc_sid") or "") in ({sid, ""} if user_id else {sid}))]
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


def _store_saml_pkce(req_id: str, redirect_uri: str, code_challenge: str, state: str, client_type: str,
                     client: str = "") -> bool:
    now = time.time()
    exp = now + saml_auth.REQUEST_TTL_S
    with _SAML_PKCE_LOCK:
        if not _admit_pending(_SAML_PKCE_STATE, client, now, 4):
            return False
        _SAML_PKCE_STATE[req_id] = (redirect_uri, code_challenge, state, client_type, exp, client)
    return True


def _pop_saml_pkce(req_id: str) -> tuple[str, str, str, str] | None:
    if not req_id:
        return None
    now = time.time()
    with _SAML_PKCE_LOCK:
        entry = _SAML_PKCE_STATE.pop(req_id, None)
        expired = [k for k, v in _SAML_PKCE_STATE.items() if v[4] <= now]
        for k in expired:
            del _SAML_PKCE_STATE[k]
    if entry is None or entry[4] <= now:
        return None
    return entry[0], entry[1], entry[2], entry[3]


def _redacted_sso(pol: dict | None = None) -> dict:
    if pol is None:
        pol = policy.load_policy()
    toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
    ldap_cfg = pol.get("ldap") if isinstance(pol.get("ldap"), dict) else {}
    saml_cfg = pol.get("saml") if isinstance(pol.get("saml"), dict) else {}
    oidc_cfg = pol.get("oidc") if isinstance(pol.get("oidc"), dict) else {}
    known = redact.known_values()
    return {
        "ldap": {
            "enabled": bool(toggles.get("ldap_sso", False)),
            "url": redact.text(str(ldap_cfg.get("url") or ""), known),
            "starttls": bool(ldap_cfg.get("starttls", False)),
            "bind_dn": str(ldap_cfg.get("bind_dn") or ""),
            "bind_password_set": bool(users.get_secret("ldap_bind_pw")),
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
            "idp_sso_url": redact.text(str(saml_cfg.get("idp_sso_url") or ""), known),
            "idp_slo_url": redact.text(str(saml_cfg.get("idp_slo_url") or ""), known),
            "idp_cert_set": bool(str(saml_cfg.get("idp_cert_pem") or "").strip()),
            "idp_certs_count": len([c for c in (saml_cfg.get("idp_certs_pem") or []) if str(c).strip()]),
            "sp_key_set": bool(users.get_secret("saml_sp_key")),
            "role_attr": str(saml_cfg.get("role_attr") or "groups"),
            "group_map": dict(saml_cfg.get("group_map") or {}),
            "default_role": str(saml_cfg.get("default_role") or "viewer"),
            "jit_provision": bool(saml_cfg.get("jit_provision", True)),
        },
        "oidc": {
            "enabled": bool(toggles.get("oidc_sso", False)),
            "issuer_url": redact.text(str(oidc_cfg.get("issuer_url") or ""), known),
            "client_id": str(oidc_cfg.get("client_id") or ""),
            "client_secret_set": bool(users.get_secret("oidc_client_secret")),
            "redirect_uri": redact.text(str(oidc_cfg.get("redirect_uri") or ""), known),
            "scopes": str(oidc_cfg.get("scopes") or "openid profile email groups"),
            "groups_claim": str(oidc_cfg.get("groups_claim") or "groups"),
            "group_map": dict(oidc_cfg.get("group_map") or {}),
            "default_role": str(oidc_cfg.get("default_role") or "viewer"),
            "jit_provision": bool(oidc_cfg.get("jit_provision", True)),
        },
        "scim": {
            "enabled": bool(toggles.get("scim_enabled", False)),
            "token_set": bool(users.get_secret("scim_token")),
        },
    }


async def _external_user_login(page, source: str, ext: dict, cfg: dict) -> dict:
    from ..setup_page import Refused
    if cfg.get("jit_provision", True):
        return await anyio.to_thread.run_sync(
            lambda: users.upsert_external_user(
                source,
                ext["external_id"],
                ext["username"],
                ext["role"],
                display_name=ext.get("display_name", ""),
                email=ext.get("email", ""),
            )
        )
    if source in ("saml", "oidc", "ldap"):
        await anyio.to_thread.run_sync(users.migrate_federated_ids)
    existing = await anyio.to_thread.run_sync(users.get_by_username, ext["username"])
    if existing is None or not existing.get("active", True) or existing.get("source") != source:
        raise Refused(401, "Account not provisioned or disabled")
    if existing.get("external_id") and not users.external_id_matches(existing, source, ext["external_id"]):
        raise Refused(401, "Account not provisioned or disabled")
    return existing


def routes(page) -> list[tuple]:
    from ..setup_page import Refused

    g = lambda fn: page.guard(fn, write=False)  # noqa: E731
    w = lambda fn: page.guard(fn, write=True)  # noqa: E731

    # ---------- overview & toggles ----------
    async def overview(request, body):
        cfg = config.load()
        on = modules.enabled(cfg)
        toggles = await anyio.to_thread.run_sync(policy.get_toggles)
        pol = copy.deepcopy(await anyio.to_thread.run_sync(policy.load_policy))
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
        if not toggles.get("multiuser_login") and not await page._is_unlocked(request):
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
            except Refused:
                if toggles.get("cert_management"):
                    cert_summary = {"configured": False}
        elif toggles.get("cert_management"):
            cert_summary = {"configured": False, "demo": True}
        return {
            "enabled": "enterprise" in on,
            "toggles": toggles,
            "policy": pol,
            "counts": counts,
            "cert_summary": cert_summary,
            "rbac": _rbac_schema(),
        }

    async def set_toggles(request, body):
        demo.stop()
        toggles = body.get("toggles")
        pol_arg = body.get("policy")
        sections_arg = {
            k: body[k]
            for k in ("sessions", "password", "ldap", "saml", "oidc", "siem", "acme", "network", "devices")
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
                "siem_forwarding", "activity_audit", "allow_legacy_device_tokens",
                "mtls_enabled", "cert_management", "acme_enabled",
            })
            if eff_toggles:
                cur_toggles = (await anyio.to_thread.run_sync(policy.load_policy)).get("toggles") or {}
                if (
                    eff_toggles.get("rbac") is False
                    or eff_toggles.get("setup_code_fallback") is True
                    or any(
                        k in sec_toggles and v != bool(cur_toggles.get(k))
                        for k, v in eff_toggles.items()
                    )
                ):
                    raise Refused(403, "only administrators may change security-critical toggles")
            restricted_sections = {"password", "sessions", "ldap", "saml", "oidc", "network", "siem", "acme", "devices"}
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
        # Claim bare SAML/OIDC account ids under the issuer configured now, before this change can switch it
        # (the kit writes the external user store; the root helper cannot).
        await anyio.to_thread.run_sync(users.migrate_federated_ids)
        before = await anyio.to_thread.run_sync(policy.load_policy)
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
        target = await anyio.to_thread.run_sync(users.get_user, uid)
        if target is None:
            raise Refused(404, f"user {uid!r} not found")
        if not await anyio.to_thread.run_sync(rbac.is_subset_of, target.get("role", ""), caller.get("role", "")):
            raise Refused(403, "cannot modify a user with higher permissions than your own")
        if caller.get("role") != "administrator" and await anyio.to_thread.run_sync(
            rbac.is_admin_role, target.get("role", "")
        ):
            raise Refused(403, "only an administrator may manage an administrator-class account")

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
            if caller.get("role") != "administrator" and await anyio.to_thread.run_sync(rbac.is_admin_role, target_role):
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
        _emit("enterprise.user_changed", {"type": "hub", "id": username}, {"target": username, "action": "created", "role": role or "viewer"})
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
            if caller.get("role") != "administrator" and await anyio.to_thread.run_sync(rbac.is_admin_role, role):
                raise Refused(403, "only an administrator may assign an administrator-class role")
        email = _str_field(body, "email", max_len=256)
        active = _bool_field(body, "active")
        if active is None:
            active = _bool_field(body, "enabled")
        existing = await anyio.to_thread.run_sync(users.get_user, uid)
        if existing is not None and existing.get("source", "local") != "local":
            try:
                updated_user = await anyio.to_thread.run_sync(
                    lambda: users.update_user(
                        uid,
                        role=role,
                        display_name=display_name,
                        email=email,
                        active=active,
                    )
                )
            except (users.UserError, ValueError, KeyError) as e:
                raise Refused(400, str(e)) from e
            r = {"user": updated_user}
        else:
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
        if active is False or role is not None:
            await anyio.to_thread.run_sync(sessions.revoke_user_sessions, uid)
        _emit("enterprise.user_changed", {"type": "hub", "id": uid}, {"target": uid, "action": "updated", "role": role or ""})
        page.audit(request, f"enterprise user {uid} updated")
        return {"ok": True, "user": r.get("user")}

    async def users_password(request, body):
        demo.stop()
        uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
        await _check_target_user_subset(request, uid)
        password = _str_field(body, "password", required=True, max_len=256)
        await page._helper({
            "op": "enterprise_user_op",
            "action": "set_password",
            "code": body.get("code", ""),
            "user_id": uid,
            "password": password,
        })
        await anyio.to_thread.run_sync(sessions.revoke_user_sessions, uid)
        await anyio.to_thread.run_sync(users.clear_user_fails, uid)
        _emit("enterprise.user_changed", {"type": "hub", "id": uid}, {"target": uid, "action": "password_changed", "role": ""})
        page.audit(request, f"enterprise user {uid} password changed")
        return {"ok": True}

    async def users_delete(request, body):
        demo.stop()
        uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
        await _check_target_user_subset(request, uid)
        existing = await anyio.to_thread.run_sync(users.get_user, uid)
        if existing is not None and existing.get("source", "local") != "local":
            try:
                await anyio.to_thread.run_sync(users.delete_user, uid)
            except (users.UserError, ValueError, KeyError) as e:
                raise Refused(400, str(e)) from e
        else:
            await page._helper({
                "op": "enterprise_user_op",
                "action": "delete",
                "code": body.get("code", ""),
                "user_id": uid,
            })
        await anyio.to_thread.run_sync(sessions.revoke_user_sessions, uid)
        await anyio.to_thread.run_sync(users.prune_user_mfa, uid)
        _emit("enterprise.user_changed", {"type": "hub", "id": uid}, {"target": uid, "action": "deleted", "role": ""})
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
                rbac.is_admin_permissions(cand_perms)
                or (existing is not None and await anyio.to_thread.run_sync(rbac.is_admin_role, existing["id"]))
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
            if existing is not None and caller.get("role") != "administrator" and await anyio.to_thread.run_sync(
                rbac.is_admin_role, existing["id"]
            ):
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
        sess_list = await anyio.to_thread.run_sync(sessions.list_sessions)
        return {"sessions": sess_list}

    async def sessions_revoke(request, body):
        demo.stop()
        sid = _valid_id(request.path_params.get("session_id", ""), "session_id")
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None:
            all_sess = await anyio.to_thread.run_sync(sessions.list_sessions)
            target_sess = next((s for s in all_sess if s.get("id") == sid), None)
            if target_sess is not None and target_sess.get("user_id"):
                await _check_target_user_subset(request, target_sess["user_id"])
        # F-002: the root seal of that session goes first (while the caller's own session still stands), or a
        # rewritten record would regain root operations
        await page._helper({"op": "session_seals_drop", "session_ids": [sid], "code": body.get("code", "")})
        await anyio.to_thread.run_sync(sessions.revoke_session, sid)
        _emit(
            "enterprise.session_revoked",
            {"type": "hub", "id": sid},
            {"target": sid, "session_id": sid, "reason": "admin_revoke"},
        )
        page.audit(request, f"enterprise session {sid} revoked")
        return {"ok": True}

    async def sessions_revoke_all(request, body):
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and caller.get("role") != "administrator":
            raise Refused(403, "only administrators may revoke all sessions")
        await page._helper({"op": "session_seals_drop", "all": True, "code": body.get("code", "")})     # F-002, first
        count = await anyio.to_thread.run_sync(sessions.revoke_all_sessions)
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
        # the root helper forgets its own copy of the factor first (I15)
        await page._helper({"op": "enterprise_mfa_reset", "code": body.get("code", ""), "user_id": uid})
        try:
            pub_user = await anyio.to_thread.run_sync(
                lambda: users.set_user_mfa(uid, False, "", [], 0)
            )
        except (users.UserError, ValueError, KeyError) as e:
            raise Refused(400, str(e)) from e
        from ..enterprise import mfa
        await anyio.to_thread.run_sync(mfa.reset_user_mfa_state, uid)
        await anyio.to_thread.run_sync(
            lambda: sessions.sync_user_sessions(uid, mfa_enrolled=False)
        )
        await anyio.to_thread.run_sync(sessions.revoke_user_sessions, uid)
        await anyio.to_thread.run_sync(users.clear_user_fails, uid)
        _emit("enterprise.user_changed", {"type": "hub", "id": uid}, {"target": uid, "action": "mfa_reset", "role": ""})
        page.audit(request, f"enterprise user {uid} MFA reset")
        return {"ok": True, "user": pub_user}

    async def users_mfa_enrol_code(request, body):
        """Issue a local account's single-use MFA enrolment code (shown once; only its hash is kept)."""
        demo.stop()
        uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
        await _check_target_user_subset(request, uid)
        from ..enterprise import mfa
        # issued and kept by the root helper, which checks it at enrolment (I11, E11 c)
        r = await page._helper({"op": "enterprise_mfa_enrol_code", "code": body.get("code", ""), "user_id": uid})
        code, expires_at = r.get("enrol_code"), r.get("expires_at")
        if not code:                    # no root helper here (a dev PC): the kit's own code, for its own enrolment
            try:
                code, expires_at = await anyio.to_thread.run_sync(mfa.issue_enrol_code, uid)
            except (users.UserError, ValueError, KeyError) as e:
                raise Refused(400, str(e)) from e
        _emit("enterprise.user_changed", {"type": "hub", "id": uid}, {"target": uid, "action": "mfa_enrol_code_issued", "role": ""})
        page.audit(request, f"enterprise user {uid} MFA enrolment code issued")
        return {"ok": True, "enrol_code": code, "expires_at": int(expires_at), "ttl_s": mfa.ENROL_CODE_TTL_S}

    # ---------- SSO (LDAP & SAML) ----------
    async def sso_get(request, body):
        return await anyio.to_thread.run_sync(_redacted_sso)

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
                    "bind_password is required when changing the server URL, TLS settings or bind DN",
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
        try:
            claimed = await anyio.to_thread.run_sync(users.claim_ldap_accounts, from_host)
        except users.UserError as e:
            raise Refused(400, str(e), field="from_host") from e
        for u in claimed:
            _emit("enterprise.user_changed", {"type": "hub", "id": u["username"]},
                  {"target": u["username"], "action": "ldap_claimed", "role": ""})
        page.audit(request, f"enterprise LDAP accounts of {from_host} claimed for the configured directory")
        return {"ok": True, "claimed": [u["username"] for u in claimed]}

    async def ldap_sync(request, body):
        """The page's form of `spoolwarden enterprise ldap-sync [--confirm]`: one pass now; `confirm` applies the
        removals the share guard stopped."""
        demo.stop()
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None and (caller.get("role") or "").strip().lower() != "administrator":
            raise Refused(403, "Administrator role required")
        confirm = _bool_field(body, "confirm") is True
        from ..enterprise import scheduler
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        res = await anyio.to_thread.run_sync(lambda: scheduler.ldap_sync_pass(pol, confirm=confirm))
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
            # Claim bare SAML/OIDC account ids under the issuer configured now, before this change can switch it
            # (the kit writes the external user store; the root helper cannot).
            await anyio.to_thread.run_sync(users.migrate_federated_ids)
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
        # Claim bare SAML/OIDC account ids under the issuer configured now, before this change can switch it
        # (the kit writes the external user store; the root helper cannot).
        await anyio.to_thread.run_sync(users.migrate_federated_ids)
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
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
        acme_cfg = dict(pol.get("acme") or {})
        acme_out = {**acme_cfg, "enabled": bool(toggles.get("acme_enabled", False))}
        if demo.is_on():
            return {"cert": None, "ca_installed": False, "acme": acme_out, "demo": True}
        r = await page._helper({"op": "cert_info"})
        ca_installed = await anyio.to_thread.run_sync(lambda: bool(users.get_secret("ca_bundle")))
        return {"cert": r.get("cert"), "ca_installed": ca_installed, "acme": acme_out}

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
        decision = (await anyio.to_thread.run_sync(audit_read.decide, caller) if caller is not None
                    else audit_read.decide(None, unlocked=await page._is_unlocked(request)))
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
        kinds = category[:-2] if category and category.endswith(".*") else category
        window = {"since": since, "limit": limit} if since is not None else {"newest": limit}
        return await anyio.to_thread.run_sync(
            lambda: alerts_api.events_answer(**window, kinds=kinds, activity=True, actor=actor, audit=decision)
        )

    # ---------- SIEM ----------
    async def siem_get(request, body):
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
        before = await anyio.to_thread.run_sync(policy.load_policy)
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
            if caller.get("role") != "administrator" and await anyio.to_thread.run_sync(rbac.is_admin_role, role):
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
        r = await page._helper(req)
        _emit(
            "enterprise.service_account_changed",
            {"type": "hub", "id": name},
            {"target": name, "action": "created", "role": role},
        )
        page.audit(request, f"service account {name} created")
        return {"ok": True, **r}

    async def service_accounts_revoke(request, body):
        demo.stop()
        sa_id = _valid_id(request.path_params.get("sa_id", ""), "sa_id")
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None:
            from ..enterprise import service_accounts
            all_sa = await anyio.to_thread.run_sync(service_accounts.list_service_accounts)
            target_sa = next((s for s in all_sa if s.get("id") == sa_id), None)
            if target_sa is None:
                raise Refused(404, f"service account {sa_id!r} not found")
            if not await anyio.to_thread.run_sync(rbac.is_subset_of, target_sa.get("role", ""), caller.get("role", "")):
                raise Refused(403, "cannot revoke a service account with higher permissions than your own")
        await page._helper({
            "op": "enterprise_service_account_op",
            "action": "revoke",
            "code": body.get("code", ""),
            "sa_id": sa_id,
        })
        _emit(
            "enterprise.service_account_changed",
            {"type": "hub", "id": sa_id},
            {"target": sa_id, "action": "revoked", "role": ""},
        )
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
            # Claim bare SAML/OIDC account ids under the issuer configured now, before this change can switch it
            # (the kit writes the external user store; the root helper cannot).
            await anyio.to_thread.run_sync(users.migrate_federated_ids)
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
        before = await anyio.to_thread.run_sync(policy.load_policy)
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
        pol = await anyio.to_thread.run_sync(policy.load_policy)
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


def _auth_endpoints(page) -> list[tuple]:
    """Auth endpoints mounted both at root (`/auth/*`) and under `/setup/api/auth/*`."""
    from ..setup_page import BAD_HOST, HEADERS, HOME_ONLY, MAX_BODY, Refused

    def guard_auth(fn, *, check_origin: bool = False):
        async def route(request: Request):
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
            if not page._lan(request):
                return JSONResponse({"error": HOME_ONLY}, 403)
            if not page._host_ok(request):
                return JSONResponse({"error": BAD_HOST}, 403)
            if check_origin and request.method == "POST" and not page._origin_ok(request):
                return JSONResponse({"error": "bad origin"}, 403)
            cfg = await anyio.to_thread.run_sync(config.load)
            if "enterprise" not in modules.enabled(cfg):
                return JSONResponse({"error": "enterprise_disabled"}, 404)
            try:
                return await fn(request)
            except Refused as e:
                return JSONResponse({"error": e.message, **e.extra}, e.status)
            except demo.DemoError as e:
                return JSONResponse({"error": e.message, "code": e.code}, 409)
            except Exception:  # noqa: BLE001
                log.exception("auth %s", request.url.path)
                return JSONResponse({"error": "internal error"}, 500)
        return route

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

    async def login_page(request: Request):
        q = request.query_params
        preserved = {
            k: v
            for k in ("mfa_token", "redirect_uri", "code_challenge", "state", "client_type")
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
        limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "auth_login")
        if limited is not None:
            return limited
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        username = _str_field(body, "username", required=True, max_len=64)
        password = _str_field(body, "password", required=True, max_len=256)
        provider = _str_field(body, "provider", max_len=16) or "local"
        if provider not in _VALID_PROVIDERS:
            raise Refused(400, "provider must be local or ldap", field="provider")

        pol = await anyio.to_thread.run_sync(policy.load_policy)
        ldap_reservations: list = []
        client_key = page._client_key(request)
        device = users.clean_device_marker(request.cookies.get(users.DEVICE_COOKIE))
        # the cheap refusals before the try queues: a locked account or typed name, or this network's own
        # administrator delay, answered as a wrong password with the same work (the address's limit ran above)
        refuse, pre_lane = await anyio.to_thread.run_sync(
            lambda: users.login_precheck(name=username, client=client_key, policy=pol, device=device)
        )
        if refuse:
            await anyio.to_thread.run_sync(users.dummy_verify, password)
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": username},
                {"username": username, "method": provider, "ip": client_key, "reason": "locked"},
            )
            raise Refused(401, _LOGIN_REFUSED)
        try:
            # one try at a time per account, waited for on the event loop (no worker thread held while waiting), in
            # its network's lane: a network that signed in before is served first and never refused
            async with login_gate.account_gate(username, users.client_network(client_key), lane=pre_lane):
                if pre_lane != "proven":   # a network that signed in before carries no account-wide slow-down
                    delay = await anyio.to_thread.run_sync(lambda: users.tarpit_seconds(name=username, policy=pol))
                    await login_gate.slow_down(username, delay)
                if provider == "local":
                    if not (pol.get("toggles") or {}).get("local_accounts"):
                        raise Refused(403, "Local account authentication is disabled")
                    rec = await anyio.to_thread.run_sync(users.get_by_username, username)
                    local_rec = rec if rec is not None and rec.get("source", "local") == "local" else None
                    # the admin allow-list is decided before the password is checked, with a wrong password's answer
                    if local_rec is not None and _admin_login_denied(request, pol, local_rec, provider) is not None:
                        await anyio.to_thread.run_sync(users.dummy_verify, password)
                        raise Refused(401, _LOGIN_REFUSED)
                    # the account's lock (uncontended inside the gate; it orders this path with any other process path)
                    acct_lock = users.account_lock(username)
                    locked = False
                    try:
                        await anyio.to_thread.run_sync(acct_lock.acquire)
                        locked = True
                        stamp = None
                        if local_rec is not None:
                            # reserve the try as a failure before the password is checked, so parallel tries cannot all pass
                            is_admin = await anyio.to_thread.run_sync(rbac.is_admin_role, local_rec.get("role", ""))
                            try:
                                stamp = await anyio.to_thread.run_sync(
                                    lambda: users.reserve_attempt(local_rec["id"], admin=is_admin, policy=pol, client=client_key, sleep=False,
                                                                  device=device)
                                )
                            except users.AuthError as e:
                                await anyio.to_thread.run_sync(users.dummy_verify, password)
                                _emit(
                                    "auth.login_failed",
                                    {"type": "hub", "id": username},
                                    {"username": username, "method": provider, "ip": page._client_key(request), "reason": "locked"},
                                )
                                raise Refused(401, _LOGIN_REFUSED) from e
                        try:
                            r = await page._helper({
                                "op": "enterprise_auth_local",
                                "username": username,
                                "password": password,
                            })
                        except Refused as e:
                            if e.status != 401 and stamp is not None:
                                await anyio.to_thread.run_sync(lambda: users.refund_attempt(local_rec["id"], stamp, client=client_key))
                            if e.status in (401, 403):
                                _emit(
                                    "auth.login_failed",
                                    {"type": "hub", "id": username},
                                    {"username": username, "method": provider, "ip": page._client_key(request), "reason": "bad_credentials"},
                                )
                            if e.status == 401:
                                raise Refused(401, _LOGIN_REFUSED) from e
                            raise
                        user = r.get("user")
                        if not isinstance(user, dict):
                            raise Refused(401, _LOGIN_REFUSED)
                        user.pop("mfa_marker_current", None)
                        if stamp is not None:
                            # an MFA-enrolled account keeps its earlier failures until the code is verified too
                            mfa_pending = bool(user.get("mfa_enabled"))
                            await anyio.to_thread.run_sync(
                                lambda: users.refund_attempt(local_rec["id"], stamp, clear=not mfa_pending, client=client_key)
                            )
                    finally:
                        if locked:
                            acct_lock.release()
                else:
                    if not pol.get("toggles", {}).get("ldap_sso"):
                        raise Refused(403, "LDAP authentication is disabled")
                    bind_pw = await anyio.to_thread.run_sync(users.get_secret, "ldap_bind_pw") or ""
                    ca_pem = await anyio.to_thread.run_sync(users.get_secret, "ca_bundle") or ""
                    try:
                        ext, ldap_reservations = await anyio.to_thread.run_sync(
                            lambda: users.authenticate_ldap_locked(
                                username, password, pol["ldap"], bind_pw=bind_pw, ca_pem=ca_pem, policy=pol, client=client_key,
                                tarpit=False, device=device,
                            )
                        )
                    except users.AuthError as e:
                        _emit(
                            "auth.login_failed",
                            {"type": "hub", "id": username},
                            {"username": username, "method": provider, "ip": page._client_key(request),
                             "reason": "locked" if e.reason == "locked" else "ldap_error"},
                        )
                        raise Refused(401, _LOGIN_REFUSED) from e
                    try:
                        user = await _external_user_login(page, "ldap", ext, pol["ldap"])
                    except (users.UserError, users.AuthError) as e:
                        raise Refused(401, _LOGIN_REFUSED) from e
        except login_gate.GateFull:
            return JSONResponse({"error": _LOGIN_REFUSED}, 401, headers={
                "Retry-After": str(max(1, int(-(-users.ADMIN_TARPIT_CAP_S // 1)))), "Cache-Control": "no-store"})

        if _admin_login_denied(request, pol, user, provider) is not None:
            raise Refused(401, _LOGIN_REFUSED)

        # a local second factor is for local accounts only; an LDAP sign-in has none here
        toggles = pol.get("toggles") or {}
        is_local = provider == "local"
        mfa_enrolled = is_local and bool(user.get("mfa_enabled"))
        mfa_required = mfa_enrolled or (
            is_local and await anyio.to_thread.run_sync(sessions.local_mfa_required, toggles, user)
        )
        if mfa_enrolled:
            mfa_token = await anyio.to_thread.run_sync(lambda: sessions.create_mfa_challenge(user, provider))
            return JSONResponse(
                {"ok": True, "mfa_required": True, "mfa_token": mfa_token},
                headers={"Cache-Control": "no-store"},
            )

        mfa_enroll_needed = bool(mfa_required and not mfa_enrolled)
        max_age_days = int((pol.get("password") or {}).get("max_age_days") or 0)
        expired = await anyio.to_thread.run_sync(lambda: users.is_password_expired(user, max_age_days))
        must_change = bool(user.get("must_change_password")) or expired

        raw_token, sess = await anyio.to_thread.run_sync(
            lambda: sessions.create_session(
                user,
                kind="browser",
                auth_method=provider,
                client_ip=page._client_key(request),
                user_agent=request.headers.get("user-agent", ""),
                must_change_password=must_change,
                mfa_enroll_required=mfa_enroll_needed,
                mfa_satisfied=False,     # a password alone: refused once the account has a second factor (F-064)
            )
        )
        if ldap_reservations:
            await anyio.to_thread.run_sync(users.clear_reservations, ldap_reservations, client_key)
        device_out = device or users.new_device_marker()
        await anyio.to_thread.run_sync(users.remember_network, user["id"], client_key, device_out)
        _emit(
            "auth.login",
            {"type": "hub", "id": username},
            {"method": provider, "ip": page._client_key(request), "surface": "setup"},
        )
        page.audit(request, f"user {username} signed in")
        payload: dict = {"ok": True, "user": user}
        if mfa_enroll_needed:
            payload["mfa_enroll_required"] = True
        if must_change:
            payload["must_change_password"] = True
        resp = JSONResponse(payload, headers={"Cache-Control": "no-store"})
        _set_session_cookie(resp, raw_token, int(sess.get("idle_s") or 28800))
        _set_device_cookie(resp, device_out, device)
        return resp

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
        pub_user = await anyio.to_thread.run_sync(users.get_user, sess["user_id"])
        if pub_user is None or pub_user.get("active") is not True:
            return JSONResponse({"authenticated": False, "user": None}, headers={"Cache-Control": "no-store"})
        return JSONResponse(
            {
                "authenticated": True,
                "user": {
                    "id": pub_user["id"],
                    "username": pub_user["username"],
                    "role": pub_user["role"],
                    "mfa_enroll_required": bool(sess.get("mfa_enroll_required")),
                    "must_change_password": bool(pub_user.get("must_change_password")) or bool(sess.get("must_change_password")),
                },
            },
            headers={"Cache-Control": "no-store"},
        )

    def _pkce_consent_reply(user: dict, client_type: str, code_challenge: str, redirect_uri: str, state: str,
                            json_extra: dict | None = None, *, source_session: str = "", **pkce_kw) -> Response:
        """The one place a client sign-in (PC sync, Android, any loopback client) gets its PKCE code: never at once,
        only after the user allows it on the consent page (`/auth/client-login/consent`). Every route that signs a
        client in (client-login, the SAML ACS, the OIDC callback, MFA verify) calls this instead of issuing the code.
        The pending record is single use, lives _CLIENT_LOGIN_TTL_S, and is bound to this browser by a cookie.
        `source_session` is the browser session it came from (client-login): Allow needs that session still alive."""
        now = time.time()
        rec_id, bind = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        rec = {"user": dict(user), "client_type": client_type or "client", "code_challenge": code_challenge.strip(),
               "redirect_uri": redirect_uri.strip(), "state": state or "", "bind": bind,
               "exp": now + _CLIENT_LOGIN_TTL_S, "pkce_kw": pkce_kw, "source_session": source_session}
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
                client_name = catalogue_text("ent_client_kind_pc_sync", "{product} PC sync")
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
        current = await anyio.to_thread.run_sync(users.get_user, str(user.get("id") or ""))
        if current is None or current.get("active") is not True:
            raise Refused(401, "not authenticated")
        source = str(rec.get("source_session") or "")
        if source:          # the browser session it came from was ended meanwhile (logout, revoke, back-channel)
            live = await anyio.to_thread.run_sync(lambda: sessions.list_sessions(str(user.get("id") or "")))
            if not any(s.get("id") == source for s in live):
                raise Refused(401, "not authenticated")
        try:
            code = await anyio.to_thread.run_sync(
                lambda: sessions.create_pkce_code(user, rec["client_type"], rec["code_challenge"], rec["redirect_uri"],
                                                  **rec["pkce_kw"])
            )
        except sessions.SessionError as e:
            raise Refused(400, str(e)) from e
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
        sess = await anyio.to_thread.run_sync(sessions.validate_session, token) if isinstance(token, str) and token else None
        pub_user = await anyio.to_thread.run_sync(users.get_user, sess["user_id"]) if sess else None
        if not sess or pub_user is None or pub_user.get("active") is not True:
            next_qs = urlencode({k: v for k, v in q.items() if isinstance(v, str)})
            return RedirectResponse(f"/auth/login?{next_qs}" if next_qs else "/auth/login", status_code=302)
        if bool(pub_user.get("must_change_password")) or bool(sess.get("must_change_password")):
            raise Refused(403, "password_change_required")
        if bool(sess.get("mfa_enroll_required")):
            raise Refused(403, "mfa_enroll_required")
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        denied = _admin_login_denied(request, pol, pub_user, sess.get("auth_method") or "session")
        if denied is not None:
            return denied
        toggles = pol.get("toggles") or {}
        if not pub_user.get("mfa_enabled"):
            need_mfa = await anyio.to_thread.run_sync(sessions.local_mfa_required, toggles, pub_user)
            if need_mfa:
                raise Refused(403, "mfa_enroll_required")
        return _pkce_consent_reply(
            {"id": pub_user["id"], "username": pub_user["username"], "role": pub_user["role"]},
            client_type, code_challenge, redirect_uri, state,
            auth_method=str(sess.get("auth_method") or ""),
            saml_name_id=str(sess.get("saml_name_id") or ""),
            saml_session_index=str(sess.get("saml_session_index") or ""),
            oidc_sid=str(sess.get("oidc_sid") or ""),
            source_session=str(sess.get("id") or ""),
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
        limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "saml_login")
        if limited is not None:
            return limited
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
        if redirect_uri is not None or code_challenge is not None:
            if not _safe_redirect_uri(redirect_uri, q.get("code_challenge_method")):
                raise Refused(400, "invalid redirect_uri", field="redirect_uri")
            if not isinstance(code_challenge, str) or not code_challenge.strip():
                raise Refused(400, "code_challenge is required", field="code_challenge")
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        if not (pol.get("toggles") or {}).get("saml_sso"):
            raise Refused(403, "SAML SSO is disabled")
        next_path = (q.get("next") or "")[:256]
        relay_state = _safe_relay_state(next_path) if next_path else ""
        client = _pending_client(page, request)
        try:
            url, req_id = await anyio.to_thread.run_sync(
                lambda: saml_auth.build_authn_request(pol["saml"], relay_state=relay_state, client=client)
            )
        except saml_auth.PendingLimit as e:
            raise Refused(429, str(e)) from e
        except saml_auth.SamlError as e:
            raise Refused(400, str(e)) from e
        if redirect_uri and code_challenge:
            if not _store_saml_pkce(req_id, redirect_uri.strip(), code_challenge.strip(), state, client_type, client):
                raise Refused(429, "too many SAML sign-ins are in progress; try again in a few minutes")
        resp = RedirectResponse(url, status_code=302)
        resp.set_cookie(
            _SSO_NONCE_COOKIE,
            req_id,
            max_age=int(saml_auth.REQUEST_TTL_S),
            path="/",
            secure=True,
            httponly=True,
            samesite="none",
        )
        return resp

    async def _sso_mfa_gate(
        request: Request,
        pol: dict,
        user: dict,
        provider: str,
        *,
        nonce_samesite: str = "lax",
        client_type: str = "",
        redirect_uri: str = "",
        code_challenge: str = "",
        state: str = "",
    ) -> tuple[Response | None, bool]:
        """An SSO sign-in's second factor belongs to its identity provider: no local challenge is
        issued and no local enrolment is demanded. Kept as the one place SSO handlers ask, so that stays so."""
        return None, False

    async def saml_acs(request: Request):
        demo.stop()
        limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "saml_acs")
        if limited is not None:
            return limited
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

        pol = await anyio.to_thread.run_sync(policy.load_policy)
        if not (pol.get("toggles") or {}).get("saml_sso"):
            raise Refused(403, "SAML SSO is disabled")
        cookie_nonce = request.cookies.get(_SSO_NONCE_COOKIE) or ""
        if not cookie_nonce:
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": "saml"},
                {"username": "", "method": "saml", "ip": page._client_key(request), "reason": "nonce_missing"},
            )
            raise Refused(401, "SAML authentication failed")
        try:
            import base64
            from lxml import etree
            raw_xml = base64.b64decode(saml_response.strip(), validate=True)
            parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
            pre_root = etree.fromstring(raw_xml, parser=parser)
            pre_irt = (pre_root.attrib.get("InResponseTo") or "").strip()
        except Exception:  # noqa: BLE001
            pre_irt = ""
        if pre_irt and not secrets.compare_digest(cookie_nonce, pre_irt):
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": "saml"},
                {"username": "", "method": "saml", "ip": page._client_key(request), "reason": "nonce_mismatch"},
            )
            raise Refused(401, "SAML authentication failed")
        try:
            ext = await anyio.to_thread.run_sync(
                saml_auth.process_acs_response, saml_response.strip(), pol["saml"]
            )
        except saml_auth.SamlError as e:
            log.warning("SAML ACS authentication failed: %s", e)
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": "saml"},
                {"username": "", "method": "saml", "ip": page._client_key(request), "reason": "saml_error"},
            )
            raise Refused(401, "SAML authentication failed") from None

        in_response_to = str(ext.get("in_response_to") or "")
        if not in_response_to or not secrets.compare_digest(cookie_nonce, in_response_to):
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": "saml"},
                {"username": "", "method": "saml", "ip": page._client_key(request), "reason": "nonce_mismatch"},
            )
            raise Refused(401, "SAML authentication failed")
        pkce_entry = _pop_saml_pkce(in_response_to)

        try:
            user = await _external_user_login(page, "saml", ext, pol["saml"])
        except (users.UserError, users.AuthError) as e:
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": str(ext.get("username") or "saml")},
                {"username": str(ext.get("username") or ""), "method": "saml", "ip": page._client_key(request), "reason": "user_error"},
            )
            raise Refused(401, str(e)) from e

        denied = _admin_login_denied(request, pol, user, "saml")
        if denied is not None:
            return denied

        pkce_redirect, pkce_challenge, pkce_state, pkce_client = pkce_entry if pkce_entry is not None else ("", "", "", "")
        mfa_resp, mfa_enroll_needed = await _sso_mfa_gate(
            request,
            pol,
            user,
            "saml",
            nonce_samesite="none",
            client_type=pkce_client,
            redirect_uri=pkce_redirect,
            code_challenge=pkce_challenge,
            state=pkce_state,
        )
        if mfa_resp is not None:
            return mfa_resp

        username = str(user.get("username") or "saml")
        _emit("auth.login", {"type": "hub", "id": username}, {"method": "saml", "ip": page._client_key(request), "surface": "setup"})
        page.audit(request, f"user {username} signed in via SAML")

        if pkce_entry is not None and not mfa_enroll_needed:
            redirect_uri, code_challenge, state, client_type = pkce_entry
            resp = _pkce_consent_reply(
                user, client_type, code_challenge, redirect_uri, state,
                auth_method="saml",
                saml_name_id=str(ext.get("name_id") or ""),
                saml_session_index=str(ext.get("session_index") or ""),
                mfa_satisfied=False,     # SSO: the identity provider's factor, no local one (ruling 1)
            )
            resp.delete_cookie(_SSO_NONCE_COOKIE, path="/", secure=True, httponly=True, samesite="none")
            return resp

        raw_token, sess = await anyio.to_thread.run_sync(
            lambda: sessions.create_session(
                user,
                kind="browser",
                auth_method="saml",
                client_ip=page._client_key(request),
                user_agent=request.headers.get("user-agent", ""),
                mfa_enroll_required=mfa_enroll_needed,
                saml_name_id=str(ext.get("name_id") or ""),
                saml_session_index=str(ext.get("session_index") or ""),
                mfa_satisfied=False,     # SSO: the identity provider's factor, no local one (ruling 1)
            )
        )
        target = _safe_relay_state(relay_state)
        resp = RedirectResponse(target, status_code=302)
        _set_session_cookie(resp, raw_token, int(sess.get("idle_s") or 28800))
        resp.delete_cookie(_SSO_NONCE_COOKIE, path="/", secure=True, httponly=True, samesite="none")
        return resp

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
        limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "change_password")
        if limited is not None:
            return limited
        token = request.cookies.get(SESSION_COOKIE)
        sess = await anyio.to_thread.run_sync(sessions.validate_session, token) if isinstance(token, str) and token else None
        if not sess:
            raise Refused(401, "authentication required")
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
        client_key = page._client_key(request)
        try:   # reserved before the check, as a login is (F-105): parallel wrong passwords all count
            stamp = await anyio.to_thread.run_sync(users.reserve_session_secret, sess["user_id"], client_key, pol)
        except users.AuthError as e:
            raise Refused(429, str(e)) from e
        try:
            await page._helper({
                "op": "enterprise_change_password",
                "enterprise_session": request.cookies.get(SESSION_COOKIE, ""),
                "user_id": sess["user_id"],
                "current_password": current_pw,
                "new_password": new_pw,
                "keep_session_id": sess["id"],
            })
        except Refused as e:
            if e.status != 401:     # only a wrong password stays counted
                await anyio.to_thread.run_sync(lambda: users.refund_attempt(sess["user_id"], stamp, client=client_key))
            raise
        await anyio.to_thread.run_sync(lambda: users.refund_attempt(sess["user_id"], stamp, clear=True, client=client_key))
        await anyio.to_thread.run_sync(
            lambda: sessions.revoke_user_sessions(sess["user_id"], except_session_id=sess["id"])
        )
        await anyio.to_thread.run_sync(users.clear_user_fails, sess["user_id"])
        await anyio.to_thread.run_sync(sessions.clear_must_change_password, sess["user_id"])
        _emit("enterprise.user_changed", {"type": "hub", "id": sess["username"]}, {"target": sess["username"], "action": "password_changed", "role": sess.get("role", "")})
        page.audit(request, f"user {sess['username']} changed password")
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    async def mfa_enroll_post(request: Request):
        demo.stop()
        token = request.cookies.get(SESSION_COOKIE)
        sess = await anyio.to_thread.run_sync(sessions.validate_session, token) if isinstance(token, str) and token else None
        if not sess:
            raise Refused(401, "authentication required")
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
        internal_user = await anyio.to_thread.run_sync(users.get_user_internal, sess["user_id"])
        if internal_user is None:
            raise Refused(401, "authentication required")
        if (internal_user.get("source") or "local") != "local":
            raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
        from ..enterprise import mfa
        # E11 b: the root helper makes the seed, checks the enrolment code or the current code, and keeps the seed;
        # the kit shows it this once and keeps no copy
        got = await page._helper({"op": "enterprise_mfa_enrol_begin", "user_id": sess["user_id"],
                                  "enterprise_session": token,
                                  "enrol_code": _str_field(body, "enrol_code", max_len=64) or "",
                                  "current_code": _str_field(body, "current_code", max_len=64) or ""})
        if got.get("secret") and got.get("uri"):
            return JSONResponse(
                {"ok": True, "secret": got["secret"], "uri": got["uri"], "qr_svg": mfa.qr_svg(got["uri"]),
                 "recovery_codes": got.get("recovery_codes") or []},
                headers={"Cache-Control": "no-store"},
            )
        # no root helper here (a dev PC): the kit's own enrolment, which the root helper never seals (E11 e)
        if not internal_user.get("mfa_enabled") and mfa.FIRST_ENROL_NEEDS_CODE:
            # a first enrolment needs the administrator's single-use code: the password alone binds nothing
            limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "mfa_enroll")
            if limited is not None:
                return limited
            enrol_code = _str_field(body, "enrol_code", max_len=64) or ""
            if not enrol_code:
                raise Refused(403, "an enrolment code from an administrator is required", field="enrol_code")
            is_admin = await anyio.to_thread.run_sync(rbac.is_admin_role, internal_user.get("role", ""))
            try:
                stamp = await anyio.to_thread.run_sync(
                    lambda: users.reserve_attempt(sess["user_id"], admin=is_admin, policy=pol, client=page._client_key(request))
                )
            except users.AuthError as e:
                raise Refused(429, str(e)) from e
            if not await anyio.to_thread.run_sync(mfa.consume_enrol_code, sess["user_id"], enrol_code):
                raise Refused(403, "invalid or expired enrolment code", field="enrol_code")
            await anyio.to_thread.run_sync(
                lambda: users.refund_attempt(sess["user_id"], stamp, client=page._client_key(request))
            )
        if internal_user.get("mfa_enabled"):
            limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "mfa_enroll")
            if limited is not None:
                return limited
            current_code = _str_field(body, "current_code", max_len=64) or ""
            if not current_code:
                raise Refused(403, "current MFA code is required to re-enroll", field="current_code")
            client_key = page._client_key(request)
            try:   # reserved before the check, as a login is (F-105): parallel wrong codes all count
                stamp = await anyio.to_thread.run_sync(users.reserve_session_secret, sess["user_id"], client_key, pol)
            except users.AuthError as e:
                raise Refused(429, str(e)) from e
            if not await anyio.to_thread.run_sync(mfa.verify_user_mfa, sess["user_id"], current_code):
                raise Refused(403, "current MFA code is required to re-enroll", field="current_code")
            await anyio.to_thread.run_sync(lambda: users.refund_attempt(sess["user_id"], stamp, clear=True, client=client_key))
        info = await anyio.to_thread.run_sync(mfa.begin_enrollment, sess["user_id"], sess["username"])
        secret = info["secret"]
        recovery_hashes = list(
            info.get("recovery_hashes")
            or [mfa._hash_recovery_code(c) for c in (info.get("recovery_codes") or [])]
        )
        await anyio.to_thread.run_sync(mfa.store_enroll_pending, sess["user_id"], secret, recovery_hashes)
        return JSONResponse(
            {
                "ok": True,
                "secret": secret,
                "uri": info["uri"],
                "qr_svg": info["qr_svg"],
                "recovery_codes": info["recovery_codes"],
            },
            headers={"Cache-Control": "no-store"},
        )

    async def mfa_confirm_post(request: Request):
        demo.stop()
        limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "mfa_confirm")
        if limited is not None:
            return limited
        token = request.cookies.get(SESSION_COOKIE)
        sess = await anyio.to_thread.run_sync(sessions.validate_session, token) if isinstance(token, str) and token else None
        if not sess:
            raise Refused(401, "authentication required")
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
        if body.get("secret") is not None:
            raise Refused(400, "secret must not be supplied by client", field="secret")
        code = _str_field(body, "code", required=True, max_len=32)
        from ..enterprise import mfa, secrets_store
        owner = await anyio.to_thread.run_sync(users.get_user, sess["user_id"])
        if owner is None or (owner.get("source") or "local") != "local":
            raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
        pending = await anyio.to_thread.run_sync(mfa.get_enroll_pending, sess["user_id"])
        if not pending:
            # the root helper's enrolment (E11 b): it checks the code against the seed it keeps
            done = await page._helper({"op": "enterprise_mfa_enrol_confirm", "user_id": sess["user_id"], "code": code,
                                       "enterprise_session": token})
            if done.get("enrolled") is not True:
                raise Refused(400, "no pending MFA enrollment; call /auth/mfa/enroll first")
            await anyio.to_thread.run_sync(
                lambda: users.set_user_mfa(sess["user_id"], True, mfa.ROOT_SEED, [], 0)
            )
            await anyio.to_thread.run_sync(sessions.clear_mfa_enroll_required, sess["user_id"])
            await anyio.to_thread.run_sync(
                lambda: sessions.sync_user_sessions(sess["user_id"], mfa_enrolled=True)
            )
            _emit("auth.mfa_enrolled", {"type": "hub", "id": sess["username"]},
                  {"username": sess["username"], "method": "totp"})
            page.audit(request, f"user {sess['username']} enrolled in MFA")
            return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
        secret, recovery_hashes = pending[0], pending[1]
        ok, step = await anyio.to_thread.run_sync(lambda: mfa.verify_totp(secret, code, last_step=0))
        if not ok:
            exceeded = await anyio.to_thread.run_sync(mfa.record_enroll_failure, sess["user_id"])
            raise Refused(400, "invalid TOTP verification code", field="code")
        await anyio.to_thread.run_sync(mfa.pop_enroll_pending, sess["user_id"])
        await anyio.to_thread.run_sync(mfa.clear_enroll_failures, sess["user_id"])
        # this session has just passed the new factor: marked before the account counts as enrolled, so the root
        # helper's MFA marker write below still accepts it (F-064)
        await anyio.to_thread.run_sync(lambda: sessions.confirm_mfa_enrolment(sess["user_id"], sess["id"],
                                                                              revoke_others=False))
        secret_enc = await anyio.to_thread.run_sync(secrets_store.encrypt_secret, f"mfa:{sess['user_id']}", secret)
        try:
            await anyio.to_thread.run_sync(
                lambda: users.set_user_mfa(
                    sess["user_id"],
                    True,
                    secret_enc,
                    recovery_hashes,
                    step,
                )
            )
        except (users.UserError, ValueError, KeyError) as e:
            raise Refused(400, str(e)) from e
        try:  # the account record's MFA marker lives in /etc, which only the root helper writes
            await page._helper({
                "op": "enterprise_mfa_set",
                "user_id": sess["user_id"],
                "enabled": True,
                "secret_enc": secret_enc,
                "recovery_hashes": recovery_hashes,
                "last_step": step,
            })
        except Refused:
            log.warning("MFA marker for user %s not written by the setup helper", sess["user_id"])
        # this session passed the new factor; every other session of the account goes (F-064)
        await anyio.to_thread.run_sync(sessions.confirm_mfa_enrolment, sess["user_id"], sess["id"])
        _emit("auth.mfa_enrolled", {"type": "hub", "id": sess["username"]}, {"username": sess["username"], "method": "totp"})
        page.audit(request, f"user {sess['username']} enrolled in MFA")
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    async def mfa_verify_post(request: Request):
        demo.stop()
        limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "mfa_verify")
        if limited is not None:
            return limited
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        mfa_token = _str_field(body, "mfa_token", required=True, max_len=256)
        code = _str_field(body, "code", max_len=32)
        recovery_code = _str_field(body, "recovery_code", max_len=64)
        if not code and not recovery_code:
            raise Refused(400, "code or recovery_code is required", field="code")
        from ..enterprise import mfa
        code_or_recovery = code or recovery_code
        method_used = "totp" if code else "recovery"
        client_key = page._client_key(request)
        device = users.clean_device_marker(request.cookies.get(users.DEVICE_COOKIE))
        reserved: dict = {}

        def _verify_and_consume() -> tuple[str, dict | None]:
            # the account's lock (not the challenge lock every user needs) is held across the check
            pre = sessions.peek_mfa_challenge(mfa_token)
            if pre is None:
                return _verify_locked()
            with users.account_lock(pre.get("username") or ""):
                return _verify_locked()

        def _verify_locked() -> tuple[str, dict | None]:
            lock = getattr(mfa, "MFA_CHALLENGE_LOCK", None) or getattr(mfa, "_MFA_CHALLENGE_LOCK", None)
            with (lock if lock is not None else _FALLBACK_CHALLENGE_LOCK):
                ch = sessions.peek_mfa_challenge(mfa_token)
                if ch is None:
                    return ("invalid_token", None)
                # a wrong code counts against the account, like a wrong password, whatever challenge or address
                pw_cfg = policy.load_policy().get("password") or {}
                if sessions.check_ip_rate_limit(
                    "user:" + ch["user_id"],
                    "mfa_verify_account",
                    int(pw_cfg.get("ip_rate_max", 20)),
                    int(pw_cfg.get("ip_rate_window_s", 300)),
                ) > 0:
                    return ("rate_limited", ch)
                try:
                    reserved["stamp"] = users.reserve_attempt(
                        ch["user_id"], admin=rbac.is_admin_role(ch.get("role", "")), client=client_key, sleep=False,
                        device=device,
                    )
                except users.AuthError:
                    return ("locked", ch)
                # the admin allow-list is decided before the code is checked, with the answer of a wrong code
                # (F-116): an address outside it learns nothing about the code
                current = users.get_user(ch["user_id"]) or {}
                allowlist = (policy.load_policy().get("network") or {}).get("admin_allowlist") or []
                ip_denied = bool(
                    rbac.is_admin_role(current.get("role", ch.get("role", "")))
                    and allowlist and not page._admin_ip_allowed(request, allowlist)
                )
                if ip_denied or not mfa.verify_user_mfa(ch["user_id"], code_or_recovery):
                    res = mfa.record_challenge_failure(mfa_token)
                    exceeded = res if isinstance(res, bool) else (
                        isinstance(res, int) and res >= getattr(mfa, "MFA_CHALLENGE_MAX_FAILS", 5)
                    )
                    if exceeded:
                        sessions.consume_mfa_challenge(mfa_token)
                    return ("ip_denied" if ip_denied else "bad_code", ch)
                consumed = sessions.consume_mfa_challenge(mfa_token)
                mfa.clear_challenge_failures(mfa_token)
                if consumed is None:
                    return ("invalid_token", None)
                return ("ok", ch)

        pre = await anyio.to_thread.run_sync(sessions.peek_mfa_challenge, mfa_token)
        pre_lane = "unknown"
        if pre is not None:
            # the cheap refusals before the verification queues (the address's limit ran above)
            refuse, pre_lane = await anyio.to_thread.run_sync(
                lambda: users.login_precheck(user_id=pre["user_id"], client=client_key, device=device)
            )
            if refuse:
                _emit(
                    "auth.mfa_failed",
                    {"type": "hub", "id": pre.get("username") or ""},
                    {"username": pre.get("username") or "", "method": method_used, "ip": client_key, "reason": "locked"},
                )
                raise Refused(429, "account is temporarily locked due to failed attempts")
        try:
            # one verification at a time per account, waited for on the event loop, in its client network's lane; the
            # administrator slow-down is slept here, never under the challenge lock every user's verification needs
            async with (login_gate.account_gate(pre["username"], users.client_network(client_key), lane=pre_lane)
                        if pre is not None else contextlib.nullcontext()):
                if pre is not None and pre_lane != "proven":
                    delay = await anyio.to_thread.run_sync(lambda: users.tarpit_seconds(user_id=pre["user_id"]))
                    await login_gate.slow_down(pre["username"], delay)
                status, challenge = await anyio.to_thread.run_sync(_verify_and_consume)
        except login_gate.GateFull:
            return JSONResponse({"error": "invalid MFA code"}, 401, headers={
                "Retry-After": str(max(1, int(-(-users.ADMIN_TARPIT_CAP_S // 1)))), "Cache-Control": "no-store"})
        if status == "invalid_token":
            _emit(
                "auth.mfa_failed",
                {"type": "hub", "id": "mfa"},
                {"username": "", "method": method_used, "ip": page._client_key(request), "reason": "invalid_token"},
            )
            raise Refused(401, "invalid or expired MFA challenge")
        if status in ("locked", "rate_limited"):
            _emit(
                "auth.mfa_failed",
                {"type": "hub", "id": challenge["username"]},
                {"username": challenge["username"], "method": method_used, "ip": page._client_key(request), "reason": status},
            )
            raise Refused(429, "account is temporarily locked due to failed attempts")
        if status in ("bad_code", "ip_denied"):
            _emit(
                "auth.mfa_failed",
                {"type": "hub", "id": challenge["username"]},
                {"username": challenge["username"], "method": method_used, "ip": page._client_key(request),
                 "reason": "admin_ip_denied" if status == "ip_denied" else "bad_code"},
            )
            raise Refused(401, "invalid MFA code")

        pub_user = await anyio.to_thread.run_sync(users.get_user, challenge["user_id"])
        if pub_user is None or pub_user.get("active") is not True:
            _emit(
                "auth.mfa_failed",
                {"type": "hub", "id": challenge["username"]},
                {"username": challenge["username"], "method": method_used, "ip": page._client_key(request), "reason": "inactive"},
            )
            raise Refused(401, "Account is disabled")
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        denied = _admin_login_denied(request, pol, pub_user, challenge.get("auth_method") or "local")
        if denied is not None:
            return denied
        await anyio.to_thread.run_sync(users.clear_attempts, pub_user["id"], client_key, reserved.get("stamp"))
        device_out = device or users.new_device_marker()
        await anyio.to_thread.run_sync(users.remember_network, pub_user["id"], client_key, device_out)
        max_age_days = int((pol.get("password") or {}).get("max_age_days") or 0)
        expired = await anyio.to_thread.run_sync(lambda: users.is_password_expired(pub_user, max_age_days))
        must_change = bool(pub_user.get("must_change_password")) or expired

        redirect_uri = str(challenge.get("redirect_uri") or "")
        code_challenge = str(challenge.get("code_challenge") or "")
        pkce_state = str(challenge.get("state") or "")
        client_type = str(challenge.get("client_type") or "desktop")
        if redirect_uri and code_challenge:
            _emit(
                "auth.login",
                {"type": "hub", "id": pub_user["username"]},
                {"method": challenge.get("auth_method") or "local", "ip": page._client_key(request), "surface": "setup"},
            )
            page.audit(request, f"user {pub_user['username']} signed in (MFA)")
            json_extra = None
            if "application/json" in (request.headers.get("accept") or "").lower():
                json_extra = {"ok": True, "user": pub_user, **({"must_change_password": True} if must_change else {})}
            resp = _pkce_consent_reply(pub_user, client_type, code_challenge, redirect_uri, pkce_state, json_extra,
                                       mfa_satisfied=True)
            _set_device_cookie(resp, device_out, device)
            return resp

        raw_token, sess = await anyio.to_thread.run_sync(
            lambda: sessions.create_session(
                pub_user,
                kind="browser",
                auth_method=challenge.get("auth_method") or "local",
                client_ip=page._client_key(request),
                user_agent=request.headers.get("user-agent", ""),
                must_change_password=must_change,
                mfa_satisfied=True,
            )
        )
        _emit(
            "auth.login",
            {"type": "hub", "id": pub_user["username"]},
            {"method": challenge.get("auth_method") or "local", "ip": page._client_key(request), "surface": "setup"},
        )
        page.audit(request, f"user {pub_user['username']} signed in (MFA)")
        payload: dict = {"ok": True, "user": pub_user}
        if must_change:
            payload["must_change_password"] = True
        resp = JSONResponse(payload, headers={"Cache-Control": "no-store"})
        _set_session_cookie(resp, raw_token, int(sess.get("idle_s") or 28800))
        _set_device_cookie(resp, device_out, device)
        return resp

    async def mfa_disable_post(request: Request):
        demo.stop()
        limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "mfa_disable")
        if limited is not None:
            return limited
        token = request.cookies.get(SESSION_COOKIE)
        sess = await anyio.to_thread.run_sync(sessions.validate_session, token) if isinstance(token, str) and token else None
        if not sess:
            raise Refused(401, "authentication required")
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        toggles = pol.get("toggles") or {}
        pub_user = await anyio.to_thread.run_sync(users.get_user, sess["user_id"])
        denied = _admin_login_denied(request, pol, pub_user or sess, sess.get("auth_method") or "session")
        if denied is not None:
            return denied
        is_local = (pub_user or {}).get("source", "local") == "local"
        is_admin = await anyio.to_thread.run_sync(rbac.is_admin_role, (pub_user or {}).get("role", ""))
        if (
            bool(toggles.get("mfa_enabled"))
            or (bool(toggles.get("mfa_require_all_local")) and is_local)
            or (bool(toggles.get("mfa_require_admins")) and is_admin)
        ):
            raise Refused(403, "MFA is mandatory for your account and cannot be disabled")
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        code = _str_field(body, "code", required=True, max_len=64)
        from ..enterprise import mfa
        client_key = page._client_key(request)
        try:   # one try reserved before both checks, as a login is (F-105): parallel wrong codes all count
            stamp = await anyio.to_thread.run_sync(users.reserve_session_secret, sess["user_id"], client_key, pol)
        except users.AuthError as e:
            raise Refused(429, str(e)) from e
        ok = await anyio.to_thread.run_sync(mfa.verify_user_mfa, sess["user_id"], code)
        if not ok:
            raise Refused(401, "invalid MFA code", field="code")
        if is_local:
            password = _str_field(body, "password", required=True, max_len=256)
            if not await anyio.to_thread.run_sync(users.verify_local_password, sess["user_id"], password):
                raise Refused(401, "password is incorrect", field="password")
        await anyio.to_thread.run_sync(lambda: users.refund_attempt(sess["user_id"], stamp, clear=True, client=client_key))
        try:
            await anyio.to_thread.run_sync(
                lambda: users.set_user_mfa(sess["user_id"], False, "", [], 0)
            )
        except (users.UserError, ValueError, KeyError) as e:
            raise Refused(400, str(e)) from e
        await anyio.to_thread.run_sync(mfa.reset_user_mfa_state, sess["user_id"])
        await anyio.to_thread.run_sync(
            lambda: sessions.sync_user_sessions(sess["user_id"], mfa_enrolled=False)
        )
        _emit("enterprise.user_changed", {"type": "hub", "id": sess["username"]}, {"target": sess["username"], "action": "mfa_disabled", "role": sess.get("role", "")})
        page.audit(request, f"user {sess['username']} disabled MFA")
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    async def oidc_login(request: Request):
        demo.stop()
        limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "oidc_login")
        if limited is not None:
            return limited
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        if not (pol.get("toggles") or {}).get("oidc_sso"):
            raise Refused(403, "OIDC SSO is disabled")
        from ..enterprise import oidc_auth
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
        if redirect_uri or code_challenge:
            if not _safe_redirect_uri(redirect_uri, q.get("code_challenge_method")):
                raise Refused(400, "invalid redirect_uri", field="redirect_uri")
            if not isinstance(code_challenge, str) or not code_challenge.strip():
                raise Refused(400, "code_challenge is required", field="code_challenge")
        oidc_cfg = pol.get("oidc") or {}
        oidc_redirect = str(oidc_cfg.get("redirect_uri") or "").strip() or (
            f"{request.url.scheme}://{request.url.netloc}/auth/oidc/callback"
        )
        ca_pem = await anyio.to_thread.run_sync(users.get_secret, "ca_bundle") or ""
        client = _pending_client(page, request)
        try:
            url, meta = await anyio.to_thread.run_sync(
                lambda: oidc_auth.build_auth_url(oidc_cfg, oidc_redirect, ca_pem=ca_pem, client=client)
            )
        except oidc_auth.PendingLimit as e:
            raise Refused(429, str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise _oidc_refused(400, "OIDC sign-in could not start", e) from None
        oidc_state = meta["state"]
        now = time.time()
        with _OIDC_STATE_LOCK:
            if not _admit_pending(_OIDC_STATE, client, now, 6):
                raise Refused(429, "too many OIDC sign-ins are in progress; try again in a few minutes")
            _OIDC_STATE[oidc_state] = (next_path, redirect_uri, code_challenge, pkce_state, client_type, oidc_redirect,
                                       now + 600, client)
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
        limited = await anyio.to_thread.run_sync(_check_rate_limit, page, request, "oidc_callback")
        if limited is not None:
            return limited
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        if not (pol.get("toggles") or {}).get("oidc_sso"):
            raise Refused(403, "OIDC SSO is disabled")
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
        now = time.time()
        with _OIDC_STATE_LOCK:
            entry = _OIDC_STATE.pop(oidc_state, None)
        if entry is None or entry[6] <= now:
            raise Refused(400, "invalid or expired OIDC state")
        next_path, redirect_uri, code_challenge, pkce_state, client_type, oidc_redirect, _, _ = entry
        oidc_cfg = pol.get("oidc") or {}
        client_secret = await anyio.to_thread.run_sync(users.get_secret, "oidc_client_secret") or ""
        ca_pem = await anyio.to_thread.run_sync(users.get_secret, "ca_bundle") or ""
        from ..enterprise import oidc_auth
        try:
            ext = await anyio.to_thread.run_sync(
                lambda: oidc_auth.exchange_and_verify(
                    code,
                    oidc_state,
                    oidc_cfg,
                    client_secret=client_secret,
                    redirect_uri=oidc_redirect,
                    ca_pem=ca_pem,
                )
            )
        except Exception as e:  # noqa: BLE001
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": "oidc"},
                {"username": "", "method": "oidc", "ip": page._client_key(request), "reason": "oidc_error"},
            )
            raise _oidc_refused(401, "OIDC authentication failed", e) from None
        try:
            user = await _external_user_login(page, "oidc", ext, oidc_cfg)
        except (users.UserError, users.AuthError) as e:
            _emit(
                "auth.login_failed",
                {"type": "hub", "id": str(ext.get("username") or "oidc")},
                {"username": str(ext.get("username") or ""), "method": "oidc", "ip": page._client_key(request), "reason": "user_error"},
            )
            raise Refused(401, str(e)) from e
        denied = _admin_login_denied(request, pol, user, "oidc")
        if denied is not None:
            return denied
        mfa_resp, mfa_enroll_needed = await _sso_mfa_gate(
            request,
            pol,
            user,
            "oidc",
            nonce_samesite="lax",
            client_type=client_type,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            state=pkce_state,
        )
        if mfa_resp is not None:
            return mfa_resp

        username = str(user.get("username") or "oidc")
        _emit("auth.login", {"type": "hub", "id": username}, {"method": "oidc", "ip": page._client_key(request), "surface": "setup"})
        page.audit(request, f"user {username} signed in via OIDC")
        if redirect_uri and code_challenge and not mfa_enroll_needed:
            resp = _pkce_consent_reply(user, client_type, code_challenge, redirect_uri, pkce_state,
                                       auth_method="oidc", oidc_sid=str(ext.get("sid") or ""),
                                       mfa_satisfied=False)
            resp.delete_cookie(_SSO_NONCE_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
            return resp
        raw_token, sess = await anyio.to_thread.run_sync(
            lambda: sessions.create_session(
                user,
                kind="browser",
                auth_method="oidc",
                client_ip=page._client_key(request),
                user_agent=request.headers.get("user-agent", ""),
                mfa_enroll_required=mfa_enroll_needed,
                oidc_sid=str(ext.get("sid") or ""),
                mfa_satisfied=False,     # SSO: the identity provider's factor, no local one (ruling 1)
            )
        )
        resp = RedirectResponse(next_path, status_code=302)
        _set_session_cookie(resp, raw_token, int(sess.get("idle_s") or 28800))
        resp.delete_cookie(_SSO_NONCE_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return resp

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
            claims = await anyio.to_thread.run_sync(
                lambda: oidc_auth.verify_logout_token(tokens[0], oidc_cfg, ca_pem=ca_pem)
            )
        except oidc_auth.OidcError as e:
            return _refuse(e)
        target = None
        if claims["sub"]:
            ext_id = users.federated_external_id(claims["iss"], claims["sub"])
            target = await anyio.to_thread.run_sync(lambda: users.find_external_user("oidc", ext_id))
        revoked = 0
        if target is not None or not claims["sub"]:
            uid = target["id"] if target else ""
            revoked = await anyio.to_thread.run_sync(lambda: sessions.revoke_sessions_by_oidc(uid, claims["sid"]))
            _drop_consents(uid, claims["sid"])
        try:                # recorded only now: a revoke that failed leaves the provider's retry acceptable
            await anyio.to_thread.run_sync(lambda: oidc_auth.remember_logout_jti(claims))
        except oidc_auth.OidcError as e:
            return _refuse(e)
        name = str((target or {}).get("username") or claims["sub"] or claims["sid"])
        _emit(
            "enterprise.session_revoked",
            {"type": "hub", "id": name[:200]},
            {"target": name[:200], "session_id": claims["sid"], "reason": "oidc_backchannel_logout"},
            actor={"type": "service", "id": "oidc", "name": "OIDC provider"},
        )
        page.audit(request, f"OIDC back-channel logout ended {revoked} session(s) of {name[:200]}")
        return Response(status_code=200, headers=no_store)

    return [
        ("/auth/login", guard_auth(login_page), "GET"),
        ("/auth/login", guard_auth(login_post, check_origin=True), "POST"),
        ("/auth/logout", guard_auth(logout_post, check_origin=True), "POST"),
        ("/auth/me", guard_auth(me_get), "GET"),
        ("/auth/change-password", guard_auth(change_password_post, check_origin=True), "POST"),
        ("/auth/mfa/enroll", guard_auth(mfa_enroll_post, check_origin=True), "POST"),
        ("/auth/mfa/confirm", guard_auth(mfa_confirm_post, check_origin=True), "POST"),
        ("/auth/mfa/verify", guard_auth(mfa_verify_post, check_origin=True), "POST"),
        ("/auth/mfa/disable", guard_auth(mfa_disable_post, check_origin=True), "POST"),
        ("/auth/client-login", guard_auth(client_login), "GET"),
        ("/auth/client-login/consent", guard_auth(consent_get), "GET"),
        ("/auth/client-login/consent", guard_auth(consent_post, check_origin=True), "POST"),
        ("/auth/oidc/login", guard_auth(oidc_login), "GET"),
        ("/auth/oidc/callback", guard_auth(oidc_callback), "GET"),
        ("/auth/oidc/backchannel-logout", guard_auth(oidc_backchannel_logout), "POST"),
        ("/auth/saml/metadata.xml", guard_auth(saml_metadata), "GET"),
        ("/auth/saml/login", guard_auth(saml_login), "GET"),
        ("/auth/saml/acs", guard_auth(saml_acs, check_origin=False), "POST"),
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

    async def _scim_gate(request: Request):
        from ..setup_page import BAD_HOST, HOME_ONLY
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
        from ..enterprise import scim
        auth = request.headers.get("authorization", "")
        if not await anyio.to_thread.run_sync(scim.authenticate_scim, auth):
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
        return scim

    async def scim_users(request: Request):
        gate = await _scim_gate(request)
        if isinstance(gate, JSONResponse):
            return gate
        scim = gate
        try:
            if request.method == "GET":
                q = request.query_params
                start = _int_field(q.get("startIndex"), "startIndex", minimum=1) or 1
                count = _int_field(q.get("count"), "count", minimum=1) or 100
                flt = q.get("filter")
                try:
                    res = await anyio.to_thread.run_sync(
                        lambda: scim.list_users_response(start_index=start, count=count, filter_expr=flt)
                    )
                except scim.ScimError as e:
                    return JSONResponse(
                        {
                            "schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
                            "scimType": "invalidFilter",
                            "detail": str(e),
                            "status": "400",
                        },
                        400,
                    )
                return JSONResponse(res, status_code=200)
            try:
                body = await http_body.read_json_object(request, MAX_BODY, allow_empty=False)
            except http_body.BodyTooLarge:
                return JSONResponse({"detail": http_body.too_large_text()}, 413)
            except http_body.BadBody as e:
                return JSONResponse({"detail": str(e)}, 400)
            demo.stop()
            try:
                created = await anyio.to_thread.run_sync(scim.create_user_from_scim, body)
            except (scim.ScimError, users.UserError, ValueError) as e:
                return JSONResponse({"detail": str(e)}, 400)
            target = str(created.get("userName") or created.get("id") or "")
            _emit(
                "enterprise.user_changed",
                {"type": "hub", "id": target},
                {"target": target, "action": "scim_created", "role": ""},
                actor=_SCIM_ACTOR,
            )
            page.audit(request, f"SCIM created user {target}")
            return JSONResponse(created, status_code=201)
        except Refused as e:
            return JSONResponse({"detail": e.message}, 400)

    async def scim_user_item(request: Request):
        gate = await _scim_gate(request)
        if isinstance(gate, JSONResponse):
            return gate
        scim = gate
        try:
            uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
            if request.method == "GET":
                item = await anyio.to_thread.run_sync(scim.get_user_response, uid)
                if item is None:
                    return JSONResponse({"detail": "Not found"}, 404)
                return JSONResponse(item, status_code=200)
            if request.method == "DELETE":
                demo.stop()
                try:
                    deleted = await anyio.to_thread.run_sync(scim.delete_user_from_scim, uid)
                except (scim.ScimError, users.UserError, ValueError) as e:
                    return JSONResponse({"detail": str(e)}, 400)
                if not deleted:
                    return JSONResponse({"detail": "Not found"}, 404)
                await anyio.to_thread.run_sync(sessions.revoke_user_sessions, uid)
                await anyio.to_thread.run_sync(users.clear_user_fails, uid)
                _emit(
                    "enterprise.user_changed",
                    {"type": "hub", "id": uid},
                    {"target": uid, "action": "scim_deleted", "role": ""},
                    actor=_SCIM_ACTOR,
                )
                page.audit(request, f"SCIM deleted user {uid}")
                return Response(status_code=204)
            try:
                body = await http_body.read_json_object(request, MAX_BODY, allow_empty=False)
            except http_body.BodyTooLarge:
                return JSONResponse({"detail": http_body.too_large_text()}, 413)
            except http_body.BadBody as e:
                return JSONResponse({"detail": str(e)}, 400)
            demo.stop()
            prev = await anyio.to_thread.run_sync(users.get_user, uid)
            try:
                updated = await anyio.to_thread.run_sync(lambda: scim.patch_user_from_scim(uid, body))
            except (scim.ScimError, users.UserError, ValueError) as e:
                return JSONResponse({"detail": str(e)}, 400)
            if updated is None:
                return JSONResponse({"detail": "Not found"}, 404)
            after = await anyio.to_thread.run_sync(users.get_user, uid)
            role_changed = prev is not None and after is not None and after.get("role") != prev.get("role")
            if updated.get("active") is False or role_changed:
                await anyio.to_thread.run_sync(sessions.revoke_user_sessions, uid)
            if updated.get("active") is False:
                await anyio.to_thread.run_sync(users.clear_user_fails, uid)
            _emit(
                "enterprise.user_changed",
                {"type": "hub", "id": uid},
                {"target": uid, "action": "scim_updated", "role": ""},
                actor=_SCIM_ACTOR,
            )
            page.audit(request, f"SCIM updated user {uid}")
            return JSONResponse(updated, status_code=200)
        except Refused as e:
            return JSONResponse({"detail": e.message}, 400)

    async def scim_groups(request: Request):
        gate = await _scim_gate(request)
        if isinstance(gate, JSONResponse):
            return gate
        scim = gate
        res = await anyio.to_thread.run_sync(scim.list_groups_response)
        return JSONResponse(res, status_code=200)

    extra = [
        Route("/.well-known/acme-challenge/{token}", acme_challenge, methods=["GET"]),
        Route("/scim/v2/Users", scim_users, methods=["GET", "POST"]),
        Route("/scim/v2/Users/{user_id}", scim_user_item, methods=["GET", "PUT", "PATCH", "DELETE"]),
        Route("/scim/v2/Groups", scim_groups, methods=["GET"]),
    ]
    return base + aliases + extra
