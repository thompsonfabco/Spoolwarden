"""Enterprise DB Checks row (`hub.enterprise-db`) and Database panel summary.

Uses a declarative ``HEALTH_CHECKS`` registry in priority order to evaluate
all 11 states of revision 5 §10.4 using the exact string catalogue keys and
verbatim English fallbacks of ``CONTRACT.md`` §8.3.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .... import datastore_mode
from ....station.page import catalogue_text
from .. import refused
from ..restore import locks
from ..types import DrillResult
from .probes import (
    BLOAT_WARN_PERCENT,
    CHECK_KEY,
    DISK_WARN_PERCENT,
    _collect_health_snapshot,
    _fmt_utc,
)


def _drill_text(res: DrillResult) -> str:
    if res.ok:
        return catalogue_text(
            "ent_db_check_drill_ok",
            "Last Enterprise restore drill passed ({at})",
            at=_fmt_utc(res.at),
        )
    return catalogue_text(
        "ent_db_check_drill_failed",
        "Enterprise restore drill failed ({failures} in a row; last: {reason})",
        failures=str(res.failures_in_a_row),
        reason=str(res.reason or "unknown"),
    )


@dataclass(frozen=True)
class HealthCheckRule:
    """Declarative rule mapping a collected health snapshot to a ``hub.enterprise-db`` row."""

    name: str
    predicate: Callable[[dict[str, Any]], bool]
    build: Callable[[dict[str, Any]], dict[str, Any]]


ROLES_MISSING_KEY = "hub.enterprise-db-roles"     # the Checks key of the "roles missing" note
LOCKS_LOW_KEY = "hub.enterprise-db-locks"        # the Checks key of the "too few locks" note
SERVER_CA_KEY = "hub.enterprise-db-ca"           # the Checks key of the "CA file differs" note
STALE_CREDENTIAL_KEY = "hub.enterprise-db-credential"   # the Checks key of the "older credential in use" note


def _row(state: str, text: str, fix: str, key: str = CHECK_KEY) -> dict[str, Any]:
    return {"state": state, "text": text, "fix": fix, "key": key}


def _build_restore_incomplete(snap: dict[str, Any]) -> dict[str, Any]:
    return _row(
        "fail",
        catalogue_text(
            "ent_db_check_restore_incomplete",
            "An Enterprise database restore did not finish (step: {step})",
            step=str(snap["restore_step"] or "unknown"),
        ),
        catalogue_text(
            "ent_db_check_restore_incomplete_fix",
            "Finish or abandon the restore: sudo {command} enterprise db restore --resume (or --abandon)",
        ),
    )


def _build_break_glass(_snap: dict[str, Any]) -> dict[str, Any]:
    return _row(
        "warn",
        catalogue_text(
            "ent_db_check_break_glass",
            "The legacy break-glass file is ignored. Sign-in is unchanged.",
        ),
        catalogue_text(
            "ent_db_check_break_glass_fix",
            "Remove the ignored file: sudo {command} enterprise break-glass clear",
        ),
    )


def _build_server_ca(_snap: dict[str, Any]) -> dict[str, Any]:
    return _row(
        "fail",
        catalogue_text(
            "ent_db_check_server_ca",
            "The copy of the database server's CA certificate is missing or damaged, so the server is not trusted",
        ),
        catalogue_text("ent_db_check_server_ca_fix", "Make the copy again: sudo {command} features apply"),
    )


def _build_server_ca_differs(_snap: dict[str, Any]) -> dict[str, Any]:
    return _row(  # its own row beside the database row
        "warn",
        catalogue_text(
            "ent_db_check_server_ca_differs",
            "The database server's CA file differs from the copy the Hub connects with",
        ),
        catalogue_text("ent_db_check_server_ca_differs_fix", "Take the file over: sudo {command} features apply"),
        SERVER_CA_KEY,
    )


def _build_role_failed(snap: dict[str, Any]) -> dict[str, Any]:
    check = str(snap["role_failed"])
    return _row("fail", refused.what_of(str(snap.get("role_why") or check)), refused.fix_of(check))


def _build_schema_old(snap: dict[str, Any]) -> dict[str, Any]:
    actual, required = snap["schema_old"]
    return _row(
        "fail",
        catalogue_text(
            "ent_db_check_schema_old",
            "Enterprise database schema ({actual}) is older than this Hub requires ({required})",
            actual=str(actual),
            required=str(required),
        ),
        catalogue_text(
            "ent_db_check_schema_old_fix",
            "Finish the database update: sudo {command} update",
        ),
    )


def _build_schema_new(snap: dict[str, Any]) -> dict[str, Any]:
    actual, compat = snap["schema_new"]
    return _row(
        "fail",
        catalogue_text(
            "ent_db_check_schema_new",
            "Enterprise database schema ({actual}) is newer than this Hub supports (compatible from {compatible_from})",
            actual=str(actual),
            compatible_from=str(compat),
        ),
        catalogue_text(
            "ent_db_check_schema_new_fix",
            "Update the Hub to match the database schema",
        ),
    )


def _build_unreachable(snap: dict[str, Any]) -> dict[str, Any]:
    since = snap["unreachable_since"] or _fmt_utc(datetime.now(timezone.utc))
    fix = catalogue_text(    # what the owner is told to do
        "ent_db_check_unreachable_fix",
        "Check the database service: sudo {command} enterprise db status",
    )
    if snap.get("mode") == "local":    # this machine's own cluster: the Hub can name its start
        fix = catalogue_text("ent_db_check_unreachable_local_fix",
                             "Start the database: sudo {command} enterprise db start")
    if snap.get("mode") == "remote":    # a changed server CA looks like an outage to the Hub's account
        fix = catalogue_text(
            "ent_db_check_unreachable_remote_fix",
            "Check the database service: sudo {command} enterprise db status. If the server's CA certificate was "
            "changed: sudo {command} features apply",
        )
    return _row(
        "fail",
        catalogue_text(
            "ent_db_check_unreachable",
            "Enterprise database unreachable since {since}",
            since=str(since),
        ),
        fix,
    )


def _build_store_refusal(snap: dict[str, Any]) -> dict[str, Any]:
    fields = snap["store_refusal"]
    if fields.get("action") == datastore_mode.HOME_PG_ACTION:     # Enterprise on, the record still HOME
        return _row(
            "fail",
            catalogue_text("ent_db_check_not_switched_on",
                           "The Enterprise database is not in use: this Hub still keeps its data in files"),
            catalogue_text("ent_db_check_not_switched_on_fix",
                           "If you switched Enterprise on, the switch on did not finish: run sudo {command} features "
                           "apply and read what it says."),
        )
    return _row("fail", f"{fields['message']} ({fields['reason']})", fields["action"])


def _build_roles_missing(_snap: dict[str, Any]) -> dict[str, Any]:
    return _row(  # its own row beside the database row
        "info",
        catalogue_text(
            "ent_db_check_roles_missing",
            "Remote database roles missing: ask your database administrator to rerun the role script",
        ),
        catalogue_text(
            "ent_db_check_roles_missing_fix",
            "Print the role script: sudo {command} enterprise db dba-script",
        ),
        ROLES_MISSING_KEY,
    )


def _build_drill_refusal(snap: dict[str, Any]) -> dict[str, Any]:
    fields = snap["drill_refusal"]
    return _row("warn", f"Last restore drill unavailable. {fields['message']} ({fields['reason']})", fields["action"])


def _build_drill_failed(snap: dict[str, Any]) -> dict[str, Any]:
    last_drill: DrillResult = snap["last_drill"]
    state = "fail" if last_drill.failures_in_a_row >= 2 else "warn"
    return _row(
        state,
        _drill_text(last_drill),
        catalogue_text(
            "ent_db_check_drill_failed_fix",
            "Run a drill to inspect the failure: sudo {command} enterprise db drill",
        ),
    )


def _build_disk_high(snap: dict[str, Any]) -> dict[str, Any]:
    disk_pct = float(snap["disk_percent"])
    return _row(
        "fail" if disk_pct >= 90.0 else "warn",
        catalogue_text(
            "ent_db_check_disk_high",
            "Enterprise database data folder is {percent}% full",
            percent=str(round(disk_pct)),
        ),
        catalogue_text(
            "ent_db_check_disk_high_fix",
            "Free disk space or check audit retention in Enterprise > SIEM Forwarding",
        ),
    )


def _build_bloat_high(snap: dict[str, Any]) -> dict[str, Any]:
    bloat_pct = float(snap["bloat_percent"])
    return _row(
        "warn",
        catalogue_text(
            "ent_db_check_bloat",
            "Enterprise database has {percent}% dead tuples",
            percent=str(round(bloat_pct)),
        ),
        catalogue_text(
            "ent_db_check_bloat_fix",
            "Run database maintenance: sudo {command} enterprise db maintain",
        ),
    )


def _build_spool_refused(snap: dict[str, Any]) -> dict[str, Any]:
    return _row(
        "warn",
        catalogue_text(
            "ent_db_check_spool_refused",
            "Enterprise audit spool holds {count} events the database refused; they are not in the audit trail",
            count=str(snap["spool_refused"]),
        ),
        catalogue_text(
            "ent_db_check_spool_refused_fix",
            "Read the audit.spool_broken events and the .refused files in the audit spool folders, record what "
            "they hold, then remove the files",
        ),
    )


def _build_spool_backlog(snap: dict[str, Any]) -> dict[str, Any]:
    return _row(
        "warn",
        catalogue_text(
            "ent_db_check_spool_backlog",
            "Enterprise audit spool has {count} events waiting to drain",
            count=str(snap["spool_backlog"]),
        ),
        catalogue_text(
            "ent_db_check_spool_backlog_fix",
            "Ensure the database is running and run: sudo {command} enterprise db maintain",
        ),
    )


def _build_major_old(snap: dict[str, Any]) -> dict[str, Any]:
    return _row(
        "warn",
        catalogue_text(
            "ent_db_check_major_old",
            "PostgreSQL {major} is below this system's default ({default_major})",
            major=str(snap["pg_major"]),
            default_major=str(snap["default_major"]),
        ),
        catalogue_text(
            "ent_db_check_major_old_fix",
            "Install PostgreSQL {default_major}: sudo apt install postgresql-{default_major}, then: "
            "sudo {command} enterprise db upgrade",
            default_major=str(snap["default_major"]),
        ),
    )


# Ordered by severity/precedence: restore-incomplete and break-glass override
# all downstream checks; connectivity and schema checks precede operational warnings.
HEALTH_CHECKS: tuple[HealthCheckRule, ...] = (
    HealthCheckRule("restore_incomplete", lambda s: bool(s["restore_incomplete"]), _build_restore_incomplete),
    HealthCheckRule("break_glass", lambda s: bool(s["break_glass"]), _build_break_glass),
    HealthCheckRule("server_ca", lambda s: bool(s.get("ca_problem")) and not s["connected"] and not s.get("store_refusal"),
                    _build_server_ca),
    HealthCheckRule("role_failed", lambda s: bool(s["role_failed"]), _build_role_failed),
    HealthCheckRule("schema_old", lambda s: s["schema_old"] is not None, _build_schema_old),
    HealthCheckRule("schema_new", lambda s: s["schema_new"] is not None, _build_schema_new),
    HealthCheckRule("store_refusal", lambda s: bool(s.get("store_refusal")), _build_store_refusal),
    HealthCheckRule("unreachable", lambda s: not s["connected"], _build_unreachable),
    HealthCheckRule("drill_refusal", lambda s: bool(s.get("drill_refusal")), _build_drill_refusal),
    HealthCheckRule(
        "drill_failed",
        lambda s: s["last_drill"] is not None and not s["last_drill"].ok,
        _build_drill_failed,
    ),
    HealthCheckRule(
        "disk_high",
        lambda s: s["disk_percent"] is not None and s["disk_percent"] > DISK_WARN_PERCENT,
        _build_disk_high,
    ),
    HealthCheckRule(
        "bloat_high",
        lambda s: s["bloat_percent"] is not None and s["bloat_percent"] > BLOAT_WARN_PERCENT,
        _build_bloat_high,
    ),
    HealthCheckRule("spool_refused", lambda s: s.get("spool_refused", 0) > 0, _build_spool_refused),
    HealthCheckRule("spool_backlog", lambda s: s["spool_backlog"] > 0, _build_spool_backlog),
    HealthCheckRule(
        "major_old",
        lambda s: (
            s["mode"] == "local"
            and s["pg_major"] is not None
            and s["default_major"] is not None
            and s["pg_major"] < s["default_major"]
        ),
        _build_major_old,
    ),
)


def _locks_low(snap: dict[str, Any]) -> bool:
    limit = snap.get("lock_limit")
    return limit is not None and locks.too_few_locks(limit[0])


def _build_locks_low(snap: dict[str, Any]) -> dict[str, Any]:
    return _row(  # its own row beside the database row
        "warn",
        catalogue_text(
            "ent_db_check_locks_low",
            "A restore of the Enterprise database would be refused: max_locks_per_transaction is {value}",
            value=str(snap["lock_limit"][0]),
        ),
        locks.advice(snap["lock_limit"][1]),
        LOCKS_LOW_KEY,
    )


def _build_stale_credential(snap: dict[str, Any]) -> dict[str, Any]:
    return _row(  # its own row beside the database row, which says what this command's own connection found
        "warn",
        catalogue_text(
            "ent_db_check_stale_credential",
            "Still running with an older database password or certificate than the file holds: {units}",
            units=str(snap["stale_units"]),
        ),
        catalogue_text("ent_db_check_stale_credential_fix",
                       "Restart with the current one: sudo {command} features apply"),
        STALE_CREDENTIAL_KEY,
    )


# Notes: rows shown beside the database row. A note never takes the place of that row, so it never lowers its state.
NOTE_CHECKS: tuple[HealthCheckRule, ...] = (
    HealthCheckRule("roles_missing", lambda s: bool(s.get("roles_missing")), _build_roles_missing),
    # a restore into a remote server is refused by design: its lock limit is nothing to ask the administrator about
    HealthCheckRule("locks_low", lambda s: s.get("mode") != "remote" and _locks_low(s), _build_locks_low),
    HealthCheckRule("server_ca_differs", lambda s: bool(s.get("ca_differs")), _build_server_ca_differs),
    HealthCheckRule("stale_credential", lambda s: bool(s.get("stale_units")), _build_stale_credential),
)


def _row_from_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """Build the `hub.enterprise-db` Checks row from a collected health snapshot. The notes that apply ride along
    under `notes`, each a row of its own (absent when there is none)."""
    row = _main_row(snap)
    notes = [rule.build(snap) for rule in NOTE_CHECKS if rule.predicate(snap)]
    return {**row, "notes": notes} if notes else row


def _main_row(snap: dict[str, Any]) -> dict[str, Any]:
    for rule in HEALTH_CHECKS:
        if rule.predicate(snap):
            return rule.build(snap)

    pg_major = snap["pg_major"]
    return _row(
        "ok",
        catalogue_text(
            "ent_db_check_ok",
            "Enterprise database connected (PostgreSQL {major}, schema {schema}, pool {used}/{max})",
            major=str(pg_major if pg_major is not None else "?"),
            schema=str(snap["schema_version"] if snap["schema_version"] is not None else "?"),
            used=str(snap["pool_used"]),
            max=str(snap["pool_max"]),
        ),
        "",
    )


def status_row() -> dict[str, Any]:
    """Return the `hub.enterprise-db` Checks row (`state`, `text`, `fix`, `key`)."""
    return _row_from_snapshot(_collect_health_snapshot())


def db_panel_summary() -> dict[str, Any]:
    """Return the structured Database panel summary for the Hub Enterprise tab."""
    snap = _collect_health_snapshot()
    last_drill: DrillResult | None = snap["last_drill"]
    drill_dict: dict[str, Any] | None = None
    if last_drill is not None:
        drill_dict = {
            "ok": last_drill.ok,
            "at": _fmt_utc(last_drill.at),
            "duration_s": last_drill.duration_s,
            "failures_in_a_row": last_drill.failures_in_a_row,
            "removed_by_never_wider": dict(last_drill.removed_by_never_wider),
            "reason": last_drill.reason,
            "text": _drill_text(last_drill),
        }
    return {
        "mode": snap["mode"],
        "connected": snap["connected"],
        "pg_major": snap["pg_major"],
        "schema_version": snap["schema_version"],
        "pool_used": snap["pool_used"],
        "pool_max": snap["pool_max"],
        "last_drill": drill_dict,
        "drill_refusal": snap.get("drill_refusal"),
        "store_refusal": snap.get("store_refusal"),
        "spool_backlog": snap["spool_backlog"],
        "spool_refused": snap.get("spool_refused", 0),
        "restore_incomplete": snap["restore_incomplete"],
        "break_glass": snap["break_glass"],
        "roles_missing": list(snap.get("roles_missing") or ()),
    }
