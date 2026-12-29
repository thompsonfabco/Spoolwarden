"""Enterprise authentication, MFA, generic factor, step-up, and approver routes."""
from __future__ import annotations

import math
from datetime import datetime

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import event_sink, http_body, pairing
from ..core.constants import BodyLimit
from .context import get_ctx


def _auth_on(request: Request) -> bool:
    """Enterprise sign-in applies to this request: the startup module set, or the database mode per request.
    In ENTERPRISE_PG, MIGRATING and RECOVERY_REQUIRED these routes answer as on, never "module off"."""
    from .. import enterprise
    return enterprise.auth_enabled(on="enterprise" in get_ctx(request).on)
from .middleware import (
    _LEGACY_MFA_CODES,
    BadRequest,
    _admins_local_only_message,
    _client_address,
    _db_busy_response,
    _db_unavailable_response,
    _device_kind,
    _err,
    _gate_full,
    _in_account_gate,
    _json,
    _module_off,
    _opt,
    _store_error_response,
    _verify_enterprise_token,
    _web_unit_hop_address,
)
from .router import route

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


async def _refuse_web_token(request: Request) -> JSONResponse | None:
    """Refuse a paired web-unit Bearer token on routes reserved for direct API or user callers."""
    header = request.headers.get("authorization", "")
    scheme, _, tok = header.partition(" ")
    raw_tok = tok.strip() if scheme.lower() == "bearer" and tok.strip() else None
    if raw_tok:
        got = await run_in_threadpool(pairing.authorize, raw_tok, request.headers.get("x-spoolwarden-client"))
        if got is not None and got[1] == "web":
            return _err(403, "forbidden", "the web unit's token is for the web unit's routes only")
    return None


CLIENT_LABEL_MAX = 32   # the helper's limit for a session's client_type; a longer label is cut, never refused late


def _client_ctx(request: Request, *, client_type: str = "api", surface: str = "api"):
    from .. import enterprise
    from ..enterprise.auth.types import ClientContext

    hop = _web_unit_hop_address(request, client_type=client_type)
    client_ip = hop if hop is not None else _client_address(request)
    device_marker = enterprise.users.clean_device_marker(request.headers.get(enterprise.users.DEVICE_HEADER))
    net = enterprise.users.client_network(client_ip) if client_ip else ""
    return ClientContext(
        kind="client",
        surface=surface,
        client_type=(client_type or "").strip()[:CLIENT_LABEL_MAX] or "api",
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent", ""),
        network=net,
        device_marker=device_marker,
        origin=request.headers.get("origin", ""),
    )


def _serialize_provider(prov, *, enrolled: bool | None = None) -> dict:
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


