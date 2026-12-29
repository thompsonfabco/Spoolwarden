"""HTTP handlers for manual attempt dispatch commands, reconciliation, and command receipts."""
from __future__ import annotations

import json
from uuid import uuid4

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from ...enterprise.store.repos import production_assignment, production_dispatch
from . import admission_anchor, service
from .jobs_api import _control_fields, _fields, _int, _text, _uuid
from .private_api import _proof, _reply, _scoped


_DISPATCH_OPS = frozenset({"stage", "start", "resume", "pause", "cancel"})  # Stage 2 physical command operations.
_MAX_BODY_BYTES = 8192  # Bounded JSON request body cap for dispatch control and reconciliation payloads.


def _dispatch_result(result, *, enqueue=False):
    if result is None:
        return _reply({"error": "not_found"}, 404)
    outcome = result.get("outcome")
    if outcome in ("ok", "created", "enqueued"):
        return _reply(result, 202 if enqueue else 200)
    if outcome == "existing":
        return _reply(result, 200)
    if outcome == "held":
        payload = {"error": "held", "reason_code": result.get("reason_code", "held")}
        return _reply(payload, 409)
    status = {
        "conflict": 409,
        "submission_reconciliation_required": 409,
        "invalid": 422,
        "not_found": 404,
        "denied": 403,
        "unavailable": 503,
    }.get(outcome, 409)
    return _reply({"error": outcome or "conflict"}, status)


def _run(request, proof, body):
    resource = request.url.path.removeprefix("/api/production/v1/")
    if request.method in ("GET", "HEAD"):
        service.require_capability("manual_execution", during_drain=True)
        if request.query_params:
            raise ValueError
        command_id = _uuid(request.path_params["id"])
        result = _scoped(proof, lambda tx: production_dispatch.get_command(tx, command_id))
        if result is None:
            return _reply({"error": "not_found"}, 404)
        return _reply(result, 200)

    action = resource.rsplit("/", 1)[-1]
    if "/reservations/" in request.url.path:    # material a restore holds, settled after its attempt
        service.require_capability("manual_execution", during_drain=True)
        _fields(body, {"choice", "evidence"}, set())
        state = {"release": "released", "keep": "held"}.get(_text(body["choice"], 16))
        evidence = _text(body["evidence"], 512).strip()
        if state is None or not evidence:
            raise ValueError
        reservation_id = _uuid(request.path_params["id"])
        token, actor = proof
        with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
            result = production_assignment.reconcile_reservation_resolve(tx, reservation_id, state, evidence)
        return _dispatch_result(result)
    attempt_id = _uuid(request.path_params["id"])
    token, actor = proof

    if action == "reconcile":
        service.require_capability("manual_execution", during_drain=True)
        _fields(body, {"revision", "target_state", "evidence"}, {"run_identity", "command_id", "command_outcome"})
        revision = _int(body["revision"], 1, 2**63 - 1)
        target_state = _text(body["target_state"], 64).strip()
        evidence = _text(body["evidence"], 512).strip()
        if not target_state or not evidence:
            raise ValueError
        run_identity = _text(body["run_identity"], 160).strip() if body.get("run_identity") is not None else None
        run_identity = run_identity or None     # nothing typed means the run the Hub recorded
        command_id = _uuid(body["command_id"]) if body.get("command_id") is not None else None
        command_outcome = (
            _text(body["command_outcome"], 64).strip() if body.get("command_outcome") is not None else None
        )
        if command_outcome == "" or (command_id is None) != (command_outcome is None):
            raise ValueError    # a command is settled only with its outcome
        if run_identity is None and target_state != "not_started":     # read in the caller's own read scope
            run_identity = _scoped(proof, lambda tx: production_dispatch.stored_run_identity(tx, attempt_id))
        with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
            result = production_dispatch.reconcile_attempt(
                tx,
                attempt_id,
                revision,
                target_state,
                run_identity,
                evidence,
                command_id=command_id,
                command_outcome=command_outcome,
            )
        return _dispatch_result(result)

    if action not in _DISPATCH_OPS:
        raise ValueError

    service.require_capability("manual_execution", during_drain=(action in ("pause", "cancel")))
    epoch = admission_anchor.read()
    if epoch is None:
        return _reply({"error": "unavailable"}, 503)
    _fields(
        body,
        {"revision"},
        {
            "operation_key",
            "idempotency_key",
            "readiness_id",
            "observation_id",
            "confirm_intervention",
            "circuit_id",
            "circuit_revision",
            "config_revision",
        },
    )
    revision = _int(body["revision"], 1, 2**63 - 1)
    raw_op_key = body.get("operation_key") if body.get("operation_key") is not None else body.get("idempotency_key")
    op_key = _uuid(raw_op_key) if raw_op_key is not None else uuid4()
    readiness_id = _uuid(body["readiness_id"]) if body.get("readiness_id") is not None else None
    observation_id = _uuid(body["observation_id"]) if body.get("observation_id") is not None else None
    raw_confirm = body.get("confirm_intervention", False)
    if type(raw_confirm) is not bool:
        raise ValueError
    confirm_intervention = raw_confirm
    circuit_id = _uuid(body["circuit_id"]) if body.get("circuit_id") is not None else None
    circuit_revision = (
        _int(body["circuit_revision"], 1, 2**63 - 1) if body.get("circuit_revision") is not None else None
    )
    config_revision = (
        _int(body["config_revision"], 1, 2**63 - 1) if body.get("config_revision") is not None else None
    )
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        result = production_dispatch.enqueue(
            tx,
            attempt_id,
            action,
            revision,
            op_key,
            epoch,
            readiness_id=readiness_id,
            observation_id=observation_id,
            confirm_intervention=confirm_intervention,
            circuit_id=circuit_id,
            circuit_revision=circuit_revision,
            config_revision=config_revision,
        )
    return _dispatch_result(result, enqueue=True)


async def handle(request):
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
