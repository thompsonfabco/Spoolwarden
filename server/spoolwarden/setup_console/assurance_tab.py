"""Restricted operations evidence for the Hub Checks section."""
import anyio

from .. import operations_assurance as assurance
from ..setup_page import Refused


def routes(page):
    async def allowed(request):
        if not getattr(request.state, "enterprise_user", None) and not await page._is_unlocked(request, propagate_explicit_refusal=True):
            from ..setup_page.app import NEED_CODE
            raise Refused(403, NEED_CODE, field="code")

    async def report(request, body):
        await allowed(request)
        return await anyio.to_thread.run_sync(assurance.report)

    async def enterprise_capacity(request, body):
        await allowed(request)
        return await anyio.to_thread.run_sync(assurance.enterprise_capacity)

    async def devices(request, body):
        await allowed(request)
        return await anyio.to_thread.run_sync(assurance.report, True)

    async def change(request, body):
        if not isinstance(body, dict):
            raise Refused(400, "Invalid operations request")
        if body.get("action") == "probe" and set(body) <= {"action", "code"}:
            result = await anyio.to_thread.run_sync(assurance.probe)
            page.audit(request, "configured inventory connection checked")
            return {"result": result}
        if body.get("action") == "tracking" and set(body) <= {"action", "on", "code"}:
            try:
                await anyio.to_thread.run_sync(assurance.activate, body.get("on"))
            except ValueError as exc:
                raise Refused(400, str(exc)) from None
            page.audit(request, "operations history tracking updated")
            return await anyio.to_thread.run_sync(assurance.report)
        raise Refused(400, "Choose an operations action")

    return [("/operations/assurance", page.guard(report), "GET"),
            ("/operations/assurance", page.guard(change, write=True), "POST"),
            ("/operations/enterprise-capacity", page.guard(enterprise_capacity), "GET"),
            ("/operations/devices", page.guard(devices), "GET")]
