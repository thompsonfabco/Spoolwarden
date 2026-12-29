"""Stage 6 HTTP handlers, scoped CSV/JSON exports, redacted report contributor, and alert types."""
from __future__ import annotations

import csv
from datetime import datetime
import io
import json
import math
from uuid import UUID

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from ... import alerts, demo, http_body, modules
from ...enterprise import store
from ...enterprise.store.repos import production_analytics
from . import energy_meter, environment_corr, service
from .jobs_api import _control_fields, _int, _result, _text, _uuid
from .private_api import _proof, _reply

MAX_PAGE_LIMIT = 100  # Maximum rows per telemetry, interval, or report page.
MAX_EXPORT_BYTES = 1024 * 1024  # Maximum export payload size (1 MiB).
EXPORT_COLUMNS = (
    "rollup_id",
    "report_kind",
    "period_start",
    "period_end",
    "period_zone",
    "status",
    "version",
    "metric_version",
    "currency",
    "units",
    "coverage",
    "accepted_units",
    "cost_per_good_unit",
    "measured_energy_wh",
    "modeled_energy_wh",
)  # Canonical CSV export columns with units, currency, coverage, metric_version, period_zone, and status.

MAINTENANCE_DUE_ALERT = alerts.AlertType(
    "extension.print_management.maintenance_due",
    "Print management maintenance due",
    ("extension.print_management.service_status",),
    hub_only=True,
)  # Non-sensitive redacted alert definition for maintenance-due reminders.
alert_type = MAINTENANCE_DUE_ALERT  # Alias exported for Wave 3 plugin wiring.


def _route_capability(resource: str) -> str | None:
    if resource == "meters" or resource.startswith("meters/"):
        return "metering"
    if resource in ("telemetry", "reports", "exports") or resource.startswith("exports/"):
        return "analytics"
    if resource == "maintenance" or resource.startswith("maintenance/"):
        return "maintenance_schedule"
    if resource == "environment-correlation":
        return "environment"
    return None


def _req_text(value, limit: int) -> str:
    text = _text(value, limit)
    if not text.strip():
        raise ValueError
    return text


def _bool(value) -> bool:
    if not isinstance(value, bool):
        raise ValueError
    return value


def _positive_number(value) -> int | float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError
    return value


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    text = _text(raw, 64)
    dt = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
    if dt.utcoffset() is None:
        raise ValueError("timezone offset required")
    return dt


def _format_export_csv(reports: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(EXPORT_COLUMNS), lineterminator="\n")
    writer.writeheader()
    for r in reports:
        metrics = dict(r.get("metrics") or {})
        if metrics.get("cost_per_good_unit") is None:
            metrics["cost_per_good_unit"] = "unavailable"
        cov = r.get("coverage") or {}
        writer.writerow(
            {
                "rollup_id": r.get("rollup_id", ""),
                "report_kind": r.get("report_kind", ""),
                "period_start": r.get("period_start", ""),
                "period_end": r.get("period_end", ""),
                "period_zone": r.get("iana_timezone", "UTC"),
                "status": r.get("status", ""),
                "version": r.get("version", ""),
                "metric_version": r.get("calc_version", ""),
                "currency": r.get("currency") or "unavailable",
                "units": "units,Wh",
                "coverage": cov.get("energy_coverage_pct") if cov.get("energy_coverage_pct") is not None else "N/A",
                "accepted_units": metrics.get("accepted_units", 0),
                "cost_per_good_unit": (
                    metrics.get("cost_per_good_unit")
                    if metrics.get("cost_per_good_unit") is not None
                    else "unavailable"
                ),
                "measured_energy_wh": metrics.get("measured_energy_wh", "0"),
                "modeled_energy_wh": metrics.get("modeled_energy_wh", "0"),
            }
        )
    return buf.getvalue()


def _format_export_json(reports: list[dict]) -> dict:
    rows = []
    for r in reports:
        metrics = dict(r.get("metrics") or {})
        if metrics.get("cost_per_good_unit") is None:
            metrics["cost_per_good_unit"] = "unavailable"
        cov = r.get("coverage") or {}
        rows.append(
            {
                "rollup_id": r.get("rollup_id"),
                "report_kind": r.get("report_kind"),
                "period_start": r.get("period_start"),
                "period_end": r.get("period_end"),
                "period_zone": r.get("iana_timezone", "UTC"),
                "status": r.get("status"),
                "version": r.get("version"),
                "metric_version": r.get("calc_version"),
                "currency": r.get("currency"),
                "units": {"energy": "Wh", "mass": "g", "throughput": "units"},
                "coverage": cov,
                "metrics": metrics,
            }
        )
    return {"outcome": "ok", "rows": rows}


