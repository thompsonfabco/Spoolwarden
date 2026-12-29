"""Trusted read-only print management contributions."""
import json

from ...alerts import AlertType
from ...core.maintenance import HealthCheck, MaintenanceTask
from ...core.plugins import CommandSpec, HubPlugin, HubTabSpec, ModuleMeta, RouteSpec
from ...event_kinds import Kind
from ...rule_execution import ActionExecutor
from ...rules import ActionSpec


async def _private_read(request):
    # Discovery also runs while the module registry is being constructed.
    from .private_api import _handle
    return await _handle(request)


async def _readiness(request):
    from .readiness_api import handle
    return await handle(request)


async def _circuits(request):
    from .circuit_api import handle
    return await handle(request)


async def _assignment(request):
    from .assignment_api import handle
    return await handle(request)


async def _jobs(request):
    from .jobs_api import handle
    return await handle(request)


async def _dispatch(request):
    from .dispatch_api import handle
    return await handle(request)


async def _usage_review(request):
    from .usage_api import handle
    return await handle(request)


def _review_material(args):
    from .reservations import review_command
    return review_command(args)


def _inventory_authority(args):
    from .usage_cutover import command
    return command(args)


def _usage_tick():
    from .usage_links import tick
    tick()


async def _upload(request):
    from .upload_api import handle
    return await handle(request)


async def _endpoint(request):
    from .endpoint_registry import _handle
    return await _handle(request)


async def _fleet(request):
    from .fleet_api import handle
    return await handle(request)


async def _gateway_status(request):
    from .gateway_status_api import handle
    return await handle(request)


async def _gateway_submit(request):
    from .gateway.listener import handle_submit
    return await handle_submit(request)


async def _gateway_commands(request):
    from .gateway.commands import handle
    return await handle(request)


async def _gateway_camera(request):
    from .gateway.media_relay import handle
    return await handle(request)


async def _gateway_qualification_http(request):
    from .gateway.qualification import handle
    return await handle(request)


async def _rules(request):
    from .rules_api import handle
    return await handle(request)


async def _automation(request):
    from .automation_api import handle
    return await handle(request)


async def _file_cleanup(request):
    from .file_cleanup_api import handle
    return await handle(request)


async def _work_orders(request):
    from .work_orders_api import handle
    return await handle(request)


async def _shift_tasks(request):
    from .shift_tasks_api import handle
    return await handle(request)


async def _analytics(request):
    from .analytics_api import handle
    return await handle(request)


_AUTHED_WEBHOOKS = None  # Lazily wrapped middleware._authed(webhooks_api.handle) handler.


def _authed_webhooks():
    global _AUTHED_WEBHOOKS
    if _AUTHED_WEBHOOKS is None:
        from ...api.middleware import _authed
        from .webhooks_api import handle

        _AUTHED_WEBHOOKS = _authed(handle)
    return _AUTHED_WEBHOOKS


async def _webhooks(request):
    from starlette.concurrency import run_in_threadpool
    from . import service
    from .private_api import _reply

    if not await run_in_threadpool(service.capability_configured, "webhooks"):
        return _reply({"error": "not_found"}, 404)
    return await _authed_webhooks()(request)


def _gateway_client(args):
    from .companion.identity import gateway_client_command

    argv = args if isinstance(args, list) else list(getattr(args, "args", []) or [])
    return gateway_client_command(argv)


def _gateway_qualification(args):
    from .gateway.qualification import gateway_qualification_command

    argv = args if isinstance(args, list) else list(getattr(args, "args", []) or [])
    return gateway_qualification_command(argv)


def _fleet_hub_routes(page):
    from .fleet_api import hub_routes
    return hub_routes(page)


def _production_hub_routes(page):
    from .hub_api import hub_routes
    return hub_routes(page)


def _status(_args):
    from ...modules import ModuleError
    from . import service

    try:
        result = service.status()
    except ModuleError as exc:
        print(str(exc))
        return 1
    if result["state"] == "DRAINING":
        result["end_drain"] = service.END_DRAIN_COMMAND
    from . import file_cleanup

    try:
        result["print_files"] = file_cleanup.current()
    except Exception:  # noqa: BLE001 - the status still prints when the database cannot say
        result["print_files"] = None
    print(json.dumps(result))
    return 0


def _end_drain(_args):
    from ... import modules, output
    from ...cli import context
    from . import service

    if not context._require_root():
        return 1
    try:
        ended = service.end_drain()
    except modules.ModuleError as exc:
        output.error(str(exc))
        return 1
    if not ended:
        output.out("Print management is not draining.")
        return 0
    if not service.capability_configured("manual_execution"):
        output.out("The drain is ended. This profile only observes, so job intake stays closed.")
        return 0
    output.out("The drain is ended. Job intake stays closed until you open it: "
               "sudo spoolwarden print-management admission-anchor --open-intake")
    return 0


