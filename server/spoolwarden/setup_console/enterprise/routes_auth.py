"""Sign-in, step-up, logout, PKCE/handoff, and factor enrollment routes for Setup Console Enterprise."""
from __future__ import annotations

from datetime import datetime
from urllib.parse import parse_qs, urlencode

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from ... import demo, http_body
from ...enterprise import login_gate, policy, rbac, sessions, users
from .context import (
    EnterpriseRouteCtx,
    _LOGIN_REFUSED,
    _VALID_PROVIDERS,
    _admins_local_only_text,
    _clear_session_cookie,
    _consent_page,
    _delete_consent,
    _consent_record,
    _gate_full_reply,
    _in_account_gate,
    _pkce_consent_reply,
    _pop_sso_ui_meta,
    _safe_redirect_uri,
    _sanitize_proof,
    _serialize_credential,
    _serialize_provider,
    _store_sso_ui_meta,
    _str_field,
    _valid_id,
)


def _own_page(value: str | None) -> str:
    """`value` when it is a path on this Hub that a sign-in may return to, else "". A browser drops tabs and line
    breaks from an address and reads a backslash as a slash, so any of them could name another host."""
    if not value or len(value) > 256 or not value.startswith("/") or value.startswith("//"):
        return ""
    return "" if any(c == "\\" or c <= " " or c == "\x7f" for c in value) else value


async def login_page(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import HEADERS
    q = request.query_params
    preserved = {
        k: v
        for k in ("mfa_token", "redirect_uri", "code_challenge", "code_challenge_method", "state", "client_type")
        if (v := q.get(k))
    }
    if back := _own_page(q.get("next")):
        preserved["next"] = back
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


async def login_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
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
    pkce_params = ctx.extract_pkce_from_body_or_query(request, body)
    pid = "password" if provider == "local" else provider

    from ...enterprise.auth import signin
    client_ctx = await anyio.to_thread.run_sync(lambda: ctx.hub_client_ctx(
        request,
        kind="browser",
        surface="hub",
        client_type=(pkce_params["client_type"] if pkce_params else "hub"),
    ))

    def _run():
        return signin.begin(
            pid,
            {"username": username, "password": password},
            client_ctx,
            pkce_challenge=(pkce_params["code_challenge"] if pkce_params else ""),
            redirect_uri=(pkce_params["redirect_uri"] if pkce_params else ""),
        )

    try:
        place = await anyio.to_thread.run_sync(lambda: signin.gate_place(client_ctx, username=username))
        outcome = await _in_account_gate(place, _run)
    except login_gate.GateFull:
        return _gate_full_reply(_LOGIN_REFUSED)
    if outcome.state == "NEED" and pkce_params is not None and outcome.pending_ref:
        _store_sso_ui_meta(outcome.pending_ref, {"pkce": pkce_params})
    if outcome.state in ("COMPLETE", "RESTRICTED"):
        ctx.page.audit(request, f"user {username} signed in")
    return ctx.format_hub_outcome(request, outcome, pkce_params=pkce_params, json_response=True)


async def logout_post(ctx: EnterpriseRouteCtx, request: Request):
    token = sessions.session_token(request.cookies)
    if not demo.is_on() and isinstance(token, str) and token:
        sess = await anyio.to_thread.run_sync(lambda: sessions.validate_session(token, touch=False))
        if sess:
            await anyio.to_thread.run_sync(sessions.revoke_session, sess["id"])
            await anyio.to_thread.run_sync(sessions.request_root_unseal, token)     # F-002: the root seal goes too
            ctx.emit("auth.logout", {"type": "hub", "id": sess.get("username") or ""}, {"surface": "setup"})
    resp = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    _clear_session_cookie(resp)
    return resp


async def me_get(ctx: EnterpriseRouteCtx, request: Request):
    token = sessions.session_token(request.cookies)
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
                "phr_enroll_required": ("enrol_phr" in restrictions),
                "restrictions": restrictions,
                "phishing_resistant": bool(sess.get("phishing_resistant")),
            },
        },
        headers={"Cache-Control": "no-store"},
    )


async def consent_get(ctx: EnterpriseRouteCtx, request: Request):
    demo.stop()
    rec_id = request.query_params.get("id") or ""
    return _consent_page(rec_id, _consent_record(request, rec_id, pop=False))


