"""Print Management printer control gate and maintenance/rule actuation interlock.

This gate enforces Hub-level control ownership for printers managed by Print
Management and unconditionally blocks printer actuation inside rule-execution
and maintenance callbacks.

Independent local physical emergency stop, power cutoff, and local printer UI
stop remain out-of-band and cannot be prevented by Hub software. Direct local,
cloud, or resident-queue bypasses are a site control-ownership qualification
constraint outside Hub software enforcement.
"""
from __future__ import annotations

from contextlib import contextmanager
import threading

_BLOCKED_MESSAGE = "this printer is managed by Print Management and cannot be controlled from this route"  # Generic non-leaking refusal message.
_LOCK_GUARD = threading.Lock()  # Protects creation of per-printer re-entrant locks.
_PRINTER_LOCKS: dict[str, threading.RLock] = {}  # Per-printer RLocks preventing nested facade self-deadlock.
_FORBIDDEN_STATE = threading.local()  # Thread-local depth counter for forbid_printer_actuation().
_HELD_PRINTERS = threading.local()  # Thread-local map of held cross-process printer locks.
_DRAIN_MITIGATION_ACTIONS = frozenset({"pause", "cancel"})  # Active-run mitigation operations allowed during drain.


class ControlBlocked(Exception):
    """Raised when printer actuation is blocked by Print Management or an interlock."""

    code = "production_control_blocked"  # Stable HTTP/API error code for blocked printer control.

    def __init__(self, message: str = _BLOCKED_MESSAGE) -> None:
        super().__init__(message)


class _ProductionGateToken:
    """Internal capability token passed by Print Management dispatch paths."""


_PRODUCTION_TOKEN_CLS = _ProductionGateToken  # Internal token class verified on managed dispatch.


def _in_forbidden_callback() -> bool:
    return getattr(_FORBIDDEN_STATE, "depth", 0) > 0


def _printer_rlock(printer_id: str) -> threading.RLock:
    with _LOCK_GUARD:
        lock = _PRINTER_LOCKS.get(printer_id)
        if lock is None:
            lock = threading.RLock()
            _PRINTER_LOCKS[printer_id] = lock
        return lock


@contextmanager
def _cross_process_lock(printer_id: str):
    from ... import work_admission

    held: dict[str, int] | None = getattr(_HELD_PRINTERS, "counts", None)
    if held is None:
        held = {}
        _HELD_PRINTERS.counts = held
    count = held.get(printer_id, 0)
    if count > 0:
        held[printer_id] = count + 1
        try:
            yield
        finally:
            held[printer_id] = count
        return
    with work_admission.command(printer_id):
        held[printer_id] = 1
        try:
            yield
        finally:
            held.pop(printer_id, None)


@contextmanager
def forbid_printer_actuation():
    """Unconditionally forbid printer actuation on the current thread."""
    depth = getattr(_FORBIDDEN_STATE, "depth", 0)
    _FORBIDDEN_STATE.depth = depth + 1
    try:
        yield
    finally:
        _FORBIDDEN_STATE.depth = depth


@contextmanager
def acquire_printer(
    printer_id: str,
    action: str,
    *,
    source: str = "legacy",
    production_token: _ProductionGateToken | None = None,
):
    """Acquire printer actuation permission or raise ControlBlocked."""
    del source
    if _in_forbidden_callback():
        raise ControlBlocked()

    from ... import config

    cfg = config.load()
    if not (cfg.get("modules") or {}).get("print_management") and config.print_management_activation() is None:
        with _printer_rlock(printer_id):
            yield
        return

    from ... import demo, modules
    from ...enterprise import store
    from ...enterprise.store.repos import production_control
    from . import service

    with _printer_rlock(printer_id), _cross_process_lock(printer_id):
        if demo.is_on():
            raise ControlBlocked()
        try:
            with store.get("service").read.task("status") as tx:
                state = production_control.printer_control_state(tx, printer_id)
        except (store.StoreError, OSError, modules.ModuleError, RuntimeError) as exc:
            raise ControlBlocked() from exc

        if state == "unmanaged" and production_token is None:
            yield
            return
        if production_token is None or not isinstance(production_token, _PRODUCTION_TOKEN_CLS):
            raise ControlBlocked()
        allow_drain = action in _DRAIN_MITIGATION_ACTIONS
        try:
            service.require_capability("manual_execution", during_drain=allow_drain)
        except (modules.ModuleError, store.StoreError, OSError, RuntimeError) as exc:
            raise ControlBlocked() from exc
        if not (state == "managed" or (allow_drain and state == "drain_only")):
            raise ControlBlocked()
        yield
