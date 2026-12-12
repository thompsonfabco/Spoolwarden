"""Authenticated subscription administration and sanitized delivery receipts."""
from __future__ import annotations

import hashlib

import anyio

from .. import webhook_transport, webhooks


def routes(page):
    async def manage(request, body):
        from ..setup_page import Refused
        if not await page._is_unlocked(request, propagate_explicit_refusal=True) and not (
                request.method == "POST" and not getattr(request.state, "enterprise_on", False)):
            raise Refused(403, "Unlock the Hub to manage webhook subscriptions.")
        ent = bool(getattr(request.state, "enterprise_on", False))
        issuer = None
        if ent:
            from ..enterprise import sessions
            user = getattr(request.state, "enterprise_user", None)
            if not user or not await anyio.to_thread.run_sync(page._rbac_allowed, user, "POST", "/setup/api/webhooks"):
                raise Refused(403, "Administrator permission required.")
            token = sessions.session_token(request.cookies)
            if not token:
                raise Refused(403, "Sign in to manage subscriptions.")
            issuer = hashlib.sha256(token.encode()).digest()
        if request.method == "GET":
            return await anyio.to_thread.run_sync(webhooks.view)
        try:
            result = await anyio.to_thread.run_sync(lambda: webhooks.configure(body, ent=ent, issuer=issuer))
        except webhook_transport.Refusal as exc:  # written for the form: say which field to fix
            raise Refused(400, str(exc)) from None
        except (ValueError, OSError):
            raise Refused(400, "Check the subscription version, selected events and permitted HTTPS destination.") from None
        page.audit(request, "webhook subscription configuration changed")
        return result
    return [("/webhooks", page.guard(manage), "GET"), ("/webhooks", page.guard(manage, write=True), "POST")]
