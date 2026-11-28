"""Enterprise authentication, RBAC, SSO (LDAP / SAML), certificate management, and activity routes.

Setup Console routes (mounted under /setup/api by setup_console/__init__.py):
    GET  /enterprise/overview                 module state, toggles, policy, counts, cert summary, RBAC schema
    POST /enterprise/toggles                  update feature toggles & session/password policy
    GET  /enterprise/users                    list local/enterprise users
    POST /enterprise/users                    create user
    POST /enterprise/users/{user_id}          update user
    POST /enterprise/users/{user_id}/password set user password
    POST /enterprise/users/{user_id}/delete   delete user
    GET  /enterprise/roles                    list custom & built-in roles
    POST /enterprise/roles                    create or update custom role
    POST /enterprise/roles/{role_id}/delete   delete custom role
    GET  /enterprise/sessions                 list active sessions
    POST /enterprise/sessions/{session_id}/revoke  revoke an active session
    GET  /enterprise/sso                      redacted LDAP & SAML configuration
    POST /enterprise/ldap                     save LDAP configuration
    POST /enterprise/ldap/test                test LDAP connection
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
    POST /auth/login                          local or LDAP login (sets fk_session cookie)
    POST /auth/logout                         clear fk_session cookie and revoke session
    GET  /auth/me                             current authenticated session user
    GET  /auth/client-login                   PKCE interactive login for Android / PC-Sync
    GET  /auth/saml/metadata.xml              SP SAML metadata
    GET  /auth/saml/login                     initiate SAML SSO redirect
    POST /auth/saml/acs                       SAML Assertion Consumer Service
    POST /auth/saml/logout                    SAML logout
"""
from __future__ import annotations

import base64
import logging
import re
import secrets
import threading
import time
from urllib.parse import parse_qs, urlencode, urlparse

import anyio
import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .. import alerts_api, config, demo, event_sink, events, http_body, modules, pairing, redact
from ..enterprise import certs, ldap_auth, policy, rbac, saml_auth, sessions, users

log = logging.getLogger(__name__)

SESSION_COOKIE = sessions.SESSION_COOKIE
_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_ACCESS_LEVELS = frozenset({"NA", "RO", "RW"})
_VALID_PROVIDERS = frozenset({"local", "ldap"})
_MAX_PEM_BYTES = 256 * 1024
_MAX_SAML_BYTES = 512 * 1024

_SAML_PKCE_LOCK = threading.Lock()
_SAML_PKCE_STATE: dict[str, tuple[str, str, str, str, float]] = {}
_MFA_ENROLL_LOCK = threading.Lock()
_MFA_ENROLL_PENDING: dict[str, tuple[str, float]] = {}
_OIDC_STATE_LOCK = threading.Lock()
_OIDC_STATE: dict[str, tuple[str, str, str, str, str, str, float]] = {}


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


def _clear_session_cookie(resp: Response) -> None:
    resp.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=True, samesite="lax")


def _safe_redirect_uri(uri: str | None) -> bool:
    """Allow only `spoolwarden://` and `http://127.0.0.1:<port>/...` or `http://localhost:<port>/...`."""
    if not isinstance(uri, str) or not uri.strip():
        return False
    cleaned = uri.strip()
    if any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned):
        return False
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme == "spoolwarden":
        return True
    if scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        try:
            port = parsed.port
        except ValueError:
            return False
        return port is not None and 1 <= port <= 65535
    return False


def _safe_relay_state(relay_state: object) -> str:
    """Validate SAML RelayState as a strict same-origin relative path."""
    if isinstance(relay_state, str):
        rs = relay_state.strip()
        if rs.startswith("/") and not rs.startswith("//") and not rs.startswith("/\\"):
            return rs
    return "/setup"


def _store_saml_pkce(req_id: str, redirect_uri: str, code_challenge: str, state: str, client_type: str) -> None:
    now = time.time()
    exp = now + saml_auth.REQUEST_TTL_S
    with _SAML_PKCE_LOCK:
        expired = [k for k, v in _SAML_PKCE_STATE.items() if v[4] <= now]
        for k in expired:
            del _SAML_PKCE_STATE[k]
        _SAML_PKCE_STATE[req_id] = (redirect_uri, code_challenge, state, client_type, exp)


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


def _extract_in_response_to(saml_response_b64: str) -> str:
    try:
        raw_xml = base64.b64decode(saml_response_b64, validate=True)
        root = DET.fromstring(raw_xml)
    except (ValueError, DefusedXmlException):
        return ""
    val = root.attrib.get("InResponseTo", "").strip()
    if val:
        return val
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1] if "}" in elem.tag else elem.tag
        if tag == "SubjectConfirmationData":
            sub_val = elem.attrib.get("InResponseTo", "").strip()
            if sub_val:
                return sub_val
    return ""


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