def _format_refused_outcome(outcome, *, exchange_shape: bool, legacy_mfa: bool) -> JSONResponse:
    status = int(outcome.http_status or 401)
    code = outcome.error_code or (
        "ent_db_unavailable" if status == 503 else
        "rate_limited" if status == 429 else
        "invalid_code" if exchange_shape else
        "invalid_mfa_code" if legacy_mfa else
        "invalid_credentials"
    )
    if legacy_mfa:
        code = _LEGACY_MFA_CODES.get(code, code)
        if code == "factor_not_applicable":
            status, code = 401, "mfa_not_enabled"
    if status == 503 and getattr(outcome, "datastore_refusal", None):
        return JSONResponse({"error": code, **outcome.datastore_refusal}, 503, headers={"Cache-Control": "no-store"})
    if status == 503 or code == "ent_db_unavailable":
        busy = getattr(outcome, "busy_reason", "")
        return _db_busy_response(busy) if busy else _db_unavailable_response(outcome)
    if code == "admins_local_only":
        return _err(403, "admins_local_only", _admins_local_only_message(), code="admins_local_only")
    if code == "admin_ip_denied" and status == 403:
        return _err(403, "admin_ip_denied", "admin IP not allowed", code="admin_ip_denied")
    if status == 429:
        retry_after = max(1, int(outcome.retry_after_s or 1))
        return JSONResponse(
            {"error": code, "code": code, "message": "rate limit exceeded", "retry_after": retry_after},
            status_code=429,
            headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )
    default_msg = (
        "invalid or expired authorization code" if exchange_shape else
        "invalid or expired MFA challenge" if legacy_mfa and code == "invalid_mfa_token" else
        "invalid MFA code" if legacy_mfa else
        "Invalid username or password"
    )
    resp = _err(status, code, default_msg, code=code)
    if outcome.retry_after_s > 0:
        resp.headers["Retry-After"] = str(max(1, int(outcome.retry_after_s)))
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _format_session_outcome(outcome, *, client_type: str, exchange_shape: bool) -> JSONResponse:
    from .. import enterprise

    sess = outcome.session or {}
    prin = outcome.principal
    user_id = prin.id if prin is not None else str(sess.get("user_id") or "")
    username = prin.username if prin is not None else str(sess.get("username") or "")
    role_id = prin.role_id if prin is not None else str(sess.get("role") or "")
    perms = (
        prin.permissions
        if prin is not None and prin.permissions
        else (enterprise.rbac.effective_permissions(role_id) if role_id else {})
    )
    advertised = enterprise.rbac.advertised_permissions(k for k, lvl in perms.items() if lvl > 0)
    restrictions = tuple(outcome.restrictions or (prin.restrictions if prin is not None else ()) or sess.get("restrictions") or ())
    must_change = ("change_password" in restrictions) or bool(sess.get("must_change_password"))
    mfa_enroll = ("enrol_factor" in restrictions) or bool(sess.get("mfa_enroll_required"))
    if exchange_shape:
        out: dict = {
            "token": outcome.session_token,
            "user": {"id": user_id, "username": username},
            "role": role_id,
            "permissions": advertised,
            "must_change_password": must_change,
        }
        if mfa_enroll:
            out["mfa_enroll_required"] = True
        if "enrol_phr" in restrictions:
            out["phr_enroll_required"] = True
        if restrictions:
            out["restrictions"] = list(restrictions)
        return JSONResponse(out, headers={"Cache-Control": "no-store"})
    out = {
        "token": outcome.session_token,
        "user": {"id": user_id, "username": username},
        "role": role_id,
        "permissions": advertised,
        "client": client_type or str(sess.get("client_type") or "api"),
    }
    if mfa_enroll:
        out["mfa_enroll_required"] = True
    if must_change:
        out["must_change_password"] = True
    if "enrol_phr" in restrictions:
        out["phr_enroll_required"] = True
    if restrictions:
        out["restrictions"] = list(restrictions)
    if outcome.device_marker:
        out["device_marker"] = outcome.device_marker
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


def _format_api_outcome(outcome, *, client_type: str = "api", exchange_shape: bool = False, legacy_mfa: bool = False) -> JSONResponse:
    state = outcome.state
    if state == "REFUSED":
        return _format_refused_outcome(outcome, exchange_shape=exchange_shape, legacy_mfa=legacy_mfa)
    if state == "CHALLENGE":
        ch = outcome.challenge
        ch_dict = (
            {
                "provider_id": ch.provider_id,
                "input_kind": ch.input_kind,
                "data": dict(ch.data),
                "expires_at": ch.expires_at.isoformat() if isinstance(ch.expires_at, datetime) else ch.expires_at,
            }
            if ch is not None else None
        )
        return JSONResponse(
            {"state": "CHALLENGE", "pending_ref": outcome.pending_ref, "challenge": ch_dict, "options": list(outcome.options)},
            headers={"Cache-Control": "no-store"},
        )
    if state == "NEED":
        return JSONResponse(
            {
                "state": "NEED",
                "mfa_required": True,
                "mfa_token": outcome.pending_ref,
                "pending_ref": outcome.pending_ref,
                "options": list(outcome.options),
            },
            headers={"Cache-Control": "no-store"},
        )
    return _format_session_outcome(outcome, client_type=client_type, exchange_shape=exchange_shape)


def _auth_store_response(exc: Exception) -> JSONResponse | None:
    from .. import datastore_mode
    from ..enterprise.auth.helper_client import HelperRefused

    refused = datastore_mode.refusal_from(exc)
    fields = datastore_mode.refusal_fields(refused) if refused is not None else None
    if isinstance(exc, HelperRefused):
        fields = exc.datastore_fields()
    if fields is not None:
        return JSONResponse({"error": fields["code"], **fields}, 503, headers={"Cache-Control": "no-store"})
    return _store_error_response(exc)