def _drain(_args):
    from ... import config, demo, modules
    from ...cli import context
    from . import service

    if not context._require_root():
        return 1
    with config._save_lock(config.paths().etc):
        cfg = config.load_raw()
        if demo.is_on():
            raise modules.ModuleError("print management is unavailable")
        local = config.print_management_activation()
        if local is None or local == b"release-approved\n":
            raise modules.ModuleError("print management has no active local policy")
        approved = service.saved_policy(local)
        flags = cfg.get("modules")
        if not isinstance(flags, dict) or not all(flags.get(name) is True for name in ("server", "enterprise")):
            raise modules.ModuleError("restore the server and enterprise features before recovering print management")
        if type(flags.get("print_management", False)) is not bool:
            raise modules.ModuleError("print management needs a boolean feature flag")
        # A partial restore can omit this switch while local obligations still exist.
        # Recover only the PM switch; the operator must restore its other dependencies.
        flags["print_management"] = True
        service.validate_config(cfg)
        cfg.setdefault("print_management", {})["draining"] = True
        approved_profile = approved["print_management"]["profile"]
        actual_profile = cfg.get("print_management", {}).get("profile", "manual_core")
        allowed_caps = service._PROFILES[approved_profile] & service._PROFILES[actual_profile]
        candidates = [
            (len(caps), name)
            for name, caps in service._PROFILES.items()
            if caps <= allowed_caps
        ]
        cfg["print_management"]["profile"] = max(candidates)[1] if candidates else "observe_only"
        allowed_exts = sorted(service._extensions(approved) & service._extensions(cfg))
        if allowed_exts:
            cfg["print_management"]["extensions"] = allowed_exts
        else:
            cfg["print_management"].pop("extensions", None)
        config.save(cfg, reconcile_print_policy=True)
    from ...enterprise.store import StoreError, admin_ops
    from . import admission_anchor

    closed = True  # False when the database could not be reached, so the intake closure is unconfirmed
    try:
        with admin_ops.open_owner_connection() as conn, conn.cursor() as cur:
            admission_anchor.close_intake(cur)
    except StoreError:
        closed = False  # Enterprise DB may be unreachable during offline or partial recovery drain.
    print("Print management is draining.")
    print(f"To end the drain later: {service.END_DRAIN_COMMAND}")
    if not closed:
        print("The database could not be reached, so closing job intake is unconfirmed. "
              "Disabling stays refused until closure is confirmed, no recovery hold is set and no open work remains.")
    return 0


def _scope_policy(args):
    from .scope_admin import command
    return command(args)


def _admission_anchor(args):
    clear_hold = bool(getattr(args, "clear_recovery_hold", False))
    evidence = getattr(args, "evidence", None)
    recover = bool(getattr(args, "recover", False))
    open_intake = bool(getattr(args, "open_intake", False))
    if clear_hold or evidence is not None:
        from ... import output
        from ...cli import context
        from ...enterprise.store import StoreError, admin_ops
        from . import admission_anchor, service

        if recover or open_intake:
            output.error("--clear-recovery-hold and --evidence cannot be combined with --recover or --open-intake.")
            return 1
        if not clear_hold:
            output.error("--evidence requires --clear-recovery-hold.")
            return 1
        if not context._require_root():
            return 1
        if not isinstance(evidence, str) or not evidence.strip():
            output.error("--clear-recovery-hold requires non-empty --evidence.")
            return 1
        # Recovery, not running work: every profile may clear a hold, also while draining (a hold blocks ending the
        # drain). It opens no intake.
        service.require_capability("core", during_drain=True)
        try:
            with admin_ops.open_owner_connection() as conn, conn.cursor() as cur:
                admission_anchor.clear_recovery_hold(cur, evidence=evidence)
        except (OSError, ValueError) as exc:
            output.error(str(exc))
            return 1
        except StoreError:
            output.error("The Enterprise owner connection is unavailable or a restore is pending.")
            return 1
        output.out("Admission recovery hold cleared.")
        return 0
    from .admission_anchor import provision_command
    return provision_command(args)


def _expire_uploads():
    from .artifact_store import sweep_expired
    sweep_expired()


def _clean_files():
    from .file_cleanup import run
    run()


def _retain_receipts():
    from ...enterprise.store.repos.production_jobs import retention_tick
    retention_tick()


def _reconcile_tick():
    from .dispatch import reconcile_tick
    reconcile_tick()


