"""Root-side privileged helper package for Spoolwarden (`spoolwarden.helper`).

What lives here & how to add a helper op:
    This package runs as root (`filament-kit-setup@.service` via `python -I -m spoolwarden.helper`)
    on `/run/filament-kit-setup/setup.sock` (mode 0660 root:filament-kit) and accepts one JSON
    request line from a closed `OP_REGISTRY` of `OpSpec` entries, never arbitrary commands or paths.

    Package layout:
    - `protocol.py`: Wire framing, `MAX_REQUEST`/`READ_TIMEOUT`, `Refused`, input sanitizers, `normalise()`.
    - `tx.py`: DB/state transaction helpers (`_helper_write_tx`, `_repos`), role/policy queries, audit events.
    - `access.py` & `_access_floors.py`: `_access` RBAC/local/setup-code gate, `core.hooks` authorization
      delegation, `policy_eval.floor_ok` assurance floors, and in-transaction re-authorization.
    - `dispatch.py`: `OP_REGISTRY` compiling `_SCHEMAS`, `OPS`, `_ACCESS_RULES`, and `_AUDIT_EVENTS`.
    - `server.py`: Unix socket server, `handle()`, systemd job runner (`run_job`), and `main()`.
    - `ops_*.py`: Domain operation modules (`ops_system`, `ops_storage`, `ops_printers`, `ops_backup`,
      `ops_certs`, `ops_enterprise_secrets`, `ops_enterprise_policy`, `ops_enterprise_auth`).

    To add a new helper op:
    1. Implement the handler function (<= 60 LOC) in the appropriate `ops_*.py` module.
    2. Append an `OpSpec(name, schema, AccessRule(...), handler, audit_event=...)` to `OP_SPECS` there.
    3. Classify its access rule in `access.py` / `_access_floors.py` (or add to `NO_CODE_OPS` in `dispatch.py`).
"""

from __future__ import annotations

from . import _jobs
from .dispatch import BASE_NO_CODE_OPS, LOCKED_OPS, NO_CODE_OPS, OPS, OP_REGISTRY, _SCHEMAS
from .access import may_start
from .ops_printers import station_url_error
from .ops_storage import GENERAL, SETTINGS, SHARE_KEY, general_value
from .ops_system import _SETUP_NAME, journal_units
from .protocol import MAX_REQUEST, MAX_DEPTH, READ_TIMEOUT, Refused, normalise
from .server import (
    ACTIVE,
    APPLYING,
    BUSY,
    FINISHED,
    HEADER_WORDS,
    JOBS,
    JOB_PREFIX,
    UPDATE_UNIT,
    WRAPPER,
    CannotTell,
    handle,
    header,
    job_log,
    job_name_of,
    job_run,
    job_unit,
    main,
    run_dir,
    run_job,
)
from .tx import _REPLY_EVENTS, _emit_enterprise_event, store_reply_events


def _applying() -> bool:
    return _jobs._applying()


def _no_systemd() -> bool:
    return _jobs._no_systemd()

__all__ = [
    "ACTIVE",
    "APPLYING",
    "BASE_NO_CODE_OPS",
    "BUSY",
    "CannotTell",
    "FINISHED",
    "GENERAL",
    "HEADER_WORDS",
    "JOBS",
    "JOB_PREFIX",
    "LOCKED_OPS",
    "MAX_DEPTH",
    "MAX_REQUEST",
    "NO_CODE_OPS",
    "OPS",
    "OP_REGISTRY",
    "READ_TIMEOUT",
    "Refused",
    "SETTINGS",
    "SHARE_KEY",
    "UPDATE_UNIT",
    "WRAPPER",
    "_REPLY_EVENTS",
    "_SCHEMAS",
    "_SETUP_NAME",
    "_applying",
    "_emit_enterprise_event",
    "_no_systemd",
    "general_value",
    "handle",
    "header",
    "job_log",
    "job_name_of",
    "job_run",
    "job_unit",
    "journal_units",
    "may_start",
    "main",
    "normalise",
    "run_dir",
    "run_job",
    "station_url_error",
    "store_reply_events",
]
