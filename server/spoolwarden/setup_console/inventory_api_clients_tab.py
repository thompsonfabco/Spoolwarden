"""The "API clients" screen of the console (plan 3.3, 5.2): the tools on the home network that may use the compatible
inventory API, at `#inventory/api-clients`. The list is the access control (those tools send no credentials), so the
addresses show only behind the setup code and every call is a POST that carries it.

    POST inventory/api-clients/list {code}                         the entries (helper op inventory_api_clients, `list`)
    POST inventory/api-clients/add {code, address, name}           add one; a new client always reads only (no role is taken)
    POST inventory/api-clients/remove {code, address}              take one off the list
    POST inventory/api-clients/role {code, address, role}          change what one may do
Each answer is `{bind, clients: [{address, name, role}]}`; a listener that could not follow the saved list adds
`listener_error`, and a Hub not yet on the built-in inventory adds `note` (the list is saved and takes effect later).
The Hub API's read-only twin is GET /api/inventory/api-clients (names and roles, no addresses).
"""
from __future__ import annotations


def routes(page) -> list[tuple]:
    from ..setup_page import Refused

    def text(body, key: str) -> str:
        value = body.get(key, "")
        if not isinstance(value, str):
            raise Refused(400, f"{key} must be text", field=key)
        return value

    def change(kind: str):
        async def handler(request, body):
            req = {"op": "inventory_api_clients", "code": body.get("code", ""), "change": kind}
            if kind != "list":
                req["address"] = text(body, "address")
            if kind == "add":
                req["name"] = text(body, "name")
            if kind in ("add", "role") and (kind == "role" or "role" in body):
                req["role"] = text(body, "role")
            reply = await page._helper(req)
            if kind != "list":
                page.audit(request, f"API client {kind}" + ("" if reply.get("listener_error") is None else " (listener not updated)"))
            return {k: reply[k] for k in ("bind", "clients", "listener_error", "note") if k in reply}
        return handler

    return [("/inventory/api-clients/list", page.guard(change("list"), write="helper"), "POST"),
            ("/inventory/api-clients/add", page.guard(change("add"), write="helper"), "POST"),
            ("/inventory/api-clients/remove", page.guard(change("remove"), write="helper"), "POST"),
            ("/inventory/api-clients/role", page.guard(change("role"), write="helper"), "POST")]
