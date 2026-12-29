"""HTTP handlers for delegated automation arm/disarm, status, and PM-506 exclusion qualification."""
from __future__ import annotations

from datetime import datetime, timezone
import json

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from . import automation, external_exclusion, service
from .jobs_api import _control_fields, _fields, _int, _text, _uuid
from .private_api import _proof, _reply

_SCOPE_KINDS = frozenset({"site", "pool", "printer"})  # Valid automation latch/grant scope kinds.
_AUTOMATION_ACTIONS = frozenset({"stage", "start"})  # Valid delegated automation action names.
_MAX_BODY_BYTES = 16384  # Bounded JSON body cap for automation and exclusion payloads.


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
        service.require_capability("auto_start", during_drain=during_drain)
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


def _outcome_reply(result):
    if result is None:
        return _reply({"error": "not_found"}, 404)
    outcome = result.get("outcome")
    if outcome in ("ok", "created", "existing"):
        return _reply(result, 200)
    if outcome == "held":
        return _reply({"error": "held", "reason_code": result.get("reason_code", "held")}, 409)
    status = {
        "conflict": 409,
        "invalid": 422,
        "not_found": 404,
        "denied": 403,
        "unavailable": 503,
    }.get(outcome, 409)
    return _reply({"error": outcome or "conflict"}, status)


def _run(request, proof, body, *, prefix="/api/production/v1/"):
    resource = request.url.path.removeprefix(prefix)
    if request.method in ("GET", "HEAD"):
        query = request.query_params
        if set(query) - {"scope_kind", "scope_id"} or len(query.multi_items()) != len(query):
            raise ValueError
        scope_kind = query.get("scope_kind")
        scope_id = query.get("scope_id")
        if scope_kind is not None and scope_kind not in _SCOPE_KINDS:
            raise ValueError
        if scope_id is not None and not _text(scope_id, 160).strip():
            raise ValueError
        result = automation.latch_status(proof, scope_kind=scope_kind, scope_id=scope_id)
        if result is None:
            return _reply({"error": "forbidden"}, 403)
        return _reply(result, 200)

    if resource == "automation/arm":
        _fields(
            body,
            {"scope_kind", "scope_id", "actions", "window_start", "window_end", "policy_revision"},
            {"qualification_id", "exclusion_id", "job_class", "owner_id"},
        )
        owner_id = _text(body["owner_id"], 160).strip() if "owner_id" in body else None
        if owner_id == "":
            raise ValueError
        scope_kind = body["scope_kind"]
        if scope_kind not in _SCOPE_KINDS:
            raise ValueError
        scope_id = _text(body["scope_id"], 160).strip()
        if not scope_id:
            raise ValueError
        actions = body["actions"]
        if not isinstance(actions, list) or not actions or not set(actions) <= _AUTOMATION_ACTIONS:
            raise ValueError
        window_start = _parse_iso_utc(body["window_start"])
        window_end = _parse_iso_utc(body["window_end"])
        if window_end <= window_start:
            raise ValueError
        policy_revision = _int(body["policy_revision"], 1, 2**63 - 1)
        qualification_id = _uuid(body["qualification_id"]) if body.get("qualification_id") is not None else None
        exclusion_id = _uuid(body["exclusion_id"]) if body.get("exclusion_id") is not None else None
        job_class = _text(body.get("job_class", "standard"), 64).strip()
        if not job_class:
            raise ValueError
        result = automation.arm_scope(
            proof,
            scope_kind=scope_kind,
            scope_id=scope_id,
            actions=actions,
            window_start=window_start,
            window_end=window_end,
            policy_revision=policy_revision,
            qualification_id=qualification_id,
            exclusion_id=exclusion_id,
            job_class=job_class,
            **({"owner_id": owner_id} if owner_id is not None else {}),
        )
        return _outcome_reply(result)

    if resource == "automation/disarm":
        _fields(body, {"scope_kind", "scope_id", "reason"}, {"owner_id"})
        owner_id = _text(body["owner_id"], 160).strip() if "owner_id" in body else None
        if owner_id == "":
            raise ValueError
        scope_kind = body["scope_kind"]
        if scope_kind not in _SCOPE_KINDS:
            raise ValueError
        scope_id = _text(body["scope_id"], 160).strip()
        reason = _text(body["reason"], 512).strip()
        if not scope_id or not reason:
            raise ValueError
        result = automation.disarm_scope(
            proof, scope_kind=scope_kind, scope_id=scope_id, reason=reason,
            **({"owner_id": owner_id} if owner_id is not None else {}),
        )
        return _outcome_reply(result)

    if resource.startswith("fleet/") and resource.endswith("/exclusion-qualification"):
        printer_id = _text(request.path_params["id"], 160).strip()
        if not printer_id:
            raise ValueError
        _fields(
            body,
            {
                "qualification_id",
                "mode",
                "resident_queue_verified",
                "startup_macro_verified",
                "delayed_action_verified",
                "alternate_paths_inventory",
                "residual_limits",
                "evidence_digest",
            },
        )
        mode = body["mode"]
        if mode not in external_exclusion.EXCLUSION_MODES:
            raise ValueError
        for bfield in ("resident_queue_verified", "startup_macro_verified", "delayed_action_verified"):
            if type(body[bfield]) is not bool:
                raise ValueError
        if not isinstance(body["alternate_paths_inventory"], dict):
            raise ValueError
        residual_limits = _text(body["residual_limits"], 2000).strip()
        digest = _text(body["evidence_digest"], 64).strip()
        if not residual_limits or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError
        result = automation.qualify_exclusion(
            proof,
            printer_id=printer_id,
            qualification_id=_uuid(body["qualification_id"]),
            mode=mode,
            resident_queue_verified=body["resident_queue_verified"],
            startup_macro_verified=body["startup_macro_verified"],
            delayed_action_verified=body["delayed_action_verified"],
            alternate_paths=body["alternate_paths_inventory"],
            residual_limits=residual_limits,
            evidence_digest=digest,
        )
        return _outcome_reply(result)

    return _reply({"error": "not_found"}, 404)


async def handle(request):
    """HTTP entrypoint for Stage 5 automation arm/disarm, status, and exclusion qualification."""
    path = request.url.path
    allow_drain = (
        (request.method in ("GET", "HEAD") and path.endswith("/automation/status"))
        or (request.method == "POST" and path.endswith("/automation/disarm"))
    )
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
