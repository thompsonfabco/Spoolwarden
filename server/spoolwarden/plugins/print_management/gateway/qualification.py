"""Qualification manifest API, version-pin validator, and drift-invalidation CLI."""
from __future__ import annotations

import argparse
import json
import re

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .... import modules
from ....enterprise import service_accounts, store
from ....enterprise.store.repos import production_gateway_qualification
from .. import service
from ..companion import auth as companion_auth

REQUIRED_FEATURES = (
    "native_status",
    "upload",
    "start",
    "pause_resume_cancel",
    "material_sync",
    "camera",
    "admission_context_retry",
    "restore_replay_refusal",
    "executable_policy",
    "strict_tls_http_wss",
)  # Canonical 10 feature keys required in every gateway_protocol_profile record.

VALID_STATUSES = frozenset({
    "not_tested",
    "pass",
    "fail",
    "blocked",
    "unsupported",
    "not_applicable",
    "invalidated",
})  # Allowed qualification status values.

VALID_EVIDENCE_LEVELS = frozenset({"D", "S", "F", "H", "R"})  # Allowed evidence rigor levels.
ROLLING_BRANCH_TOKENS = frozenset({"main", "master", "head", "nightly", "latest", "dev", "edge"})  # Unpinned rolling refs.
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")  # Lowercase 64-hex SHA-256 digest pattern.
RECORD_QUALIFICATION_KEYS = frozenset({
    "profile_id",
    "profile_revision",
    "slicer_build",
    "slicer_sha256",
    "source_commit",
    "plugin_version",
    "plugin_sha256",
    "os_platform",
    "printer_family",
    "printer_model",
    "firmware_version",
    "printer_authorization_mode",
    "gateway_version",
    "auth_mode",
    "tls_mode",
    "acl_revision",
    "preserves_admission_context",
    "status",
    "evidence_level",
    "feature_results",
    "evidence_refs",
})  # Accepted keyword parameters for production_gateway_qualification.record_qualification.


def _capability_enabled(cap: str) -> bool:
    fn = getattr(service, "capability_enabled", None)
    if callable(fn):
        return bool(fn(cap))
    try:
        service.require_capability(cap)
        return True
    except Exception:
        return False


def _reply(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "private, no-store"})


def validate_qualification_record(record: dict) -> list[str]:
    """Validate a qualification manifest record against Stage 0/3 pin and evidence rules."""
    errors: list[str] = []
    if not isinstance(record, dict):
        return ["record must be a JSON object"]
    status = record.get("status")
    level = record.get("evidence_level")
    if status not in VALID_STATUSES:
        errors.append("invalid status")
    if level not in VALID_EVIDENCE_LEVELS:
        errors.append("invalid evidence_level")

    features = record.get("feature_results")
    if not isinstance(features, dict):
        errors.append("feature_results must be an object")
    else:
        for key in REQUIRED_FEATURES:
            if key not in features:
                errors.append(f"missing feature_results.{key}")
            elif features[key] not in VALID_STATUSES:
                errors.append(f"invalid status for feature_results.{key}")

    slicer_build = str(record.get("slicer_build") or "").strip().lower()
    source_commit = str(record.get("source_commit") or "").strip().lower()
    if slicer_build in ROLLING_BRANCH_TOKENS or source_commit in ROLLING_BRANCH_TOKENS:
        errors.append("rolling branch references are rejected")

    sha = record.get("slicer_sha256")
    if sha is not None and (not isinstance(sha, str) or not SHA256_HEX_RE.match(sha)):
        errors.append("slicer_sha256 must be 64 lowercase hex characters")

    if status == "pass" and level == "R":
        if record.get("tls_mode") not in ("strict_ca", "strict_mtls"):
            errors.append("release-approved qualification requires strict_ca or strict_mtls")
        if not sha or not SHA256_HEX_RE.match(str(sha)):
            errors.append("release-approved qualification requires pinned slicer_sha256")
        if not record.get("acl_revision"):
            errors.append("release-approved qualification requires acl_revision (IPv4/IPv6 VLAN ACL)")
        if not record.get("reviewer") or not record.get("approved_at"):
            errors.append("release-approved qualification requires reviewer and approved_at")
        if record.get("profile_id") == "bambu-native":
            refs = record.get("evidence_refs")
            if not isinstance(refs, list) or not refs or not any(
                isinstance(r, dict) and r.get("vendor_authorized") is True for r in refs
            ):
                errors.append("bambu-native requires vendor_authorized evidence_refs for R approval")
    return errors


def handle_unsupported_profile(profile_id: str) -> dict:
    """Return an honest unavailable response for unsupported native profiles (AT-040)."""
    return {
        "status": "unavailable",
        "profile_id": profile_id,
        "reason": "unsupported_native_profile",
        "companion_supported": True,
        "companion_native": False,
    }


async def handle(request) -> JSONResponse:
    """HTTP handler for GET /api/production/v1/gateway/qualification."""
    if not _capability_enabled("native_slicer"):
        return _reply({"error": "not_found"}, 404)
    principal = companion_auth.proof(request)
    if principal is None:
        return _reply({"error": "unauthorized"}, 401)
    if principal.principal_kind != "user":
        return _reply({"error": "forbidden"}, 403)

    def _load(tx, _actor):
        return production_gateway_qualification.list_qualifications(tx)

    try:
        rows = await run_in_threadpool(
            companion_auth.scoped_tx,
            principal,
            action="production.gateway.manage",
            min_level=1,
            op="status",
            callback=_load,
        )
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (modules.ModuleError, store.StoreError):
        return _reply({"error": "unavailable"}, 503)
    if rows is None:
        return _reply({"error": "forbidden"}, 403)
    return _reply({"profiles": rows})


def gateway_qualification_command(args: list[str]) -> int:
    """CLI handler for `spoolwarden print-management gateway-qualification {show,record,invalidate}`."""
    from ....cli import context

    if not context._require_root():
        return 1
    parser = argparse.ArgumentParser(prog="spoolwarden print-management gateway-qualification")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    sub.add_parser("show")

    p_rec = sub.add_parser("record")
    p_rec.add_argument("--manifest", required=True, help="Path to qualification manifest JSON file")

    p_inv = sub.add_parser("invalidate")
    p_inv.add_argument("--profile-id", required=True)
    p_inv.add_argument("--revision", type=int, required=True)
    p_inv.add_argument("--reason", required=True)

    parsed = parser.parse_args(args)
    if parsed.subcommand == "show":
        with store.get("helper").read.helper() as rtx:
            rows = production_gateway_qualification.list_qualifications(rtx) or []
        print(json.dumps({"profiles": rows}))
        return 0
    if parsed.subcommand == "record":
        with open(parsed.manifest, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        errs = validate_qualification_record(manifest)
        if errs:
            print(json.dumps({"outcome": "invalid", "errors": errs}))
            return 1
        filtered = {k: v for k, v in manifest.items() if k in RECORD_QUALIFICATION_KEYS}
        with store.get("helper").write.helper() as wtx:
            res = production_gateway_qualification.record_qualification(wtx, **filtered)
        print(json.dumps(res))
        return 0 if res.get("outcome") == "ok" else 1
    service_accounts._require_root("invalidating gateway qualification")
    with store.get("helper").write.helper() as wtx:
        res = production_gateway_qualification.invalidate_qualification(
            wtx,
            profile_id=parsed.profile_id,
            profile_revision=parsed.revision,
            reason=parsed.reason,
        )
    print(json.dumps(res))
    return 0 if res.get("outcome") == "ok" else 1
