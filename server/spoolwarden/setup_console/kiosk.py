"""Short-lived read-only inventory status grants for a separate display browser."""
from __future__ import annotations

from functools import wraps
import hashlib
from html import escape
import secrets
import threading
import time

import anyio
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .. import config, datastore_mode, demo, enterprise, languages, trusted
from ..enterprise import sessions
from ..inventory_backends import configured_client
from ..inventory_identity import authority_id
from ..inventory_port import inventory_provider
from .inventory_report_tab import public_row


class DisplayGrants:
    def __init__(self):
        self.lock = threading.Lock()  # Make exchange, revocation and expiry atomic.
        self.pending = {}  # Only digests of short-lived single-use pairing codes.
        self.active = {}  # Only digests of read-only display credentials.

    def mint(self, authority, issuer):
        now = time.monotonic()
        with self.lock:
            for table in (self.pending, self.active):
                for k in [k for k, row in table.items() if row[0] <= now]:
                    del table[k]
            if len(self.active) + len(self.pending) >= 64:
                raise ValueError("Revoke unused displays before pairing another.")
            code = secrets.token_urlsafe(18)
            self.pending[_digest(code)] = (now + 300, authority, issuer)
            return code

    def exchange(self, code):
        with self.lock:
            entry = self.pending.pop(_digest(code), None)
            if not entry or entry[0] <= time.monotonic():
                return None
            token = secrets.token_urlsafe(32)
            self.active[_digest(token)] = (time.monotonic() + 3600, *entry[1:])
            return token

    def lookup(self, token):
        with self.lock:
            entry = self.active.get(_digest(token))
            return entry if entry and entry[0] > time.monotonic() else None

    def revoke(self):
        with self.lock:
            self.pending.clear()
            self.active.clear()


def _digest(raw):
    return hashlib.sha256(raw.encode()).digest() if isinstance(raw, str) and 0 < len(raw) <= 100 else None


def _scope(cfg):
    return authority_id(cfg), enterprise.auth_enabled(), demo.is_on()


def _issuer(request):
    user = getattr(request.state, "enterprise_user", None)
    if user:
        return _digest(sessions.session_token(request.cookies))
    return None


def _status(entry, page):
    cfg = config.load()
    _, scope, issuer = entry
    if _scope(cfg) != scope:
        return None
    if issuer is not None:
        from ..enterprise import store
        with store.get("service").read.user(issuer, consistency="fresh") as (_, row):
            user = sessions.user_row_to_session_dict(row) if row else None
            if (not user or user.get("restrictions") or not page._rbac_allowed(user, "POST", "/setup/api/kiosk/issue")
                    or not page._rbac_allowed(user, "GET", "/setup/api/spools")):
                return None
    rows = inventory_provider(configured_client(cfg)).list_spools()
    count = sum(1 for r in rows if public_row(r) and public_row(r.get("filament") or {}) and
                public_row((r.get("filament") or {}).get("vendor") or {}) and getattr(r, "authority", scope[0]) == scope[0])
    if _scope(config.load()) != scope:
        return None
    return {"active_spools": count}


def control_routes(page):
    grants = page.display_grants = DisplayGrants()
    async def issue(request, body):
        from ..setup_page import Refused
        user = getattr(request.state, "enterprise_user", None)
        # with multi-user login off there is no sign-in: the setup code the guard checked pairs the display
        if getattr(request.state, "multiuser_login", False) and user is None:
            raise Refused(403, "Sign in to pair a display.")
        if user and not await anyio.to_thread.run_sync(page._rbac_allowed, user, "GET", "/setup/api/spools"):
            raise Refused(403, "Inventory permission required.")
        issuer = _issuer(request)
        if user and not issuer:
            raise Refused(403, "Sign in again to pair a display.")
        try:
            code = await anyio.to_thread.run_sync(lambda: grants.mint(_scope(config.load()), issuer))
        except ValueError as exc:
            raise Refused(409, str(exc)) from None
        page.audit(request, "read-only display pairing issued")
        return {"pairing_code": code}
    async def revoke(request, body):
        grants.revoke()
        page.audit(request, "read-only display sessions revoked")
        return {"ok": True}
    return [("/kiosk/issue", page.guard(issue, write=True), "POST"), ("/kiosk/revoke", page.guard(revoke, write=True), "POST")]


