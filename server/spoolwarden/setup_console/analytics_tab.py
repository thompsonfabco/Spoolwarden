"""The Analytics section: filament used over the last months, from the printers' filament-used logs.

    GET  analytics?months=12&printer=<id>    as the kit route GET /api/analytics: {months: [{month, grams, prints,
                                         unfinished_prints, unfinished_grams, logged_only_grams, no_weight_prints,
                                         by_printer: [{id, name, grams, prints}], by_material: [{material, grams}],
                                         top_material?}], insights: [{key, text}], notes: [text]}. `months` is 1 to 13
                                         (12 when left out), `printer` is one printer's id (all printers when left out).
                                         Looking needs no code: the answer holds no address, serial or secret
"""
from __future__ import annotations

import time

import anyio
from starlette.responses import HTMLResponse, Response

try:
    from .. import analytics as _analytics          # 's module; not in every build yet (see read())
except ImportError:
    _analytics = None

from .. import audit_read, config, demo, enterprise, labels, operating_report, orders_import, usage_cost
from ..inventory_identity import authority_id
from .texts import say

EMPTY = {"months": [], "insights": [], "notes": []}


def _orders_summary(read: tuple[list[dict], bool] | None = None) -> dict:
    """The orders summary; a damaged history is flagged and its file named. `read` is one `read_orders` answer."""
    items, damaged = read or orders_import.read_orders()
    summary = orders_import.summarize_orders(items)
    if damaged:
        summary.update(damaged=True, damaged_file=str(orders_import.orders_path()),
                       damaged_folder=orders_import.orders_is_folder())
    return summary


def read(months: int, printer: str | None) -> dict:
    """The kit's analytics for `months` months (one printer when `printer`), in the shape the Hub page reads. Until the kit has
    its analytics module the answer is the shape with nothing in it, which the page shows as "No usage yet"."""
    view = getattr(_analytics, "view", None)
    out = view(months=months, printer=printer) if callable(view) else dict(EMPTY)
    if "orders" not in out:
        out["orders"] = _orders_summary()
    cfg = config.load()
    if callable(view) and cfg.get("spoolman_url"):
        out["price_currency"] = usage_cost.inventory_currency(authority_id(cfg))
    return out


