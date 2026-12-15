"""Durable command dispatch worker and crash/lost-ACK reconciliation loop."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import http.client
import logging
import os
import stat
from uuid import UUID

from ... import config, demo, modules
from ...bridge.klipper import moonraker
from ...datastore_mode import DatastoreRefused, guard_store
from ...enterprise import store
from ...enterprise.store.repos import production_dispatch
from . import admission_anchor, automation, control_gate, dispatch_ports as ports, external_exclusion, service


log = logging.getLogger(__name__)  # Keep private printer identifiers and upstream exceptions out of shared logs.
_TASK_DISPATCH = "production_dispatch"  # PostgreSQL task for durable command claim, admission, outcome, and reap.


def _read_epoch():
    try:
        return admission_anchor.read()
    except OSError:
        return None


def _review_from_claim(claim):
    return ports.DispatchReview(
        artifact_digest=claim["artifact_digest"],
        byte_count=claim["byte_count"],
        configuration_digest=claim["configuration_digest"],
        configuration_revision=claim["configuration_revision"],
    )


def _open_artifact(artifact_digest, byte_count):
    artifacts_dir = config.paths().state / "production" / "artifacts"
    guard_store("O40", artifacts_dir, backend="file")
    path = artifacts_dir / artifact_digest
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except (FileNotFoundError, OSError) as exc:
        raise ports.PreSendAborted("approved artifact unavailable") from exc
    stream = os.fdopen(fd, "rb")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != byte_count:
            raise ports.PreSendAborted("approved artifact unavailable")
        digest = hashlib.sha256()
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        if digest.hexdigest() != artifact_digest:
            raise ports.PreSendAborted("approved artifact unavailable")
        stream.seek(0)
    except (FileNotFoundError, OSError) as exc:
        stream.close()
        raise ports.PreSendAborted("approved artifact unavailable") from exc
    except BaseException:
        stream.close()
        raise
    return stream


def _release_lease(command_id, lease_gen, worker_id):
    try:
        with store.get("service").write.task(_TASK_DISPATCH) as tx:
            production_dispatch.release_lease(tx, command_id, lease_gen, worker_id)
    except store.StoreError:
        log.warning("failed to release dispatch lease")


def _execute_port_io(port, attempt_id, operation, review, pre_send_check, *, artifact_stream=None):
    if operation == "stage":
        if artifact_stream is not None:
            return port.stage(attempt_id, artifact_stream, review=review, pre_send_check=pre_send_check)
        with _open_artifact(review.artifact_digest, review.byte_count) as stream:
            return port.stage(attempt_id, stream, review=review, pre_send_check=pre_send_check)
    if operation == "start":
        return port.start(attempt_id, review=review, pre_send_check=pre_send_check)
    if operation == "resume":
        return port.resume(attempt_id, review=review, pre_send_check=pre_send_check)
    if operation == "pause":
        return port.pause(attempt_id, review=review, pre_send_check=pre_send_check)
    if operation == "cancel":
        return port.cancel(attempt_id, review=review, pre_send_check=pre_send_check)
    raise ports.PreSendAborted("unsupported dispatch operation")


def execute_command(printers, command_id, *, worker_id, lease_s=30, review_loader=None, pre_send_hook=None):
    """Execute one durable command through claim -> gate -> preflight -> admit_send -> device I/O -> record_outcome."""
    epoch = _read_epoch()
    if epoch is None:
        return {"outcome": "held", "reason_code": "admission_epoch_unavailable"}

    try:
        service.require_capability("manual_execution", during_drain=True)
    except (modules.ModuleError, store.StoreError, OSError):
        return {"outcome": "pre_send_aborted", "reason_code": "disarmed_or_epoch_changed"}

    with store.get("service").write.task(_TASK_DISPATCH) as tx:
        claim = production_dispatch.claim(tx, command_id, worker_id, epoch, lease_s)
    if claim.get("outcome") not in ("ok", "claimed"):
        return claim

    lease_gen = claim["lease_generation"]
    admitted_send = False
    outcome_recorded = False
    try:
        printer_id = claim["printer_id"]
        attempt_id = UUID(str(claim["attempt_id"]))
        operation = claim["action"]
        origin = claim.get("origin", "manual")
        latch_generation = claim.get("latch_generation")
        scope_keys = [("printer", printer_id)]
        if claim.get("pool_id"):
            scope_keys.append(("pool", claim["pool_id"]))
        if claim.get("owner_id"):
            scope_keys.append(("site", claim["owner_id"]))
        circuit_id = UUID(str(claim["circuit_id"])) if claim.get("circuit_id") else None
        circuit_rev = claim.get("circuit_revision")
        during_drain = operation in ("pause", "cancel")
        review = review_loader(claim) if review_loader is not None else _review_from_claim(claim)

        with ExitStack() as stack:
            try:
                stack.enter_context(
                    control_gate.acquire_printer(
                        printer_id,
                        operation,
                        source="production",
                        production_token=control_gate._ProductionGateToken(),
                    )
                )
                service.require_capability("manual_execution", during_drain=during_drain)
                if _read_epoch() != epoch:
                    raise modules.ModuleError("admission epoch changed")
            except (control_gate.ControlBlocked, modules.ModuleError, store.StoreError, OSError):
                _release_lease(command_id, lease_gen, worker_id)
                outcome_recorded = True
                return {"outcome": "pre_send_aborted", "reason_code": "disarmed_or_epoch_changed"}

            port = printers.production_dispatch_port(printer_id) if printers is not None else None
            if port is None:
                _release_lease(command_id, lease_gen, worker_id)
                outcome_recorded = True
                return {"outcome": "held", "reason_code": "printer_unavailable"}

            try:
                preflight = port.inspect_preflight(attempt_id, review=review, during_drain=during_drain)
            except (ports.DispatchHeld, modules.ModuleError, OSError, http.client.HTTPException, moonraker.MoonrakerError) as exc:
                _release_lease(command_id, lease_gen, worker_id)
                outcome_recorded = True
                return {"outcome": "held", "reason_code": str(exc) or "preflight_failed"}

            observed_config_digest = preflight["configuration_digest"]

            artifact_stream = None
            if operation == "stage":
                try:
                    artifact_stream = stack.enter_context(
                        _open_artifact(review.artifact_digest, review.byte_count)
                    )
                except ports.PreSendAborted as exc:
                    with store.get("service").write.task(_TASK_DISPATCH) as tx:
                        result = production_dispatch.record_outcome(
                            tx,
                            command_id,
                            lease_gen,
                            worker_id,
                            "rejected",
                            {"reason": str(exc) or "approved_artifact_unavailable"},
                        )
                    outcome_recorded = True
                    return result

            with store.get("service").write.task(_TASK_DISPATCH) as tx:
                admitted = production_dispatch.admit_send(
                    tx,
                    command_id,
                    lease_gen,
                    worker_id,
                    epoch,
                    observed_config_digest,
                    circuit_id,
                    circuit_rev,
                )
            if admitted.get("outcome") not in ("ok", "admitted"):
                _release_lease(command_id, lease_gen, worker_id)
                outcome_recorded = True
                return admitted
            admitted_send = True
            io_started = False

            def _pre_send_check():
                nonlocal io_started
                if operation == "stage":
                    guard_store("O40", config.paths().state / "production" / "artifacts", backend="file")
                try:
                    service.require_capability("manual_execution", during_drain=during_drain)
                    if _read_epoch() != epoch:
                        raise ports.PreSendAborted("admission epoch changed before send")
                except (modules.ModuleError, store.StoreError, OSError) as exc:
                    raise ports.PreSendAborted(str(exc) or "execution disarmed before send") from None
                grant_scope = (claim.get("grant_scope_kind"), claim.get("grant_scope_id"))
                if origin == "automation" and automation.is_disarmed(
                    scope_keys,
                    latch_generation,
                    grant_scope=grant_scope,
                    armed_at=claim.get("armed_at"),
                    owner_id=claim.get("owner_id"),
                ):
                    raise ports.PreSendAborted("automation disarmed before send")
                exclusion_mode = (
                    (admitted.get("exclusion_mode") if isinstance(admitted, dict) else None)
                    or claim.get("exclusion_mode")
                    or claim.get("mode")
                    or (preflight.get("exclusion_mode") if isinstance(preflight, dict) else None)
                )
                guard_client = (
                    claim.get("guard_client")
                    or (preflight.get("guard_client") if isinstance(preflight, dict) else None)
                    or getattr(port, "guard_client", None)
                    or getattr(port, "client", None)
                    or getattr(port, "_client", None)
                )
                if (
                    origin == "automation"
                    and operation == "start"
                    and exclusion_mode == "conditional_device_guard"
                ):
                    if guard_client is None:
                        raise ports.PreSendAborted("conditional_device_guard_unavailable")
                    try:
                        external_exclusion.verify_conditional_start_guard(
                            guard_client,
                            expected_idle_state=str(claim.get("expected_idle_state") or "idle"),
                        )
                    except external_exclusion.ExternalExclusionUnqualified as exc:
                        raise ports.PreSendAborted(str(exc) or "external_exclusion_unqualified") from None
                if pre_send_hook is not None:
                    pre_send_hook()
                io_started = True

            try:
                port_result = _execute_port_io(
                    port,
                    attempt_id,
                    operation,
                    review,
                    _pre_send_check,
                    artifact_stream=artifact_stream,
                )
                if operation == "stage":
                    outcome_state = "confirmed"
                    detail = {"stage": port_result}
                else:
                    outcome_state = "acknowledged"
                    detail = {"result": port_result}
            except ports.PreSendAborted as exc:
                outcome_state = "rejected"
                detail = {"reason": str(exc)}
            except (ports.UncertainReceipt, ports.DispatchHeld, OSError, TimeoutError,
                    http.client.HTTPException, moonraker.MoonrakerError) as exc:
                outcome_state = "uncertain"
                detail = {"reason": str(exc)}
            except DatastoreRefused as exc:
                post_admit_state = "uncertain" if io_started else "rejected"
                try:
                    with store.get("service").write.task(_TASK_DISPATCH) as tx:
                        production_dispatch.record_outcome(
                            tx, command_id, lease_gen, worker_id, post_admit_state, {"reason": str(exc)}
                        )
                    outcome_recorded = True
                except store.StoreError:
                    log.warning("failed to record dispatch refusal outcome")
                raise
            except Exception as exc:
                outcome_state = "uncertain"
                detail = {"reason": str(exc)}

            with store.get("service").write.task(_TASK_DISPATCH) as tx:
                result = production_dispatch.record_outcome(
                    tx, command_id, lease_gen, worker_id, outcome_state, detail
                )
            outcome_recorded = True
            return result
    finally:
        if not admitted_send and not outcome_recorded:
            _release_lease(command_id, lease_gen, worker_id)


def reconcile_tick(printers=None, *, worker_id="reconciler", limit=50):
    """Reap expired command leases in the current admission epoch."""
    if demo.is_on():
        return {"outcome": "skipped", "reason": "demo"}
    cfg = config.load()
    flags = cfg.get("modules")
    if not isinstance(flags, dict) or not all(flags.get(name) is True for name in ("server", "enterprise", "print_management")):
        return {"outcome": "skipped", "reason": "off"}
    cap_fn = getattr(service, "capability_enabled", None)
    if callable(cap_fn):
        if not cap_fn("manual_execution"):
            return {"outcome": "skipped", "reason": "observe_only"}
    elif cfg.get("print_management", {}).get("profile", "manual_core") == "observe_only":
        return {"outcome": "skipped", "reason": "observe_only"}
    try:
        service.require_capability("manual_execution", during_drain=True)
    except (modules.ModuleError, store.StoreError):
        return {"outcome": "skipped", "reason": "unavailable"}

    epoch = _read_epoch()
    if epoch is None:
        return {"outcome": "skipped", "reason": "admission_epoch_unavailable"}

    with store.get("service").write.task(_TASK_DISPATCH) as tx:
        return production_dispatch.reap_stale(tx, epoch, limit)
