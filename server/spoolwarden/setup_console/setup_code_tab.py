"""A new setup code from Settings > Security, in two steps so that a lost answer locks nobody out.

    POST setup-code/new {code}                              a new code, its end and a proof; nothing is changed
    POST setup-code/use {code, new, expires, proof}         take it into use

`code` is the typed current code; the root helper refuses a trusted computer's cookie in its place. The new code goes out
only in the answer to `new`, never into the audit line.
"""
from __future__ import annotations


def routes(page) -> list[tuple]:
    from ..setup_page import Refused

    hw = lambda fn: page.guard(fn, write="helper")  # noqa: E731

    def _code(body) -> str:
        code = body.get("code", "")
        if not isinstance(code, str):
            raise Refused(400, "code must be text", field="code")
        return code

    async def new(request, body):
        r = await page._helper({"op": "setup_code_new", "code": _code(body)})
        page.audit(request, "new setup code offered")
        return {"ok": True, "new": r["new"], "expires": r["expires"], "proof": r["proof"]}

    async def use(request, body):
        await page._helper({"op": "setup_code_use", "code": _code(body), "new": body.get("new"),
                            "expires": body.get("expires"), "proof": body.get("proof")})
        page.audit(request, "setup code changed")
        return {"ok": True}

    return [("/setup-code/new", hw(new), "POST"), ("/setup-code/use", hw(use), "POST")]
