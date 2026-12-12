"""OIDC, SAML, LDAP, and SCIM configuration & SSO auth routes for Setup Console Enterprise."""
from __future__ import annotations

import copy
import logging
import secrets
from urllib.parse import parse_qs

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from ... import demo, http_body
from ...enterprise import ldap_auth, policy, rbac, saml_auth, sessions, users
from .context import (
    EnterpriseRouteCtx,
    _MAX_PEM_BYTES,
    _MAX_SAML_BYTES,
    _SSO_NONCE_COOKIE,
    _SSO_UI_META,
    _sso_nonce,
    _bool_field,
    _clear_session_cookie,
    _drop_consents,
    _pop_sso_ui_meta,
    _redacted_sso,
    _safe_redirect_uri,
    _store_sso_ui_meta,
    _str_field,
)

log = logging.getLogger(__name__)


def _oidc_refused(status: int, message: str, err: Exception):
    """A fixed reply with a reference for anonymous OIDC callers; the IdP's or the policy's detail goes to the log."""
    from ...setup_page import Refused
    ref = secrets.token_hex(6)
    log.warning("OIDC sign-in refused (ref %s): %s", ref, err)
    return Refused(status, message, ref=ref)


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


def _checked_group_rules(body: dict) -> None:
    """A group_rules value that is present must be a list of {group, role} string pairs: anything else is a typed 400
    on `group_rules` (an omitted key keeps the stored rules, an explicit [] clears them)."""
    from ...setup_page import Refused
    rules = body.get("group_rules")
    if rules is None:
        return
    if not isinstance(rules, list) or not all(
        isinstance(r, dict) and isinstance(r.get("group"), str) and isinstance(r.get("role"), str) for r in rules
    ):
        raise Refused(400, "group_rules must be a list of {group, role} string pairs", field="group_rules")


async def _check_sso_roles_subset(request: Request, default_role: str | None, group_map: dict | None, group_rules) -> None:
    from ...setup_page import Refused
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


