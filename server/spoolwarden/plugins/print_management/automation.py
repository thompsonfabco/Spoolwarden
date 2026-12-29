"""Stage 5 delegated automation, fast in-process disarm signal, ActionExecutor, and auto-start worker."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import threading
from typing import Any, Callable
from uuid import UUID, uuid4

from ... import demo, modules
from ...enterprise import store
from ...enterprise.store.repos import production_automation
from ...rule_execution import CALLER_ID, ActionExecutor
from . import admission_anchor, control_gate, dispatch, service

_DISARM_LOCK = threading.Lock()  # Guards in-process fast-path disarm epoch table.
_DISARM_EPOCHS: dict[tuple[str | None, str, str], tuple[int, datetime]] = {}  # Disarm generation and time by owner and scope.
_TASK_AUTOMATION = "production_automation"  # PostgreSQL task for automated command enqueue and rule audit.
_RECOMPUTE_WAKEUPS: deque[dict[str, Any]] = deque(maxlen=256)  # Bounded in-process wakeup buffer for schedule recomputation intents.
_EPOCH_ZERO_UTC = datetime.min.replace(tzinfo=timezone.utc)  # Sentinel timestamp before any disarm event.


def _coerce_utc(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        dt = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
    elif isinstance(value, datetime):
        dt = value
    else:
        return None
    if dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def record_disarm(
    scope_kind: str,
    scope_id: str,
    latch_generation: int,
    disarmed_at: datetime | None = None,
    *,
    owner_id: str | None = None,
) -> None:
    """Record the in-process disarm generation and time for one owner and scope."""
    key = (owner_id, scope_kind, scope_id)
    ts = _coerce_utc(disarmed_at) or datetime.now(timezone.utc)
    with _DISARM_LOCK:
        prev_gen, prev_ts = _DISARM_EPOCHS.get(key, (0, _EPOCH_ZERO_UTC))
        if latch_generation > prev_gen or ts > prev_ts:
            _DISARM_EPOCHS[key] = (max(latch_generation, prev_gen), max(ts, prev_ts))


def clear_disarm_epochs() -> None:
    """Clear the in-process disarm epoch table (intended for test isolation)."""
    with _DISARM_LOCK:
        _DISARM_EPOCHS.clear()


def is_disarmed(
    scope_keys: list[tuple[str, str]] | tuple[tuple[str, str], ...],
    latch_generation: int | None,
    *,
    grant_scope: tuple[str | None, str | None] | None = None,
    armed_at: datetime | str | None = None,
    owner_id: str | None = None,
) -> bool:
    """Return True if the grant scope or any covering scope has recorded a matching disarm."""
    if latch_generation is None:
        return True
    armed_utc = _coerce_utc(armed_at)
    has_grant_scope = (
        grant_scope is not None
        and len(grant_scope) == 2
        and bool(grant_scope[0])
        and bool(grant_scope[1])
    )
    with _DISARM_LOCK:
        if has_grant_scope:
            gen, _ = _DISARM_EPOCHS.get((owner_id, str(grant_scope[0]), str(grant_scope[1])), (0, _EPOCH_ZERO_UTC))
            if gen >= latch_generation:
                return True
        else:
            for kind, label in scope_keys:
                gen, _ = _DISARM_EPOCHS.get((owner_id, kind, label), (0, _EPOCH_ZERO_UTC))
                if gen >= latch_generation:
                    return True
        if armed_utc is not None:
            for kind, label in scope_keys:
                key = (owner_id, kind, label)
                if key in _DISARM_EPOCHS:
                    _, disarmed_at = _DISARM_EPOCHS[key]
                    if disarmed_at >= armed_utc:
                        return True
    return False


def arm_scope(
    proof,
    *,
    scope_kind: str,
    scope_id: str,
    actions: list[str],
    window_start: datetime,
    window_end: datetime,
    policy_revision: int,
    qualification_id: UUID | None = None,
    exclusion_id: UUID | None = None,
    job_class: str = "standard",
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Arm delegated automation for a bounded scope, action set, and time window."""
    service.require_capability("auto_start")
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        return production_automation.arm(
            tx,
            scope_kind=scope_kind,
            scope_id=scope_id,
            actions=actions,
            window_start=window_start,
            window_end=window_end,
            policy_revision=policy_revision,
            qualification_id=qualification_id,
            exclusion_id=exclusion_id,
            job_class=job_class,
            owner_id=owner_id,
        )