def _assignment_reconcile_tick():
    from .assignment_reconcile import reconcile_tick
    reconcile_tick()


def _service_schedules_tick():
    from .maintenance_schedule import service_schedules_tick
    service_schedules_tick()


def _telemetry_pruning_tick():
    from .sample_ingest import prune_expired_samples
    prune_expired_samples()


def _report_contributor(cfg, journal):
    from .analytics_api import report_contributor
    return report_contributor(cfg, journal)


def _healthy():
    from . import service
    return service.status()["state"] in {"ENABLED/DISARMED", "DRAINING"}


def _validate_config(cfg):
    from .service import validate_config
    return validate_config(cfg)


def _maintenance_due_health():
    from .maintenance_schedule import maintenance_due_health
    return maintenance_due_health()


def _lazy_executor(key, loader):
    return ActionExecutor(
        key=key,
        authorize=lambda intent, caller: loader().authorize(intent, caller),
        execute=lambda intent: loader().execute(intent),
        audit=lambda intent, status, caller: loader().audit(intent, status, caller),
    )


def _request_recompute_executor():
    from .assignment_rules import build_request_recompute_executor
    return build_request_recompute_executor()


def _recompute_schedule_executor():
    from .automation import recompute_schedule_executor
    return recompute_schedule_executor()


