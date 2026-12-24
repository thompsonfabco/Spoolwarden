"""Context-bound order admission and versioned human decisions."""
from datetime import datetime, timezone
import json
from uuid import UUID, uuid4

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from ...enterprise.store.repos import production, production_gateway_clients, production_jobs, production_work_orders
from . import service
from .companion import auth as companion_auth
from .private_api import _reply, _scoped


def _control_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs) or any(isinstance(v, str) and v and not v.isprintable() for _, v in pairs):
        raise ValueError
    return fields


def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit or (value and not value.isprintable()):
        raise ValueError
    return value


def _int(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError
    return value


def _uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError
    return UUID(value)


def _fields(value, required, optional=()):
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - set(optional):
        raise ValueError


def _payload(body):
    # Domain validation runs once in the repository, shared by HTTP and other callers.
    if "artifact_id" not in body:
        raise ValueError
    body["artifact_id"] = str(_uuid(body["artifact_id"]))
    if "due_at" in body:
        raw = _text(body["due_at"], 40)
        if "T" not in raw:
            raise ValueError
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00") if raw.endswith("Z") else raw)
        if parsed.utcoffset() is None:
            raise ValueError
        body["due_at"] = parsed.astimezone(timezone.utc).isoformat()
    if "pool_id" in body and "printer_id" in body:
        raise ValueError
    return _text(body.get("project_id", ""), 160), _text(body.get("pool_id", body.get("printer_id", "hub")), 160)


def _result(result):
    outcome = result["outcome"]
    if outcome in ("ok", "created", "existing"):
        return _reply(result, 201 if outcome == "created" else 200)
    status = {"submission_reconciliation_required": 409, "conflict": 409, "invalid": 422,
              "not_found": 404, "denied": 403}[outcome]
    response = {"error": outcome}
    if outcome == "submission_reconciliation_required" and result.get("reconciliation_id"):
        response["reconciliation_id"] = str(result["reconciliation_id"])
    return _reply(response, status)


def _user_tuple(proof):
    if isinstance(proof, companion_auth.PrincipalProof):
        if proof.principal_kind != "user":
            raise store.PermissionDenied("user session required")
        return proof.token_hash, proof.principal_id
    return proof


def _check_companion_sa(proof, *, during_drain=False):
    if (
        isinstance(proof, companion_auth.PrincipalProof)
        and proof.principal_kind == "service_account"
        and not service.capability_enabled("companion_submission", during_drain=during_drain)
    ):
        raise store.PermissionDenied("companion submission disabled")


def _run(request, proof, body, *, prefix="/api/production/v1/"):
    resource = request.url.path.removeprefix(prefix)
    if request.method in ("GET", "HEAD"):
        if resource.startswith("jobs/"):
            job_id = _uuid(request.path_params["id"])

            def detail(tx):
                original = production.job_metadata(tx, job_id)
                if original:
                    current = production_jobs.detail(tx, job_id)
                    if current and current.get("outcome") == "ok":
                        original.update({k: v for k, v in current.items() if k != "outcome"})
                    status_info = service.status()
                    drain = dict(production_jobs.drain_summary(tx) or {})
                    drain["draining"] = status_info["state"] == "DRAINING"
                    drain["state"] = status_info["state"]
                    original["drain"] = drain
                return original

            if isinstance(proof, companion_auth.PrincipalProof) and proof.principal_kind == "service_account":
                _check_companion_sa(proof, during_drain=True)
                service.require_capability("core", during_drain=True)

                def _sa_detail(tx, _actor):
                    original = production_gateway_clients.companion_job_get(tx, job_id)
                    if isinstance(original, dict) and original.get("outcome") == "denied":
                        raise store.PermissionDenied("companion job access denied")
                    if not original or (isinstance(original, dict) and original.get("outcome") == "not_found"):
                        return None
                    status_info = service.status()
                    drain = dict(production_jobs.drain_summary(tx) or {})
                    drain["draining"] = status_info["state"] == "DRAINING"
                    drain["state"] = status_info["state"]
                    original["drain"] = drain
                    return original

                result = companion_auth.scoped_tx(
                    proof,
                    action="production.jobs.view",
                    min_level=1,
                    op="read_own",
                    callback=_sa_detail,
                )
            elif isinstance(proof, companion_auth.PrincipalProof):
                service.require_capability("core", during_drain=True)
                result = companion_auth.scoped_tx(
                    proof,
                    action="production.jobs.view",
                    min_level=1,
                    op="read_own",
                    callback=lambda tx, _actor: detail(tx),
                )
            else:
                result = _scoped(proof, detail)
            return _reply(result) if result else _reply({"error": "not_found"}, 404)
        service.require_capability("manual_execution", during_drain=True)
        query = request.query_params
        if set(query) - {"key", "project"} or len(query.multi_items()) != len(query):
            raise ValueError
        key = _uuid(query["key"]) if "key" in query else None
        project = _text(query.get("project", ""), 160)
        if isinstance(proof, companion_auth.PrincipalProof) and proof.principal_kind == "service_account":
            _check_companion_sa(proof, during_drain=True)
            reconcile_res = companion_auth.scoped_tx(
                proof,
                action="production.jobs.view",
                min_level=1,
                op="read_own",
                project=project,
                callback=lambda tx, _actor: production_gateway_clients.companion_reconciliation(
                    tx,
                    project=project,
                    limit=500 if key is not None else 100,
                ),
            )
            if key is not None and isinstance(reconcile_res, dict) and reconcile_res.get("outcome") == "ok":
                reconcile_res = {
                    **reconcile_res,
                    "items": [
                        item
                        for item in (reconcile_res.get("items") or [])
                        if str(item.get("idempotency_key") or "") == str(key)
                    ],
                }
        elif isinstance(proof, companion_auth.PrincipalProof):
            reconcile_res = companion_auth.scoped_tx(
                proof,
                action="production.jobs.view",
                min_level=1,
                op="read_own",
                project=project,
                callback=lambda tx, _actor: production_jobs.reconciliation(tx, key=key, project=project),
            )
        else:
            reconcile_res = _scoped(proof, lambda tx: production_jobs.reconciliation(tx, key=key, project=project))
        return _result(reconcile_res)

    if resource.startswith("submission-reconciliation/"):
        cfg = service.require_capability("core", during_drain=True)
        if not service.capability_enabled("manual_execution", cfg, during_drain=True):
            raise modules.ModuleError("manual job reconciliation is unavailable")
    else:
        allow_drain = resource.startswith("jobs/") and resource.rsplit("/", 1)[-1] in ("hold", "cancel")
        service.require_capability("manual_execution", during_drain=allow_drain)

    if resource in ("jobs", "admission-contexts"):
        submitting = resource == "jobs"
        if submitting and not {"admission_context_id", "admission_epoch", "idempotency_key"} <= body.keys():
            return _reply({"error": "admission_context_required"}, 422)
        key = _uuid(body.pop("idempotency_key")) if "idempotency_key" in body else uuid4()
        if submitting:
            context = _uuid(body.pop("admission_context_id"))
            epoch = _uuid(body.pop("admission_epoch"))
        project, destination = _payload(body)
        args = dict(project=project, destination=destination, key=key, payload=body)

        def _submit_tx(tx, _actor=None):
            if isinstance(proof, companion_auth.PrincipalProof) and proof.principal_kind == "service_account":
                live_epoch = production_jobs._epoch()
                epoch_str = str(live_epoch) if live_epoch is not None else None
                if submitting:
                    return production_gateway_clients.companion_submit(
                        tx,
                        context_id=str(context),
                        live_epoch=epoch_str,
                        claimed_epoch=str(epoch),
                        project=project,
                        destination=destination,
                        key=str(key),
                        payload=body,
                    )
                return production_gateway_clients.companion_context(
                    tx,
                    epoch=epoch_str,
                    project=project,
                    destination=destination,
                    key=str(key),
                    payload=body,
                )
            if submitting:
                return production_jobs.submit(tx, context=context, epoch=epoch, **args)
            return production_jobs.new_context(tx, **args)

        if isinstance(proof, companion_auth.PrincipalProof):
            _check_companion_sa(proof)
            result = companion_auth.scoped_write_tx(
                proof,
                action="production.jobs.submit",
                min_level=2,
                op="submit",
                project=project,
                callback=_submit_tx,
            )
        else:
            token, actor = proof
            with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
                result = _submit_tx(tx)
        if submitting and result["outcome"] == "conflict":
            return _reply({"error": "idempotency_conflict"}, 409)
        if not submitting and result["outcome"] in ("ok", "created"):
            result["idempotency_key"] = str(key)
        return _result(result)

    token, actor = _user_tuple(proof)
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        if resource.startswith("jobs/"):
            _fields(body, {"revision"}, {"reason"})
            result = production_jobs.change(tx, _uuid(request.path_params["id"]), action=resource.split("/")[-1],
                revision=_int(body["revision"], 1, 2**63-1), reason=_text(body.get("reason", ""), 512))
        elif resource.endswith("/quality"):
            _fields(
                body,
                {"revision", "accepted", "rejected", "reason"},
                {"correction_of", "uninspected", "material_lot", "qualification_id", "defect_codes"},
            )
            if not _text(body["reason"], 512):
                raise ValueError
            stage5_keys = {"uninspected", "material_lot", "qualification_id", "defect_codes"}
            if stage5_keys & body.keys():
                if not service.capability_enabled("work_orders"):
                    return _reply({"error": "not_found"}, 404)
                uninspected = _int(body.get("uninspected", 0), 0, 1000)
                material_lot = _text(body["material_lot"], 160) if body.get("material_lot") is not None else None
                qualification_id = (
                    _uuid(body["qualification_id"]) if body.get("qualification_id") is not None else None
                )
                raw_defects = body.get("defect_codes")
                if raw_defects is None:
                    defect_codes = []
                else:
                    if not isinstance(raw_defects, list) or len(raw_defects) > 32:
                        raise ValueError
                    defect_codes = [_text(code, 64).strip() for code in raw_defects]
                    if any(not code for code in defect_codes):
                        raise ValueError
                result = production_work_orders.inspect_attempt_v2(
                    tx,
                    _uuid(request.path_params["id"]),
                    revision=_int(body["revision"], 1, 2**63 - 1),
                    accepted=_int(body["accepted"], 0, 1000),
                    rejected=_int(body["rejected"], 0, 1000),
                    uninspected=uninspected,
                    reason=body["reason"],
                    correction_of=_uuid(body["correction_of"]) if "correction_of" in body else None,
                    material_lot=material_lot,
                    qualification_id=qualification_id,
                    defect_codes=defect_codes,
                )
            else:
                result = production_jobs.inspect_attempt(tx, _uuid(request.path_params["id"]),
                    revision=_int(body["revision"], 1, 2**63-1), accepted=_int(body["accepted"], 0, 1000),
                    rejected=_int(body["rejected"], 0, 1000), reason=body["reason"],
                    correction_of=_uuid(body["correction_of"]) if "correction_of" in body else None)
        else:
            _fields(body, {"resolution", "evidence"})
            if body["resolution"] not in ("retained_original", "already_fulfilled", "unresolved", "explicit_new_order"):
                raise ValueError
            if not _text(body["evidence"], 512):
                raise ValueError
            result = production_jobs.reconcile(tx, _uuid(request.path_params["id"]),
                                                reason=body["resolution"], evidence=body["evidence"])
    return _result(result)


async def handle(request):
    proof = companion_auth.proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        body = {}
        if request.method == "POST":
            raw = await http_body.read_bytes(request, http_body.DEFAULT_JSON_CAP)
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
    except store.ConstraintViolation as exc:
        if exc.constraint == "production_file_cleaned":    # submitted for a file whose bytes were cleaned up
            return _reply({"error": "file_cleaned"}, 409)
        return _reply({"error": "unavailable"}, 503)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (OSError, modules.ModuleError, store.StoreError):
        return _reply({"error": "unavailable"}, 503)
