"""Printer-owner maintenance, material compatibility and observed connection reports."""
from __future__ import annotations

import datetime as dt
import time

import anyio

from .. import audit_read, enterprise, printer_care as care, printer_observations, workshop_digest
from ..bridge import registry
from .history_tab import _require_get_code


def _period(days, now):
    if days not in ("7", "30", "90"):
        raise ValueError("Choose a seven, thirty or ninety day window.")
    end = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    return end - dt.timedelta(days=int(days)), end


def printer_view(pid, decision, days, now):
    printer = registry.load().get(pid)
    if printer is None or not printer.configured:
        raise ValueError("Choose a configured printer.")
    start, end = _period(days, now)
    rows = printer_observations.scoped_intervals(pid, start, end, decision)
    values = dict.fromkeys((*printer_observations.STATES, "unknown"), 0)
    for a, b, kind in printer_observations.segments(rows, start.timestamp(), now):
        values[kind] += b - a
    online = values["busy"] + values["idle"] + values["online"] + values["fault"]
    coverage = online + values["offline"]
    state = care.view(pid, now)
    seen = {}
    for ev in workshop_digest.scoped_events(start, end, decision):
        if ev.get("kind") != "print.failed" or (ev.get("subject") or {}).get("id") != pid:
            continue
        source = (ev.get("data") or {}).get("reason") or "unknown"
        seen[str(ev["id"])] = {"id": ev["id"], "at": ev["at"], "observed": source,
                               "cancelled": source in ("canceled", "cancelled", "cancel")}
    state["failures"] = {eid: item for eid, item in state["failures"].items() if eid in seen}
    state["events"] = list(seen.values())
    state["downtime"] = [r for r in state["downtime"] if r["start"] < now and r["end"] > start.timestamp()]
    state["connection"] = {"from": start.isoformat(), "until": end.isoformat(), "online": online,
                           "offline": values["offline"], "unknown": values["unknown"],
                           "uptime": online / coverage if coverage and not isinstance(rows, printer_observations.IdleWithheld) else None}
    state["observed_downtime"] = [[max(a, start.timestamp()), min(b, now), kind] for a, b, kind in rows
                                  if kind in ("offline", "idle", "fault") and a < now and b > start.timestamp()]
    state["family"] = printer.family
    state["model"] = printer.model
    return state


def routes(page):
    from ..setup_page import Refused
    from .spools_tab import inventory_refusal
    async def route(request, body):
        if request.method == "GET":
            token = await _require_get_code(page, request)
            if token:
                request.state.set_trust = token
        user = getattr(request.state, "enterprise_user", None)
        decision = audit_read.decide(user, caller=audit_read.hub_caller(request), unlocked=user is None) if enterprise.auth_enabled() else None
        pid = request.path_params["serial"]
        now = time.time()
        matrix = request.method == "GET" and request.query_params.get("matrix") == "1"
        if matrix and user is not None and not await anyio.to_thread.run_sync(page._rbac_allowed, user, "GET", "/setup/api/spools"):
            raise Refused(403, "Inventory access is required.")
        def run():
            days = request.query_params.get("days", "30")
            if matrix:
                from .. import config
                from ..inventory_backends import configured_client
                from ..inventory_port import inventory_provider
                from ..spoolman import SpoolmanError
                printer = registry.load().get(pid)
                if not printer or not printer.configured:
                    raise ValueError("Choose a configured printer.")
                offset = int(request.query_params.get("offset", "0"))
                if offset < 0:
                    raise ValueError("Invalid catalogue offset.")
                try:
                    catalog = inventory_provider(configured_client(config.load())).list_filaments()
                except SpoolmanError as exc:
                    refused = inventory_refusal(exc)
                    if refused is not None:
                        raise refused from None
                    raise Refused(502, "Inventory is unavailable.") from exc
                return care.material_matrix(pid, catalog, offset)
            state = printer_view(pid, decision, days, now)
            if request.method == "GET":
                return state
            actor = str(user.get("user_id") or "") if user else "local-setup"
            if not actor:
                raise PermissionError("A verified account is required.")
            if body.get("action") == "compatibility":
                return care.compatible(state["capability"], body)
            evidence = None
            if body.get("action") == "failure":
                ev = next((e for e in state["events"] if e["id"] == body.get("event")), None)
                if ev:
                    evidence = {"id": ev["id"], "data": {"reason": ev["observed"]}}
            care.apply(pid, state["model"], actor, body, evidence, now)
            return printer_view(pid, decision, days, now)
        try:
            return await anyio.to_thread.run_sync(run)
        except PermissionError as exc:
            raise Refused(403, str(exc)) from None
        except (ValueError, TypeError, KeyError) as exc:
            raise Refused(400, str(exc)) from None
    path = "/printers/{serial}/care"
    return [(path, page.guard(route), "GET"), (path, page.guard(route, write=True), "POST")]
