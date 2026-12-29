"""HTTP handlers for Stage 5 operator tasks and shift handoffs."""
from __future__ import annotations

from datetime import datetime, timezone
import json

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from . import service, shift_tasks
from .jobs_api import _control_fields, _fields, _int, _result, _text, _uuid
from .private_api import _proof, _reply

_MAX_BODY_BYTES = 16384  # Bounded JSON body cap for operator task and shift handoff payloads.


def _parse_iso_utc(raw: str) -> datetime:
    text = _text(raw, 64).strip()
    if "T" not in text:
        raise ValueError
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
    if parsed.utcoffset() is None:
        raise ValueError
    return parsed.astimezone(timezone.utc)


def _check_capability(*, during_drain: bool = False):
    try:
        service.require_capability("work_orders", during_drain=during_drain)
        return None
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except modules.ModuleError as exc:
        if isinstance(exc.__cause__, store.StoreError):
            return _reply({"error": "unavailable"}, 503)
        msg = str(exc).lower()
        if "postgresql" in msg or "draining" in msg:
            return _reply({"error": "unavailable"}, 503)
        return _reply({"error": "not_found"}, 404)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (store.StoreError, OSError):
        return _reply({"error": "unavailable"}, 503)


def _run(request, proof, body, *, prefix="/api/production/v1/"):
    resource = request.url.path.removeprefix(prefix)
    if request.method in ("GET", "HEAD"):
        query = request.query_params
        if resource == "tasks":
            if set(query) - {"pool_id", "task_kind", "state", "offset", "limit"} or len(query.multi_items()) != len(query):
                raise ValueError
            pool_id = _text(query["pool_id"], 160) if "pool_id" in query else None
            task_kind = query.get("task_kind")
            if task_kind is not None and task_kind not in shift_tasks.TASK_KINDS:
                raise ValueError
            state = query.get("state")
            if state is not None and state not in shift_tasks.TASK_STATES:
                raise ValueError
            offset = _int(int(query.get("offset", "0")), 0, 1_000_000)
            limit = _int(int(query.get("limit", "50")), 1, 100)
            items = shift_tasks.list_tasks(
                proof, pool_id=pool_id, task_kind=task_kind, state=state, offset=offset, limit=limit
            )
            if items is None:
                return _reply({"error": "forbidden"}, 403)
            return _reply({"tasks": items}, 200)

        if resource == "shift-handoffs":
            if set(query) - {"pool_id", "offset", "limit"} or len(query.multi_items()) != len(query):
                raise ValueError
            pool_id = _text(query["pool_id"], 160) if "pool_id" in query else None
            offset = _int(int(query.get("offset", "0")), 0, 1_000_000)
            limit = _int(int(query.get("limit", "50")), 1, 100)
            items = shift_tasks.list_handoffs(proof, pool_id=pool_id, offset=offset, limit=limit)
            if items is None:
                return _reply({"error": "forbidden"}, 403)
            return _reply({"handoffs": items}, 200)

        return _reply({"error": "not_found"}, 404)

    if resource == "tasks":
        _fields(
            body,
            {"task_kind"},
            {"printer_id", "plate_id", "attempt_id", "work_order_id", "escalate_after", "evidence"},
        )
        task_kind = body["task_kind"]
        if task_kind not in shift_tasks.TASK_KINDS:
            raise ValueError
        printer_id = _text(body["printer_id"], 160).strip() if body.get("printer_id") is not None else None
        if printer_id == "":
            raise ValueError
        plate_id = _uuid(body["plate_id"]) if body.get("plate_id") is not None else None
        attempt_id = _uuid(body["attempt_id"]) if body.get("attempt_id") is not None else None
        work_order_id = _uuid(body["work_order_id"]) if body.get("work_order_id") is not None else None
        escalate_after = _parse_iso_utc(body["escalate_after"]) if body.get("escalate_after") is not None else None
        evidence = body.get("evidence")
        if evidence is not None and not isinstance(evidence, dict):
            raise ValueError
        result = shift_tasks.create_task(
            proof,
            task_kind=task_kind,
            printer_id=printer_id,
            plate_id=plate_id,
            attempt_id=attempt_id,
            work_order_id=work_order_id,
            escalate_after=escalate_after,
            evidence=evidence,
        )
        return _result(result)

    if resource.startswith("tasks/") and resource.endswith("/complete"):
        task_id = _uuid(request.path_params["id"])
        _fields(body, {"revision"}, {"evidence"})
        revision = _int(body["revision"], 1, 2**63 - 1)
        evidence = body.get("evidence")
        if evidence is not None and not isinstance(evidence, dict):
            raise ValueError
        result = shift_tasks.complete_task(proof, task_id, revision=revision, evidence=evidence)
        if result.get("outcome") == "held":
            return _reply({"error": "held", "reason_code": result.get("reason_code", "held")}, 409)
        return _result(result)

    if resource.startswith("tasks/") and resource.endswith("/escalate"):
        task_id = _uuid(request.path_params["id"])
        _fields(body, {"revision", "reason"})
        revision = _int(body["revision"], 1, 2**63 - 1)
        reason = _text(body["reason"], 512).strip()
        if not reason:
            raise ValueError
        result = shift_tasks.escalate_task(proof, task_id, revision=revision, reason=reason)
        return _result(result)

    if resource == "shift-handoffs":
        _fields(body, set(), {"pool_id", "notes", "project_id"})
        pool_id = _text(body["pool_id"], 160).strip() if body.get("pool_id") is not None else None
        if pool_id == "":
            raise ValueError
        notes = _text(body.get("notes", ""), 2000)
        project = _text(body.get("project_id", ""), 160)
        result = shift_tasks.create_handoff(proof, pool_id=pool_id, notes=notes, project=project)
        return _result(result)

    if resource.startswith("shift-handoffs/") and resource.endswith("/ack"):
        handoff_id = _uuid(request.path_params["id"])
        _fields(body, set())
        result = shift_tasks.ack_handoff(proof, handoff_id)
        return _result(result)

    return _reply({"error": "not_found"}, 404)


async def handle(request):
    """HTTP entrypoint for Stage 5 operator tasks and shift handoffs."""
    allow_drain = request.method in ("GET", "HEAD")
    gate = await run_in_threadpool(lambda: _check_capability(during_drain=allow_drain))
    if gate is not None:
        return gate

    proof = _proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        body = {}
        if request.method == "POST":
            raw = await http_body.read_bytes(request, _MAX_BODY_BYTES)
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_control_fields)
            if not isinstance(body, dict) or request.query_params:
                raise ValueError
        return await run_in_threadpool(_run, request, proof, body)
    except http_body.BodyTooLarge:
        return _reply({"error": "request_too_large"}, 413)
    except (ValueError, OverflowError, RecursionError):
        return _reply({"error": "invalid_request"}, 422)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (OSError, modules.ModuleError, store.StoreError):
        return _reply({"error": "unavailable"}, 503)
