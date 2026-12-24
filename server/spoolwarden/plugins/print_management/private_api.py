"""Private read endpoints. Every page and download chunk uses a fresh sealed user transaction."""
from __future__ import annotations

import hashlib
import os
import stat
from uuid import UUID

from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, StreamingResponse

from ... import config, modules
from ...datastore_mode import guard_store
from ...enterprise import store
from ...enterprise.store.repos import production, production_retention
from . import artifact_store, service

_JOB_STATUSES = frozenset({
    "all",
    "awaiting_approval",
    "held",
    "queued",
    "assigned",
    "executing",
    "quality_review",
    "rework_required",
    "uncertain",
    "recovery_held",
    "accepted",
    "cancelled",
})  # Allowlisted plate/queue status filter values for job listings.


def _reply(data, status=200):
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "private, no-store"})


def _proof(request):
    raw = getattr(request.state, "token", None)
    user = getattr(request.state, "user", None) or {}
    if not raw or not user.get("id") or user.get("type", "user") != "user":
        return None
    return hashlib.sha256(raw.encode()).digest(), user["id"]


def _scoped(proof, callback):
    service.require_capability("core", during_drain=True)
    token, user_id = proof
    with store.get("service").read.user(token, consistency="fresh") as (tx, user):
        if not user or user.user_id != user_id:
            raise store.PermissionDenied("session unavailable")
        return callback(tx)


def _id(request):
    return UUID(request.path_params["id"])


def _read(request):
    proof = _proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    resource = request.url.path.removeprefix("/api/production/v1/")
    try:
        if resource == "jobs":
            if set(request.query_params) - {"offset", "limit", "status"} or len(request.query_params.multi_items()) != len(request.query_params):
                raise ValueError
            offset = int(request.query_params.get("offset", "0"))
            limit = int(request.query_params.get("limit", "50"))
            status = request.query_params.get("status")
            if not 0 <= offset <= 1000000 or not 1 <= limit <= 100 or (status is not None and status not in _JOB_STATUSES):
                raise ValueError
            result = _scoped(proof, lambda tx: production.jobs_page(tx, offset, limit, status=status))
            if result is None:
                return _reply({"error": "forbidden"}, 403)
        elif resource == "events":
            if set(request.query_params) - {"cursor", "limit"}:
                return _reply({"error": "snapshot_required"}, 409)
            cursor = request.query_params.get("cursor")
            limit = int(request.query_params.get("limit", "50"))
            result = _scoped(proof, lambda tx: production.event_page(tx, cursor, limit))
        elif resource.endswith("/download"):
            return _download(proof, _id(request))
        elif resource.startswith("artifacts/"):
            artifact_id = _id(request)

            def _artifact(tx):
                meta = production.artifact_metadata(tx, artifact_id)
                if meta is None:
                    return None
                cleaned = production_retention.cleaned_at(tx, artifact_id)
                if cleaned is not None:
                    meta["file_cleaned_at"] = cleaned
                blob_status = production.artifact_blob_status(tx, artifact_id)
                if blob_status is not None:
                    meta["blob_hold_reason"] = blob_status
                return meta

            result = _scoped(proof, _artifact)
        else:
            result = _scoped(proof, lambda tx: production.job_metadata(tx, _id(request)))
    except production.EventCursorResetRequired:
        return _reply({"error": "snapshot_required"}, 409)
    except ValueError:
        return _reply({"error": "invalid_request"}, 422)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except modules.ModuleError:
        return _reply({"error": "unavailable"}, 503)
    if result is None:
        return _reply({"error": "not_found"}, 404)
    return _reply(result)


def _cleaned(when):
    """The answer for a file whose bytes were cleaned up: gone on purpose, not damaged."""
    return _reply({"error": "file_cleaned", "file_cleaned_at": when}, 410)


def _download(proof, artifact_id):
    service.require_capability("core", during_drain=True)
    if artifact_store.in_database():
        return _download_stored(proof, artifact_id)
    artifacts_dir = config.paths().state / "production" / "artifacts"
    guard_store("O40", artifacts_dir, backend="file")
    token, user_id = proof
    with store.get("service").write.user(token, expected_user_id=user_id) as (tx, _):
        row = production.open_artifact(tx, artifact_id)
        cleaned = production_retention.cleaned_at(tx, artifact_id) if row else None
    if not row:
        return _reply({"error": "not_found"}, 404)
    if cleaned is not None:
        return _cleaned(cleaned)
    digest, size = row
    path = artifacts_dir / digest
    guard_store("O40", artifacts_dir, backend="file")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except OSError:
        return _reply({"error": "artifact_unavailable"}, 503)
    stream = os.fdopen(fd, "rb")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            stream.close()
            return _reply({"error": "artifact_unavailable"}, 503)
        checksum = hashlib.sha256()
        for block in iter(lambda: stream.read(64 * 1024), b""):
            checksum.update(block)
        if checksum.hexdigest() != digest:
            stream.close()
            return _reply({"error": "artifact_unavailable"}, 503)
        stream.seek(0)
    except BaseException:
        stream.close()
        raise
    return _send(proof, artifact_id, stream, size)


def _download_stored(proof, artifact_id):
    token, user_id = proof
    with store.get("service").write.user(token, expected_user_id=user_id) as (tx, _):
        row = production.open_artifact(tx, artifact_id)
        cleaned = production_retention.cleaned_at(tx, artifact_id) if row else None
    if not row:
        return _reply({"error": "not_found"}, 404)
    if cleaned is not None:
        return _cleaned(cleaned)
    digest, size = row
    try:
        # A second transaction: the access record above stays, as it does when the file is unavailable.
        with artifact_store.large_turn(size), store.get("service").write.user(token, expected_user_id=user_id) as (tx, _):
            stream = artifact_store.open_stored(tx, digest, size)
    except artifact_store.PayloadDamaged:
        return _reply({"error": "artifact_unavailable"}, 503)
    return _send(proof, artifact_id, stream, size)


def _send(proof, artifact_id, stream, size):
    def content():
        try:
            while _scoped(proof, lambda tx: production.can_download(tx, artifact_id)):
                block = stream.read(64 * 1024)
                if not block:
                    break
                yield block
        except (store.StoreError, modules.ModuleError):
            return  # The next chunk requires a currently valid session and feature policy.
        finally:
            stream.close()

    return StreamingResponse(content(), background=BackgroundTask(stream.close), media_type="application/octet-stream", headers={
        "Cache-Control": "private, no-store", "Content-Disposition": 'attachment; filename="artifact.bin"',
        "Content-Length": str(size), "X-Content-Type-Options": "nosniff",
    })


async def _handle(request):
    return await run_in_threadpool(_read, request)
