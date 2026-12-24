"""Mounted manual assignment decisions and the scoped commitment list."""
import json
import logging

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from . import service
from .jobs_api import _control_fields, _fields, _int, _result, _text, _uuid
from .private_api import _proof, _reply, _scoped

log = logging.getLogger(__name__)  # Report non-fatal shadow audit failures without leaking user data.


def _assignment_enabled() -> bool:
    try:
        service.require_capability("assignment", during_drain=True)
        return True
    except modules.ModuleError as exc:
        if "capability is disabled" in str(exc):
            return False
        raise


def _match_published_rule(items, snap):
    plate = snap.get("plate") or {}
    job = snap.get("job") or {}
    owner_id = plate.get("owner_id")
    project_key = plate.get("project_key") or ""
    dest = job.get("destination")
    matched = []
    for r in items:
        if r.get("status") != "published":
            continue
        if r.get("owner_id") and owner_id and r.get("owner_id") != owner_id:
            continue
        r_proj = r.get("project_key") or ""
        if r_proj and r_proj != project_key:
            continue
        r_pool = r.get("pool_id")
        if r_pool is not None and r_pool != dest:
            continue
        matched.append(r)
    if not matched:
        return None
    matched.sort(key=lambda r: (r.get("pool_id") is None, not bool(r.get("project_key")), -int(r.get("revision") or 0)))
    return matched[0]


def _candidates(request, proof):
    if not _assignment_enabled():
        return _reply({"error": "not_found"}, 404)
    query = request.query_params
    if set(query) - {"rule_set_id"} or len(query.multi_items()) != len(query):
        raise ValueError
    rule_id = _uuid(query["rule_set_id"]) if "rule_set_id" in query else None
    plate = _uuid(request.path_params["id"])

    def _load(tx):
        from ...enterprise.store.repos import production_assignment

        snap = production_assignment.candidates_snapshot(tx, plate)
        if snap.get("outcome") != "ok":
            return snap
        rule = None
        if rule_id is not None:
            rule_res = production_assignment.rule_get(tx, rule_id)
            if rule_res.get("outcome") != "ok":
                return rule_res
            rule = rule_res.get("rule_set")
        else:
            rules_res = production_assignment.rules_list(tx, pool=None, after=None, limit=100)
            if rules_res.get("outcome") == "ok":
                rule = _match_published_rule(rules_res.get("items", []), snap)
        from . import assignment_engine

        decision = assignment_engine.evaluate(snap, rule)
        return {
            "outcome": "ok",
            "plate_id": decision.plate_id,
            "required_mass_g": str(decision.required_mass_g),
            "excluded_factors": list(decision.excluded_factors),
            "active_weight_sum": str(decision.active_weight_sum),
            "recommended_printer_id": decision.recommended_printer_id,
            "candidates": list(decision.candidates),
        }

    return _result(_scoped(proof, _load))


def _prepare_shadow_decision(proof, plate):
    from ...enterprise.store.repos import production_assignment
    from . import assignment_engine

    def _load(tx):
        snap = production_assignment.candidates_snapshot(tx, plate)
        if not isinstance(snap, dict) or snap.get("outcome") != "ok":
            return None
        rules_res = production_assignment.rules_list(tx, pool=None, after=None, limit=100)
        if not isinstance(rules_res, dict) or rules_res.get("outcome") != "ok":
            return None
        rule = _match_published_rule(rules_res.get("items", []), snap)
        if rule is None:
            return None
        decision = assignment_engine.evaluate(snap, rule)
        return (rule, snap, decision)

    try:
        return _scoped(proof, _load)
    except (ValueError, store.StoreError, modules.ModuleError, KeyError, TypeError) as exc:
        log.warning("Shadow pre-assignment evaluation skipped (%s)", type(exc).__name__)
        return None


