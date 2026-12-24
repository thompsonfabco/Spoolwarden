"""Scoped review of versioned static electrical policy."""
import json

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from ...enterprise.store.repos import production_control
from . import service
from .jobs_api import _control_fields, _fields, _int, _result, _text, _uuid
from .private_api import _proof, _reply, _scoped


def _run(request, proof, body):
    service.require_capability("manual_execution", during_drain=request.method in ("GET", "HEAD"))
    if request.method in ("GET", "HEAD"):
        return _result(_scoped(proof, production_control.list_circuits))

    circuit = _uuid(request.path_params["id"]) if "id" in request.path_params else None
    bindings = request.url.path.endswith("/bindings")
    expected = budget = allowance = members = source = source_revision = None
    fields = {"site_evidence"}
    if circuit is not None:
        fields.add("revision")
    if not bindings:
        fields.update(("usable_budget_w", "external_allowance_w"))
    if bindings or circuit is None:
        fields.update(("members", "member_list_complete"))
    _fields(body, fields, {"from_circuit_id", "from_revision"} if bindings else ())
    evidence = _text(body["site_evidence"], 1000).strip()
    if not evidence:
        raise ValueError
    if circuit is not None:
        expected = _int(body["revision"], 1, 2**63-2)
    if not bindings:
        budget = _int(body["usable_budget_w"], 1, 2**31-1)
        allowance = _int(body["external_allowance_w"], 0, 2**31-1)
    if "members" in fields:
        records = body["members"]
        if body["member_list_complete"] is not True or not isinstance(records, list) or not 1 <= len(records) <= 256:
            raise ValueError
        for member in records:
            _fields(member, {"member_id", "printer_id", "max_input_w"})
            if not _text(member["member_id"], 160).strip():
                raise ValueError
            if member["printer_id"] is not None and not _text(member["printer_id"], 160).strip():
                raise ValueError
            _int(member["max_input_w"], 1, 2**31-1)
        members = records
    if "from_circuit_id" in body or "from_revision" in body:
        if not {"from_circuit_id", "from_revision"} <= body.keys():
            raise ValueError
        source = _uuid(body["from_circuit_id"])
        source_revision = _int(body["from_revision"], 1, 2**63-2)
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        return _result(
            production_control.review_circuit(
                tx,
                circuit,
                expected,
                budget,
                allowance,
                members,
                source,
                source_revision,
                evidence,
            )
        )


async def handle(request):
    proof = _proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        if request.query_params:
            raise ValueError
        body = None
        if request.method not in ("GET", "HEAD"):
            raw = await http_body.read_bytes(request, 65536)
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_control_fields)
        return await run_in_threadpool(_run, request, proof, body)
    except http_body.BodyTooLarge:
        return _reply({"error": "request_too_large"}, 413)
    except (ValueError, RecursionError, OverflowError):
        return _reply({"error": "invalid_request"}, 422)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except store.StoreError as exc:
        if "active_claim_conflict" in str(exc):
            return _reply({"error": "conflict"}, 409)
        return _reply({"error": "unavailable"}, 503)
    except (modules.ModuleError, OSError):
        return _reply({"error": "unavailable"}, 503)
