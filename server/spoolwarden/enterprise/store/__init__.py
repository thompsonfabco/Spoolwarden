"""Enterprise PostgreSQL storage entry point.

psycopg and psycopg_pool are imported lazily only when get() opens a Store;
importing this package with Enterprise disabled never loads psycopg.
"""
from __future__ import annotations

import threading

from . import conninfo, errors, handles, pool, tx, types
from .errors import (
    ConstraintViolation,
    PermissionDenied,
    RestorePendingError,
    RoleCheckError,
    SchemaIncompatibleError,
    StoreBusy,
    StoreError,
    StoreUnavailable,
)
from .handles import ReadHandle, WriteHandle
from .pool import Store, check_restore_pending_file, open_store
from .tx import Tx
from .types import (
    AcmeAccountRow,
    AttemptReserveResult,
    BackupSpec,
    ChainHeadRecord,
    ClusterInfo,
    ConditionRecord,
    Consistency,
    DeviceKind,
    DrillResult,
    DumpManifest,
    EventRecord,
    MaintenanceReport,
    OidcFlowRow,
    PendingRow,
    PkceExchangeResult,
    PolicyDocumentRecord,
    ProcessName,
    PublicPolicyRow,
    RestoreResult,
    RoleRecord,
    SamlRequestRow,
    ServiceAccountAuthRow,
    ServiceAccountRecord,
    SessionRecord,
    SiemTargetRecord,
    SigninProofRow,
    UpsertFederatedResult,
    UserRecord,
    UserRow,
)

_LOCK = threading.Lock()
_STORES: dict[ProcessName, Store] = {}
# the names get_store accepts; each one gets its own pools
_VALID_PROCESSES: tuple[ProcessName, ...] = ("service", "web", "helper", "owner", "backup", "inventory")


def get(process: ProcessName = "service") -> Store:
    """Return the process-scoped PostgreSQL Store, opening pools lazily on first call."""
    if process not in _VALID_PROCESSES:
        raise ValueError(f"unknown process name: {process!r}")

    with _LOCK:
        existing = _STORES.get(process)
        if existing is not None and not existing.closed:
            try:
                check_restore_pending_file()
            except RestorePendingError:
                _STORES.pop(process, None)
                existing.close()
                raise
            return existing

        store = open_store(process)
        _STORES[process] = store
        return store


def open_stores() -> list[Store]:
    """The stores this process has open, without opening one and without waiting for one that is being opened."""
    return [store for store in list(_STORES.values()) if not store.closed]


def jsonb(value: object) -> object:
    """Wrap a JSON-serializable Python value in psycopg.types.json.Jsonb lazily."""
    from psycopg.types.json import Jsonb

    return Jsonb(value)


def reset_for_tests() -> None:
    """Close and discard all cached process stores (for test teardown)."""
    with _LOCK:
        stores = list(_STORES.values())
        _STORES.clear()
    for st in stores:
        try:
            st.close()
        except Exception:
            pass


__all__ = [
    "conninfo",
    "errors",
    "handles",
    "pool",
    "tx",
    "types",
    "get",
    "jsonb",
    "reset_for_tests",
    "open_store",
    "Store",
    "ReadHandle",
    "WriteHandle",
    "Tx",
    "StoreBusy",
    "StoreError",
    "StoreUnavailable",
    "RestorePendingError",
    "SchemaIncompatibleError",
    "RoleCheckError",
    "ConstraintViolation",
    "PermissionDenied",
    "ProcessName",
    "Consistency",
    "DeviceKind",
    "PublicPolicyRow",
    "UserRow",
    "ServiceAccountAuthRow",
    "UserRecord",
    "SessionRecord",
    "PkceExchangeResult",
    "UpsertFederatedResult",
    "AttemptReserveResult",
    "PendingRow",
    "SigninProofRow",
    "SamlRequestRow",
    "OidcFlowRow",
    "RoleRecord",
    "PolicyDocumentRecord",
    "ServiceAccountRecord",
    "AcmeAccountRow",
    "EventRecord",
    "ConditionRecord",
    "ChainHeadRecord",
    "SiemTargetRecord",
    "BackupSpec",
    "DumpManifest",
    "RestoreResult",
    "DrillResult",
    "MaintenanceReport",
    "ClusterInfo",
]
