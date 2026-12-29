"""Trusted computers on the Devices tab: `trusted.py` has what it means. The root helper keeps them and checks them.

    GET  trust                       is this browser trusted, and is the feature on
    POST trust {code[, name]}        trust this browser: only with the setup code typed, never with a trusted cookie
    POST trust/list {code}           the list
    POST trust/{id}/rename {code, name}  trust/{id}/revoke {code}  trust/revoke_all {code}
    POST trust/enabled {code, enabled}   the off switch: off forgets them all

While Enterprise policy decides the switch, GET trust answers `governed: true` and turning it on is refused (409); turning it
off and forgetting computers still work, because they only take trust away.

The cookie goes out only in Set-Cookie: a reply's body never holds the token. `code` is either the typed code or, when a trusted
browser sends none, its cookie (SetupPage.guard).
"""
from __future__ import annotations

import anyio

from .. import modules, security_limits, security_view, trusted


def _auth_on(cfg: dict) -> bool:
    """A sign-in gate applies Enterprise rules: the module flag in `cfg`, or the database mode per request."""
    from .. import enterprise
    return enterprise.auth_enabled(on="enterprise" in modules.enabled(cfg))


def routes(page) -> list[tuple]:
    from ..setup_page import Refused, _public_policy, _toggles_from_public
    from ..setup_page.proxy import auth_settings

    hw = lambda fn: page.guard(fn, write="helper")  # noqa: E731

    def device_id(request) -> str:
        did = request.path_params["id"]
        if not trusted.ID.fullmatch(did):
            raise Refused(404, "no such trusted computer")
        return did

    async def closed():
        """The answer that offers nothing; it still names the days, which the page's texts show."""
        days = await anyio.to_thread.run_sync(security_limits.shown_trusted_days)
        return {"enabled": False, "trusted": False, "id": None, "name": None, "expires": None, "days": days}

    async def state(request, body):
        cfg = await anyio.to_thread.run_sync(auth_settings)
        if _auth_on(cfg):
            pub = await anyio.to_thread.run_sync(_public_policy)
            toggles = _toggles_from_public(pub) if pub is not None else {}
            if security_view.governed(security_view.row("trusted"), toggles):
                return {**await closed(), "governed": True}
        token = trusted.cookie_token(request.cookies)
        try:
            return await page._helper({"op": "trust_status", "token": token if isinstance(token, str) else None})
        except Refused:            # no helper yet: the page still works, with the code
            return await closed()

    def _code(body) -> str:
        code = body.get("code", "")
        if not isinstance(code, str):
            raise Refused(400, "code must be text", field="code")
        return code

    async def add(request, body):
        code = _code(body)
        if code.startswith(trusted.PREFIX):
            raise Refused(403, "type the setup code to trust another browser")
        name = body.get("name") or trusted.name_from_agent(request.headers.get("user-agent"))
        r = await page._helper({"op": "trust_add", "code": code, "name": name})
        request.state.set_trust = r["token"]
        page.audit(request, f"computer {r['id']} trusted")
        return {"ok": True, "id": r["id"], "name": trusted.clean_name(name)}

    async def listing(request, body):
        r = await page._helper({"op": "trust_list", "code": _code(body)})
        return {"enabled": r["enabled"], "devices": r["devices"], "this": r.get("this")}

    async def rename(request, body):
        did = device_id(request)
        await page._helper({"op": "trust_rename", "code": _code(body), "id": did, "name": body.get("name")})
        page.audit(request, f"trusted computer {did} renamed")
        return {"ok": True}

    async def revoke(request, body):
        did = device_id(request)
        r = await page._helper({"op": "trust_revoke", "code": _code(body), "id": did})
        request.state.clear_trust = bool(r.get("self"))
        page.audit(request, f"trusted computer {did} revoked")
        return {"ok": True, "self": bool(r.get("self"))}

    async def revoke_all(request, body):
        r = await page._helper({"op": "trust_revoke_all", "code": _code(body)})
        request.state.clear_trust = bool(trusted.cookie_token(request.cookies))
        page.audit(request, f"all trusted computers revoked ({r.get('count', 0)})")
        return {"ok": True, "count": r.get("count", 0)}

    async def set_enabled(request, body):
        on = body.get("enabled")
        if not isinstance(on, bool):
            raise Refused(400, "enabled must be true or false")
        if on:
            cfg = await anyio.to_thread.run_sync(auth_settings)
            toggles = await anyio.to_thread.run_sync(security_view.policy_toggles, modules.enabled(cfg))
            if toggles and security_view.governed(security_view.row("trusted"), toggles):     # not readable: the helper decides
                raise Refused(409, "Set by Enterprise policy")
        r = await page._helper({"op": "trust_enabled", "code": _code(body), "enabled": on})
        if not on:
            request.state.clear_trust = bool(trusted.cookie_token(request.cookies))
        page.audit(request, f"trusted computers turned {'on' if on else 'off'}")
        return {"ok": True, "enabled": on, "forgotten": r.get("forgotten", 0)}

    return [("/trust", page.guard(state), "GET"), ("/trust", hw(add), "POST"), ("/trust/list", hw(listing), "POST"),
            ("/trust/revoke_all", hw(revoke_all), "POST"), ("/trust/enabled", hw(set_enabled), "POST"),
            ("/trust/{id}/rename", hw(rename), "POST"), ("/trust/{id}/revoke", hw(revoke), "POST")]