def _map_factor_exception(exc: Exception) -> JSONResponse:
    mapped = _auth_store_response(exc)
    if mapped is not None:
        return mapped
    if isinstance(exc, KeyError):
        return _err(400, "provider_unknown", f"unknown authentication provider: {exc}", code="provider_unknown")
    status = getattr(exc, "status", None)
    code = getattr(exc, "code", None)
    if status is not None or code is not None:
        return _err(int(status or 400), str(code or "bad_request"), str(exc) or str(code or "bad_request"), code=str(code or "bad_request"))
    if isinstance(exc, ValueError):
        return _err(400, "bad_request", str(exc), code="bad_request")
    raise exc


async def _store_down() -> JSONResponse | None:
    from ..enterprise.auth import signin
    from ..enterprise.store.errors import StoreUnavailable

    try:
        await run_in_threadpool(signin.store_check)
    except StoreUnavailable as exc:
        return _store_error_response(exc)
    return None


async def auth_login(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    if (down := await _store_down()) is not None:
        return down
    body = await _json(request)
    username, password = body.get("username"), body.get("password")
    client, raw_provider = _opt(body, "client", str, "api"), _opt(body, "provider", str, "")
    if not isinstance(username, str) or not username.strip():
        raise BadRequest("username is required", "username")
    if not isinstance(password, str) or not password:
        raise BadRequest("password is required", "password")
    if len(password) > 256:
        raise BadRequest("password is too long", "password")
    from .. import enterprise
    from ..enterprise import login_gate
    from ..enterprise.auth import signin

    if len(username) > enterprise.users.MAX_USERNAME_LEN:
        raise BadRequest("username is too long", "username")
    ctx = await run_in_threadpool(lambda: _client_ctx(request, client_type=client, surface="api"))

    def _run():
        proof = {"username": username.strip(), "password": password}
        if raw_provider:
            pid = "password" if raw_provider == "local" else raw_provider
            return signin.begin(pid, proof, ctx)
        return signin.begin_identify(proof, ctx)

    try:
        place = await run_in_threadpool(lambda: signin.gate_place(ctx, username=username.strip()))
        outcome = await _in_account_gate(login_gate, place, _run)
    except login_gate.GateFull:
        return _gate_full(_err(401, "invalid_credentials", "Invalid username or password", code="invalid_credentials"))
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    return _format_api_outcome(outcome, client_type=client)


async def auth_mfa_verify(request: Request):
    if (refused := await _refuse_web_token(request)) is not None:
        return refused
    if not _auth_on(request):
        return _module_off("enterprise")
    if (down := await _store_down()) is not None:
        return down
    body = await _json(request)
    mfa_token = body.get("mfa_token") or body.get("pending_ref")
    code, recovery_code = body.get("code"), body.get("recovery_code")
    if not isinstance(mfa_token, str) or not mfa_token.strip():
        raise BadRequest("mfa_token is required", "mfa_token")
    has_code = isinstance(code, str) and bool(code.strip())
    has_recovery = isinstance(recovery_code, str) and bool(recovery_code.strip())
    if not has_code and not has_recovery:
        raise BadRequest("code or recovery_code is required", "code")

    from ..enterprise import login_gate
    from ..enterprise.auth import signin

    ctx = await run_in_threadpool(lambda: _client_ctx(request, client_type="api", surface="api"))

    def _run():
        provider_id, proof = signin.legacy_mfa_step(code if has_code else "", recovery_code if has_recovery else "")
        return signin.continue_step(mfa_token.strip(), provider_id, proof, ctx)

    try:
        place = await run_in_threadpool(lambda: signin.gate_place(ctx, pending_ref=mfa_token.strip()))
        outcome = await _in_account_gate(login_gate, place, _run)
    except login_gate.GateFull:
        return _gate_full(_err(401, "invalid_mfa_code", "invalid MFA code", code="invalid_mfa_code"))
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    return _format_api_outcome(outcome, client_type="", legacy_mfa=True)


async def auth_mfa_enroll(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    principal = getattr(request.state, "principal", None)
    user = getattr(request.state, "user", None)
    if principal is None or getattr(principal, "type", None) != "user" or user is None or not user.get("session_id"):
        return _err(403, "forbidden", "enterprise user session required")
    if getattr(principal, "source", "local") != "local":
        return _err(403, "mfa_handled_by_idp", "MFA for this account is handled by its identity provider")
    try:
        body = await http_body.read_json_object(request, http_body.DEFAULT_JSON_CAP, allow_empty=True)
    except http_body.BadBody as e:
        raise BadRequest(str(e)) from None
    current_code = _opt(body, "current_code", str, "")
    enrol_code = _opt(body, "enrol_code", str, "")
    if len(current_code) > 64:
        raise BadRequest("current_code is too long", "current_code")
    if len(enrol_code) > 64:
        raise BadRequest("enrol_code is too long", "enrol_code")

    def _run():
        from ..enterprise.auth import signin

        ctx = _client_ctx(request, client_type="api", surface="api")
        req_data = {
            "enrol_code": enrol_code,
            "current_code": current_code,
            "enterprise_session": getattr(request.state, "token", "") or "",
        }
        return signin.enrol_begin(principal, "totp", req_data, ctx)

    from ..enterprise.auth.helper_client import HelperRefused

    try:
        ch = await run_in_threadpool(_run)
    except HelperRefused as exc:
        if exc.status == 403 and exc.code in ("enrol_code_required", "invalid_enrol_code"):
            return _err(403, exc.code, exc.error)
        return _map_factor_exception(exc)
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    data = dict(ch.data or {})
    out: dict = {"ok": True, **data}
    if ch.credential_id:
        out["credential_id"] = ch.credential_id
    if data.get("uri") and not data.get("qr_svg"):
        from ..enterprise import mfa as ent_mfa

        out["qr_svg"] = ent_mfa.qr_svg(data["uri"])
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


async def auth_mfa_confirm(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    principal = getattr(request.state, "principal", None)
    user = getattr(request.state, "user", None)
    if principal is None or getattr(principal, "type", None) != "user" or user is None or not user.get("session_id"):
        return _err(403, "forbidden", "enterprise user session required")
    if getattr(principal, "source", "local") != "local":
        return _err(403, "mfa_handled_by_idp", "MFA for this account is handled by its identity provider")
    body = await _json(request)
    if body.get("secret") is not None:
        raise BadRequest("secret must not be supplied by client", "secret")
    code = body.get("code")
    if not isinstance(code, str) or not code.strip():
        raise BadRequest("code is required", "code")
    if len(code.strip()) > 32:
        raise BadRequest("code is too long", "code")
    cred_id = _opt(body, "credential_id", str, "")

    def _run():
        from ..enterprise.auth import signin

        ctx = _client_ctx(request, client_type="api", surface="api")
        proof = {"code": code.strip(), "enterprise_session": getattr(request.state, "token", "") or "", "session_id": user.get("session_id") or ""}
        if cred_id:
            proof["credential_id"] = cred_id
        return signin.enrol_finish(principal, "totp", proof, ctx)

    from ..enterprise.auth.helper_client import HelperRefused

    try:
        await run_in_threadpool(_run)
    except HelperRefused as exc:
        if exc.status == 400 and not exc.code:
            return _err(400, "invalid_mfa_code", "invalid TOTP verification code", code="invalid_mfa_code")
        return _map_factor_exception(exc)
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


async def auth_change_password(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    principal = getattr(request.state, "principal", None)
    user = getattr(request.state, "user", None)
    if principal is None or getattr(principal, "type", None) != "user" or user is None or not user.get("session_id"):
        return _err(403, "forbidden", "enterprise user session required")
    body = await _json(request)
    current_pw, new_pw = body.get("current_password"), body.get("new_password")
    if not isinstance(current_pw, str) or not current_pw:
        raise BadRequest("current_password is required", "current_password")
    if not isinstance(new_pw, str) or not new_pw:
        raise BadRequest("new_password is required", "new_password")
    if len(current_pw) > 256 or len(new_pw) > 256:
        raise BadRequest("password is too long", "new_password")

    def _run():
        from ..enterprise.auth import helper_client

        client_ip = _client_address(request)
        raw_tok = getattr(request.state, "token", "") or ""
        return helper_client.call(
            "enterprise_change_password",
            {
                "user_id": principal.id,
                "current_password": current_pw,
                "new_password": new_pw,
                "keep_session_id": principal.session_id,
            },
            client=client_ip,
            enterprise_session=raw_tok,
        )

    try:
        await run_in_threadpool(_run)
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


async def auth_exchange(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    if (down := await _store_down()) is not None:
        return down
    body = await _json(request)
    code, verifier, redirect_uri = body.get("code"), body.get("code_verifier"), body.get("redirect_uri")
    if not isinstance(code, str) or not code.strip():
        raise BadRequest("code is required", "code")
    if not isinstance(verifier, str) or not verifier.strip():
        raise BadRequest("code_verifier is required", "code_verifier")
    if not isinstance(redirect_uri, str) or not redirect_uri.strip():
        raise BadRequest("redirect_uri is required", "redirect_uri")

    def _run():
        from ..enterprise.auth import signin

        ctx = _client_ctx(request, client_type="client", surface="pkce")
        return signin.exchange_pkce(code.strip(), verifier.strip(), redirect_uri.strip(), ctx)

    try:
        outcome = await run_in_threadpool(_run)
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    return _format_api_outcome(outcome, exchange_shape=True)


async def auth_factors_available(request: Request):
    if (refused := await _refuse_web_token(request)) is not None:
        return refused
    if not _auth_on(request):
        return _module_off("enterprise")
    if (down := await _store_down()) is not None:
        return down
    header = request.headers.get("authorization", "")
    scheme, _, tok = header.partition(" ")
    raw_tok = tok.strip() if scheme.lower() == "bearer" and tok.strip() else ""

    def _run():
        from ..enterprise.auth import signin

        principal = None
        if raw_tok:
            _user, found, _code = _verify_enterprise_token(raw_tok)
            if found is not None and getattr(found, "type", None) == "user":
                principal = found
        role_filter = None
        if principal is not None:
            role_filter = request.query_params.get("role") or None
            if role_filter == "all":
                role_filter = None
            if role_filter not in (None, "first", "second"):
                raise BadRequest("role must be first, second or all", "role")
        ctx = _client_ctx(request, client_type="api", surface="api")
        pairs = signin.available_factors(principal, ctx, role=role_filter)
        return {"providers": [_serialize_provider(p, enrolled=e) for p, e in pairs]}

    try:
        body = await run_in_threadpool(_run)
    except BadRequest:
        raise
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


async def auth_factor_begin(request: Request):
    if (refused := await _refuse_web_token(request)) is not None:
        return refused
    if not _auth_on(request):
        return _module_off("enterprise")
    if (down := await _store_down()) is not None:
        return down
    body = await _json(request)
    provider_id = body.get("provider")
    if not isinstance(provider_id, str) or not provider_id.strip():
        raise BadRequest("provider is required", "provider")
    client = _opt(body, "client", str, "api")
    pkce_challenge = _opt(body, "pkce_challenge", str, "")
    redirect_uri = _opt(body, "redirect_uri", str, "")
    raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
        k: v for k, v in body.items() if k not in ("provider", "client", "pkce_challenge", "redirect_uri")
    }
    proof_or_init = _sanitize_proof(raw_proof)

    from ..enterprise import login_gate
    from ..enterprise.auth import registry, signin

    def _run():
        registry.ensure_builtins_loaded()
        registry.get(provider_id.strip())
        return signin.begin(
            provider_id.strip(), proof_or_init, ctx, pkce_challenge=pkce_challenge, redirect_uri=redirect_uri
        )

    try:
        ctx = await run_in_threadpool(lambda: _client_ctx(request, client_type=client, surface="api"))
        typed = str(proof_or_init.get("username") or "").strip() if isinstance(proof_or_init, dict) else ""
        place = await run_in_threadpool(lambda: signin.gate_place(ctx, username=typed)) if typed else signin.GatePlace()
        outcome = await _in_account_gate(login_gate, place, _run)
    except login_gate.GateFull:
        return _gate_full(_err(401, "invalid_credentials", "Invalid username or password", code="invalid_credentials"))
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    return _format_api_outcome(outcome, client_type=client)


def _is_redirect_federated(provider_id: str) -> bool:
    from ..enterprise.auth import registry
    from ..enterprise.auth.types import Kind

    registry.ensure_builtins_loaded()
    try:
        prov = registry.get(provider_id.strip())
    except KeyError:
        return False
    return prov.kind == Kind.FEDERATED and prov.ui.input_kind == "redirect"


async def auth_factor_verify(request: Request):
    if (refused := await _refuse_web_token(request)) is not None:
        return refused
    if not _auth_on(request):
        return _module_off("enterprise")
    if (down := await _store_down()) is not None:
        return down
    body = await _json(request)
    pending_ref = body.get("pending_ref") or body.get("mfa_token")
    provider_id = body.get("provider")
    if not isinstance(pending_ref, str) or not pending_ref.strip():
        raise BadRequest("pending_ref is required", "pending_ref")
    if not isinstance(provider_id, str) or not provider_id.strip():
        raise BadRequest("provider is required", "provider")
    raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
        k: v for k, v in body.items() if k not in ("pending_ref", "mfa_token", "provider")
    }
    proof = _sanitize_proof(raw_proof)

    from ..enterprise import login_gate
    from ..enterprise.auth import registry, signin

    def _run():
        registry.ensure_builtins_loaded()
        registry.get(provider_id.strip())
        return signin.continue_step(pending_ref.strip(), provider_id.strip(), proof, ctx)

    try:
        ctx = await run_in_threadpool(lambda: _client_ctx(request, client_type="api", surface="api"))
        if await run_in_threadpool(_is_redirect_federated, provider_id):
            try:
                event_sink.emit(
                    "auth.login_failed",
                    {"type": "hub", "id": provider_id.strip()},
                    {"username": "", "method": provider_id.strip(), "ip": ctx.client_ip, "reason": "factor_not_applicable"},
                )
            except Exception:  # noqa: BLE001
                pass
            return _err(400, "factor_not_applicable", "this sign-in completes on the provider's return page", code="factor_not_applicable")
        typed = str(proof.get("username") or "").strip() if isinstance(proof, dict) else ""
        place = await run_in_threadpool(lambda: signin.gate_place(ctx, username=typed, pending_ref=pending_ref.strip()))
        outcome = await _in_account_gate(login_gate, place, _run)
    except login_gate.GateFull:
        return _gate_full(_err(401, "invalid_credentials", "Invalid username or password", code="invalid_credentials"))
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    return _format_api_outcome(outcome)


async def auth_factors_list(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    principal = getattr(request.state, "principal", None)
    if principal is None or getattr(principal, "type", None) != "user":
        return _err(403, "forbidden", "enterprise user session required")

    def _run():
        from .. import enterprise
        from ..enterprise.auth import registry

        registry.ensure_builtins_loaded()
        pol = enterprise.policy.load_policy()
        ctx = _client_ctx(request, client_type="api", surface="api")
        provs = registry.available(None, pol, ctx)
        tok = getattr(request.state, "token", "") or ""
        creds = enterprise.users.list_credentials(principal.id, session_token=tok)
        return {
            "credentials": [_serialize_credential(c) if not isinstance(c, dict) else c for c in creds],
            "providers": [_serialize_provider(p) for p in provs],
        }

    return JSONResponse(await run_in_threadpool(_run), headers={"Cache-Control": "no-store"})


async def auth_factor_enrol_begin(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    principal = getattr(request.state, "principal", None)
    if principal is None or getattr(principal, "type", None) != "user":
        return _err(403, "forbidden", "enterprise user session required")
    body = await _json(request)
    provider_id = body.get("provider")
    if not isinstance(provider_id, str) or not provider_id.strip():
        raise BadRequest("provider is required", "provider")
    req_data = _sanitize_proof({k: v for k, v in body.items() if k != "provider"})
    req_data["enterprise_session"] = getattr(request.state, "token", "") or ""

    def _run():
        from ..enterprise.auth import registry, signin

        registry.ensure_builtins_loaded()
        registry.get(provider_id.strip())
        ctx = _client_ctx(request, client_type="api", surface="api")
        return signin.enrol_begin(principal, provider_id.strip(), req_data, ctx)

    try:
        ch = await run_in_threadpool(_run)
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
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


async def auth_factor_enrol_confirm(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    principal = getattr(request.state, "principal", None)
    if principal is None or getattr(principal, "type", None) != "user":
        return _err(403, "forbidden", "enterprise user session required")
    body = await _json(request)
    provider_id = body.get("provider")
    if not isinstance(provider_id, str) or not provider_id.strip():
        raise BadRequest("provider is required", "provider")
    raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
        k: v for k, v in body.items() if k != "provider"
    }
    proof = _sanitize_proof(raw_proof)
    proof.pop("recovery_codes", None)
    proof["enterprise_session"] = getattr(request.state, "token", "") or ""
    proof["session_id"] = principal.session_id or ""

    def _run():
        from ..enterprise.auth import registry, signin

        registry.ensure_builtins_loaded()
        registry.get(provider_id.strip())
        ctx = _client_ctx(request, client_type="api", surface="api")
        return signin.enrol_finish(principal, provider_id.strip(), proof, ctx)

    try:
        cred = await run_in_threadpool(_run)
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    resp = {"ok": True, "credential": _serialize_credential(cred)}
    codes = proof.get("recovery_codes") or getattr(cred, "recovery_codes", None)
    if codes:
        resp["recovery_codes"] = list(codes)
    return JSONResponse(resp, headers={"Cache-Control": "no-store"})


async def auth_factor_revoke(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    principal = getattr(request.state, "principal", None)
    if principal is None or getattr(principal, "type", None) != "user":
        return _err(403, "forbidden", "enterprise user session required")
    cred_id = (request.path_params.get("credential_id") or "").strip()
    if not cred_id:
        raise BadRequest("credential_id is required", "credential_id")
    try:
        body = await http_body.read_json_object(request, http_body.DEFAULT_JSON_CAP, allow_empty=True)
    except http_body.BadBody as e:
        raise BadRequest(str(e)) from None
    target_user_id = _opt(body, "user_id", str, "") or principal.id
    proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
        k: v for k, v in body.items() if k != "user_id"
    }
    proof = {**_sanitize_proof(proof), "enterprise_session": getattr(request.state, "token", "") or ""}

    def _run():
        from ..enterprise.auth import signin

        ctx = _client_ctx(request, client_type="api", surface="api")
        signin.revoke_credential(principal, target_user_id, cred_id, proof, ctx)

    try:
        await run_in_threadpool(_run)
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    return JSONResponse({"ok": True, "revoked": True}, headers={"Cache-Control": "no-store"})


async def auth_step_up_begin(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    principal = getattr(request.state, "principal", None)
    if principal is None or getattr(principal, "type", None) != "user":
        return _err(403, "forbidden", "enterprise user session required")
    provider_id = (await _json(request)).get("provider")
    if not isinstance(provider_id, str) or not provider_id.strip():
        raise BadRequest("provider is required", "provider")

    def _run():
        from ..enterprise.auth import registry, signin

        registry.ensure_builtins_loaded()
        registry.get(provider_id.strip())
        ctx = _client_ctx(request, client_type="api", surface="api")
        return signin.step_up_begin(principal, provider_id.strip(), ctx)

    try:
        ch = await run_in_threadpool(_run)
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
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


async def auth_step_up_verify(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    principal = getattr(request.state, "principal", None)
    if principal is None or getattr(principal, "type", None) != "user":
        return _err(403, "forbidden", "enterprise user session required")
    body = await _json(request)
    provider_id = body.get("provider")
    if not isinstance(provider_id, str) or not provider_id.strip():
        raise BadRequest("provider is required", "provider")
    proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
        k: v for k, v in body.items() if k != "provider"
    }
    proof = {**_sanitize_proof(proof), "enterprise_session": getattr(request.state, "token", "") or ""}

    def _run():
        from ..enterprise.auth import registry, signin

        registry.ensure_builtins_loaded()
        registry.get(provider_id.strip())
        ctx = _client_ctx(request, client_type="api", surface="api")
        return signin.step_up_verify(principal, provider_id.strip(), proof, ctx)

    try:
        outcome = await run_in_threadpool(_run)
    except Exception as exc:  # noqa: BLE001
        return _map_factor_exception(exc)
    return _format_api_outcome(outcome)


async def auth_logout(request: Request):
    if not _auth_on(request):
        return _module_off("enterprise")
    user = getattr(request.state, "user", None)
    if user and user.get("session_id"):
        from .. import enterprise

        await run_in_threadpool(enterprise.sessions.revoke_session, user["session_id"])
        try:
            event_sink.emit(
                "auth.logout",
                {"type": "hub", "id": user.get("username") or ""},
                {"surface": "api"},
                actor={"type": "user", "id": user["id"], "name": user.get("username") or ""},
            )
        except Exception:
            pass
    return JSONResponse({"logged_out": True})


async def auth_approver(request: Request):
    device = getattr(request.state, "device", None)
    if not device or await run_in_threadpool(_device_kind, device, "web") != "web":
        return _err(403, "forbidden", "this route is for the web unit only")
    body = await _json(request)
    uid, approved_at = body.get("user_id"), body.get("approved_at", 0)
    token, recheck, approval = body.get("token"), body.get("recheck") is True, body.get("approval")
    if "aal" in body or "auth_method" in body:
        return JSONResponse({"approver": False})
    if not recheck and not (isinstance(token, str) and token and len(token) <= 512):
        return JSONResponse({"approver": False})
    if recheck and not (isinstance(approval, str) and approval and len(approval) <= 128):
        return JSONResponse({"approver": False})
    if (
        not _auth_on(request)
        or not isinstance(uid, str)
        or not uid
        or len(uid) > 64
        or isinstance(approved_at, bool)
        or not isinstance(approved_at, (int, float))
        or not math.isfinite(approved_at)
    ):
        return JSONResponse({"approver": False})
    ask = {"user_id": uid, "approved_at": approved_at, "recheck": True, "approval": approval} if recheck else {
        "user_id": uid, "approved_at": approved_at, "token": token
    }
    from .. import enterprise
    from ..enterprise.auth import helper_client

    def _check() -> dict:
        try:
            reply = helper_client.call("enterprise_approver_check", ask)
        except helper_client.HelperRefused as exc:
            if exc.status == 503:
                raise
            return {"approver": False}
        if reply.get("approver") is not True or enterprise.sessions.sessions_revoked_at(uid) > float(approved_at):
            return {"approver": False}
        stamp = reply.get("approval")
        return {"approver": True, **({"approval": stamp} if not recheck and isinstance(stamp, str) else {})}

    try:
        answer = await run_in_threadpool(_check)
    except Exception as exc:  # noqa: BLE001
        mapped = _auth_store_response(exc)
        if mapped is not None:
            return mapped
        answer = {"approver": False}
    return JSONResponse(answer)


async def auth_me(request: Request):
    from ..enterprise import rbac

    user = getattr(request.state, "user", None)
    if user is not None:
        return JSONResponse({
            "user": {
                "id": user.get("id") or "",
                "username": user.get("username") or user.get("name") or user.get("id") or "",
            },
            "role": user.get("role"),
            "permissions": await run_in_threadpool(rbac.advertised_permissions, user.get("permissions") or ()),
        })
    dev_id = getattr(request.state, "device", None)
    role = await run_in_threadpool(pairing.role_of, dev_id) if dev_id else None
    return JSONResponse({"device": dev_id, "role": role, "permissions": []})


ROUTES = (
    route("POST", "/api/auth/login", auth_login, auth_policy="public"),
    route("POST", "/api/auth/mfa/verify", auth_mfa_verify, auth_policy="public"),
    route("POST", "/api/auth/mfa/enroll", auth_mfa_enroll),
    route("POST", "/api/auth/mfa/confirm", auth_mfa_confirm),
    route("POST", "/api/auth/change-password", auth_change_password),
    route("POST", "/api/auth/exchange", auth_exchange, auth_policy="public"),
    route("GET", "/api/auth/factors/available", auth_factors_available, auth_policy="public"),
    route("POST", "/api/auth/factor/begin", auth_factor_begin, auth_policy="public"),
    route("POST", "/api/auth/factor/verify", auth_factor_verify, auth_policy="public"),
    route("GET", "/api/auth/factors", auth_factors_list),
    route("POST", "/api/auth/factors/enrol/begin", auth_factor_enrol_begin),
    route("POST", "/api/auth/factors/enrol/confirm", auth_factor_enrol_confirm),
    route("DELETE", "/api/auth/factors/{credential_id}", auth_factor_revoke),
    route("POST", "/api/auth/factors/{credential_id}/revoke", auth_factor_revoke),
    route("POST", "/api/auth/step-up/begin", auth_step_up_begin),
    route("POST", "/api/auth/step-up/verify", auth_step_up_verify),
    route("POST", "/api/auth/logout", auth_logout),
    route("GET", "/api/auth/me", auth_me),
    route("POST", "/api/auth/approver", auth_approver),
)
