"""HTTP handlers for Stage 5 work orders CRUD and plate rework."""
from __future__ import annotations

from datetime import datetime, timezone
import json

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from . import service, work_orders
from .jobs_api import _control_fields, _fields, _int, _result, _text, _uuid
from .private_api import _proof, _reply

_MAX_BODY_BYTES = 16384  # Bounded JSON body cap for work order and rework payloads.


def _parse_due_at(raw: str) -> datetime:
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
        if resource == "work-orders":
            query = request.query_params
            if set(query) - {"state", "offset", "limit"} or len(query.multi_items()) != len(query):
                raise ValueError
            state = query.get("state")
            if state is not None and state not in work_orders.WORK_ORDER_STATES:
                raise ValueError
            offset = _int(int(query.get("offset", "0")), 0, 1_000_000)
            limit = _int(int(query.get("limit", "50")), 1, 100)
            items = work_orders.list_work_orders(proof, state=state, offset=offset, limit=limit)
            if items is None:
                return _reply({"error": "forbidden"}, 403)
            return _reply({"work_orders": items}, 200)

        if resource.startswith("work-orders/"):
            wo_id = _uuid(request.path_params["id"])
            item = work_orders.get_work_order(proof, wo_id)
            if item is None:
                return _reply({"error": "not_found"}, 404)
            return _reply(item, 200)
        return _reply({"error": "not_found"}, 404)

    if resource == "work-orders" and request.method == "POST":
        _fields(
            body,
            {"title", "requested_quantity"},
            {"customer_ref", "priority", "aging_cap_bonus", "due_at", "routing_policy", "project_id"},
        )
        title = _text(body["title"], 200).strip()
        if not title:
            raise ValueError
        customer_ref = _text(body["customer_ref"], 160).strip() if body.get("customer_ref") is not None else None
        priority = _int(body.get("priority", 50), 0, 100)
        aging_cap_bonus = _int(body.get("aging_cap_bonus", 25), 0, 100)
        due_at = _parse_due_at(body["due_at"]) if body.get("due_at") is not None else None
        requested_quantity = _int(body["requested_quantity"], 1, 1_000_000)
        routing_policy = body.get("routing_policy", "manual")
        if routing_policy not in work_orders.ROUTING_POLICIES:
            raise ValueError
        project = _text(body.get("project_id", ""), 160)
        result = work_orders.create_work_order(
            proof,
            title=title,
            customer_ref=customer_ref,
            priority=priority,
            aging_cap_bonus=aging_cap_bonus,
            due_at=due_at,
            requested_quantity=requested_quantity,
            routing_policy=routing_policy,
            project=project,
        )
        return _result(result)

    if resource.startswith("work-orders/") and request.method == "PATCH":
        wo_id = _uuid(request.path_params["id"])
        _fields(
            body,
            {"revision"},
            {"title", "priority", "due_at", "requested_quantity", "routing_policy", "state"},
        )
        revision = _int(body["revision"], 1, 2**63 - 1)
        title = _text(body["title"], 200).strip() if body.get("title") is not None else None
        if title == "":
            raise ValueError
        priority = _int(body["priority"], 0, 100) if body.get("priority") is not None else None
        due_at = _parse_due_at(body["due_at"]) if body.get("due_at") is not None else None
        requested_quantity = (
            _int(body["requested_quantity"], 1, 1_000_000) if body.get("requested_quantity") is not None else None
        )
        routing_policy = body.get("routing_policy")
        if routing_policy is not None and routing_policy not in work_orders.ROUTING_POLICIES:
            raise ValueError
        state = body.get("state")
        if state is not None and state not in work_orders.WORK_ORDER_STATES:
            raise ValueError
        result = work_orders.update_work_order(
            proof,
            wo_id,
            revision=revision,
            title=title,
            priority=priority,
            due_at=due_at,
            requested_quantity=requested_quantity,
            routing_policy=routing_policy,
            state=state,
        )
        return _result(result)

    if resource.startswith("plates/") and resource.endswith("/rework") and request.method == "POST":
        plate_id = _uuid(request.path_params["id"])
        _fields(body, {"revision", "reason"})
        revision = _int(body["revision"], 1, 2**63 - 1)
        reason = _text(body["reason"], 1000).strip()
        if not reason:
            raise ValueError
        result = work_orders.rework_plate(proof, plate_id, revision=revision, reason=reason)
        return _result(result)

    return _reply({"error": "not_found"}, 404)


async def handle(request):
    """HTTP entrypoint for Stage 5 work orders and plate rework."""
    allow_drain = request.method in ("GET", "HEAD")
    gate = await run_in_threadpool(lambda: _check_capability(during_drain=allow_drain))
    if gate is not None:
        return gate

    proof = _proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        body = {}
        if request.method in ("POST", "PATCH"):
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