def routes(page) -> list[tuple]:
    from ..setup_page import Refused

    async def get(request, body):
        q = request.query_params
        try:
            months = int(q.get("months") or 12)
        except ValueError:
            months = 0
        if not 1 <= months <= 13:
            raise Refused(400, "months must be 1 to 13")
        printer = (q.get("printer") or "").strip() or None
        return await anyio.to_thread.run_sync(read, months, printer)

    async def report_decision(request):
        decision = None
        if enterprise.auth_enabled():
            caller = audit_read.hub_caller(request)
            if caller is None:
                from .history_tab import _require_get_code
                token = await _require_get_code(page, request)
                if token:
                    request.state.set_trust = token
                caller = audit_read.hub_caller(request)
            user = getattr(request.state, "enterprise_user", None)
            decision = await anyio.to_thread.run_sync(lambda: audit_read.decide(user, unlocked=user is None, caller=caller))
        return decision

    async def digest(request, body):
        from .. import workshop_digest
        from .history_tab import _require_get_code
        token = await _require_get_code(page, request) if request.method == "GET" else None
        if token:
            request.state.set_trust = token
        user = getattr(request.state, "enterprise_user", None)
        who = str(user.get("user_id") or "") if user else "local-setup"
        if not who:
            raise Refused(403, "A verified recipient is required.")
        decision = await report_decision(request)
        try:
            if request.method == "POST":
                demo.stop()
                await anyio.to_thread.run_sync(workshop_digest.settings, who, body)
            return await anyio.to_thread.run_sync(workshop_digest.view, who, decision)
        except PermissionError as exc:
            raise Refused(403, str(exc)) from None
        except (ValueError, TypeError) as exc:
            raise Refused(400, str(exc)) from None

    async def enterprise_workshop(request, body):
        from ..enterprise import sessions, workshop
        from ..enterprise.store.errors import ConstraintViolation, PermissionDenied
        user = getattr(request.state, "enterprise_user", None)
        if not enterprise.auth_enabled() or not user:
            raise Refused(403, "Sign in to Enterprise to access workshop operations.")
        try:
            result = await anyio.to_thread.run_sync(workshop.request, sessions.session_token(request.cookies),
                                                     user.get("user_id"), body if request.method == "POST" else None)
        except PermissionDenied as exc:
            raise Refused(403, str(exc)) from None
        except (ValueError, ConstraintViolation) as exc:
            raise Refused(400, "Invalid workshop operation.") from exc
        if request.method == "POST":
            page.audit(request, "Enterprise workshop " + str(body.get("action")))
        return result

    async def utilization(request, body):
        from .. import printer_observations
        q = request.query_params
        pid = q.get("printer", "")
        if not pid or len(pid) > 255:
            raise Refused(400, "Choose one printer.")
        try:
            now = time.time()
            start, end = operating_report.bounds(q.get("month", ""), q.get("zone", "UTC"), now)
            decision = await report_decision(request)
            def compute():
                rows = printer_observations.scoped_intervals(pid, start, end, decision)
                return {"hours": printer_observations.heatmap(rows, start, end, now, q.get("denominator", "observed"))}
            return await anyio.to_thread.run_sync(compute)
        except PermissionError as exc:
            raise Refused(403, str(exc)) from None
        except ValueError as exc:
            raise Refused(400, str(exc)) from None

    async def monthly_report(request, body):
        q = request.query_params
        fmt = q.get("format", "html")
        if fmt not in ("html", "csv"):
            raise Refused(400, "Choose HTML or CSV.")
        decision = await report_decision(request)
        try:
            month = q.get("month", "")
            def build():
                data = operating_report.report(month, q.get("zone", "UTC"), q.get("printer") or None, time.time(),
                                               decision=decision, overhead=float(q.get("overhead") or 0),
                                               overhead_currency=(q.get("currency") or "").strip().upper())
                return operating_report.render(data, say, csv_format=fmt == "csv")
            document = await anyio.to_thread.run_sync(build)
        except PermissionError as e:
            raise Refused(403, str(e)) from None
        except ValueError as e:
            raise Refused(400, str(e)) from None
        if fmt == "csv":
            return Response(document, media_type="text/csv", headers={**labels.PAGE_HEADERS,
                            "Content-Disposition": f'attachment; filename="workshop-{month}.csv"'})
        return HTMLResponse(document, headers=labels.PAGE_HEADERS)

    async def cost_currency(request, body):
        def save():
            value = body.get("currency")
            if not isinstance(value, str):
                raise ValueError("Enter a currency code or leave it empty for unknown.")
            return usage_cost.inventory_currency(authority_id(config.load()), value.strip().upper())
        try:
            value = await anyio.to_thread.run_sync(save)
        except ValueError as e:
            raise Refused(400, str(e)) from None
        page.audit(request, "inventory price currency changed")
        return {"currency": value}

    async def get_orders(request, body):
        def _load():
            items, damaged = orders_import.read_orders()
            summary = _orders_summary((items, damaged))
            return {"orders": items, "summary": summary}
        return await anyio.to_thread.run_sync(_load)

    async def import_orders_route(request, body):
        if demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
        if not isinstance(body, dict) or not isinstance(body.get("data"), str):
            raise Refused(400, "Order data is required", field="order_data")
        fmt = body.get("format") or "auto"
        if not isinstance(fmt, str):
            raise Refused(400, "Invalid format", field="order_format")
        replace = bool(body.get("replace", False))
        try:
            out = await anyio.to_thread.run_sync(
                lambda: orders_import.import_orders(body["data"], fmt=fmt, replace=replace, only_damaged=True)
            )
        except orders_import.OrderImportError as e:
            raise Refused(e.status, str(e), reason=e.code, field="order_data") from None
        kept = f"; the damaged history is kept as {out['kept_as']}" if out["kept_as"] else ""
        page.audit(request, f"imported {out['imported']} filament orders{kept}")
        return {
            "imported": out["imported"],
            "skipped": out["skipped"],
            "total": out["total"],
            "kept_as": out["kept_as"],
            "summary": orders_import.summarize_orders(out["orders"]),
        }

    return [
        ("/analytics", page.guard(get), "GET"),
        ("/analytics/operations", page.guard(enterprise_workshop), "GET"),
        ("/analytics/operations", page.guard(enterprise_workshop, write=True), "POST"),
        ("/analytics/utilization", page.guard(utilization), "GET"),
        ("/analytics/digest", page.guard(digest), "GET"),
        ("/analytics/digest", page.guard(digest, write=True), "POST"),
        ("/analytics/report", page.guard(monthly_report), "GET"),
        ("/settings/report-currency", page.guard(cost_currency, write=True), "POST"),
        ("/orders", page.guard(get_orders), "GET"),
        ("/orders/import", page.guard(import_orders_route, write=True), "POST"),
    ]