def _external_user_login(source: str, ext: dict, cfg: dict) -> dict:
    from ..setup_page import Refused
    if cfg.get("jit_provision", True):
        return users.upsert_external_user(
            source,
            ext["external_id"],
            ext["username"],
            ext["role"],
            display_name=ext.get("display_name", ""),
            email=ext.get("email", ""),
        )
    existing = users.get_by_username(ext["username"])
    if existing is None or not existing.get("active", True) or existing.get("source") != source:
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
        pol = await anyio.to_thread.run_sync(policy.load_policy)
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
        sections_arg = {k: body[k] for k in ("sessions", "password", "ldap", "saml") if k in body and body[k] is not None}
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
        req: dict = {"op": "enterprise_policy_set", "code": body.get("code", "")}
        if toggles is not None:
            req["toggles"] = toggles
        if pol_arg is not None:
            req["policy"] = pol_arg
        req.update(sections_arg)
        r = await page._helper(req)
        saved_pol = r.get("policy") or {}
        _emit("enterprise.policy_changed", {"type": "hub", "id": "enterprise"},
              {"setting": "policy", "state": "updated"})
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
        email = _str_field(body, "email", max_len=256)
        active = _bool_field(body, "active")
        if active is None:
            active = _bool_field(body, "enabled")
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
        _emit("enterprise.user_changed", {"type": "hub", "id": uid}, {"target": uid, "action": "password_changed", "role": ""})
        page.audit(request, f"enterprise user {uid} password changed")
        return {"ok": True}

    async def users_delete(request, body):
        demo.stop()
        uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
        await _check_target_user_subset(request, uid)
        await page._helper({
            "op": "enterprise_user_op",
            "action": "delete",
            "code": body.get("code", ""),
            "user_id": uid,
        })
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
        caller = getattr(request.state, "enterprise_user", None)
        if caller is not None:
            cand_perms = _effective_candidate_perms(sections, functions)
            if not await anyio.to_thread.run_sync(rbac.is_subset_of, cand_perms, caller.get("role", "")):
                raise Refused(403, "cannot grant permissions exceeding your own role")
        existing = await anyio.to_thread.run_sync(rbac.get_role, role_id)
        action = "update" if existing is not None and not existing.get("builtin") else "create"
        r = await page._helper({
            "op": "enterprise_role_op",
            "action": action,
            "code": body.get("code", ""),
            "id": role_id,
            "name": name,
            "sections": sections,
            "functions": functions or {},
        })
        _emit("enterprise.role_changed", {"type": "hub", "id": role_id}, {"role": role_id, "action": action})
        page.audit(request, f"enterprise role {name} saved")
        return {"ok": True, "role": r.get("role")}

    async def roles_delete(request, body):
        demo.stop()
        rid = _valid_id(request.path_params.get("role_id", ""), "role_id")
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
        r = await page._helper({
            "op": "enterprise_mfa_reset",
            "code": body.get("code", ""),
            "user_id": uid,
        })
        _emit("enterprise.user_changed", {"type": "hub", "id": uid}, {"target": uid, "action": "mfa_reset", "role": ""})
        page.audit(request, f"enterprise user {uid} MFA reset")
        return {"ok": True, "user": r.get("user")}

    # ---------- SSO (LDAP & SAML) ----------
    async def sso_get(request, body):
        return await anyio.to_thread.run_sync(_redacted_sso)

    async def ldap_save(request, body):
        demo.stop()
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
        if enabled is True and not url:
            raise Refused(400, "url is required when LDAP is enabled", field="url")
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
        if ldap_patch or enabled is not None:
            await page._helper(req)
        if bind_password is not None:
            secret_req: dict = {"op": "enterprise_secret_set", "code": body.get("code", ""), "name": "ldap_bind_pw"}
            if bind_password == "":
                secret_req["delete"] = True
            else:
                secret_req["value"] = bind_password
            await page._helper(secret_req)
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

        def _run_test():
            pol = policy.load_policy()
            cfg = dict(pol.get("ldap") or {})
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
        except ldap_auth.LdapError as e:
            raise Refused(400, str(e)) from e
        return {"ok": True, "reachable": True, "details": details}

    async def saml_save(request, body):
        demo.stop()
        enabled = _bool_field(body, "enabled")
        sp_base_url = _str_field(body, "sp_base_url", max_len=512) or _str_field(body, "entity_id", max_len=512)
        idp_entity_id = _str_field(body, "idp_entity_id", max_len=512)
        idp_sso_url = _str_field(body, "idp_sso_url", max_len=512)
        idp_slo_url = _str_field(body, "idp_slo_url", max_len=512)
        idp_cert_pem = _str_field(body, "idp_cert_pem", max_len=_MAX_PEM_BYTES) or _str_field(body, "idp_cert", max_len=_MAX_PEM_BYTES)
        role_attr = _str_field(body, "role_attr", max_len=128)
        default_role = _str_field(body, "default_role", max_len=64)
        jit_provision = _bool_field(body, "jit_provision")
        group_map = body.get("group_map")
        if group_map is not None and (
            not isinstance(group_map, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in group_map.items())
        ):
            raise Refused(400, "group_map must map group names to role ids", field="group_map")
        if enabled is True and not idp_sso_url:
            raise Refused(400, "idp_sso_url is required when SAML is enabled", field="idp_sso_url")
        saml_patch: dict = {}
        for k, v in (
            ("sp_base_url", sp_base_url), ("idp_entity_id", idp_entity_id),
            ("idp_sso_url", idp_sso_url), ("idp_slo_url", idp_slo_url),
            ("idp_cert_pem", idp_cert_pem), ("role_attr", role_attr),
            ("default_role", default_role), ("jit_provision", jit_provision),
            ("group_map", group_map),
        ):
            if v is not None:
                saml_patch[k] = v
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
        await anyio.to_thread.run_sync(saml_auth.ensure_sp_keypair)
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
        remove = _bool_field(body, "remove") is True
        ca_pem = _str_field(body, "ca_pem", max_len=_MAX_PEM_BYTES) or _str_field(body, "ca", max_len=_MAX_PEM_BYTES)
        if not remove and not ca_pem:
            raise Refused(400, "ca_pem is required", field="ca_pem")
        await page._helper({
            "op": "cert_ca_bundle",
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
        return {"ok": True, "ca_installed": not remove}

    # ---------- activity ----------
    async def activity(request, body):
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
            lambda: alerts_api.events_answer(**window, kinds=kinds, activity=True, actor=actor)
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
        return {
            "enabled": bool(toggles.get("siem_forwarding", False)),
            "siem": siem_cfg,
            "webhook_secret_set": webhook_secret_set,
        }
    async def siem_save(request, body):
        demo.stop()
        enabled = _bool_field(body, "enabled")
        syslog_host = _str_field(body, "syslog_host", max_len=256)
        syslog_port = _int_field(body.get("syslog_port"), "syslog_port", minimum=1)
        syslog_tls = _bool_field(body, "syslog_tls")
        webhook_url = _str_field(body, "webhook_url", max_len=512)
        webhook_secret = _str_field(body, "webhook_secret", max_len=512)
        fmt = _str_field(body, "format", max_len=32)
        retention_days = _int_field(body.get("retention_days"), "retention_days", minimum=1)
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
        if siem_patch or enabled is not None:
            await page._helper(req)
        if webhook_secret is not None:
            s_req: dict = {"op": "enterprise_secret_set", "code": body.get("code", ""), "name": "siem_webhook_secret"}
            if webhook_secret == "":
                s_req["delete"] = True
            else:
                s_req["value"] = webhook_secret
            await page._helper(s_req)
        _emit("enterprise.policy_changed", {"type": "hub", "id": "siem"}, {"setting": "siem", "state": "saved"})
        page.audit(request, "enterprise SIEM configuration saved")
        return {"ok": True}

    async def siem_test(request, body):
        demo.stop()
        from ..enterprise import siem
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        cfg = dict(pol.get("siem") or {})
        for k in ("syslog_host", "webhook_url", "format"):
            v = _str_field(body, k, max_len=512)
            if v is not None:
                cfg[k] = v
        if "syslog_port" in body and body["syslog_port"] is not None:
            cfg["syslog_port"] = _int_field(body.get("syslog_port"), "syslog_port", minimum=1)
        if "syslog_tls" in body and body["syslog_tls"] is not None:
            cfg["syslog_tls"] = _bool_field(body, "syslog_tls")
        try:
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
        req: dict = {
            "op": "enterprise_service_account_op",
            "action": "create",
            "code": body.get("code", ""),
            "name": name,
            "role": role,
            "created_by": caller.get("username", "") if caller else "",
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
        enabled = _bool_field(body, "enabled")
        issuer_url = _str_field(body, "issuer_url", max_len=512)
        client_id = _str_field(body, "client_id", max_len=256)
        client_secret = _str_field(body, "client_secret", max_len=512)
        redirect_uri = _str_field(body, "redirect_uri", max_len=512)
        scopes = _str_field(body, "scopes", max_len=256)
        groups_claim = _str_field(body, "groups_claim", max_len=128)
        default_role = _str_field(body, "default_role", max_len=64)
        jit_provision = _bool_field(body, "jit_provision")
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
        if acme_patch or enabled is not None:
            await page._helper(req)
        page.audit(request, "enterprise ACME configuration saved")
        return {"ok": True}

    async def acme_renew(request, body):
        demo.stop()
        r = await page._helper({"op": "cert_acme_renew", "code": body.get("code", "")})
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
        trusted_proxies = body.get("trusted_proxies")
        admin_allowlist = body.get("admin_allowlist")
        for fname, val in (("trusted_proxies", trusted_proxies), ("admin_allowlist", admin_allowlist)):
            if val is not None and (not isinstance(val, list) or not all(isinstance(x, str) for x in val)):
                raise Refused(400, f"{fname} must be a list of IP/CIDR strings", field=fname)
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
            if request.url.path.endswith("/auth/login"):
                pol = await anyio.to_thread.run_sync(policy.load_policy)
                allowlist = (pol.get("network") or {}).get("admin_allowlist") or []
                if allowlist and not page._admin_ip_allowed(request, allowlist):
                    return JSONResponse({"error": "admin_ip_denied"}, 403)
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

    async def login_page(request: Request):
        body = (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Sign in</title></head>"
            "<body><main><h1>Sign in</h1>"
            "<p><a href='/setup#login'>Continue to Setup Console sign in</a></p>"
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
        if provider == "local":
            try:
                r = await page._helper({
                    "op": "enterprise_auth_local",
                    "username": username,
                    "password": password,
                })
            except Refused as e:
                if e.status in (401, 403):
                    _emit(
                        "auth.login_failed",
                        {"type": "hub", "id": username},
                        {"username": username, "method": provider, "ip": page._client_key(request), "reason": "bad_credentials"},
                    )
                raise
            user = r.get("user")
            if not isinstance(user, dict):
                raise Refused(401, "invalid username or password")
        else:
            if not pol.get("toggles", {}).get("ldap_sso"):
                raise Refused(403, "LDAP authentication is disabled")
            bind_pw = await anyio.to_thread.run_sync(users.get_secret, "ldap_bind_pw") or ""
            ca_pem = await anyio.to_thread.run_sync(users.get_secret, "ca_bundle") or ""
            try:
                ext = await anyio.to_thread.run_sync(
                    lambda: ldap_auth.authenticate_ldap(username, password, pol["ldap"], bind_pw=bind_pw, ca_pem=ca_pem)
                )
            except ldap_auth.LdapError as e:
                _emit(
                    "auth.login_failed",
                    {"type": "hub", "id": username},
                    {"username": username, "method": provider, "ip": page._client_key(request), "reason": "ldap_error"},
                )
                raise Refused(401, str(e)) from e
            try:
                user = await anyio.to_thread.run_sync(lambda: _external_user_login("ldap", ext, pol["ldap"]))
            except (users.UserError, users.AuthError) as e:
                raise Refused(401, str(e)) from e

        toggles = pol.get("toggles") or {}
        mfa_enrolled = bool(user.get("mfa_enabled"))
        mfa_required = (
            bool(toggles.get("mfa_enabled"))
            or mfa_enrolled
            or (bool(toggles.get("mfa_require_admins")) and user.get("role") == "administrator")
            or (bool(toggles.get("mfa_require_all_local")) and provider == "local")
        )
        if mfa_required and mfa_enrolled:
            mfa_token = await anyio.to_thread.run_sync(lambda: sessions.create_mfa_challenge(user, provider))
            return JSONResponse(
                {"ok": True, "mfa_required": True, "mfa_token": mfa_token},
                headers={"Cache-Control": "no-store"},
            )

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
            )
        )
        _emit(
            "auth.login",
            {"type": "hub", "id": username},
            {"method": provider, "ip": page._client_key(request), "surface": "setup"},
        )
        page.audit(request, f"user {username} signed in")
        payload: dict = {"ok": True, "user": user}
        if mfa_required and not mfa_enrolled:
            payload["mfa_enroll_required"] = True
        if must_change:
            payload["must_change_password"] = True
        resp = JSONResponse(payload, headers={"Cache-Control": "no-store"})
        _set_session_cookie(resp, raw_token, int(sess.get("idle_s") or 28800))
        return resp

    async def logout_post(request: Request):
        token = request.cookies.get(SESSION_COOKIE)
        if not demo.is_on() and isinstance(token, str) and token:
            sess = await anyio.to_thread.run_sync(lambda: sessions.validate_session(token, touch=False))
            if sess:
                await anyio.to_thread.run_sync(sessions.revoke_session, sess["id"])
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
        return JSONResponse(
            {
                "authenticated": True,
                "user": {
                    "id": sess["user_id"],
                    "username": sess["username"],
                    "role": sess["role"],
                },
            },
            headers={"Cache-Control": "no-store"},
        )

    async def client_login(request: Request):
        demo.stop()
        q = request.query_params
        redirect_uri = q.get("redirect_uri")
        code_challenge = q.get("code_challenge")
        state = q.get("state") or ""
        client_type = (q.get("client_type") or "client").strip()
        if not _safe_redirect_uri(redirect_uri):
            raise Refused(400, "invalid redirect_uri", field="redirect_uri")
        if not isinstance(code_challenge, str) or not code_challenge.strip():
            raise Refused(400, "code_challenge is required", field="code_challenge")
        token = request.cookies.get(SESSION_COOKIE)
        sess = await anyio.to_thread.run_sync(sessions.validate_session, token) if isinstance(token, str) and token else None
        if not sess:
            next_qs = urlencode({k: v for k, v in q.items() if isinstance(v, str)})
            return RedirectResponse(f"/auth/login?{next_qs}" if next_qs else "/auth/login", status_code=302)
        if sess.get("must_change_password"):
            raise Refused(403, "password_change_required")
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        toggles = pol.get("toggles") or {}
        pub_user = await anyio.to_thread.run_sync(users.get_user, sess["user_id"])
        if pub_user and not pub_user.get("mfa_enabled"):
            need_mfa = (
                bool(toggles.get("mfa_enabled"))
                or (bool(toggles.get("mfa_require_admins")) and pub_user.get("role") == "administrator")
                or (bool(toggles.get("mfa_require_all_local")) and pub_user.get("source", "local") == "local")
            )
            if need_mfa:
                raise Refused(403, "mfa_enroll_required")
        try:
            code = await anyio.to_thread.run_sync(
                lambda: sessions.create_pkce_code(
                    {"id": sess["user_id"], "username": sess["username"], "role": sess["role"]},
                    client_type,
                    code_challenge.strip(),
                    redirect_uri.strip(),
                )
            )
        except sessions.SessionError as e:
            raise Refused(400, str(e)) from e
        sep = "&" if "?" in redirect_uri else "?"
        params = urlencode({"code": code, **({"state": state} if state else {})})
        return RedirectResponse(f"{redirect_uri.strip()}{sep}{params}", status_code=302)

    async def saml_metadata(request: Request):
        demo.stop()
        try:
            pol = await anyio.to_thread.run_sync(policy.load_policy)
            sp_cert, _ = await anyio.to_thread.run_sync(saml_auth.ensure_sp_keypair)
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
        if redirect_uri is not None or code_challenge is not None:
            if not _safe_redirect_uri(redirect_uri):
                raise Refused(400, "invalid redirect_uri", field="redirect_uri")
            if not isinstance(code_challenge, str) or not code_challenge.strip():
                raise Refused(400, "code_challenge is required", field="code_challenge")
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        if not (pol.get("toggles") or {}).get("saml_sso"):
            raise Refused(403, "SAML SSO is disabled")
        try:
            url, req_id = await anyio.to_thread.run_sync(saml_auth.build_authn_request, pol["saml"])
        except saml_auth.SamlError as e:
            raise Refused(400, str(e)) from e
        if redirect_uri and code_challenge:
            _store_saml_pkce(req_id, redirect_uri.strip(), code_challenge.strip(), state, client_type)
        next_path = (q.get("next") or "")[:256]
        if next_path:
            relay_state = _safe_relay_state(next_path)
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{urlencode({'RelayState': relay_state})}"
        return RedirectResponse(url, status_code=302)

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
        try:
            ext = await anyio.to_thread.run_sync(
                saml_auth.process_acs_response, saml_response.strip(), pol["saml"]
            )
        except saml_auth.SamlError as e:
            raise Refused(401, str(e)) from e

        in_response_to = _extract_in_response_to(saml_response.strip())
        pkce_entry = _pop_saml_pkce(in_response_to)

        try:
            user = await anyio.to_thread.run_sync(lambda: _external_user_login("saml", ext, pol["saml"]))
        except (users.UserError, users.AuthError) as e:
            raise Refused(401, str(e)) from e

        username = str(user.get("username") or "saml")
        _emit("auth.login", {"type": "hub", "id": username}, {"method": "saml", "ip": page._client_key(request), "surface": "setup"})
        page.audit(request, f"user {username} signed in via SAML")

        if pkce_entry is not None:
            redirect_uri, code_challenge, state, client_type = pkce_entry
            try:
                pkce_code = await anyio.to_thread.run_sync(
                    lambda: sessions.create_pkce_code(user, client_type, code_challenge, redirect_uri)
                )
            except sessions.SessionError as e:
                raise Refused(400, str(e)) from e
            sep = "&" if "?" in redirect_uri else "?"
            params = urlencode({"code": pkce_code, **({"state": state} if state else {})})
            return RedirectResponse(f"{redirect_uri}{sep}{params}", status_code=302)

        raw_token, sess = await anyio.to_thread.run_sync(
            lambda: sessions.create_session(
                user,
                kind="browser",
                auth_method="saml",
                client_ip=page._client_key(request),
                user_agent=request.headers.get("user-agent", ""),
                saml_name_id=str(ext.get("external_id") or ""),
                saml_session_index=str(ext.get("session_index") or ""),
            )
        )
        target = _safe_relay_state(relay_state)
        resp = RedirectResponse(target, status_code=302)
        _set_session_cookie(resp, raw_token, int(sess.get("idle_s") or 28800))
        return resp

    async def saml_logout(request: Request):
        demo.stop()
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
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        current_pw = _str_field(body, "current_password", required=True, max_len=256)
        new_pw = _str_field(body, "new_password", required=True, max_len=256)
        await page._helper({
            "op": "enterprise_change_password",
            "user_id": sess["user_id"],
            "current_password": current_pw,
            "new_password": new_pw,
            "keep_session_id": sess["id"],
        })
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
        from ..enterprise import mfa
        info = await anyio.to_thread.run_sync(mfa.begin_enrollment, sess["user_id"], sess["username"])
        secret = info["secret"]
        now = time.time()
        with _MFA_ENROLL_LOCK:
            expired = [k for k, v in _MFA_ENROLL_PENDING.items() if v[1] <= now]
            for k in expired:
                del _MFA_ENROLL_PENDING[k]
            _MFA_ENROLL_PENDING[sess["user_id"]] = (secret, now + 600)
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
        token = request.cookies.get(SESSION_COOKIE)
        sess = await anyio.to_thread.run_sync(sessions.validate_session, token) if isinstance(token, str) and token else None
        if not sess:
            raise Refused(401, "authentication required")
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        code = _str_field(body, "code", required=True, max_len=32)
        secret = _str_field(body, "secret", max_len=128)
        if not secret:
            with _MFA_ENROLL_LOCK:
                entry = _MFA_ENROLL_PENDING.get(sess["user_id"])
                if entry and entry[1] > time.time():
                    secret = entry[0]
        if not secret:
            raise Refused(400, "no pending MFA enrollment; call /auth/mfa/enroll first")
        from ..enterprise import mfa, secrets_store
        ok, step = await anyio.to_thread.run_sync(lambda: mfa.verify_totp(secret, code, last_step=0))
        if not ok:
            raise Refused(400, "invalid TOTP verification code", field="code")
        recovery_codes, recovery_hashes = await anyio.to_thread.run_sync(mfa.generate_recovery_codes)
        secret_enc = await anyio.to_thread.run_sync(secrets_store.encrypt_secret, f"mfa:{sess['user_id']}", secret)
        await anyio.to_thread.run_sync(
            users.set_user_mfa, sess["user_id"], True, secret_enc, recovery_hashes, step
        )
        with _MFA_ENROLL_LOCK:
            _MFA_ENROLL_PENDING.pop(sess["user_id"], None)
        _emit("auth.mfa_enrolled", {"type": "hub", "id": sess["username"]}, {"username": sess["username"], "method": "totp"})
        page.audit(request, f"user {sess['username']} enrolled in MFA")
        return JSONResponse({"ok": True, "recovery_codes": recovery_codes}, headers={"Cache-Control": "no-store"})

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
        challenge = await anyio.to_thread.run_sync(sessions.consume_mfa_challenge, mfa_token)
        if challenge is None:
            _emit(
                "auth.mfa_failed",
                {"type": "hub", "id": "mfa"},
                {"username": "", "method": "totp", "ip": page._client_key(request), "reason": "invalid_token"},
            )
            raise Refused(401, "invalid or expired MFA challenge")

        internal_user = await anyio.to_thread.run_sync(users.get_user_internal, challenge["user_id"])
        if internal_user is None or not internal_user.get("mfa_enabled"):
            raise Refused(401, "MFA is not enabled for this user")

        from ..enterprise import mfa, secrets_store
        verified = False
        method_used = "totp"
        raw_hashes = internal_user.get("mfa_recovery_hashes", "")
        stored_hashes = (
            [h for h in raw_hashes.split(",") if h]
            if isinstance(raw_hashes, str)
            else list(raw_hashes or [])
        )
        last_step = int(internal_user.get("mfa_last_step") or 0)
        if code:
            try:
                secret = await anyio.to_thread.run_sync(
                    secrets_store.decrypt_secret, f"mfa:{internal_user['id']}", internal_user.get("mfa_secret_enc", "")
                )
            except secrets_store.SecretsError as e:
                raise Refused(400, str(e)) from e
            ok, new_step = await anyio.to_thread.run_sync(
                lambda: mfa.verify_totp(secret, code, last_step=last_step)
            )
            if ok:
                verified = True
                await anyio.to_thread.run_sync(
                    users.set_user_mfa,
                    internal_user["id"],
                    True,
                    internal_user.get("mfa_secret_enc", ""),
                    stored_hashes,
                    new_step,
                )
        elif recovery_code:
            method_used = "recovery"
            ok, remaining_hashes = await anyio.to_thread.run_sync(
                mfa.verify_and_consume_recovery_code, recovery_code, stored_hashes
            )
            if ok:
                verified = True
                await anyio.to_thread.run_sync(
                    users.set_user_mfa,
                    internal_user["id"],
                    True,
                    internal_user.get("mfa_secret_enc", ""),
                    remaining_hashes,
                    last_step,
                )

        if not verified:
            _emit(
                "auth.mfa_failed",
                {"type": "hub", "id": challenge["username"]},
                {"username": challenge["username"], "method": method_used, "ip": page._client_key(request), "reason": "bad_code"},
            )
            raise Refused(401, "invalid MFA code")

        pub_user = await anyio.to_thread.run_sync(users.get_user, internal_user["id"]) or {
            "id": challenge["user_id"],
            "username": challenge["username"],
            "role": challenge["role"],
        }
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        max_age_days = int((pol.get("password") or {}).get("max_age_days") or 0)
        expired = await anyio.to_thread.run_sync(lambda: users.is_password_expired(pub_user, max_age_days))
        must_change = bool(pub_user.get("must_change_password")) or expired

        raw_token, sess = await anyio.to_thread.run_sync(
            lambda: sessions.create_session(
                pub_user,
                kind="browser",
                auth_method=challenge.get("auth_method") or "local",
                client_ip=page._client_key(request),
                user_agent=request.headers.get("user-agent", ""),
                must_change_password=must_change,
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
        return resp

    async def mfa_disable_post(request: Request):
        demo.stop()
        token = request.cookies.get(SESSION_COOKIE)
        sess = await anyio.to_thread.run_sync(sessions.validate_session, token) if isinstance(token, str) and token else None
        if not sess:
            raise Refused(401, "authentication required")
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None
        code = _str_field(body, "code", max_len=64)
        password = _str_field(body, "password", max_len=256)
        if not code and not password:
            raise Refused(400, "code or password is required", field="code")
        if code:
            from ..enterprise import mfa
            ok = await anyio.to_thread.run_sync(mfa.verify_user_mfa, sess["user_id"], code)
            if not ok:
                raise Refused(401, "invalid MFA code", field="code")
        else:
            pub_user = await anyio.to_thread.run_sync(users.get_user, sess["user_id"])
            if pub_user and pub_user.get("source", "local") != "local":
                raise Refused(400, "MFA code is required for external accounts", field="code")
            if not await anyio.to_thread.run_sync(users.verify_local_password, sess["user_id"], password):
                raise Refused(401, "password is incorrect", field="password")
        await anyio.to_thread.run_sync(users.set_user_mfa, sess["user_id"], False, "", [], 0)
        _emit("enterprise.user_changed", {"type": "hub", "id": sess["username"]}, {"target": sess["username"], "action": "mfa_disabled", "role": sess.get("role", "")})
        page.audit(request, f"user {sess['username']} disabled MFA")
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    async def oidc_login(request: Request):
        demo.stop()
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
        if redirect_uri or code_challenge:
            if not _safe_redirect_uri(redirect_uri):
                raise Refused(400, "invalid redirect_uri", field="redirect_uri")
            if not isinstance(code_challenge, str) or not code_challenge.strip():
                raise Refused(400, "code_challenge is required", field="code_challenge")
        oidc_cfg = pol.get("oidc") or {}
        oidc_redirect = str(oidc_cfg.get("redirect_uri") or "").strip() or (
            f"{request.url.scheme}://{request.url.netloc}/auth/oidc/callback"
        )
        ca_pem = await anyio.to_thread.run_sync(users.get_secret, "ca_bundle") or ""
        try:
            url, meta = await anyio.to_thread.run_sync(
                lambda: oidc_auth.build_auth_url(oidc_cfg, oidc_redirect, ca_pem=ca_pem)
            )
        except Exception as e:  # noqa: BLE001
            raise Refused(400, str(e)) from e
        oidc_state = meta["state"]
        now = time.time()
        with _OIDC_STATE_LOCK:
            expired = [k for k, v in _OIDC_STATE.items() if v[6] <= now]
            for k in expired:
                del _OIDC_STATE[k]
            _OIDC_STATE[oidc_state] = (next_path, redirect_uri, code_challenge, pkce_state, client_type, oidc_redirect, now + 600)
        return RedirectResponse(url, status_code=302)

    async def oidc_callback(request: Request):
        demo.stop()
        q = request.query_params
        code = q.get("code") or ""
        oidc_state = q.get("state") or ""
        if not code or not oidc_state:
            raise Refused(400, "code and state are required")
        now = time.time()
        with _OIDC_STATE_LOCK:
            entry = _OIDC_STATE.pop(oidc_state, None)
        if entry is None or entry[6] <= now:
            raise Refused(400, "invalid or expired OIDC state")
        next_path, redirect_uri, code_challenge, pkce_state, client_type, oidc_redirect, _ = entry
        pol = await anyio.to_thread.run_sync(policy.load_policy)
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
            raise Refused(401, str(e)) from e
        try:
            user = await anyio.to_thread.run_sync(lambda: _external_user_login("oidc", ext, oidc_cfg))
        except (users.UserError, users.AuthError) as e:
            raise Refused(401, str(e)) from e
        username = str(user.get("username") or "oidc")
        _emit("auth.login", {"type": "hub", "id": username}, {"method": "oidc", "ip": page._client_key(request), "surface": "setup"})
        page.audit(request, f"user {username} signed in via OIDC")
        if redirect_uri and code_challenge:
            pkce_code = await anyio.to_thread.run_sync(
                lambda: sessions.create_pkce_code(user, client_type, code_challenge, redirect_uri)
            )
            sep = "&" if "?" in redirect_uri else "?"
            params = urlencode({"code": pkce_code, **({"state": pkce_state} if pkce_state else {})})
            return RedirectResponse(f"{redirect_uri}{sep}{params}", status_code=302)
        raw_token, sess = await anyio.to_thread.run_sync(
            lambda: sessions.create_session(
                user,
                kind="browser",
                auth_method="oidc",
                client_ip=page._client_key(request),
                user_agent=request.headers.get("user-agent", ""),
            )
        )
        resp = RedirectResponse(next_path, status_code=302)
        _set_session_cookie(resp, raw_token, int(sess.get("idle_s") or 28800))
        return resp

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
        ("/auth/oidc/login", guard_auth(oidc_login), "GET"),
        ("/auth/oidc/callback", guard_auth(oidc_callback), "GET"),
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

    async def _scim_gate(request: Request):
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        if not (pol.get("toggles") or {}).get("scim_enabled"):
            return JSONResponse({"detail": "SCIM is disabled"}, 404)
        from ..enterprise import scim
        auth = request.headers.get("authorization", "")
        if not await anyio.to_thread.run_sync(scim.authenticate_scim, auth):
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
                res = await anyio.to_thread.run_sync(lambda: scim.list_users_response(start_index=start, count=count))
                return JSONResponse(res, status_code=200)
            try:
                body = await http_body.read_json_object(request, MAX_BODY, allow_empty=False)
            except http_body.BodyTooLarge:
                return JSONResponse({"detail": http_body.too_large_text()}, 413)
            except http_body.BadBody as e:
                return JSONResponse({"detail": str(e)}, 400)
            try:
                created = await anyio.to_thread.run_sync(scim.create_user_from_scim, body)
            except (scim.ScimError, users.UserError) as e:
                return JSONResponse({"detail": str(e)}, 400)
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
                try:
                    deleted = await anyio.to_thread.run_sync(scim.delete_user_from_scim, uid)
                except (scim.ScimError, users.UserError) as e:
                    return JSONResponse({"detail": str(e)}, 400)
                if not deleted:
                    return JSONResponse({"detail": "Not found"}, 404)
                return Response(status_code=204)
            try:
                body = await http_body.read_json_object(request, MAX_BODY, allow_empty=False)
            except http_body.BodyTooLarge:
                return JSONResponse({"detail": http_body.too_large_text()}, 413)
            except http_body.BadBody as e:
                return JSONResponse({"detail": str(e)}, 400)
            try:
                updated = await anyio.to_thread.run_sync(scim.patch_user_from_scim, uid, body)
            except (scim.ScimError, users.UserError) as e:
                return JSONResponse({"detail": str(e)}, 400)
            if updated is None:
                return JSONResponse({"detail": "Not found"}, 404)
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
