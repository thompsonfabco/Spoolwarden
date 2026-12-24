"""Local physical checklist and maintenance actions for a scoped printer."""
import json

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from . import service
from .jobs_api import _control_fields, _fields, _int, _result, _text, _uuid
from .private_api import _proof, _reply


def _run(request, proof, body):
    service.require_capability("manual_execution")
    printer = _text(request.path_params["id"], 160)
    if request.url.path.endswith("/maintenance"):
        sql = "SELECT api.production_maintenance(%s,%s,%s,%s)"
        if set(body) == {"review"} and body["review"] is True:
            args = (printer, None, None, None)
        else:
            _fields(body, {"locked", "reason", "revision"}, {"completion_id"})
            if type(body["locked"]) is not bool:
                raise ValueError
            if "completion_id" in body:
                if body["locked"] is not False:
                    raise ValueError
                sql = "SELECT api.production_maintenance_clear(%s,%s,%s,%s)"
                args = (printer, _text(body["reason"], 512), _int(body["revision"], 1, 2**63-1),
                        _uuid(body["completion_id"]))
            else:
                args = (printer, body["locked"], _text(body["reason"], 512), _int(body["revision"], 1, 2**63-1))
    elif set(body) == {"review_plate_id"}:
        sql = "SELECT api.production_readiness_review(%s,%s)"
        args = (printer, _uuid(body["review_plate_id"]))
    else:
        _fields(body, {"plate_id", "plate_revision", "qualification_id", "idle_generation",
                       "snapshot", "circuit_id", "circuit_revision", "checklist"})
        _fields(body["snapshot"], {"configuration", "tool", "slot", "mapping", "physical_revision"})
        if any(not _text(v, 160) for v in body["snapshot"].values()):
            raise ValueError
        _fields(body["checklist"], {"bed_cleared", "plate_checked", "tool_checked", "filament_checked", "area_safe"})
        if any(v is not True for v in body["checklist"].values()):
            raise ValueError
        sql = "SELECT api.production_confirm_readiness(%s,%s,%s,%s,%s,%s,%s,%s,%s)"
        args = (printer, _uuid(body["plate_id"]), _int(body["plate_revision"], 1, 2**63-1),
                _uuid(body["qualification_id"]), _int(body["idle_generation"], 1, 2**63-1),
                store.jsonb(body["snapshot"]), _uuid(body["circuit_id"]), _int(body["circuit_revision"], 1, 2**63-1),
                store.jsonb(body["checklist"]))
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        tx.cur.execute(sql, args)
        result = tx.cur.fetchone()[0]
    return _result(result)


async def handle(request):
    proof = _proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        raw = await http_body.read_bytes(request, 8192)
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_control_fields)
        if not isinstance(body, dict) or request.query_params:
            raise ValueError
        return await run_in_threadpool(_run, request, proof, body)
    except http_body.BodyTooLarge:
        return _reply({"error": "request_too_large"}, 413)
    except (ValueError, RecursionError, OverflowError):
        return _reply({"error": "invalid_request"}, 422)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (store.StoreError, modules.ModuleError, OSError):
        return _reply({"error": "unavailable"}, 503)