def disarm_scope(proof, *, scope_kind: str, scope_id: str, reason: str, owner_id: str | None = None) -> dict[str, Any]:
    """Disarm an automation scope (allowed during drain), fence unadmitted commands, and signal fast disarm."""
    service.require_capability("auto_start", during_drain=True)
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        result = production_automation.disarm(
            tx,
            scope_kind=scope_kind,
            scope_id=scope_id,
            reason=reason,
            owner_id=owner_id,
        )
    if isinstance(result, dict) and result.get("outcome") == "ok" and result.get("latch_generation") is not None:
        record_disarm(
            scope_kind, scope_id, int(result["latch_generation"]), _coerce_utc(result.get("disarmed_at")),
            owner_id=result.get("owner_id"),
        )
    return result


def latch_status(proof, *, scope_kind: str | None = None, scope_id: str | None = None) -> dict[str, Any] | None:
    """Return scoped automation latch status and visible admitted/uncertain commands."""
    service.require_capability("auto_start", during_drain=True)
    token, user_id = proof
    with store.get("service").read.user(token, consistency="fresh") as (tx, user):
        if not user or user.user_id != user_id:
            raise store.PermissionDenied("session unavailable")
        return production_automation.latch_status(tx, scope_kind=scope_kind, scope_id=scope_id)


def qualify_exclusion(
    proof,
    *,
    printer_id: str,
    qualification_id: UUID,
    mode: str,
    resident_queue_verified: bool,
    startup_macro_verified: bool,
    delayed_action_verified: bool,
    alternate_paths: dict[str, Any],
    residual_limits: str,
    evidence_digest: str,
) -> dict[str, Any]:
    """Record a PM-506 external exclusion or conditional device guard qualification."""
    service.require_capability("auto_start")
    token, actor = proof
    with store.get("service").write.user(token, expected_user_id=actor) as (tx, _):
        return production_automation.qualify_exclusion(
            tx,
            printer_id=printer_id,
            qualification_id=qualification_id,
            mode=mode,
            resident_queue_verified=resident_queue_verified,
            startup_macro_verified=startup_macro_verified,
            delayed_action_verified=delayed_action_verified,
            alternate_paths=alternate_paths,
            residual_limits=residual_limits,
            evidence_digest=evidence_digest,
        )


SCOPE_MAX = 160  # characters of a recompute scope; the database's audit refuses more


def _has_schedule_capability() -> bool:
    """True when one of the two capabilities can be used now, False when none is configured. ModuleError ("wait") when
    one is configured and cannot be used now: draining, busy or no database."""
    waits = None
    for cap in ("auto_start", "assignment"):
        try:
            service.require_capability(cap)
            return True
        except (store.StoreError, OSError) as exc:
            waits = exc
        except modules.ModuleError as exc:
            if service.capability_configured(cap) is not False:
                waits = exc
    if waits is not None:
        raise modules.ModuleError(str(waits))
    return False


