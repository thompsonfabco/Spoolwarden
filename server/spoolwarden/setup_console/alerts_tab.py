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

import hashlib

from spoolwarden.inventory_backends import configured_client

import anyio

from .. import alert_delivery, alerts_api, audit_read, config, demo, enterprise, events, rule_execution
from ..spoolman import Spoolman, SpoolmanError



def routes(page) -> list[tuple]:
    from ..setup_page import Refused
    from .spools_tab import inventory_refusal

    def number(q, name, kind=int):
        raw = q.get(name)
        if raw in (None, ""):
            return None
        try:
            return kind(raw)
        except ValueError:
            raise Refused(400, f"{name} must be a number", field=name) from None

    def recipient(request):
        user = getattr(request.state, "enterprise_user", None) or {}
        return str(user.get("user_id") or "")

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
        decision = None
        user = getattr(request.state, "enterprise_user", None)
        principal = getattr(request.state, "principal", None)

        # F-016, F-076: security events only for the audit right, whatever the toggles, as on the activity feed: a
        # signed-in user whose role holds enterprise.audit read, or with no user the page unlocked with the code. A
        # verified caller's feed is read in that caller's own database context (v_auditor.event or v_self.event)
        if audit_read.still_on(enterprise.auth_enabled()):
            who = audit_read.hub_caller(request)
            if user is not None:
                decision = await anyio.to_thread.run_sync(lambda: audit_read.decide(user, caller=who))
                hide_enterprise_audit = not decision.allowed
            elif principal is not None and getattr(principal, "type", None) == "setup_code":
                decision = audit_read.decide(None, unlocked=True, caller=who)
            else:
                anonymous_check = True

        def run() -> dict:
            return alerts_api.events_answer(since=since, since_at=since_at, wait=min(number(q, "wait", float) or 0, 5), hub=True,
                                            kinds=q.get("kinds") or None, limit=number(q, "limit") or events.LIMIT_DEFAULT,
                                            alert=q.get("alert", "").lower() in ("1", "true", "yes"),
                                            callers=[f"client:{client}"] if client else [],
                                            # no verified caller: decided after, then stripped
                                            audit=decision if decision is not None else audit_read.token("alerts-feed"))
        res = await anyio.to_thread.run_sync(run)
        if anonymous_check and isinstance(res, dict) and any(
            audit_read.hidden((ev or {}).get("kind")) for ev in [*(res.get("events") or ()), *(res.get("conditions") or ())]
        ):
            # asked only when such an event is in the answer: this feed is polled
            # setup.js never sends X-Setup-Code on events (background Hub polling burns 0 lockout), while explicit API callers passing X-Setup-Code still satisfy test_a9 on valid code and receive visible 403/429 instead of silent 200 burn on wrong code
            hide_enterprise_audit = not await page._is_unlocked(request, propagate_explicit_refusal=True)
        if hide_enterprise_audit:
            audit_read.strip(res)
        if q.get("delivery") == "1":
            who = recipient(request)
            access = "audit" if decision and decision.allowed else "public"
            scope = hashlib.sha256(f"{who}:{access}:{demo.is_on()}".encode()).hexdigest()
            res["delivery_scope"] = scope
            if who:
                res["delivery_schedule"] = await anyio.to_thread.run_sync(alert_delivery.hub_schedule, who)
        return res

    async def delivery(request, body):
        who = recipient(request)
        if not who:
            raise Refused(400, "Sign in to save account-wide quiet hours.")
        if "schedule" not in body:
            raise Refused(400, "An alert schedule is required.")
        try:
            result = await anyio.to_thread.run_sync(alert_delivery.hub_schedule, who, body["schedule"])
        except ValueError as e:
            raise Refused(400, str(e)) from None
        return {"schedule": result}

    async def alerts_get(request, body):
        return await anyio.to_thread.run_sync(alerts_api.alerts_view)

    async def rule_queue(request, body):
        try:
            return await anyio.to_thread.run_sync(request.app.state.ctx.rule_journal.overview)
        except (OSError, ValueError, events.EventError):
            raise Refused(503, "The rule queue could not be read.") from None

    async def rule_discard(request, body):
        rule, event_id = body.get("rule"), body.get("event_id")
        if not isinstance(rule, str) or type(event_id) is not int:
            raise Refused(400, "give rule and event_id")
        journal = request.app.state.ctx.rule_journal
        try:
            outcome = await anyio.to_thread.run_sync(rule_execution.discard, journal, rule, event_id)
        except (OSError, ValueError, events.EventError):
            raise Refused(503, "The rule queue could not be read.") from None
        if outcome in alerts_api.DISCARD_REFUSALS:
            raise Refused(503 if outcome == "unrecorded" else 409, alerts_api.say(alerts_api.DISCARD_REFUSALS[outcome]))
        if outcome == "discarded":                     # a row that is gone already is no error
            page.audit(request, f"rule entry discarded, rule {rule}, event {event_id}")
        return {"ok": True}

    async def low(request, body):
        def run() -> dict:
            try:
                return alerts_api.low_view(configured_client(config.load(), default=Spoolman))
            except SpoolmanError as e:
                refused = inventory_refusal(e)
                if refused is not None:
                    raise refused from None
                raise Refused(502, str(e)) from None
        return await anyio.to_thread.run_sync(run)

    async def storage_use(request, body):
        return await anyio.to_thread.run_sync(alerts_api.storage_view)

    async def save(request, body):
        change = {k: v for k, v in body.items() if k != "code"}
        caller = getattr(request.state, "enterprise_user", None) or {}
        # with multi-user login off the setup code (checked by the guard) is the administrator's credential
        administrator = (not enterprise.auth_enabled() or caller.get("role") == "administrator"
                         or (not caller and not getattr(request.state, "multiuser_login", False)))
        try:
            view = await anyio.to_thread.run_sync(lambda: alerts_api.save(change, administrator=administrator))
        except PermissionError as e:
            raise Refused(403, str(e)) from None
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
            ("/alerts/delivery", page.guard(delivery, write=True), "POST"),
            ("/alerts/rules", page.guard(rule_queue, write=True), "POST"),
            ("/alerts/rules/discard", page.guard(rule_discard, write=True), "POST"),
            ("/spools/low", page.guard(low), "GET"), ("/storage-use", page.guard(storage_use), "GET"),
            ("/settings/alerts", page.guard(save, write=True), "POST"), ("/alerts/test", page.guard(test), "POST")]