def _record_shadow_override(
    proof,
    plate,
    printer,
    override_reason,
    shadow_ctx=None,
    post_assign_revision=None,
):
    from ...enterprise.store.repos import production_assignment
    from . import assignment_engine

    with store.get("service").write.user(proof[0], expected_user_id=proof[1]) as (tx, user):
        if not user or user.user_id != proof[1]:
            return
        if shadow_ctx is not None:
            rule, snap, decision = shadow_ctx
            if post_assign_revision is not None:
                plate_revision = int(post_assign_revision)
            else:
                fresh_snap = production_assignment.candidates_snapshot(tx, plate)
                if isinstance(fresh_snap, dict) and fresh_snap.get("outcome") == "ok":
                    plate_revision = int(fresh_snap["plate"]["revision"])
                else:
                    plate_revision = int(snap["plate"]["revision"]) + 1
        else:
            rules_res = production_assignment.rules_list(tx, pool=None, after=None, limit=100)
            if rules_res.get("outcome") != "ok":
                return
            snap = production_assignment.candidates_snapshot(tx, plate)
            if snap.get("outcome") != "ok":
                return
            rule = _match_published_rule(rules_res.get("items", []), snap)
            if rule is None:
                return
            decision = assignment_engine.evaluate(snap, rule)
            plate_revision = int(post_assign_revision) if post_assign_revision is not None else int(snap["plate"]["revision"])
        record_res = production_assignment.record_decision(
            tx,
            plate,
            rule["rule_set_id"],
            rule["revision"],
            rule["definition_digest"],
            snap["event_epoch"],
            plate_revision,
            "shadow",
            decision.required_mass_g,
            snap,
            decision.excluded_factors,
            decision.active_weight_sum,
            list(decision.candidates),
            decision.recommended_printer_id,
            printer,
            override_reason,
        )
        if not isinstance(record_res, dict) or record_res.get("outcome") != "ok":
            outcome = record_res.get("outcome") if isinstance(record_res, dict) else None
            raise ValueError(f"shadow decision recording failed: {outcome}")
        return record_res


def _run(request, proof, body):
    if request.method in ("GET", "HEAD"):
        if request.url.path.endswith("/candidates"):
            return _candidates(request, proof)
        service.require_capability("manual_execution", during_drain=True)
        query = request.query_params
        if set(query) - {"after", "limit"} or len(query.multi_items()) != len(query):
            raise ValueError
        after = _uuid(query["after"]) if "after" in query else None
        limit = _int(int(query.get("limit", "50")), 1, 100)
        from ...enterprise.store.repos import production_reservations
        return _result(_scoped(proof, lambda tx: production_reservations.page(tx, after, limit)))

    withdraw = request.url.path.endswith("/unassign")
    service.require_capability("manual_execution", during_drain=withdraw)
    if request.query_params:
        raise ValueError
    required = {"attempt_id", "revision"}
    assignment_on = not withdraw and _assignment_enabled()
    optional = ("override_reason", "allocations") if assignment_on else ()
    _fields(
        body,
        required | ({"reason"} if withdraw else {"printer_id", "qualification_id", "approval_id"}),
        optional=optional,
    )
    plate = _uuid(request.path_params["id"])
    attempt = _uuid(body["attempt_id"])
    revision = _int(body["revision"], 1, 2**63-1)
    if withdraw:
        reason = _text(body["reason"], 512).strip()
        if not reason:
            raise ValueError
        from . import reservations
        decision = reservations.unassign(proof, plate, revision=revision, attempt_id=attempt, reason=reason)
    else:
        printer = _text(body["printer_id"], 160)
        if not printer.strip():
            raise ValueError
        qualification = _uuid(body["qualification_id"])
        approval = _uuid(body["approval_id"])
        override_reason = _text(body["override_reason"], 512).strip() if body.get("override_reason") is not None else None
        allocations = body.get("allocations")
        if allocations is not None:
            if not isinstance(allocations, list) or not allocations or not all(isinstance(a, dict) for a in allocations):
                raise ValueError
        shadow_ctx = _prepare_shadow_decision(proof, plate) if assignment_on else None
        from . import reservations
        decision = reservations.assign(
            proof,
            plate,
            revision=revision,
            attempt_id=attempt,
            printer_id=printer,
            qualification_id=qualification,
            approval_id=approval,
            allocations=allocations,
        )
        if assignment_on and decision.get("outcome") == "ok":
            try:
                _record_shadow_override(
                    proof,
                    plate,
                    printer,
                    override_reason,
                    shadow_ctx,
                    post_assign_revision=decision.get("plate_revision") or decision.get("revision"),
                )
            except (ValueError, store.StoreError, modules.ModuleError, KeyError, TypeError) as exc:
                log.warning("Shadow decision recording failed (%s)", type(exc).__name__)
    if decision["outcome"] == "held":
        return _reply({"error":"held", "reason_code":decision["reason_code"]}, 409)
    return _result(decision)


async def handle(request):
    proof = _proof(request)
    if proof is None:
        return _reply({"error":"unauthorized"}, 401)
    try:
        body = {}
        if request.method == "POST":
            raw = await http_body.read_bytes(request, 8192)
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_control_fields)
        return await run_in_threadpool(_run, request, proof, body)
    except http_body.BodyTooLarge:
        return _reply({"error":"request_too_large"}, 413)
    except (ValueError, OverflowError, RecursionError):
        return _reply({"error":"invalid_request"}, 422)
    except store.PermissionDenied:
        return _reply({"error":"forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (OSError, modules.ModuleError, store.StoreError):
        return _reply({"error":"unavailable"}, 503)