async def consent_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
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
    source_token = str(rec.get("source_token") or sessions.session_token(request.cookies) or "")
    if source:
        # Verify the source browser session is still alive via ctx.begin_user
        if source_token:
            live_sess = await anyio.to_thread.run_sync(sessions.validate_session, source_token)
            if live_sess is None or str(live_sess.get("id") or "") != source:
                raise Refused(401, "not authenticated")
        else:
            # no token to check it with: the kit server cannot list sessions without one (fails closed)
            raise Refused(401, "not authenticated")
    from ...enterprise.auth import signin
    try:
        code = await anyio.to_thread.run_sync(
            lambda: signin.create_pkce_handoff(
                user,
                code_challenge=rec["code_challenge"],
                redirect_uri=rec["redirect_uri"],
                client_type=rec["client_type"],
                client_ip=ctx.page._client_key(request),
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
    _delete_consent(resp)
    return resp


async def client_login(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import Refused, _public_policy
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
    token = sessions.session_token(request.cookies)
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
    denied = await anyio.to_thread.run_sync(
        ctx.admin_login_denied, request, pol, user_view, sess.get("auth_method") or "session")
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


async def change_password_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
    demo.stop()
    token, sess, principal = await anyio.to_thread.run_sync(ctx.session_principal, request)
    pol = await anyio.to_thread.run_sync(policy.load_policy)
    denied = await anyio.to_thread.run_sync(
        ctx.admin_login_denied, request, pol, sess, sess.get("auth_method") or "session")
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
    from ...enterprise.auth import helper_client
    await anyio.to_thread.run_sync(
        lambda: helper_client.call(
            "enterprise_change_password",
            {
                "user_id": principal.id,
                "current_password": current_pw,
                "new_password": new_pw,
                "keep_session_id": principal.session_id,
            },
            client=ctx.page._client_key(request),
            enterprise_session=token,
        )
    )
    ctx.page.audit(request, f"user {principal.username} changed password")
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


async def mfa_enroll_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
    demo.stop()
    token, sess, principal = await anyio.to_thread.run_sync(ctx.session_principal, request)
    pol = await anyio.to_thread.run_sync(policy.load_policy)
    denied = await anyio.to_thread.run_sync(
        ctx.admin_login_denied, request, pol, sess, sess.get("auth_method") or "session")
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
        from ...enterprise.auth import signin
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub")
        return signin.enrol_begin(
            principal,
            "totp",
            {"enrol_code": enrol_code, "current_code": current_code, "enterprise_session": token},
            client_ctx,
        )

    ch = await anyio.to_thread.run_sync(_run)
    data = dict(ch.data or {})
    out: dict = {"ok": True, **data}
    if ch.credential_id:
        out["credential_id"] = ch.credential_id
    if data.get("uri") and not data.get("qr_svg"):
        from ...enterprise import mfa
        out["qr_svg"] = mfa.qr_svg(data["uri"])
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


async def mfa_confirm_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
    demo.stop()
    token, sess, principal = await anyio.to_thread.run_sync(ctx.session_principal, request)
    pol = await anyio.to_thread.run_sync(policy.load_policy)
    denied = await anyio.to_thread.run_sync(
        ctx.admin_login_denied, request, pol, sess, sess.get("auth_method") or "session")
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
        from ...enterprise.auth import signin
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub")
        proof = {"code": code, "enterprise_session": token, "session_id": principal.session_id or ""}
        if cred_id:
            proof["credential_id"] = cred_id
        return signin.enrol_finish(principal, "totp", proof, client_ctx)

    cred = await anyio.to_thread.run_sync(_run)
    ctx.page.audit(request, f"user {principal.username} enrolled in MFA")
    return JSONResponse({"ok": True, "credential": _serialize_credential(cred)}, headers={"Cache-Control": "no-store"})


async def mfa_verify_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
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
    pkce_params = ctx.extract_pkce_from_body_or_query(request, body) or _pop_sso_ui_meta(mfa_token).get("pkce")

    from ...enterprise.auth import signin
    client_ctx = await anyio.to_thread.run_sync(lambda: ctx.hub_client_ctx(
        request,
        kind="browser",
        surface="hub",
        client_type=(pkce_params["client_type"] if pkce_params else "hub"),
    ))

    def _run():
        provider_id, proof = signin.legacy_mfa_step(code, recovery_code)
        return signin.continue_step(mfa_token, provider_id, proof, client_ctx)

    try:
        place = await anyio.to_thread.run_sync(lambda: signin.gate_place(client_ctx, pending_ref=mfa_token))
        outcome = await _in_account_gate(place, _run)
    except login_gate.GateFull:
        return _gate_full_reply("invalid MFA code")
    if outcome.state in ("COMPLETE", "RESTRICTED"):
        u = ctx.outcome_user_dict(outcome)
        ctx.page.audit(request, f"user {u.get('username') or ''} signed in (MFA)")
    want_json = True
    if pkce_params is not None or ((outcome.session or {}).get("redirect_uri") and (outcome.session or {}).get("code_challenge")):
        want_json = "application/json" in (request.headers.get("accept") or "").lower()
    return ctx.format_hub_outcome(
        request,
        outcome,
        pkce_params=pkce_params,
        json_response=want_json,
        mfa_error=True,
    )


async def mfa_disable_post(ctx: EnterpriseRouteCtx, request: Request):
    """Disable MFA via helper factor revocation (fixes B-02; never writes users.set_user_mfa directly)."""
    from ...setup_page import MAX_BODY, Refused
    demo.stop()
    token, sess, principal = await anyio.to_thread.run_sync(ctx.session_principal, request)
    pol = await anyio.to_thread.run_sync(policy.load_policy)
    denied = await anyio.to_thread.run_sync(
        ctx.admin_login_denied, request, pol, sess, sess.get("auth_method") or "session")
    if denied is not None:
        return denied
    try:
        body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
    except http_body.BodyTooLarge:
        raise Refused(413, http_body.too_large_text()) from None
    except http_body.BadBody as e:
        raise Refused(400, str(e)) from None
    # the code is optional, as in the page's dialog: the helper takes the code, the password or a fresh sign-in
    code = _str_field(body, "code", max_len=64) or ""
    password = _str_field(body, "password", max_len=256) or ""
    credential_id = _str_field(body, "credential_id", max_len=64) or ""

    def _run():
        from ...enterprise.auth import signin
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub")
        proof = {"enterprise_session": token}
        if code:
            proof["code"] = code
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
        signin.revoke_credential(principal, principal.id, target_cred_id, proof, client_ctx)

    await anyio.to_thread.run_sync(_run)
    ctx.page.audit(request, f"user {principal.username} disabled MFA")
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


async def factors_available_get(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import Refused, _principal_from_session_dict

    def _run():
        from ...enterprise.auth import signin
        principal = None
        raw_sess = sessions.session_token(request.cookies)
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
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub")
        pairs = signin.available_factors(principal, client_ctx, role=role_filter)
        return {"providers": [_serialize_provider(p, enrolled=e) for p, e in pairs]}

    return JSONResponse(await anyio.to_thread.run_sync(_run), headers={"Cache-Control": "no-store"})


async def _gated(ctx: EnterpriseRouteCtx, request: Request, pkce_params, fn, *, username: str = "", pending_ref: str = ""):
    """`fn` inside the account's login gate, as the login and MFA routes run; None when the gate is full."""
    from ...enterprise.auth import signin
    if not username and not pending_ref:
        return await anyio.to_thread.run_sync(fn)
    client_ctx = await anyio.to_thread.run_sync(lambda: ctx.hub_client_ctx(
        request, kind="browser", surface="hub", client_type=(pkce_params["client_type"] if pkce_params else "hub"),
    ))
    place = await anyio.to_thread.run_sync(
        lambda: signin.gate_place(client_ctx, username=username, pending_ref=pending_ref)
    )
    try:
        return await _in_account_gate(place, fn)
    except login_gate.GateFull:
        return None


async def factor_begin_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
    demo.stop()
    try:
        body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
    except http_body.BodyTooLarge:
        raise Refused(413, http_body.too_large_text()) from None
    except http_body.BadBody as e:
        raise Refused(400, str(e)) from None
    provider_id = _str_field(body, "provider", required=True, max_len=64)
    pkce_params = ctx.extract_pkce_from_body_or_query(request, body)
    raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
        k: v for k, v in body.items()
        if k not in ("provider", "redirect_uri", "code_challenge", "code_challenge_method", "state", "client_type")
    }
    proof_or_init = _sanitize_proof(raw_proof)

    def _run():
        from ...enterprise.auth import registry, signin
        registry.ensure_builtins_loaded()
        registry.get(provider_id)
        client_ctx = ctx.hub_client_ctx(
            request,
            kind="browser",
            surface="hub",
            client_type=(pkce_params["client_type"] if pkce_params else "hub"),
        )
        return signin.begin(
            provider_id,
            proof_or_init,
            client_ctx,
            pkce_challenge=(pkce_params["code_challenge"] if pkce_params else ""),
            redirect_uri=(pkce_params["redirect_uri"] if pkce_params else ""),
        )

    outcome = await _gated(ctx, request, pkce_params, _run, username=str(proof_or_init.get("username") or "").strip())
    if outcome is None:
        return _gate_full_reply(_LOGIN_REFUSED)
    if outcome.state in ("CHALLENGE", "NEED") and pkce_params is not None and outcome.pending_ref:
        _store_sso_ui_meta(outcome.pending_ref, {"pkce": pkce_params})
    return ctx.format_hub_outcome(request, outcome, pkce_params=pkce_params, json_response=True)


async def factor_verify_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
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
        from ...enterprise.auth import registry
        from ...enterprise.auth.types import Kind
        registry.ensure_builtins_loaded()
        try:
            prov = registry.get(provider_id)
        except KeyError:
            return False
        return prov.kind == Kind.FEDERATED and prov.ui.input_kind == "redirect"

    # a redirect sign-in (SAML, OIDC) completes only on its own return route, bound to the browser's cookie: a
    # reference and a provider's answer sent here complete nothing
    if await anyio.to_thread.run_sync(_redirect_federated):
        ctx.emit(
            "auth.login_failed",
            {"type": "hub", "id": provider_id},
            {"username": "", "method": provider_id, "ip": ctx.page._client_key(request), "reason": "factor_not_applicable"},
        )
        raise Refused(400, "this sign-in completes on the provider's return page", code="factor_not_applicable")
    pkce_params = ctx.extract_pkce_from_body_or_query(request, body) or _pop_sso_ui_meta(pending_ref).get("pkce")
    raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
        k: v for k, v in body.items()
        if k not in ("pending_ref", "mfa_token", "provider", "redirect_uri", "code_challenge", "code_challenge_method", "state", "client_type")
    }
    proof = _sanitize_proof(raw_proof)

    def _run():
        from ...enterprise.auth import registry, signin
        registry.ensure_builtins_loaded()
        registry.get(provider_id)
        client_ctx = ctx.hub_client_ctx(
            request,
            kind="browser",
            surface="hub",
            client_type=(pkce_params["client_type"] if pkce_params else "hub"),
        )
        return signin.continue_step(pending_ref, provider_id, proof, client_ctx)

    # a first factor on a sign-in begun without a name waits in the gate of the account its proof names
    typed = str(proof.get("username") or "").strip() if isinstance(proof, dict) else ""
    outcome = await _gated(ctx, request, pkce_params, _run, username=typed, pending_ref=pending_ref)
    if outcome is None:
        return _gate_full_reply(_LOGIN_REFUSED)
    return ctx.format_hub_outcome(request, outcome, pkce_params=pkce_params, json_response=True)


async def factors_list_get(ctx: EnterpriseRouteCtx, request: Request):
    _token, _sess, principal = await anyio.to_thread.run_sync(ctx.session_principal, request)

    def _run():
        from ...enterprise.auth import registry
        registry.ensure_builtins_loaded()
        pol = policy.load_policy()
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub")
        provs = registry.available(None, pol, client_ctx)
        creds = users.list_credentials(principal.id, session_token=_token or "")
        return {
            "credentials": [_serialize_credential(c) if not isinstance(c, dict) else c for c in creds],
            "providers": [_serialize_provider(p) for p in provs],
        }

    return JSONResponse(await anyio.to_thread.run_sync(_run), headers={"Cache-Control": "no-store"})


async def factor_enrol_begin_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
    demo.stop()
    token, _sess, principal = await anyio.to_thread.run_sync(ctx.session_principal, request)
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
        from ...enterprise.auth import registry, signin
        registry.ensure_builtins_loaded()
        registry.get(provider_id)
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub")
        return signin.enrol_begin(principal, provider_id, req_data, client_ctx)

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


async def factor_enrol_confirm_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
    demo.stop()
    token, _sess, principal = await anyio.to_thread.run_sync(ctx.session_principal, request)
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
    proof.pop("recovery_codes", None)
    proof["enterprise_session"] = token
    proof["session_id"] = principal.session_id or ""

    def _run():
        from ...enterprise.auth import registry, signin
        registry.ensure_builtins_loaded()
        registry.get(provider_id)
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub")
        return signin.enrol_finish(principal, provider_id, proof, client_ctx)

    cred = await anyio.to_thread.run_sync(_run)
    payload: dict = {"ok": True, "credential": _serialize_credential(cred)}
    codes = getattr(cred, "recovery_codes", None) or proof.get("recovery_codes")
    if codes:
        payload["recovery_codes"] = list(codes)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


async def factor_revoke_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
    demo.stop()
    token, _sess, principal = await anyio.to_thread.run_sync(ctx.session_principal, request)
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
        from ...enterprise.auth import signin
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub")
        signin.revoke_credential(principal, target_user_id, cred_id, proof, client_ctx)

    await anyio.to_thread.run_sync(_run)
    return JSONResponse({"ok": True, "revoked": True}, headers={"Cache-Control": "no-store"})


async def step_up_begin_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
    demo.stop()
    _token, _sess, principal = await anyio.to_thread.run_sync(ctx.session_principal, request)
    try:
        body = await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
    except http_body.BodyTooLarge:
        raise Refused(413, http_body.too_large_text()) from None
    except http_body.BadBody as e:
        raise Refused(400, str(e)) from None
    provider_id = _str_field(body, "provider", required=True, max_len=64)

    def _run():
        from ...enterprise.auth import registry, signin
        registry.ensure_builtins_loaded()
        registry.get(provider_id)
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub")
        return signin.step_up_begin(principal, provider_id, client_ctx)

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


async def step_up_verify_post(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import MAX_BODY, Refused
    demo.stop()
    token, _sess, principal = await anyio.to_thread.run_sync(ctx.session_principal, request)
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
        from ...enterprise.auth import registry, signin
        registry.ensure_builtins_loaded()
        registry.get(provider_id)
        client_ctx = ctx.hub_client_ctx(request, kind="browser", surface="hub")
        return signin.step_up_verify(principal, provider_id, proof, client_ctx)

    outcome = await anyio.to_thread.run_sync(_run)
    return ctx.format_hub_outcome(request, outcome, json_response=True)


AUTH_ROUTE_SPECS = (
    ("/auth/login", login_page, "GET", {"sign_in": True, "page_route": True}),
    ("/auth/login", login_post, "POST", {"check_origin": True, "sign_in": True}),
    ("/auth/logout", logout_post, "POST", {"check_origin": True}),
    ("/auth/me", me_get, "GET", {}),
    ("/auth/change-password", change_password_post, "POST", {"check_origin": True}),
    ("/auth/mfa/enroll", mfa_enroll_post, "POST", {"check_origin": True}),
    ("/auth/mfa/confirm", mfa_confirm_post, "POST", {"check_origin": True}),
    ("/auth/mfa/verify", mfa_verify_post, "POST", {"check_origin": True, "sign_in": True, "page_route": True}),
    ("/auth/mfa/disable", mfa_disable_post, "POST", {"check_origin": True}),
    ("/auth/factors/available", factors_available_get, "GET", {"sign_in": True}),
    ("/auth/factor/begin", factor_begin_post, "POST", {"check_origin": True, "sign_in": True}),
    ("/auth/factor/verify", factor_verify_post, "POST", {"check_origin": True, "sign_in": True}),
    ("/auth/factors", factors_list_get, "GET", {}),
    ("/auth/factors/enrol/begin", factor_enrol_begin_post, "POST", {"check_origin": True}),
    ("/auth/factors/enrol/confirm", factor_enrol_confirm_post, "POST", {"check_origin": True}),
    ("/auth/factors/{credential_id}", factor_revoke_post, "DELETE", {"check_origin": True}),
    ("/auth/factors/{credential_id}/revoke", factor_revoke_post, "POST", {"check_origin": True}),
    ("/auth/step-up/begin", step_up_begin_post, "POST", {"check_origin": True}),
    ("/auth/step-up/verify", step_up_verify_post, "POST", {"check_origin": True}),
    ("/auth/client-login", client_login, "GET", {"sign_in": True, "page_route": True}),
    ("/auth/client-login/consent", consent_get, "GET", {"sign_in": True, "page_route": True}),
    ("/auth/client-login/consent", consent_post, "POST", {"check_origin": True, "sign_in": True, "page_route": True}),
)
