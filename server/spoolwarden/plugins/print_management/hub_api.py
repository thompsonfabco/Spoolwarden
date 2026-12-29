"""Browser-authenticated Hub routes for Print Management production workflows."""
from __future__ import annotations

import hashlib

from starlette.concurrency import run_in_threadpool

from ... import modules
from ...enterprise import sessions, store
from ...enterprise.store.repos import production, production_jobs
from . import (
    admission_anchor,
    analytics_api,
    assignment_api,
    automation_api,
    dispatch_api,
    file_cleanup_api,
    jobs_api,
    readiness_api,
    rules_api,
    service,
    shift_tasks_api,
    usage_api,
    work_orders_api,
)
from .private_api import _JOB_STATUSES, _reply, _scoped

_HUB_PREFIX = "/setup/api/production/"  # URL prefix stripped when delegating to v1 handlers.


def _browser_proof(request):
    user = getattr(request.state, "enterprise_user", None) or {}
    token = sessions.session_token(request.cookies)
    uid = user.get("id")
    if not token or not uid:
        return None
    return hashlib.sha256(token.encode("utf-8")).digest(), uid


def _status_read(request, proof):
    if request.query_params:
        raise ValueError

    def _collect(tx):
        info = service.status()
        caps = set(info["capabilities"])
        summary = dict(production_jobs.drain_summary(tx) or {})
        summary.update({
            "state": info["state"],
            "draining": info["state"] == "DRAINING",
            "profile": info["profile"],
            "capabilities": info["capabilities"],
            "family_modules": info["family_modules"],
            "work_orders_enabled": "work_orders" in caps,
            "assignment_enabled": "assignment" in caps,
            "auto_start_enabled": "auto_start" in caps,
            "analytics_enabled": "analytics" in caps,
            "metering_enabled": "metering" in caps,
            "maintenance_schedule_enabled": "maintenance_schedule" in caps,
            "environment_enabled": "environment" in caps,
        })
        # A caller who may not read the control row gets unknown, never false: the page then claims no closure.
        summary.setdefault("admission_open", None)
        summary.setdefault("recovery_hold", None)
        return summary

    return _reply(_scoped(proof, _collect))


def _jobs_list(request, proof):
    query = request.query_params
    if set(query) - {"offset", "limit", "status"} or len(query.multi_items()) != len(query):
        raise ValueError
    offset = int(query.get("offset", "0"))
    limit = int(query.get("limit", "50"))
    status = query.get("status")
    if not 0 <= offset <= 1000000 or not 1 <= limit <= 100 or (status is not None and status not in _JOB_STATUSES):
        raise ValueError
    raw = _scoped(proof, lambda tx: production.jobs_page(tx, offset, limit, status=status or "all"))
    if raw is None:
        return _reply({"error": "forbidden"}, 403)
    out = dict(raw)
    if "more" not in out:
        out["more"] = (offset + len(out.get("jobs", []))) < int(out.get("count", 0))
    return _reply(out)


def _attempt_control_read(request, proof):
    query = request.query_params
    if len(query.multi_items()) != 1 or query.get("action") not in ("pause", "cancel", "resume"):
        raise ValueError
    action = query["action"]
    service.require_capability("manual_execution", during_drain=action in ("pause", "cancel"))
    attempt_id = jobs_api._uuid(request.path_params["id"])
    epoch = admission_anchor.read()
    if epoch is None:
        return _reply({"error": "unavailable"}, 503)
    result = _scoped(proof, lambda tx: production_jobs.control_proof(tx, attempt_id, action, epoch))
    if result is None:
        return _reply({"error": "not_found"}, 404)
    return _reply(result)


def _dispatch(request, proof, body):
    path = request.url.path.removeprefix(_HUB_PREFIX)
    if request.method in ("POST", "PATCH"):
        if not isinstance(body, dict) or request.query_params:
            raise ValueError
    if path == "status":
        return _status_read(request, proof)
    if path == "file-retention":
        return file_cleanup_api._run(request, proof, body)
    if path == "jobs" and request.method in ("GET", "HEAD"):
        return _jobs_list(request, proof)
    if path.startswith("attempts/") and path.endswith("/control-proof") and request.method in ("GET", "HEAD"):
        return _attempt_control_read(request, proof)
    if path.startswith(("commands/", "reservations/")) or (
        path.startswith("attempts/") and not path.endswith("/quality")
    ):
        return dispatch_api._run(request, proof, body)
    if path.endswith("/readiness"):
        return readiness_api._run(request, proof, body)
    if path == "reservations" or path.startswith("plates/") and not path.endswith("/rework"):
        return assignment_api._run(request, proof, body)
    if path == "reconciliation" or path.startswith("reconciliation/"):
        return usage_api._run(request, proof, body)
    if path == "rules" or path.startswith("rules/"):
        return rules_api._run(request, proof, body)
    if path.startswith("automation/") or path.endswith("/exclusion-qualification"):
        allow_drain = path in ("automation/disarm", "automation/status")
        gate = automation_api._check_capability(during_drain=allow_drain)
        if gate is not None:
            return gate
        return automation_api._run(request, proof, body, prefix=_HUB_PREFIX)
    if path == "work-orders" or path.startswith("work-orders/") or path.endswith("/rework"):
        gate = work_orders_api._check_capability(during_drain=request.method in ("GET", "HEAD"))
        if gate is not None:
            return gate
        return work_orders_api._run(request, proof, body, prefix=_HUB_PREFIX)
    if path in ("tasks", "shift-handoffs") or path.startswith(("tasks/", "shift-handoffs/")):
        gate = shift_tasks_api._check_capability(during_drain=request.method in ("GET", "HEAD"))
        if gate is not None:
            return gate
        return shift_tasks_api._run(request, proof, body, prefix=_HUB_PREFIX)
    if (
        path in ("meters", "telemetry", "reports", "exports", "maintenance", "environment-correlation")
        or path.startswith(("exports/", "maintenance/"))
    ):
        cap = analytics_api._route_capability(path)
        if cap is None or not service.capability_enabled(cap, during_drain=True):
            return _reply({"error": "not_found"}, 404)
        return analytics_api._run(request, proof, body, path)
    return jobs_api._run(request, proof, body, prefix=_HUB_PREFIX)