def _scoped_read(proof, callback):
    token, user_id = proof
    with store.get("service").read.user(token, consistency="fresh") as (tx, user):
        if not user or user.user_id != user_id:
            raise store.PermissionDenied("session unavailable")
        return callback(tx)


def _scoped_write(proof, callback):
    token, user_id = proof
    with store.get("service").write.user(token, expected_user_id=user_id) as (tx, _):
        return callback(tx)


def _run(request, proof, body, resource: str):
    method = "GET" if request.method == "HEAD" else request.method
    q = request.query_params

    if resource == "meters":
        if method == "GET":
            if set(q) - {"project"} or len(q.multi_items()) != len(q):
                raise ValueError
            project = _text(q["project"], 160) if "project" in q else None
            return _result(_scoped_read(proof, lambda tx: production_analytics.list_meters(tx, project=project)))
        if method == "POST":
            if "meter_id" in body and "target_kind" in body:
                meter_id = _uuid(body.get("meter_id"))
                target_kind = _req_text(body.get("target_kind"), 32)
                target_id = _req_text(body.get("target_id"), 160)
                eff_from = _parse_iso_dt(body.get("effective_from"))
                eff_to = _parse_iso_dt(body.get("effective_to"))
                site_evidence = _req_text(body.get("site_evidence"), 1000)
                if eff_from is None or (eff_to is not None and eff_to <= eff_from):
                    raise ValueError
                return _result(
                    _scoped_write(
                        proof,
                        lambda tx: production_analytics.bind_meter(
                            tx,
                            meter_id=meter_id,
                            target_kind=target_kind,
                            target_id=target_id,
                            effective_from=eff_from,
                            effective_to=eff_to,
                            site_evidence=site_evidence,
                        ),
                    )
                )
            protocol = _req_text(body.get("protocol"), 32)
            endpoint_ref = _req_text(body.get("endpoint_ref"), 256)
            energy_meter.validate_endpoint_ref(protocol, endpoint_ref)
            if body.get("read_only_verified") is not True:
                raise ValueError
            unit = _req_text(body.get("unit"), 16)
            if unit not in energy_meter.ALLOWED_UNITS:
                raise ValueError
            owner_id = _req_text(body.get("owner_id"), 160)
            project_key = _text(body.get("project_key", ""), 160)
            pool_id = _req_text(body.get("pool_id"), 160) if body.get("pool_id") is not None else None
            parent_meter_id = _uuid(body.get("parent_meter_id")) if body.get("parent_meter_id") is not None else None
            name = _req_text(body.get("name"), 160)
            counter_width_bits = body.get("counter_width_bits")
            if counter_width_bits is not None:
                counter_width_bits = _int(counter_width_bits, 1, 64)
                if counter_width_bits not in energy_meter.ALLOWED_COUNTER_BITS:
                    raise ValueError
            calibration_revision = _req_text(body.get("calibration_revision"), 64)
            accuracy_envelope_pct = body.get("accuracy_envelope_pct")
            if accuracy_envelope_pct is not None and (
                type(accuracy_envelope_pct) not in (int, float)
                or not math.isfinite(accuracy_envelope_pct)
                or accuracy_envelope_pct < 0
                or accuracy_envelope_pct > 100
            ):
                raise ValueError
            enabled = _bool(body.get("enabled", False))
            return _result(
                _scoped_write(
                    proof,
                    lambda tx: production_analytics.register_meter(
                        tx,
                        owner_id=owner_id,
                        project_key=project_key,
                        pool_id=pool_id,
                        parent_meter_id=parent_meter_id,
                        name=name,
                        protocol=protocol,
                        endpoint_ref=endpoint_ref,
                        unit=unit,
                        counter_width_bits=counter_width_bits,
                        calibration_revision=calibration_revision,
                        accuracy_envelope_pct=accuracy_envelope_pct,
                        read_only_verified=True,
                        enabled=enabled,
                    ),
                )
            )

    if resource == "telemetry" and method == "GET":
        if set(q) - {"source", "from", "to", "limit", "offset"} or len(q.multi_items()) != len(q):
            raise ValueError
        source = _text(q["source"], 160) if "source" in q else None
        from_ts = _parse_iso_dt(q.get("from"))
        to_ts = _parse_iso_dt(q.get("to"))
        limit = _int(int(q.get("limit", "100")), 1, MAX_PAGE_LIMIT)
        offset = _int(int(q.get("offset", "0")), 0, 1000000)
        return _result(
            _scoped_read(
                proof,
                lambda tx: production_analytics.query_telemetry(
                    tx, source=source, from_ts=from_ts, to_ts=to_ts, limit=limit, offset=offset
                ),
            )
        )

    if resource == "reports" and method == "GET":
        if set(q) - {"report_kind", "from", "to", "limit", "offset"} or len(q.multi_items()) != len(q):
            raise ValueError
        kind = _text(q["report_kind"], 64) if "report_kind" in q else None
        from_ts = _parse_iso_dt(q.get("from"))
        to_ts = _parse_iso_dt(q.get("to"))
        limit = _int(int(q.get("limit", "50")), 1, MAX_PAGE_LIMIT)
        offset = _int(int(q.get("offset", "0")), 0, 1000000)
        return _result(
            _scoped_read(
                proof,
                lambda tx: production_analytics.query_reports(
                    tx, report_kind=kind, from_ts=from_ts, to_ts=to_ts, limit=limit, offset=offset
                ),
            )
        )

    if resource == "exports" and method == "POST":
        fmt = _text(body.get("format", "csv"), 16)
        if fmt not in ("csv", "json"):
            raise ValueError
        owner_id = _text(body.get("owner_id"), 160)
        project_key = _text(body.get("project_key", ""), 160)
        report_kind = _text(body.get("report_kind", "production_summary"), 64)
        filters = body.get("filters") if isinstance(body.get("filters"), dict) else {}
        from_ts = _parse_iso_dt(filters.get("from") if "from" in filters else body.get("from"))
        to_ts = _parse_iso_dt(filters.get("to") if "to" in filters else body.get("to"))

        def _do_export(tx):
            rep_res = production_analytics.query_reports(
                tx, report_kind=report_kind, from_ts=from_ts, to_ts=to_ts, limit=MAX_PAGE_LIMIT, offset=0
            )
            if rep_res.get("outcome") != "ok":
                return rep_res, None
            reports = [
                r
                for r in (rep_res.get("reports") or [])
                if (not owner_id or r.get("owner_id") == owner_id)
                and (not project_key or (r.get("project_key") or "") == project_key)
            ]
            if fmt == "csv":
                content = _format_export_csv(reports)
                raw_bytes = content.encode("utf-8")
            else:
                payload = _format_export_json(reports)
                content = json.dumps(payload, separators=(",", ":"), default=str)
                raw_bytes = content.encode("utf-8")
            if len(raw_bytes) > MAX_EXPORT_BYTES:
                return {"outcome": "invalid"}, None
            metric_ver = reports[0].get("calc_version", "stage6-rollup-v1") if reports else "stage6-rollup-v1"
            created = production_analytics.create_export(
                tx,
                owner_id=owner_id,
                project_key=project_key,
                report_kind=report_kind,
                format=fmt,
                filters=filters,
                row_count=len(reports),
                byte_size=len(raw_bytes),
                metric_version=metric_ver,
            )
            return created, content

        created, content = _scoped_write(proof, _do_export)
        if created.get("outcome") not in ("ok", "created"):
            return _result(created)
        if fmt == "csv":
            return Response(
                content=content,
                status_code=201,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Cache-Control": "private, no-store",
                    "X-Export-Id": str(created["export_id"]),
                },
            )
        return _reply({"outcome": "created", "export_id": created["export_id"], "data": json.loads(content)}, 201)

    if resource.startswith("exports/") and method == "GET":
        export_id = UUID(resource.removeprefix("exports/").removesuffix("/download"))
        res = _scoped_read(proof, lambda tx: production_analytics.get_export(tx, export_id))
        if res.get("outcome") == "ok" and res.get("export", {}).get("expired"):
            return _reply({"error": "not_found"}, 404)
        return _result(res)

    if resource in ("maintenance", "maintenance/schedules") and method == "GET":
        if set(q) - {"printer"} or len(q.multi_items()) != len(q):
            raise ValueError
        printer = _text(q["printer"], 160) if "printer" in q else None
        return _result(_scoped_read(proof, lambda tx: production_analytics.list_maintenance(tx, printer=printer)))

    if resource == "maintenance/schedules" and method == "POST":
        printer_id = _req_text(body.get("printer_id"), 160)
        name = _req_text(body.get("name"), 160)
        trigger_kind = _req_text(body.get("trigger_kind"), 32)
        interval_value = _positive_number(body.get("interval_value"))
        checklist_schema = body.get("checklist_schema")
        if checklist_schema is not None and not isinstance(checklist_schema, (dict, list)):
            raise ValueError
        enforce_lock = _bool(body.get("enforce_lock", True))
        active = _bool(body.get("active", True))
        return _result(
            _scoped_write(
                proof,
                lambda tx: production_analytics.upsert_maintenance_schedule(
                    tx,
                    printer_id=printer_id,
                    name=name,
                    trigger_kind=trigger_kind,
                    interval_value=interval_value,
                    checklist_schema=checklist_schema,
                    enforce_lock=enforce_lock,
                    active=active,
                ),
            )
        )

    if resource == "maintenance/complete" and method == "POST":
        due_id = _uuid(body.get("due_id"))
        checklist_result = body.get("checklist_result")
        if checklist_result is not None and not isinstance(checklist_result, dict):
            raise ValueError
        calibration_ref = _text(body.get("calibration_ref"), 160) if body.get("calibration_ref") is not None else None
        return _result(
            _scoped_write(
                proof,
                lambda tx: production_analytics.complete_maintenance(
                    tx,
                    due_id=due_id,
                    checklist_result=checklist_result,
                    calibration_ref=calibration_ref,
                ),
            )
        )

    if resource == "maintenance/override" and method == "POST":
        due_id = _uuid(body.get("due_id"))
        reason = _req_text(body.get("reason"), 512)
        expires_at = _parse_iso_dt(body.get("expires_at"))
        if expires_at is None:
            raise ValueError
        return _result(
            _scoped_write(
                proof,
                lambda tx: production_analytics.override_maintenance(
                    tx,
                    due_id=due_id,
                    reason=reason,
                    expires_at=expires_at,
                ),
            )
        )

    if resource == "environment-correlation" and method == "GET":
        if set(q) - {"source", "from", "to", "limit", "offset"} or len(q.multi_items()) != len(q):
            raise ValueError
        source = _text(q["source"], 160) if "source" in q else None
        from_ts = _parse_iso_dt(q.get("from"))
        to_ts = _parse_iso_dt(q.get("to"))
        limit = _int(int(q.get("limit", "100")), 1, MAX_PAGE_LIMIT)
        offset = _int(int(q.get("offset", "0")), 0, 1000000)

        def _correlate(tx):
            # Printer and meter samples are not environmental observations; filter before the page is cut.
            tel = production_analytics.query_telemetry(
                tx, source=source, from_ts=from_ts, to_ts=to_ts, limit=limit, offset=offset,
                source_kind="environment",
            )
            if tel.get("outcome") != "ok":
                return tel
            observations = [
                {
                    "source_id": s.get("source_id"),
                    "quantity": s.get("quantity"),
                    "observed_at_utc": s.get("observed_at_utc"),
                    "value": s.get("value") if s.get("value") is not None else s.get("numeric_value"),
                }
                for s in (tel.get("samples") or [])
            ]
            # Advisory correlation uses retained observations only; never spawns a duplicate collector.
            corr = environment_corr.correlate_environment(
                attempts=tel.get("attempts") or [],
                observations=observations,
            )
            corr["outcome"] = "ok"
            return corr

        return _result(_scoped_read(proof, _correlate))

    return _reply({"error": "not_found"}, 404)


