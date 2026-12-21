"""Enterprise authentication, RBAC, SSO (LDAP / SAML / OIDC), certificate management, and activity routes."""
from __future__ import annotations

import functools

import anyio
from starlette.requests import Request
from starlette.routing import Route

from ... import config, demo, modules
from ..texts import say
from . import (
    context,
    routes_audit_siem,
    routes_auth,
    routes_certs,
    routes_policy,
    routes_roles,
    routes_sso,
    routes_store,
    routes_users,
)
from .context import (
    EnterpriseRouteCtx,
    SESSION_COOKIE,
    _CONSENT,
    _SSO_NONCE_COOKIE,
    _SSO_UI_META,
    _emit,
    _pop_sso_ui_meta,
    _safe_redirect_uri,
    _sanitize_proof,
    _store_sso_ui_meta,
    _with_sso_error,
    verify_session,
)
from .routes_audit_siem import _before_audit_change
from .routes_sso import _reauth_aal

ROUTE_SPECS = (
    *routes_policy.ROUTE_SPECS,
    *routes_users.ROUTE_SPECS,
    *routes_roles.ROUTE_SPECS,
    *routes_sso.ROUTE_SPECS,
    *routes_audit_siem.ROUTE_SPECS,
    *routes_certs.ROUTE_SPECS,
    *routes_store.ROUTE_SPECS,
)

# routes whose body may exceed the page's default cap, by (path, method)
BODY_LIMITS = {
    ("/enterprise/saml/idp-metadata", "POST"): routes_sso.IDP_METADATA_BODY_LIMIT,
    ("/enterprise/certs/upload", "POST"): routes_certs.CERT_UPLOAD_BODY_LIMIT,
    ("/enterprise/certs/ca", "POST"): routes_certs.CA_BUNDLE_BODY_LIMIT,
}

AUTH_ROUTE_SPECS = (
    *routes_auth.AUTH_ROUTE_SPECS,
    *routes_sso.AUTH_ROUTE_SPECS,
)


def _enterprise_on() -> bool:
    from ... import datastore_mode      # a converted Hub keeps its account and sign-in pages

    return datastore_mode.enterprise_auth_forced() or "enterprise" in modules.enabled(config.load())


def _bind_console(ctx: EnterpriseRouteCtx, fn):
    @functools.wraps(fn)
    async def _handler(request, body):
        # a Hub with Enterprise off (or never set up) has no store to ask: the documented module-off reply, as the
        # device API gives, not 503 ent_db_unavailable (RTA-X0001)
        if not await anyio.to_thread.run_sync(_enterprise_on):
            from ...setup_page import Refused
            raise Refused(409, say("common_feature_off", feature=modules.MODULES["enterprise"].title),
                          code="module_off", module="enterprise")
        return await fn(ctx, request, body)

    return _handler


def _bind_auth(ctx: EnterpriseRouteCtx, fn):
    @functools.wraps(fn)
    async def _handler(request: Request):
        return await fn(ctx, request)

    return _handler


def _auth_endpoints(page) -> list[tuple]:
    """Auth endpoints mounted both at root (`/auth/*`) and under `/setup/api/auth/*`."""
    ctx = EnterpriseRouteCtx(page)
    return [
        (path, ctx.guard_auth(_bind_auth(ctx, fn), **guard_kw), method)
        for path, fn, method, guard_kw in AUTH_ROUTE_SPECS
    ]


def routes(page) -> list[tuple]:
    """Setup Console routes mounted under `/setup/api` by `setup_console/__init__.py`."""
    ctx = EnterpriseRouteCtx(page)
    table = [
        (path,
         ctx.w(_bind_console(ctx, fn), BODY_LIMITS.get((path, method))) if write else ctx.g(_bind_console(ctx, fn)),
         method)
        for path, fn, method, write in ROUTE_SPECS
    ]
    return table + _auth_endpoints(page)


def auth_routes(page) -> list[Route]:
    """Root-level `/auth/*`, `/api/auth/saml/*`, ACME challenge, and SCIM v2 routes mounted by `setup_page.py`."""
    ctx = EnterpriseRouteCtx(page)
    endpoints = _auth_endpoints(page)
    base = [Route(path, fn, methods=[method]) for path, fn, method in endpoints]
    by_key = {(path, method): fn for path, fn, method in endpoints}
    aliases = [
        Route("/api/auth/saml/metadata", by_key[("/auth/saml/metadata.xml", "GET")], methods=["GET"]),
        Route("/api/auth/saml/acs", by_key[("/auth/saml/acs", "POST")], methods=["POST"]),
        Route("/api/auth/saml/slo", by_key[("/auth/saml/logout", "GET")], methods=["GET"]),
        Route("/api/auth/saml/slo", by_key[("/auth/saml/logout", "POST")], methods=["POST"]),
    ]
    return base + aliases + routes_certs.acme_routes(ctx) + routes_users.scim_routes(ctx)


__all__ = [
    "AUTH_ROUTE_SPECS",
    "EnterpriseRouteCtx",
    "ROUTE_SPECS",
    "SESSION_COOKIE",
    "_CONSENT",
    "_SSO_NONCE_COOKIE",
    "_SSO_UI_META",
    "_before_audit_change",
    "_emit",
    "_pop_sso_ui_meta",
    "_reauth_aal",
    "_safe_redirect_uri",
    "_sanitize_proof",
    "_store_sso_ui_meta",
    "_with_sso_error",
    "auth_routes",
    "context",
    "demo",
    "routes",
    "verify_session",
]
