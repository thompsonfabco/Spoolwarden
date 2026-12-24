"""The setting that cleans up old print files: what it is, what a smaller number would remove, and saving it."""
import json

from starlette.concurrency import run_in_threadpool

from ... import event_sink, http_body, modules
from ...enterprise import store
from ...enterprise.store.repos import production_retention
from . import artifact_store, file_cleanup, service
from .jobs_api import _control_fields, _fields
from .private_api import _proof, _reply, _scoped


KEY = "print_files.keep_days"  # The setting's name, as `config set` takes it.


def _run(request, proof, body):
    service.require_capability("core", during_drain=True)
    if request.method in ("GET", "HEAD"):
        query = request.query_params
        if set(query) - {"keep_days"} or len(query.multi_items()) > 1:
            raise ValueError
        asked = query.get("keep_days")
        if asked is not None:
            asked = int(asked)
            if not file_cleanup.valid(asked):
                raise ValueError
        answer, may = _scoped(proof, lambda tx: (file_cleanup.status(production_retention.read(tx)),
                                            production_retention.may_change(tx)))
        answer.update(may_change=may, min_days=file_cleanup.MIN_DAYS, max_days=file_cleanup.MAX_DAYS,
                      in_database=artifact_store.in_database())
        if asked is not None:
            if not may:
                raise store.PermissionDenied("settings permission required")
            answer["preview"] = {"keep_days": asked, **file_cleanup.preview(asked)}
        return _reply(answer)
    _fields(body, {"keep_days"})
    if not file_cleanup.valid(body["keep_days"]):
        raise ValueError
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        if not production_retention.may_change(tx):
            raise store.PermissionDenied("settings permission required")
        production_retention.save(tx, body["keep_days"])
    event_sink.emit("settings.changed", "hub", {"group": "print_files", "names": KEY})
    return _reply({"keep_days": body["keep_days"]})


async def handle(request):
    proof = _proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        body = None
        if request.method not in ("GET", "HEAD"):
            if request.query_params:
                raise ValueError
            raw = await http_body.read_bytes(request, http_body.DEFAULT_JSON_CAP)
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_control_fields)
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