def _caller_token_hash(caller: dict[str, Any]) -> bytes | None:
    raw = caller.get("token_hash")
    if isinstance(raw, (bytes, bytearray)) and len(raw) == 32:
        return bytes(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if len(text) == 64:
            try:
                return bytes.fromhex(text)
            except ValueError:
                return None
    token = caller.get("token")
    if isinstance(token, (bytes, bytearray)) and len(token) == 32:
        return bytes(token)
    return None


def _principal_authorized(caller: dict[str, Any]) -> bool:
    token_hash = _caller_token_hash(caller)
    if token_hash is None:
        return False
    try:
        with store.get("service").read.user(token_hash, consistency="fresh") as (tx, user):
            if not user or user.user_id != str(caller["id"]):
                return False
            return production_automation.has_fleet_view_actor(tx)
    except (store.StoreError, OSError, ValueError):
        return False


def _intent_scope(intent) -> str:
    args = dict(getattr(intent, "arguments", ()) or ())
    raw = args.get("scope") or getattr(intent, "target", None) or "global"
    return str(raw).strip() or "global"


def recompute_schedule_executor(
    *,
    audit_sink: Callable[[Any, str, dict[str, Any]], bool] | None = None,
    wakeup_sink: Callable[[dict[str, Any]], None] | None = None,
    principal_check: Callable[[Any, dict[str, Any]], bool] | None = None,
) -> ActionExecutor:
    """Build the owned ActionExecutor for print_management.recompute_schedule."""

    def _authorize(intent, caller: dict[str, Any]) -> bool:
        if demo.is_on() or not isinstance(caller, dict) or not caller.get("id"):
            return False
        if caller.get("active") is False or caller.get("revoked") is True:
            return False
        if len(_intent_scope(intent)) > SCOPE_MAX or not _has_schedule_capability():
            return False
        if principal_check is not None:
            return principal_check(intent, caller) is True
        if caller["id"] == CALLER_ID and "token" not in caller and "token_hash" not in caller:
            return True  # the saved rule, which only root writes, is the authority
        return _principal_authorized(caller)

    def _audit(intent, status: str, caller: dict[str, Any]) -> bool:
        if audit_sink is not None:
            return audit_sink(intent, status, caller) is True
        actor = str((caller or {}).get("id") or "").strip()
        if not actor:
            return False
        scope = _intent_scope(intent)[:SCOPE_MAX]
        action = getattr(intent, "action", "print_management.recompute_schedule")
        reason = f"{action}:{status}"
        try:
            with store.get("service").write.task(_TASK_AUTOMATION) as tx:
                res = production_automation.record_schedule_recompute_audit(
                    tx,
                    actor=actor,
                    scope=scope,
                    reason=reason,
                )
            return isinstance(res, dict) and res.get("outcome") == "ok" and bool(res.get("event_id"))
        except (store.StoreError, OSError, ValueError):
            return False

    def _execute(intent) -> None:
        # Never touches printer transport; only records a durable recomputation wakeup.
        scope = _intent_scope(intent)
        payload = {
            "action": getattr(intent, "action", "print_management.recompute_schedule"),
            "scope": scope,
            "target": getattr(intent, "target", None),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        with control_gate.forbid_printer_actuation():
            if wakeup_sink is not None:
                wakeup_sink(payload)
                return
            with store.get("service").write.task(_TASK_AUTOMATION) as tx:
                res = production_automation.record_schedule_recompute_audit(
                    tx,
                    actor=CALLER_ID,
                    scope=scope,
                    reason=f"wakeup:{payload['action']}",
                )
            if not isinstance(res, dict) or res.get("outcome") != "ok":
                raise ValueError("failed to enqueue schedule recomputation wakeup")
            _RECOMPUTE_WAKEUPS.append(payload)

    return ActionExecutor(
        key="print_management.recompute_schedule",
        authorize=_authorize,
        execute=_execute,
        audit=_audit,
    )


def auto_start_tick(
    printers,
    *,
    candidates: list[dict[str, Any]] | None = None,
    worker_id: str = "auto_start",
    epoch: UUID | None = None,
) -> dict[str, Any]:
    """Evaluate armed candidates, enqueue automated commands, and dispatch via the manual outbox."""
    service.require_capability("auto_start")
    live_epoch = epoch if epoch is not None else admission_anchor.read()
    if live_epoch is None:
        return {"outcome": "skipped", "reason": "admission_epoch_unavailable"}

    results: list[dict[str, Any]] = []
    for item in candidates or ():
        op_key = item.get("operation_key") or uuid4()
        with store.get("service").write.task(_TASK_AUTOMATION) as tx:
            enqueued = production_automation.enqueue_automated_command(
                tx,
                attempt_id=item["attempt_id"],
                action=item.get("action", "start"),
                attempt_revision=item["attempt_revision"],
                operation_key=op_key,
                epoch=live_epoch,
                readiness_id=item.get("readiness_id"),
                circuit_id=item.get("circuit_id"),
                circuit_revision=item.get("circuit_revision"),
                config_revision=item.get("config_revision"),
                grant_id=item["grant_id"],
                latch_generation=item["latch_generation"],
            )
        if enqueued.get("outcome") == "ok":
            dispatched = dispatch.execute_command(
                printers,
                enqueued["command_id"],
                worker_id=worker_id,
            )
            results.append({"command_id": enqueued["command_id"], "dispatch": dispatched})
        else:
            results.append(enqueued)
    return {"outcome": "ok", "processed": len(results), "results": results}