def display_routes(page):
    from ..setup_page.auth_gate import (
        _is_store_unavailable,
        _root_recovery_hint,
        db_unavailable_body,
        db_unavailable_headers,
        db_unavailable_page_text,
    )
    from ..setup_page.proxy import auth_settings
    from ..setup_page.refusal_log import log_refusal
    from ..setup_page.shell_html import come_back
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
               "Content-Security-Policy": "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"}
    def with_refusal_response(handler, *, html=False):
        @datastore_mode.one_settings_reading
        @wraps(handler)
        async def route(request):
            try:
                response = await handler(request)
                log_refusal(request, response)
                return response
            except Exception as exc:
                refused = datastore_mode.refusal_from(exc)
                reply_headers = headers  # the headers of the 503; a database outage or busy answer adds its own
                if refused is not None:
                    fields = datastore_mode.refusal_fields(refused)
                    hint = _root_recovery_hint(exc)
                    fields["error"] = fields["message"] + hint
                    text = f"{fields['message']} {fields['action']}{hint}"
                elif _is_store_unavailable(exc):
                    text, fields = db_unavailable_page_text(exc), db_unavailable_body(exc)
                    reply_headers = {**headers, **db_unavailable_headers(exc)}
                else:
                    raise
                response = (HTMLResponse(f"<!doctype html>{come_back(request.url.query)}<p>{escape(text)}</p>", 503, headers=reply_headers) if html
                            else JSONResponse(fields, 503, headers=reply_headers))
                log_refusal(request, response, fields["code"])
                return response
        return route

    def plain_display(request):
        if not (page._lan(request) and page._host_ok(request)):
            return False
        auth_settings()     # a display has no session to check, so damaged settings refuse here
        return (not (sessions.session_token(request.cookies) or trusted.cookie_token(request.cookies)) and
                not any(k in request.headers for k in ("authorization", "x-setup-code")))
    async def view(request):
        if not await anyio.to_thread.run_sync(plain_display, request):
            return HTMLResponse("Open this display in a separate signed-out browser.", 403, headers=headers)
        lang = await anyio.to_thread.run_sync(languages.language_for, request)
        lang = escape(lang, quote=True)
        override = f'<script src="/setup/api/strings/{lang}.js"></script>' if lang != "en" else ""
        return HTMLResponse(f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" '
                            'content="width=device-width,initial-scale=1"><title>Spoolwarden</title></head><body><main></main>'
                            f'<link rel="stylesheet" href="/setup/shared/tokens.css"><link rel="stylesheet" href="/setup/shared/components.css">'
                            f'<script src="/setup/shared/strings.js"></script>{override}<script type="module" '
                            'src="/setup/setup_display.js"></script></body></html>', headers=headers)
    async def api(request):
        denied = JSONResponse({"expired": True}, 401, headers=headers)
        if not await anyio.to_thread.run_sync(plain_display, request):
            return denied
        grants = page.display_grants
        if request.method == "POST":
            if await anyio.to_thread.run_sync(enterprise.auth_enabled):
                from ..setup_page.auth_gate import check_admin_allowlist
                refusal = await check_admin_allowlist(page, request)
                if refusal is not None:
                    return refusal
            if not page._origin_ok(request):
                return denied
            code = request.headers.get("x-display-pairing")
            token = grants.exchange(code)
            return JSONResponse({"session": token}, headers=headers) if token else denied
        token = request.headers.get("x-display-session")
        entry = grants.lookup(token)
        if not entry:
            return denied
        value = await anyio.to_thread.run_sync(_status, entry, page)
        return JSONResponse(value, headers=headers) if value is not None and grants.lookup(token) else denied
    return [Route("/setup/display", with_refusal_response(view, html=True), methods=["GET"]),
            Route("/setup/api/display/status", with_refusal_response(api), methods=["GET", "POST"])]
