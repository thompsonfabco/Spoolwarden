"""Owner-scoped resumable artifact uploads for the manual production profile."""
import json
from uuid import UUID

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from . import artifact_store, service
from .companion import auth as companion_auth
from .private_api import _reply

_MESSAGES = {  # Words the sender reads, for a refusal whose code alone does not say what to do.
    "inspection_too_large": "This file is too large for this Hub to check in time. "
                            "Split it into smaller print files and send them again. "
                            "If the Hub was busy, sending the same file again may work.",
}


def _unique_keys(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate upload control key")
    return fields


async def handle(request):
    proof = companion_auth.proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        await run_in_threadpool(service.require_capability, "manual_execution")
        if proof.principal_kind == "service_account" and not await run_in_threadpool(
            service.capability_enabled, "companion_submission"
        ):
            return _reply({"error": "forbidden"}, 403)
        if "id" not in request.path_params:
            body = await http_body.read_json_object(request, http_body.SMALL_JSON_CAP)
            if (set(body) - {"size", "sha256", "filename", "project"}
                    or not {"size", "sha256", "filename"} <= body.keys()
                    or type(body["size"]) is not int
                    or not all(isinstance(body.get(k, ""), str) for k in ("filename", "sha256", "project"))):
                raise ValueError
            result = await run_in_threadpool(artifact_store.create, proof, **body)
            return _reply(result, 201)

        upload_id = UUID(request.path_params["id"])
        if request.method == "PUT":
            offsets = request.headers.getlist("upload-offset")
            if len(offsets) != 1 or not offsets[0].isascii() or not offsets[0].isdecimal() or len(offsets[0]) > 19:
                raise ValueError
            data = await http_body.read_bytes(request, artifact_store.CHUNK_BYTES)
            length = request.headers.get("content-length")
            if not data or (length is not None and int(length) != len(data)):
                raise ValueError
            result = await run_in_threadpool(artifact_store.append, proof, upload_id, offset=int(offsets[0]), data=data)
        else:
            raw = await http_body.read_bytes(request, http_body.SMALL_JSON_CAP)
            body = json.loads(raw, object_pairs_hook=_unique_keys) if raw else {}
            if not isinstance(body, dict):
                raise ValueError
            if not body:
                result = await run_in_threadpool(artifact_store.finalize, proof, upload_id)
            elif set(body) == {"cancel"} and body["cancel"] is True:
                result = await run_in_threadpool(artifact_store.cancel, proof, upload_id)
            else:
                raise ValueError
        return _reply(result)
    except artifact_store.UploadError as exc:
        message = exc.message or _MESSAGES.get(exc.code)
        return _reply({"error": exc.code, **({"message": message} if message else {})}, exc.status)
    except http_body.BodyTooLarge:
        return _reply({"error": "request_too_large"}, 413)
    except (ValueError, http_body.BadBody):
        return _reply({"error": "invalid_request"}, 422)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (OSError, store.StoreError, modules.ModuleError):
        return _reply({"error": "unavailable"}, 503)