# Module discovery supplies the opt-in feature and its health and CLI consumers.
PLUGIN = HubPlugin(
    meta=ModuleMeta(name="print_management", title="Print management",
                    description="Read-only Enterprise print management and fleet planning",
                    depends=("server", "enterprise"), opt_in=True),
    config_validators=(_validate_config,),
    commands=(CommandSpec(("print-management", "status"), "Show print management availability", _status),
              CommandSpec(("print-management", "drain"), "Stop new print management admissions", _drain,
                          requires_root=True),
              CommandSpec(("print-management", "end-drain"), "End a print management drain; job intake stays closed",
                          _end_drain, requires_root=True),
              CommandSpec(("print-management", "review-material"), "Record a reviewed physical material load plan", _review_material,
                          args=({"flags": "--file", "required": True, "help": "reviewed qualification, artifact, constraints and channel mapping JSON"},),
                          requires_root=True),
              CommandSpec(("print-management", "inventory-authority"), "Review selected inventory authority", _inventory_authority,
                          args=({"flags": "--snapshot", "help": "released quiesced inventory capture"},
                                {"flags": "--expected-generation", "type": int, "help": "last committed generation (0 for first enrollment)"},
                                {"flags": "--writers-quiesced", "action": "store_true", "help": "all source and destination writers are stopped"},
                                {"flags": "--client-ca", "help": "public PEM of the dedicated remote inventory writer CA"},
                                {"flags": "--custody-reference", "help": "administrative custody record for authorized writer certificates"},
                                {"flags": "--accept-all-spool-ca", "action": "store_true", "help": "dedicated inventory CA holders may write every spool"}),
                          requires_root=True),
              CommandSpec(("print-management", "scope-policy"), "Show or replace production scope policy", _scope_policy,
                          args=({"flags": "--file", "help": "full JSON inventory of enabled, domains, projects, pools and memberships"},
                                {"flags": "--expected-revision", "type": int, "help": "current scope revision, zero on first use"}),
                          requires_root=True),
              CommandSpec(("print-management", "admission-anchor"), "Prepare the local admission epoch", _admission_anchor,
                          args=({"flags": "--recover", "action": "store_true",
                                 "help": "rotate the host epoch after restore or clone and keep admissions closed"},
                                {"flags": "--open-intake", "action": "store_true",
                                 "help": "explicitly open manual job intake on a locally enabled host"},
                                {"flags": "--clear-recovery-hold", "action": "store_true",
                                 "help": "clear the admission recovery hold with recorded evidence"},
                                {"flags": "--evidence",
                                 "help": "recorded operator evidence when clearing a recovery hold"}),
                          requires_root=True),
              CommandSpec(("print-management", "gateway-client"), "Manage print-management gateway client credentials",
                          _gateway_client,
                          args=({"flags": "args", "nargs": "...", "help": "subcommand and arguments"},),
                          requires_root=True),
              CommandSpec(("print-management", "gateway-qualification"), "Manage print-management gateway qualification records",
                          _gateway_qualification,
                          args=({"flags": "args", "nargs": "...", "help": "subcommand and arguments"},),
                          requires_root=True)),
    hub_tabs=(HubTabSpec(tab_id="production", title="Production", group="hardware", order=21),),
    hub_routes=(_fleet_hub_routes, _production_hub_routes),
    api_routes=(
        *(RouteSpec("POST", "/api/production/v1/" + path, _jobs) for path in
          ("admission-contexts", "jobs", "jobs/{id}/validate", "jobs/{id}/approve", "jobs/{id}/hold",
           "jobs/{id}/release", "attempts/{id}/quality", "submission-reconciliation/{id}/resolve")),
        RouteSpec("GET", "/api/production/v1/plates/{id}/candidates", _assignment),
        RouteSpec("POST", "/api/production/v1/plates/{id}/assign", _assignment),
        RouteSpec("POST", "/api/production/v1/plates/{id}/unassign", _assignment),
        RouteSpec("GET", "/api/production/v1/reservations", _assignment),
        RouteSpec("POST", "/api/production/v1/reservations/{id}/reconcile", _dispatch),
        RouteSpec("GET", "/api/production/v1/rules", _rules),
        RouteSpec("POST", "/api/production/v1/rules", _rules),
        RouteSpec("POST", "/api/production/v1/rules/{id}/simulate", _rules),
        RouteSpec("POST", "/api/production/v1/rules/{id}/publish", _rules),
        RouteSpec("POST", "/api/production/v1/automation/arm", _automation),
        RouteSpec("POST", "/api/production/v1/automation/disarm", _automation),
        RouteSpec("GET", "/api/production/v1/automation/status", _automation),
        RouteSpec("POST", "/api/production/v1/fleet/{id}/exclusion-qualification", _automation),
        RouteSpec("GET", "/api/production/v1/work-orders", _work_orders),
        RouteSpec("POST", "/api/production/v1/work-orders", _work_orders),
        RouteSpec("GET", "/api/production/v1/work-orders/{id}", _work_orders),
        RouteSpec("PATCH", "/api/production/v1/work-orders/{id}", _work_orders),
        RouteSpec("POST", "/api/production/v1/plates/{id}/rework", _work_orders),
        RouteSpec("GET", "/api/production/v1/tasks", _shift_tasks),
        RouteSpec("POST", "/api/production/v1/tasks", _shift_tasks),
        RouteSpec("POST", "/api/production/v1/tasks/{id}/complete", _shift_tasks),
        RouteSpec("POST", "/api/production/v1/tasks/{id}/escalate", _shift_tasks),
        RouteSpec("GET", "/api/production/v1/shift-handoffs", _shift_tasks),
        RouteSpec("POST", "/api/production/v1/shift-handoffs", _shift_tasks),
        RouteSpec("POST", "/api/production/v1/shift-handoffs/{id}/ack", _shift_tasks),
        RouteSpec("GET", "/api/production/v1/meters", _analytics),
        RouteSpec("POST", "/api/production/v1/meters", _analytics),
        RouteSpec("GET", "/api/production/v1/telemetry", _analytics),
        RouteSpec("GET", "/api/production/v1/reports", _analytics),
        RouteSpec("POST", "/api/production/v1/exports", _analytics),
        RouteSpec("GET", "/api/production/v1/exports/{id}/download", _analytics),
        RouteSpec("GET", "/api/production/v1/maintenance", _analytics),
        RouteSpec("GET", "/api/production/v1/maintenance/schedules", _analytics),
        RouteSpec("POST", "/api/production/v1/maintenance/schedules", _analytics),
        RouteSpec("POST", "/api/production/v1/maintenance/complete", _analytics),
        RouteSpec("POST", "/api/production/v1/maintenance/override", _analytics),
        RouteSpec("GET", "/api/production/v1/environment-correlation", _analytics),
        RouteSpec("GET", "/api/production/v1/circuits", _circuits),
        RouteSpec("POST", "/api/production/v1/circuits", _circuits),
        RouteSpec("PATCH", "/api/production/v1/circuits/{id}", _circuits),
        RouteSpec("POST", "/api/production/v1/circuits/{id}/bindings", _circuits),
        RouteSpec("GET", "/api/production/v1/jobs/{id}", _jobs),
        RouteSpec("GET", "/api/production/v1/submission-reconciliation", _jobs),
        RouteSpec("GET", "/api/production/v1/reconciliation", _usage_review),
        RouteSpec("POST", "/api/production/v1/reconciliation/{id}/resolve", _usage_review),
        RouteSpec("POST", "/api/production/v1/uploads", _upload),
        RouteSpec("PUT", "/api/production/v1/uploads/{id}/chunks", _upload),
        RouteSpec("POST", "/api/production/v1/uploads/{id}/finalize", _upload),
        RouteSpec("POST", "/api/production/v1/fleet/{id}/readiness", _readiness),
        RouteSpec("POST", "/api/production/v1/fleet/{id}/maintenance", _readiness),
        RouteSpec("GET", "/api/production/v1/fleet", _fleet),
        RouteSpec("GET", "/api/production/v1/fleet/{id}", _fleet),
        RouteSpec("GET", "/api/production/v1/gateway/endpoints/{id}/status", _gateway_status),
        RouteSpec("GET", "/api/production/v1/gateway/endpoints/{id}/events", _gateway_status),
        RouteSpec("GET", "/api/production/v1/gateway/endpoints/{id}/device", _gateway_status),
        RouteSpec("GET", "/api/production/v1/webhooks", _webhooks, auth_policy="public"),
        RouteSpec("POST", "/api/production/v1/webhooks", _webhooks, auth_policy="public"),
        RouteSpec("GET", "/api/production/v1/webhooks/{id}", _webhooks, auth_policy="public"),
        RouteSpec("DELETE", "/api/production/v1/webhooks/{id}", _webhooks, auth_policy="public"),
        RouteSpec("POST", "/api/production/v1/webhooks/{id}/replay", _webhooks, auth_policy="public"),
        *(RouteSpec("GET", "/api/production/v1/" + path, _private_read) for path in
          ("jobs", "artifacts/{id}", "artifacts/{id}/download", "events")),
        RouteSpec("GET", "/api/production/v1/file-retention", _file_cleanup),
        RouteSpec("POST", "/api/production/v1/file-retention", _file_cleanup),
        RouteSpec("GET", "/api/production/v1/gateway/endpoints", _endpoint),
        RouteSpec("POST", "/api/production/v1/gateway/endpoints", _endpoint),
        RouteSpec("PATCH", "/api/production/v1/gateway/endpoints/{id}", _endpoint),
        RouteSpec("POST", "/api/production/v1/gateway/endpoints/{id}/submit", _gateway_submit),
        RouteSpec("POST", "/api/production/v1/gateway/endpoints/{id}/commands", _gateway_commands),
        RouteSpec("GET", "/api/production/v1/gateway/endpoints/{id}/camera", _gateway_camera, auth_policy="public"),
        RouteSpec("POST", "/api/production/v1/gateway/endpoints/{id}/camera", _gateway_camera),
        RouteSpec("GET", "/api/production/v1/gateway/qualification", _gateway_qualification_http),
        *(RouteSpec("POST", f"/api/production/v1/attempts/{{id}}/{op}", _dispatch) for op in
          ("stage", "start", "resume", "pause", "cancel", "reconcile")),
        RouteSpec("GET", "/api/production/v1/commands/{id}", _dispatch),
    ),
    event_specs=(Kind("extension.print_management.service_status", ("info",), ("state", "reason", "projection_id"),
                      choices=(("state", ("available", "degraded", "unavailable")),
                               ("reason", ("ready", "draining", "storage_unavailable", "recovery_required")))),
                 Kind("extension.print_management.files_cleaned", ("info",), ("files", "bytes"))),
    maintenance_tasks=(MaintenanceTask("print_management.usage_reconciliation", 300, _usage_tick),
                       MaintenanceTask("print_management.upload_cleanup", 900, _expire_uploads),
                       MaintenanceTask("print_management.receipt_retention", 3600, _retain_receipts),
                       # Looks hourly; the database lets one run a day through.
                       MaintenanceTask("print_management.file_cleanup", 3600, _clean_files),
                       MaintenanceTask("print_management.dispatch_reconcile", 300, _reconcile_tick),
                       MaintenanceTask("print_management.reservation_reconciliation", 300, _assignment_reconcile_tick),
                       MaintenanceTask("print_management.service_schedules", 300, _service_schedules_tick),
                       MaintenanceTask("print_management.telemetry_pruning", 3600, _telemetry_pruning_tick)),
    health_checks=(HealthCheck("print_management.availability", "Print management availability", "Hub", _healthy),
                   HealthCheck("print_management.maintenance_due", "Print management maintenance scheduler", "Hub",
                               _maintenance_due_health)),
    rule_actions=(ActionSpec("print_management.request_recompute", ("scope",)),
                  ActionSpec("print_management.recompute_schedule", ("scope",))),
    rule_executors=(_lazy_executor("print_management.request_recompute", _request_recompute_executor),
                    _lazy_executor("print_management.recompute_schedule", _recompute_schedule_executor)),
    alert_types=(AlertType("extension.print_management.maintenance_due",
                           "Print management maintenance due",
                           ("extension.print_management.service_status",),
                           hub_only=True),),
    report_contributors=(("print_management", _report_contributor),),
    trusted=True,
)