async def handle(request):
    """Entry point for Stage 6 HTTP endpoints. Enforces capability gate before any DB/network I/O."""
    resource = request.url.path.removeprefix("/api/production/v1/")
    cap = _route_capability(resource)
    if cap is None or demo.is_on():
        return _reply({"error": "not_found"}, 404)

    try:
        service.require_capability(cap, during_drain=True)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except modules.ModuleError as exc:
        msg = str(exc).lower()
        if "postgresql" in msg:
            return _reply({"error": "unavailable"}, 503)
        return _reply({"error": "not_found"}, 404)

    proof = _proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)

    try:
        if request.method in ("GET", "HEAD"):
            body = {}
        else:
            raw = await http_body.read_bytes(request, 65536)
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_control_fields)
            if not isinstance(body, dict):
                raise ValueError
        return await run_in_threadpool(_run, request, proof, body, resource)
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


def report_contributor(cfg, journal) -> list[str]:
    """Return public-safe redacted operational diagnostics for Hub reports (PM-606).

    Omits owner IDs, job IDs, printer names, costs, and URLs.
    """
    try:
        status = service.status()
    except Exception:
        return ["state=unavailable"]
    caps = ", ".join(status.get("capabilities") or ())
    return [
        f"state={status.get('state', 'unavailable')}",
        f"profile={status.get('profile', 'unknown')}",
        f"capabilities={caps}",
    ]
