"""Certificate, CA bundle, and ACME routes for Setup Console Enterprise."""
from __future__ import annotations

import copy

import anyio
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from ... import demo
from ...enterprise import policy, users
from .context import (
    EnterpriseRouteCtx,
    _MAX_PEM_BYTES,
    _bool_field,
    _int_field,
    _str_field,
)


async def certs_get(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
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
        r = await ctx.page._helper({"op": "cert_info"})
        ca_installed = await anyio.to_thread.run_sync(lambda: bool(users.get_secret("ca_bundle")))
        return {"cert": r.get("cert"), "ca_installed": ca_installed, "acme": acme_out}
    except Exception as exc:
        from ...enterprise.store import break_glass
        from ...setup_page import _is_store_unavailable
        if not (_is_store_unavailable(exc) and break_glass.is_active()):
            raise
        pol = copy.deepcopy(policy.DEFAULTS)
        toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
        acme_cfg = dict(pol.get("acme") or {})
        acme_out = {**acme_cfg, "enabled": bool(toggles.get("acme_enabled", False))}
        cert_info = None
        try:
            r = await ctx.page._helper({"op": "cert_info"})
            cert_info = r.get("cert")
        except Refused:
            pass
        return {"cert": cert_info, "ca_installed": False, "acme": acme_out, "db_unavailable": True, "break_glass": True}


async def certs_renew(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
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
    r = await ctx.page._helper({
        "op": "cert_renew_self",
        "code": body.get("code", ""),
        "extra_dns": extra_dns or [],
        "days": days,
    })
    cert_info = r.get("cert") or {}
    ctx.emit(
        "cert.changed",
        {"type": "hub", "id": "tls"},
        {
            "action": "renewed",
            "subject": str(cert_info.get("subject") or ""),
            "expires": str(cert_info.get("not_after") or ""),
            "fingerprint": str(cert_info.get("sha256_fingerprint") or cert_info.get("fingerprint") or ""),
        },
    )
    ctx.page.audit(request, "Hub TLS certificate renewed")
    return {"ok": True, "cert": r.get("cert")}


async def certs_csr(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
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
    r = await ctx.page._helper({
        "op": "cert_csr",
        "code": body.get("code", ""),
        "cn": cn,
        "sans": sans or [],
        "key_type": key_type,
    })
    ctx.emit(
        "cert.changed",
        {"type": "hub", "id": "tls"},
        {"action": "csr_generated", "subject": cn, "expires": "", "fingerprint": ""},
    )
    ctx.page.audit(request, "Hub TLS CSR generated")
    return {"ok": True, "csr": r.get("csr", "")}


async def certs_upload(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and caller.get("role") != "administrator":
        raise Refused(403, "only administrators may upload Hub TLS certificates")
    cert_pem = _str_field(body, "cert", required=True, max_len=_MAX_PEM_BYTES)
    key_pem = _str_field(body, "key", max_len=_MAX_PEM_BYTES)
    chain_pem = _str_field(body, "chain", max_len=_MAX_PEM_BYTES)
    r = await ctx.page._helper({
        "op": "cert_upload",
        "code": body.get("code", ""),
        "cert": cert_pem,
        "key": key_pem,
        "chain": chain_pem,
    })
    cert_info = r.get("cert") or {}
    ctx.emit(
        "cert.changed",
        {"type": "hub", "id": "tls"},
        {
            "action": "uploaded",
            "subject": str(cert_info.get("subject") or ""),
            "expires": str(cert_info.get("not_after") or ""),
            "fingerprint": str(cert_info.get("sha256_fingerprint") or cert_info.get("fingerprint") or ""),
        },
    )
    ctx.page.audit(request, "Hub TLS certificate uploaded")
    return {"ok": True, "cert": r.get("cert")}


async def certs_ca(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and caller.get("role") != "administrator":
        raise Refused(403, "only administrators may update the enterprise CA bundle")
    remove = _bool_field(body, "remove") is True
    ca_pem = _str_field(body, "ca_pem", max_len=_MAX_PEM_BYTES) or _str_field(body, "ca", max_len=_MAX_PEM_BYTES)
    if not remove and not ca_pem:
        raise Refused(400, "ca_pem is required", field="ca_pem")
    from ...enterprise import siem
    await anyio.to_thread.run_sync(siem.notice_secret_change, "ca_bundle")    # the SIEM's TLS trust changes
    r = await ctx.page._helper({
        "op": "cert_ca_bundle",
        **({"ldap_bind_password": body["ldap_bind_password"]}
           if isinstance(body.get("ldap_bind_password"), str) and body["ldap_bind_password"] else {}),
        "code": body.get("code", ""),
        "delete": remove,
        "bundle": None if remove else ca_pem,
    })
    ctx.emit(
        "cert.changed",
        {"type": "hub", "id": "ca"},
        {"action": "ca_removed" if remove else "ca_installed", "subject": "", "expires": "", "fingerprint": ""},
    )
    ctx.page.audit(request, "Enterprise CA bundle updated")
    # a CA change with a stored LDAP bind password removes it unless a fresh one came along (F-071)
    return {"ok": True, "ca_installed": not remove,
            "ldap_bind_password_cleared": bool((r or {}).get("ldap_bind_password_cleared"))}


async def acme_save(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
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
    from ...enterprise import siem
    before = await anyio.to_thread.run_sync(lambda: policy.load_policy(apply_break_glass=False))
    saved_pol = before
    if acme_patch or enabled is not None:
        saved_pol = (await ctx.page._helper(req)).get("policy") or before
    ctx.emit("enterprise.policy_changed", {"type": "hub", "id": "acme"},
             {"setting": "acme", "state": "saved", "changes": siem.policy_changes(before, saved_pol) or None})
    ctx.page.audit(request, "enterprise ACME configuration saved")
    return {"ok": True}


async def acme_renew(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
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
    from ...enterprise import acme_client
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
    r = await ctx.page._helper({
        "op": "cert_upload",
        "code": body.get("code", ""),
        "cert": res["cert_pem"],
        "key": res["key_pem"],
    })
    info = r.get("cert") or {}
    ctx.emit(
        "cert.changed",
        {"type": "hub", "id": "tls"},
        {
            "action": "acme_renewed",
            "subject": str(info.get("subject") or ""),
            "expires": str(info.get("not_after") or ""),
            "fingerprint": str(info.get("sha256_fingerprint") or info.get("fingerprint") or ""),
        },
    )
    ctx.page.audit(request, "Hub TLS certificate renewed via ACME")
    return {"ok": True, "cert": info}


async def acme_challenge(request: Request):
    from ...enterprise import acme_client
    token = request.path_params.get("token", "")
    key_auth = await anyio.to_thread.run_sync(acme_client.get_challenge, token)
    if key_auth is None:
        return Response("not found", status_code=404, media_type="text/plain")
    return Response(key_auth, status_code=200, media_type="text/plain")


def acme_routes(ctx: EnterpriseRouteCtx) -> list[Route]:
    return [Route("/.well-known/acme-challenge/{token}", acme_challenge, methods=["GET"])]


# the body of the certificate upload (certificate, key, chain): their declared PEM sizes plus room for the JSON
# escapes; the page's default 16 KiB refused a typical chain (RTA-X0165)
CERT_UPLOAD_BODY_LIMIT = 3 * _MAX_PEM_BYTES + 128 * 1024
# the body of the CA bundle save: one PEM field plus room for the JSON escapes and the LDAP bind password (RTA-X0165)
CA_BUNDLE_BODY_LIMIT = _MAX_PEM_BYTES + 64 * 1024

ROUTE_SPECS = (
    ("/enterprise/certs", certs_get, "GET", False),
    ("/enterprise/certs/renew", certs_renew, "POST", True),
    ("/enterprise/certs/csr", certs_csr, "POST", True),
    ("/enterprise/certs/upload", certs_upload, "POST", True),
    ("/enterprise/certs/ca", certs_ca, "POST", True),
    ("/enterprise/acme", acme_save, "POST", True),
    ("/enterprise/acme/renew", acme_renew, "POST", True),
)
