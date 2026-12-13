"""Authenticated Stage 4 assignment rule management and dry-run simulation routes."""
from __future__ import annotations

import json
import threading

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from ...enterprise.store.repos import production_assignment
from . import assignment_engine, assignment_rules, service
from .jobs_api import _control_fields, _fields, _int, _result, _text, _uuid
from .private_api import _proof, _reply, _scoped

# One rule publish at a time in this Hub: two publishes at once deadlock on the production control row (each holds
# it shared, then sequences its event), and a stale check and its publish are not split by another publish here.
_PUBLISH_LOCK = threading.Lock()


def _assignment_enabled() -> bool:
    try:
        service.require_capability("assignment", during_drain=True)
        return True
    except modules.ModuleError as exc:
        if "capability is disabled" in str(exc):
            return False
        raise


def _stale_draft(tx, rule_id, expected_rev):
    """Whether the draft about to be published is numbered below the revision of the same rule (same logical id) that
    is published now (RTA-X0028). Not refused, because a draft records no base revision: a draft numbered above the
    published revision but made from an older one, and a draft older than a revision that was published and has since
    been superseded by another rule.

    Read in the publishing transaction, on its own connection, right before the publish statement: the draft through
    the publish right, the published revisions (ids, numbers, digests, no definitions) under the Hub's own dispatch
    task inside a savepoint that is rolled back, which restores the caller's context. The caller needs no right beyond
    publishing and gets nothing of what was read. Publishes of this Hub wait for each other (_PUBLISH_LOCK), so none
    of them lands between this read and the publish statement; another process publishing in that gap is not seen."""
    draft = production_assignment.rule_get(tx, rule_id, "publish")
    if (draft.get("outcome") != "ok" or draft["rule_set"]["status"] != "draft"
            or int(draft["rule_set"]["revision"]) != expected_rev):
        return False   # the publish statement answers not found, denied or conflict itself
    logical, revision = str(draft["rule_set"]["logical_id"]), int(draft["rule_set"]["revision"])
    tx.cur.execute("SAVEPOINT sw_rule_stale")
    try:
        tx.cur.execute("SELECT ctx.begin_task('production_dispatch')")
        if tx.cur.fetchone()[0] is not True:
            raise store.StoreError("published rules unreadable")
        snap = production_assignment.recompute_policy_snapshot(tx)
    finally:
        tx.cur.execute("ROLLBACK TO SAVEPOINT sw_rule_stale")
        tx.cur.execute("RELEASE SAVEPOINT sw_rule_stale")
    if not isinstance(snap, dict) or snap.get("outcome") != "ok":
        raise store.StoreError("published rules unreadable")
    return any(str(r.get("logical_id")) == logical and int(r.get("revision") or 0) > revision
               for r in snap.get("rules") or [])


def _run(request, proof, body):
    if not _assignment_enabled():
        return _reply({"error": "not_found"}, 404)

    path = request.url.path
    if request.method in ("GET", "HEAD"):
        query = request.query_params
        if set(query) - {"pool", "after", "limit"} or len(query.multi_items()) != len(query):
            raise ValueError
        pool = _text(query["pool"], 160) if "pool" in query else None
        after = _uuid(query["after"]) if "after" in query else None
        limit = _int(int(query.get("limit", "50")), 1, 100)
        return _result(_scoped(proof, lambda tx: production_assignment.rules_list(tx, pool=pool, after=after, limit=limit)))

    if path.endswith("/publish"):
        service.require_capability("assignment", during_drain=False)
        if request.query_params:
            raise ValueError
        _fields(body, {"expected_revision"})
        rule_id = _uuid(request.path_params["id"])
        expected_rev = _int(body["expected_revision"], 1, 2**63 - 1)
        with _PUBLISH_LOCK, store.get("service").write.user(proof[0], expected_user_id=proof[1]) as (tx, user):
            if not user or user.user_id != proof[1]:
                raise store.PermissionDenied("session unavailable")
            if _stale_draft(tx, rule_id, expected_rev):
                return _reply({"error": "stale_revision"}, 409)
            return _result(production_assignment.rule_publish(tx, rule_id, expected_rev))

    if path.endswith("/simulate"):
        if request.query_params:
            raise ValueError
        _fields(body, {"plate_id"})
        rule_id = _uuid(request.path_params["id"])
        plate_id = _uuid(body["plate_id"])

        def _dry_run(tx):
            rule_res = production_assignment.rule_get(tx, rule_id, "simulate")
            if rule_res.get("outcome") != "ok":
                return rule_res
            target = rule_res["rule_set"]
            snap = production_assignment.candidates_snapshot(tx, plate_id)
            if snap.get("outcome") != "ok":
                return snap
            decision = assignment_engine.evaluate(snap, target)
            return {
                "outcome": "ok",
                "dry_run": True,
                "rule_set_id": str(rule_id),
                "plate_id": decision.plate_id,
                "required_mass_g": str(decision.required_mass_g),
                "excluded_factors": list(decision.excluded_factors),
                "active_weight_sum": str(decision.active_weight_sum),
                "recommended_printer_id": decision.recommended_printer_id,
                "candidates": list(decision.candidates),
            }

        return _result(_scoped(proof, _dry_run))

    # POST /rules: create validated draft rule revision
    service.require_capability("assignment", during_drain=False)
    if request.query_params:
        raise ValueError
    _fields(body, {"name", "mode", "definition"}, optional={"logical_id", "owner_id", "project_key", "pool_id"})
    name = _text(body["name"], 160).strip()
    if not name:
        raise ValueError
    mode = _text(body["mode"], 32)
    logical_id = _uuid(body["logical_id"]) if body.get("logical_id") is not None else None
    owner_id = _text(body["owner_id"], 160) if body.get("owner_id") is not None else proof[1]
    project_key = _text(body["project_key"], 160) if body.get("project_key") is not None else ""
    pool_id = _text(body["pool_id"], 160) if body.get("pool_id") is not None else None

    raw_def = dict(body["definition"]) if isinstance(body["definition"], dict) else body["definition"]
    if isinstance(raw_def, dict) and "mode" not in raw_def:
        raw_def["mode"] = mode
    validated = assignment_rules.validate_rule_set(raw_def)
    if validated.mode != mode:
        raise ValueError("rule mode mismatch")

    with store.get("service").write.user(proof[0], expected_user_id=proof[1]) as (tx, user):
        if not user or user.user_id != proof[1]:
            raise store.PermissionDenied("session unavailable")
        res = production_assignment.rule_create_draft(
            tx,
            logical_id,
            owner_id,
            project_key,
            pool_id,
            name,
            mode,
            validated.definition,
            validated.definition_digest,
        )
    if res.get("outcome") == "ok":
        return _reply({**res, "definition_digest": validated.definition_digest}, 201)
    return _result(res)


async def handle(request):
    """ASGI entrypoint for Stage 4 rules endpoints."""
    proof = _proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        if not _assignment_enabled():
            return _reply({"error": "not_found"}, 404)
        body = {}
        if request.method == "POST":
            raw = await http_body.read_bytes(request, 65536)
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_control_fields)
        return await run_in_threadpool(_run, request, proof, body)
    except http_body.BodyTooLarge:
        return _reply({"error": "request_too_large"}, 413)
    except (ValueError, OverflowError, RecursionError):
        return _reply({"error": "invalid_request"}, 422)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except (OSError, modules.ModuleError, store.StoreError):
        return _reply({"error": "unavailable"}, 503)