def _handle_sync(request, proof, body):
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        return _dispatch(request, proof, body)
    except (ValueError, OverflowError, RecursionError):
        return _reply({"error": "invalid_request"}, 422)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (OSError, modules.ModuleError, store.StoreError):
        return _reply({"error": "unavailable"}, 503)


def hub_routes(page):
    """Return Hub browser routes under `/production/` guarded by enterprise session cookies."""

    async def handle_browser(request, body):
        proof = _browser_proof(request)
        return await run_in_threadpool(_handle_sync, request, proof, body)

    routes = [
        ("/production/status", handle_browser, "GET"),
        ("/production/file-retention", handle_browser, "GET"),
        ("/production/file-retention", handle_browser, "POST"),
        ("/production/jobs", handle_browser, "GET"),
        ("/production/jobs/{id}", handle_browser, "GET"),
        ("/production/attempts/{id}/control-proof", handle_browser, "GET"),
        ("/production/commands/{id}", handle_browser, "GET"),
        ("/production/submission-reconciliation", handle_browser, "GET"),
        ("/production/reservations", handle_browser, "GET"),
        ("/production/reservations/{id}/reconcile", handle_browser, "POST"),
        ("/production/reconciliation", handle_browser, "GET"),
        ("/production/reconciliation/{id}/resolve", handle_browser, "POST"),
        ("/production/admission-contexts", handle_browser, "POST"),
        ("/production/jobs", handle_browser, "POST"),
        ("/production/submission-reconciliation/{id}/resolve", handle_browser, "POST"),
        ("/production/fleet/{id}/readiness", handle_browser, "POST"),
        ("/production/plates/{id}/candidates", handle_browser, "GET"),
        ("/production/rules", handle_browser, "GET"),
        ("/production/rules", handle_browser, "POST"),
        ("/production/rules/{id}/simulate", handle_browser, "POST"),
        ("/production/rules/{id}/publish", handle_browser, "POST"),
        ("/production/automation/arm", handle_browser, "POST"),
        ("/production/automation/disarm", handle_browser, "POST"),
        ("/production/automation/status", handle_browser, "GET"),
        ("/production/fleet/{id}/exclusion-qualification", handle_browser, "POST"),
        ("/production/work-orders", handle_browser, "GET"),
        ("/production/work-orders", handle_browser, "POST"),
        ("/production/work-orders/{id}", handle_browser, "GET"),
        ("/production/work-orders/{id}", handle_browser, "PATCH"),
        ("/production/plates/{id}/rework", handle_browser, "POST"),
        ("/production/tasks", handle_browser, "GET"),
        ("/production/tasks", handle_browser, "POST"),
        ("/production/tasks/{id}/complete", handle_browser, "POST"),
        ("/production/tasks/{id}/escalate", handle_browser, "POST"),
        ("/production/shift-handoffs", handle_browser, "GET"),
        ("/production/shift-handoffs", handle_browser, "POST"),
        ("/production/shift-handoffs/{id}/ack", handle_browser, "POST"),
        ("/production/meters", handle_browser, "GET"),
        ("/production/meters", handle_browser, "POST"),
        ("/production/telemetry", handle_browser, "GET"),
        ("/production/reports", handle_browser, "GET"),
        ("/production/exports", handle_browser, "POST"),
        ("/production/exports/{id}/download", handle_browser, "GET"),
        ("/production/maintenance", handle_browser, "GET"),
        ("/production/maintenance/schedules", handle_browser, "GET"),
        ("/production/maintenance/schedules", handle_browser, "POST"),
        ("/production/maintenance/complete", handle_browser, "POST"),
        ("/production/maintenance/override", handle_browser, "POST"),
        ("/production/environment-correlation", handle_browser, "GET"),
    ]
    for action in ("validate", "approve", "hold", "release"):
        routes.append((f"/production/jobs/{{id}}/{action}", handle_browser, "POST"))
    for action in ("stage", "start", "resume", "pause", "cancel", "reconcile", "quality"):
        routes.append((f"/production/attempts/{{id}}/{action}", handle_browser, "POST"))
    for action in ("assign", "unassign"):
        routes.append((f"/production/plates/{{id}}/{action}", handle_browser, "POST"))
    return routes
