"""The Hub page's alerts: the same answers as the kit routes of api.py, from the same code
(alerts_api), under /setup/api/. Nothing here decides what an alert says.

    GET  events [since|since_at, wait, kinds, limit, alert, client]   alerts_api.events_answer; `client` is the browser's id
    GET  alerts                      the eight alert types, last_spool_only and the numbers
    GET  spools/low                  {threshold_g, spools}, least filament first
    GET  storage-use                 {filesystems, items}
    POST settings/alerts {code, types, last_spool_only, running_low_g, storage_warn_percent}   saves; a refusal is 400
                                     with `error` and `errors` {field: text}
    POST alerts/test {client}        one test alert for that browser (no code: it stores nothing)
"""
from __future__ import annotations

import anyio

from .. import alerts_api, config, events
from ..spoolman import Spoolman, SpoolmanError


_ENTERPRISE_ACTIVITY_PREFIXES = ("auth.", "enterprise.", "cert.")


def routes(page) -> list[tuple]:
    from ..setup_page import Refused

    def number(q, name, kind=int):
        raw = q.get(name)
        if raw in (None, ""):
            return None
        try:
            return kind(raw)
        except ValueError:
            raise Refused(400, f"{name} must be a number", field=name) from None

    async def events_get(request, body):
        q = request.query_params
        since, since_at = number(q, "since"), q.get("since_at") or None
        if since is not None and since_at:
            raise Refused(400, "give since or since_at, not both")
        if since is not None and since < 0:
            raise Refused(400, "since must be 0 or more", field="since")
        if since_at:
            try:
                since_at = alerts_api.parse_time(since_at)
            except ValueError as e:
                raise Refused(400, str(e), field="since_at") from None
        client = (q.get("client") or "").strip()[:80]
        hide_enterprise_audit = False
        anonymous_check = False
        user = getattr(request.state, "enterprise_user", None)
        if user is not None:
            from .. import enterprise
            from ..enterprise import policy, rbac

            if enterprise.is_enabled():
                toggles = await anyio.to_thread.run_sync(policy.get_toggles)
                role = str(user.get("role") or "")
                if toggles.get("rbac"):
                    if not await anyio.to_thread.run_sync(rbac.allows, role, "enterprise.audit", rbac.RO):
                        hide_enterprise_audit = True
                elif toggles.get("multiuser_login"):
                    if (role or "").strip().lower() != "administrator":
                        hide_enterprise_audit = True
        else:
            from .. import enterprise
            from ..enterprise import policy

            # F-016: with multi-user login off, a caller who has not unlocked the page sees no sign-in, Enterprise or
            # certificate events, as on the activity feed
            if enterprise.is_enabled():
                toggles = await anyio.to_thread.run_sync(policy.get_toggles)
                anonymous_check = not toggles.get("multiuser_login")

        def run() -> dict:
            return alerts_api.events_answer(since=since, since_at=since_at, wait=min(number(q, "wait", float) or 0, 5),
                                            kinds=q.get("kinds") or None, limit=number(q, "limit") or events.LIMIT_DEFAULT,
                                            alert=q.get("alert", "").lower() in ("1", "true", "yes"),
                                            callers=[f"client:{client}"] if client else [])
        res = await anyio.to_thread.run_sync(run)
        if anonymous_check and isinstance(res, dict) and any(
            str(ev.get("kind") or "").startswith(_ENTERPRISE_ACTIVITY_PREFIXES) for ev in res.get("events") or ()
        ):
            # asked only when such an event is in the answer: this feed is polled
            hide_enterprise_audit = not await page._is_unlocked(request)
        if hide_enterprise_audit and isinstance(res, dict) and isinstance(res.get("events"), list):
            res["events"] = [
                ev for ev in res["events"]
                if not str(ev.get("kind") or "").startswith(_ENTERPRISE_ACTIVITY_PREFIXES)
            ]
        return res

    async def alerts_get(request, body):
        return await anyio.to_thread.run_sync(alerts_api.alerts_view)

    async def low(request, body):
        def run() -> dict:
            try:
                return alerts_api.low_view(Spoolman(config.load()["spoolman_url"]))
            except SpoolmanError as e:
                raise Refused(502, str(e)) from None
        return await anyio.to_thread.run_sync(run)

    async def storage_use(request, body):
        return await anyio.to_thread.run_sync(alerts_api.storage_view)

    async def save(request, body):
        change = {k: v for k, v in body.items() if k != "code"}
        try:
            view = await anyio.to_thread.run_sync(alerts_api.save, change)
        except alerts_api.AlertsRefused as e:
            raise Refused(400, str(e), **({"field": e.field, "errors": {e.field: str(e)}} if e.field else {})) from None
        page.overview_cache.clear()                    # the Storage and Alerts rows of the Checks read the settings
        page.audit(request, "alerts settings saved")
        return view

    async def test(request, body):
        client = str(body.get("client") or "").strip()[:80]
        if not client:
            raise Refused(400, "a test alert needs the browser id (client)", field="client")
        return {"ok": True, "test": await anyio.to_thread.run_sync(alerts_api.queue_test, f"client:{client}")}

    return [("/events", page.guard(events_get), "GET"), ("/alerts", page.guard(alerts_get), "GET"),
            ("/spools/low", page.guard(low), "GET"), ("/storage-use", page.guard(storage_use), "GET"),
            ("/settings/alerts", page.guard(save, write=True), "POST"), ("/alerts/test", page.guard(test), "POST")]