async def sso_get(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    if demo.is_on():
        return _redacted_sso(copy.deepcopy(policy.DEFAULTS), scim_token_set=None, include_secrets=False)
    # one boolean, asked without the code: no lockout count and no code_used event per page load
    from ...enterprise.auth import helper_client
    from ...enterprise.store import break_glass
    from ...setup_page import _is_store_unavailable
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


async def ldap_save(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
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
    _checked_group_rules(body)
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
        await ctx.page._helper({**secret_req, "delete": True})
    if bind_password and (ldap_patch or enabled is not None):
        # the helper checks the re-target rule itself and stores the fresh password with the change (F-071)
        req["ldap_bind_password"] = bind_password
    if ldap_patch or enabled is not None:
        await ctx.page._helper(req)
    if bind_password and not req.get("ldap_bind_password"):
        await ctx.page._helper({**secret_req, "value": bind_password})
    ctx.emit("enterprise.sso_changed", {"type": "hub", "id": "ldap"}, {"provider": "ldap", "action": "saved"})
    ctx.page.audit(request, "enterprise LDAP configuration saved")
    return {"ok": True}


async def ldap_test(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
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
        ctx.emit("enterprise.sso_changed", {"type": "hub", "id": "ldap"}, {"provider": "ldap", "action": "test_failed"})
        ctx.page.audit(request, "enterprise LDAP connection test failed")
        if isinstance(e, Refused):
            raise
        raise Refused(400, str(e)) from e
    ctx.emit("enterprise.sso_changed", {"type": "hub", "id": "ldap"}, {"provider": "ldap", "action": "tested"})
    ctx.page.audit(request, "enterprise LDAP connection tested")
    return {"ok": True, "reachable": True, "details": details}


async def ldap_claim(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    """The page's form of `spoolwarden enterprise ldap-claim OLD_HOST`: the directory once reached as `from_host`
    is the one configured now, so its accounts are re-keyed to it (sync and sign-in find them again)."""
    from ...setup_page import Refused
    demo.stop()
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and (caller.get("role") or "").strip().lower() != "administrator":
        raise Refused(403, "Administrator role required")
    from_host = _str_field(body, "from_host", required=True, max_len=512) or ""
    r = await ctx.page._helper({"op": "enterprise_ldap_claim", "code": body.get("code", ""), "old_host": from_host})
    claimed_ids = [str(uid) for uid in (r.get("claimed_ids") or [])]
    token = sessions.session_token(request.cookies) or ""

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
    ctx.page.audit(request, f"enterprise LDAP accounts of {from_host} claimed for the configured directory")
    return {"ok": True, "claimed": claimed}


async def ldap_sync(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    """The page's form of `spoolwarden enterprise ldap-sync [--confirm]`: one pass now; `confirm` applies the
    removals the share guard stopped."""
    from ...setup_page import Refused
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
    from ...enterprise import scheduler
    pol = await anyio.to_thread.run_sync(policy.load_policy)
    # the directory checks first, outside any transaction; then one short transaction under the request's grant
    # (checked again there: checks that outlast the 60 s grant end in a 401) for the changes they call for
    # the accounts and their changes are the helper's: it takes this request's code or administrator session
    cred = {
        "code": body.get("code", ""),
        "enterprise_session": sessions.session_token(request.cookies) or "",
        "client": ctx.page._client_key(request),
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
    res = await ctx.page.code_tx(
        request,
        lambda tx: scheduler.ldap_sync_apply(
            pol, checked, confirm=confirm, expected_gone=expected_gone, tx=tx, credential=cred
        ),
    )
    ctx.emit("enterprise.sso_changed", {"type": "hub", "id": "ldap"},
             {"provider": "ldap", "action": f"{'sync_confirmed' if confirm else 'sync_run'}:{res['gone']}/{res['checked']}"})
    ctx.page.audit(request, "enterprise LDAP sync " + ("confirmed" if confirm else "run"))
    return {"ok": True, **res}


async def _hub_origin_default(request: Request, section: str, key: str, suffix: str) -> str | None:
    """The Hub's own address (plus `suffix`) for an SSO setting the form does not send and the policy does not hold, so
    a first save from the Hub page leaves a working configuration; None when the setting is already stored."""
    stored = (await anyio.to_thread.run_sync(policy.load_policy)).get(section) or {}
    if str(stored.get(key) or "").strip():
        return None
    return await anyio.to_thread.run_sync(_hub_address, request) + suffix


def _hub_address(request: Request) -> str:
    """The address the browser reached the Hub page at, always https (the save passed the page's origin check, so the
    browser's origin is https://<Host>, also behind a TLS proxy); for a browser on the Hub itself (a loopback host) the
    Hub's own name, which other browsers and the identity provider can reach."""
    import ipaddress
    from urllib.parse import urlsplit

    from ... import config, setup_code

    netloc = str(request.url.netloc or "")
    host = (urlsplit("//" + netloc).hostname or "").lower()
    try:
        loopback = host == "localhost" or host.endswith(".localhost") or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not netloc or loopback:
        return setup_code.base_url(config.load()).rstrip("/")
    return f"https://{netloc}"


async def saml_save(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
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
    _checked_group_rules(body)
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
    if sp_base_url is None:
        sp_base_url = await _hub_origin_default(request, "saml", "sp_base_url", "")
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
        await ctx.page._helper(req)
    ctx.emit("enterprise.sso_changed", {"type": "hub", "id": "saml"}, {"provider": "saml", "action": "saved"})
    ctx.page.audit(request, "enterprise SAML configuration saved")
    return {"ok": True}


async def saml_idp_metadata(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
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
    await ctx.page._helper({
        "op": "enterprise_policy_set",
        "code": body.get("code", ""),
        "saml": parsed,
    })
    ctx.emit("enterprise.sso_changed", {"type": "hub", "id": "saml"}, {"provider": "saml", "action": "idp_metadata_imported"})
    ctx.page.audit(request, "enterprise SAML IdP metadata imported")
    return {"ok": True, "idp_entity_id": parsed.get("idp_entity_id"), "idp_sso_url": parsed.get("idp_sso_url")}


async def saml_sp_key(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and caller.get("role") != "administrator":
        raise Refused(403, "Administrator role required")
    await ctx.page._helper({"op": "enterprise_saml_sp_key", "code": body.get("code", "")})
    ctx.emit("enterprise.sso_changed", {"type": "hub", "id": "saml"}, {"provider": "saml", "action": "sp_key_generated"})
    ctx.page.audit(request, "enterprise SAML SP key generated")
    return {"ok": True, "sp_key_set": True}


async def oidc_save(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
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
    _checked_group_rules(body)
    await _check_sso_roles_subset(request, default_role, group_map, body.get("group_rules"))
    if enabled is True and not issuer_url:
        raise Refused(400, "issuer_url is required when OIDC is enabled", field="issuer_url")
    if redirect_uri is None:
        redirect_uri = await _hub_origin_default(request, "oidc", "redirect_uri", "/auth/oidc/callback")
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
        await ctx.page._helper(req)
    if client_secret is not None:
        s_req: dict = {"op": "enterprise_secret_set", "code": body.get("code", ""), "name": "oidc_client_secret"}
        if client_secret == "":
            s_req["delete"] = True
        else:
            s_req["value"] = client_secret
        await ctx.page._helper(s_req)
    ctx.emit("enterprise.sso_changed", {"type": "hub", "id": "oidc"}, {"provider": "oidc", "action": "saved"})
    ctx.page.audit(request, "enterprise OIDC configuration saved")
    return {"ok": True}


async def scim_save(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and caller.get("role") != "administrator":
        raise Refused(403, "only administrators may configure SCIM")
    enabled = _bool_field(body, "enabled")
    if enabled is not None:
        await ctx.page._helper({
            "op": "enterprise_policy_set",
            "code": body.get("code", ""),
            "toggles": {"scim_enabled": enabled},
        })
    ctx.emit("enterprise.policy_changed", {"type": "hub", "id": "scim"}, {"setting": "scim_enabled", "state": str(bool(enabled))})
    ctx.page.audit(request, "enterprise SCIM configuration saved")
    return {"ok": True}


async def scim_token(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and caller.get("role") != "administrator":
        raise Refused(403, "only administrators may rotate the SCIM token")
    raw_token = f"fkscim_{secrets.token_urlsafe(32)}"
    await ctx.page._helper({
        "op": "enterprise_secret_set",
        "code": body.get("code", ""),
        "name": "scim_token",
        "value": raw_token,
    })
    ctx.emit("enterprise.policy_changed", {"type": "hub", "id": "scim"}, {"setting": "scim_token", "state": "rotated"})
    ctx.page.audit(request, "enterprise SCIM bearer token rotated")
    return {"ok": True, "token": raw_token}


async def saml_metadata(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import Refused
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


async def saml_login(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import Refused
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
        from ...enterprise.auth import signin
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub", client_type=client_type)
        return signin.begin(
            "saml",
            {"relay_state": next_path, "state": state},
            client_ctx,
            pkce_challenge=(pkce_params["code_challenge"] if pkce_params else ""),
            redirect_uri=(pkce_params["redirect_uri"] if pkce_params else ""),
            reauth_aal=_reauth_aal(q.get("reauth")),
        )

    outcome = await anyio.to_thread.run_sync(_run)
    if outcome.state == "REFUSED":
        return ctx.format_hub_outcome(request, outcome)
    ch_data = dict(outcome.challenge.data) if outcome.challenge is not None else {}
    url = str(ch_data.get("redirect_url") or ch_data.get("url") or "")
    if not url:
        raise Refused(400, "SAML sign-in could not start")
    cookie_val = outcome.pending_ref or str(ch_data.get("request_id") or "")
    _store_sso_ui_meta(cookie_val, {"next_path": next_path, "pkce": pkce_params, "request_id": ch_data.get("request_id", "")},
                       client=ctx.page._client_key(request))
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


async def saml_acs(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import Refused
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
    cookie_nonce = _sso_nonce(request.cookies)
    if not cookie_nonce:
        ctx.emit(
            "auth.login_failed",
            {"type": "hub", "id": "saml"},
            {"username": "", "method": "saml", "ip": ctx.page._client_key(request), "reason": "nonce_missing"},
        )
        raise Refused(401, "SAML authentication failed")
    # the RelayState answers only the browser that began the sign-in: it must be the one worked out from this
    # browser's cookie (a response posted with another sign-in's RelayState is not this browser's)
    if not isinstance(relay_state, str) or not secrets.compare_digest(
        relay_state.encode("utf-8"), saml_auth.relay_state_for(cookie_nonce).encode("utf-8")
    ):
        ctx.emit(
            "auth.login_failed",
            {"type": "hub", "id": "saml"},
            {"username": "", "method": "saml", "ip": ctx.page._client_key(request), "reason": "nonce_mismatch"},
        )
        raise Refused(401, "SAML authentication failed")
    ui_meta = _pop_sso_ui_meta(cookie_nonce)

    def _run():
        from ...enterprise.auth import signin
        pkce_meta = ui_meta.get("pkce") or {}
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub", client_type=pkce_meta.get("client_type") or "hub")
        return signin.continue_step(
            cookie_nonce,
            "saml",
            {"saml_response": saml_response.strip(), "relay_state": relay_state},
            client_ctx,
        )

    outcome = await anyio.to_thread.run_sync(_run)
    if outcome.state in ("COMPLETE", "RESTRICTED"):
        u = ctx.outcome_user_dict(outcome)
        ctx.page.audit(request, f"user {u.get('username') or 'saml'} signed in via SAML")
    # the RelayState is opaque: the page to return to is the one this browser's sign-in started from
    target = _safe_relay_state(ui_meta.get("next_path"))
    return ctx.format_hub_outcome(
        request,
        outcome,
        pkce_params=ui_meta.get("pkce"),
        json_response=False,
        redirect_to=target,
        delete_sso_cookie="none",
    )


async def saml_logout(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import Refused
    demo.stop()
    limited = await anyio.to_thread.run_sync(ctx.check_rate_limit, request, "saml_logout")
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
        ctx.emit(
            "enterprise.session_revoked",
            {"type": "hub", "id": info["name_id"]},
            {"target": info["name_id"], "session_id": info.get("session_index", ""), "reason": "saml_slo"},
        )
        resp = JSONResponse({"ok": True, "revoked": revoked}, headers={"Cache-Control": "no-store"})
        _clear_session_cookie(resp)
        return resp

    if request.method == "GET":
        raise Refused(405, "POST is required for user-initiated logout")

    token = sessions.session_token(request.cookies)
    sess = None
    if isinstance(token, str) and token:
        sess = await anyio.to_thread.run_sync(lambda: sessions.validate_session(token, touch=False))
        if sess:
            await anyio.to_thread.run_sync(sessions.revoke_session, sess["id"])
            ctx.emit(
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


async def oidc_login(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import Refused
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
        from ...enterprise.auth import signin
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub", client_type=client_type)
        return signin.begin(
            "oidc",
            {"next": next_path, "state": pkce_state, "default_redirect_uri": default_oidc_redirect},
            client_ctx,
            pkce_challenge=(pkce_params["code_challenge"] if pkce_params else ""),
            redirect_uri=(pkce_params["redirect_uri"] if pkce_params else ""),
            reauth_aal=_reauth_aal(q.get("reauth")),
        )

    outcome = await anyio.to_thread.run_sync(_run)
    if outcome.state == "REFUSED" and outcome.error_ref and int(outcome.http_status or 0) not in (429, 503):
        # F-057: a fixed message and the reference of the log line that holds the provider's detail
        raise Refused(400, "OIDC sign-in could not start", ref=outcome.error_ref)
    if outcome.state == "REFUSED":
        return ctx.format_hub_outcome(request, outcome)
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
    }, client=ctx.page._client_key(request))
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


async def oidc_callback(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import Refused
    demo.stop()
    q = request.query_params
    code = q.get("code") or ""
    oidc_state = q.get("state") or ""
    if not code or not oidc_state:
        raise Refused(400, "code and state are required")
    cookie_nonce = _sso_nonce(request.cookies)
    if not cookie_nonce or not secrets.compare_digest(cookie_nonce, oidc_state):
        ctx.emit(
            "auth.login_failed",
            {"type": "hub", "id": "oidc"},
            {"username": "", "method": "oidc", "ip": ctx.page._client_key(request), "reason": "nonce_mismatch"},
        )
        raise Refused(400, "invalid OIDC state cookie")
    ui_meta = _pop_sso_ui_meta(oidc_state)
    pending_ref = str(ui_meta.get("pending_ref") or oidc_state)
    oidc_redirect = str(ui_meta.get("oidc_redirect") or f"{request.url.scheme}://{request.url.netloc}/auth/oidc/callback")

    def _run():
        from ...enterprise.auth import signin
        pkce_meta = ui_meta.get("pkce") or {}
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub", client_type=pkce_meta.get("client_type") or "hub")
        return signin.continue_step(
            pending_ref,
            "oidc",
            {"code": code, "state": oidc_state, "redirect_uri": oidc_redirect},
            client_ctx,
        )

    outcome = await anyio.to_thread.run_sync(_run)
    if outcome.state == "REFUSED" and outcome.error_ref and int(outcome.http_status or 0) not in (429, 503):
        raise Refused(401, "OIDC authentication failed", ref=outcome.error_ref)      # F-057, as at the start
    if outcome.state in ("COMPLETE", "RESTRICTED"):
        u = ctx.outcome_user_dict(outcome)
        ctx.page.audit(request, f"user {u.get('username') or 'oidc'} signed in via OIDC")
    return ctx.format_hub_outcome(
        request,
        outcome,
        pkce_params=ui_meta.get("pkce"),
        json_response=False,
        redirect_to=str(ui_meta.get("next_path") or "/setup"),
        delete_sso_cookie="lax",
    )


async def oidc_backchannel_logout(ctx: EnterpriseRouteCtx, request: Request):
    """OpenID Connect Back-Channel Logout 1.0: the provider POSTs a signed `logout_token` (form encoded); the
    sessions and client tokens it names end. No cookie, no Origin: the caller is the provider's server, and the
    token's signature, issuer, audience, age, event and one-time jti are the whole check."""
    from ...setup_page import MAX_BODY, Refused, _is_store_unavailable
    demo.stop()
    no_store = {"Cache-Control": "no-store"}
    bucket = "oidc_backchannel_logout"      # per exact address; only refused tokens count against it
    limited = await anyio.to_thread.run_sync(lambda: ctx.rate_limit_reply(request, bucket, record=False))
    if limited is not None:
        return limited
    pol = await anyio.to_thread.run_sync(policy.load_policy)
    if not (pol.get("toggles") or {}).get("oidc_sso"):
        raise Refused(403, "OIDC SSO is disabled")
    from ...enterprise import oidc_auth

    def _refuse(err: Exception) -> JSONResponse:
        ctx.rate_limit_reply(request, bucket, record=True)
        ref = secrets.token_hex(6)
        log.warning("OIDC back-channel logout refused (ref %s): %s", ref, err)
        ctx.emit(
            "auth.denied",
            {"type": "hub", "id": "oidc"},
            {"method": "oidc", "path": request.url.path, "required": "logout_token", "ip": ctx.page._client_key(request)},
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
        if not _is_store_unavailable(e):
            raise
        # nothing ended (the transaction rolled back): the provider retries
        ref = secrets.token_hex(6)
        log.warning("OIDC back-channel logout not completed (ref %s): %s", ref, e)
        ctx.emit(
            "auth.denied",
            {"type": "hub", "id": "oidc"},
            {"method": "oidc", "path": request.url.path, "required": "logout_store",
             "ip": ctx.page._client_key(request)},
        )
        return JSONResponse({"error": "temporarily_unavailable", "ref": ref}, 503, headers=no_store)
    revoked = int(claims.get("revoked") or 0)
    _drop_consents(claims["iss"], claims["sub"], claims["sid"])
    name = str(claims["sub"] or claims["sid"])
    ctx.emit(
        "enterprise.session_revoked",
        {"type": "hub", "id": name[:200]},
        {"target": name[:200], "session_id": claims["sid"], "reason": "oidc_backchannel_logout"},
        actor={"type": "service", "id": "oidc", "name": "OIDC provider"},
    )
    ctx.page.audit(request, f"OIDC back-channel logout ended {revoked} session(s) of {name[:200]}")
    return Response(status_code=200, headers=no_store)


# the metadata import's body: the SAML cap plus room for the JSON escapes of an XML text; the page's default 16 KiB
# refused a typical IdP's metadata, and what is stored from it is only the parsed fields
IDP_METADATA_BODY_LIMIT = _MAX_SAML_BYTES + 128 * 1024

ROUTE_SPECS = (
    ("/enterprise/sso", sso_get, "GET", False),
    ("/enterprise/ldap", ldap_save, "POST", True),
    ("/enterprise/ldap/test", ldap_test, "POST", True),
    ("/enterprise/ldap/claim", ldap_claim, "POST", True),
    ("/enterprise/ldap/sync", ldap_sync, "POST", True),
    ("/enterprise/saml", saml_save, "POST", True),
    ("/enterprise/saml/idp-metadata", saml_idp_metadata, "POST", True),
    ("/enterprise/saml/sp-key", saml_sp_key, "POST", True),
    ("/enterprise/oidc", oidc_save, "POST", True),
    ("/enterprise/scim", scim_save, "POST", True),
    ("/enterprise/scim/token", scim_token, "POST", True),
)

AUTH_ROUTE_SPECS = (
    ("/auth/oidc/login", oidc_login, "GET", {"sign_in": True, "page_route": True}),
    ("/auth/oidc/callback", oidc_callback, "GET", {"sign_in": True, "page_route": True}),
    ("/auth/oidc/backchannel-logout", oidc_backchannel_logout, "POST", {}),
    ("/auth/saml/metadata.xml", saml_metadata, "GET", {}),
    ("/auth/saml/login", saml_login, "GET", {"sign_in": True, "page_route": True}),
    ("/auth/saml/acs", saml_acs, "POST", {"check_origin": False, "sign_in": True, "page_route": True}),
    ("/auth/saml/logout", saml_logout, "GET", {"check_origin": False}),
    ("/auth/saml/logout", saml_logout, "POST", {"check_origin": True}),
)
