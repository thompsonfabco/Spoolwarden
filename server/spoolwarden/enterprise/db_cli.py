"""Enterprise database, break-glass, audit export, and policy CLI subcommands.

Private to the enterprise CLI. Wired into `cli.py` under `spoolwarden enterprise`:
- `enterprise db {status, start, migrate, maintain, restore, drill, upgrade, rotate-context-key, dba-script}`
- `enterprise break-glass clear`
- `enterprise audit {export, verify}`
- `enterprise policy set admins_local_only on|off`
- `enterprise policy repair [--allow-list CIDRS]`

Contains zero SQL and zero `psycopg` imports; delegates all DB operations to `enterprise.store.*`.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .. import output

DB_UNAVAILABLE_MSG = (    # no answer from the database; a restore is not what mends that
    "the Enterprise database is unavailable (see why: sudo spoolwarden enterprise db status)"
)
RESTORE_INCOMPLETE_MSG = (
    "a restore has not finished: sudo spoolwarden enterprise db restore --resume (or --abandon)"
)


def unavailable_message(exc: Exception) -> str:
    """What a command says of a StoreUnavailable other than an unfinished restore. Only some of them mean that the
    database is away: a refused rights check, another schema or a busy pool come from a database that answers."""
    from ..locations_cli import text as say
    from .store import refused
    from .store.errors import CommitUnknown, SchemaIncompatibleError, StoreBusy, UNCONFIRMED_TEXT, role_refusal

    rights = role_refusal(exc)
    if rights is not None:
        return f"{refused.what_of(str(rights))}. {refused.fix_of(rights.check)}"
    if isinstance(exc, SchemaIncompatibleError):
        return say("cli_ent_db_schema_refused", why=str(exc), command="spoolwarden")
    if isinstance(exc, CommitUnknown):
        return UNCONFIRMED_TEXT
    if isinstance(exc, StoreBusy):
        return say("cli_ent_db_busy")
    return DB_UNAVAILABLE_MSG


def _cli_actor_name() -> str:
    uid = str(getattr(os, "getuid", lambda: "")())
    return os.environ.get("SUDO_USER") or uid or "root"


def _cli_actor_dict() -> dict[str, str]:
    uid = str(getattr(os, "getuid", lambda: "")())
    who = os.environ.get("SUDO_USER") or uid
    return {"type": "cli", "id": os.environ.get("SUDO_UID") or uid, "name": who}


def _iso_or_none(dt: Any) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(dt)


def add_parsers(entsub: Any, *, add_yes: Callable[..., None]) -> None:
    """Attach `db`, `break-glass`, `audit`, and `policy` subparsers under `spoolwarden enterprise`."""
    ent_db = entsub.add_parser("db", help="manage the Enterprise PostgreSQL database (root)")
    dbsub = ent_db.add_subparsers(dest="db_cmd", required=True)

    dbsub.add_parser("status", help="show Enterprise database health, cluster state, spool backlog and last drill (root)")
    dbsub.add_parser("start", help="start the local Enterprise PostgreSQL cluster (root)")

    db_mig = dbsub.add_parser("migrate", help="apply pending Enterprise database schema migrations (root)")
    db_mig.add_argument("--to", dest="to_version", type=int, default=None, metavar="N",
                        help="migrate up to schema version N")
    db_mig.add_argument("--no-render", action="store_true",
                        help="skip manifest rendering and RLS gate (used during restore)")

    db_mnt = dbsub.add_parser("maintain", help="drain audit spools, prune old partitions and run database maintenance (root)")
    db_mnt.add_argument("--drill", action="store_true", help="also run the restore verification drill")

    db_res = dbsub.add_parser("restore", help="restore the Enterprise database from a dump file (root)")
    db_res.add_argument("dump", nargs="?", default=None,
                        help="path to the database dump file or a Hub backup file (omit with --resume or --abandon)")
    db_res.add_argument("--password-file", default=None, metavar="FILE",
                        help="read the password of an encrypted backup file from FILE")
    db_res.add_argument("--allow-wider", action="store_true",
                        help="skip never-wider account, credential and service-account rules (policy and roles stay carried)")
    db_res.add_argument("--disaster", action="store_true",
                        help="explicit disaster recovery mode for a verified fresh host: use the dump's access policy, "
                             "invalidate service-account keys and SCIM, and skip the pre-restore dump")
    db_res_grp = db_res.add_mutually_exclusive_group()
    db_res_grp.add_argument("--resume", action="store_true",
                            help="resume an interrupted restore from its last safe step")
    db_res_grp.add_argument("--abandon", action="store_true",
                            help="abandon an interrupted restore and roll back to the pre-restore state")
    add_yes(db_res)

    db_dr = dbsub.add_parser("drill", help="run a restore verification drill into a throwaway cluster (root)")
    db_dr.add_argument("--dump", default=None, metavar="FILE", help="dump file to drill (default: latest backup dump)")

    db_up = dbsub.add_parser("upgrade", help="upgrade the local Enterprise PostgreSQL cluster to a newer major version (root)")
    db_up.add_argument("--drop-old", action="store_true",
                       help="drop the old stopped PostgreSQL cluster after verifying the upgraded cluster")
    db_up.add_argument("--target-major", type=int, default=None, metavar="N",
                       help="target PostgreSQL major version (default: highest installed supported major)")
    add_yes(db_up)

    db_rk = dbsub.add_parser("rotate-context-key",
                             help="rotate the HMAC key protecting per-transaction database security contexts (root)")
    add_yes(db_rk)

    dbsub.add_parser("dba-script",
                     help="print the role script for the administrator of a remote Enterprise database (root)")

    ent_bg = entsub.add_parser("break-glass", help="remove the ignored Enterprise break-glass file (root)")
    ent_bg.add_argument("--network-open", action="store_true", dest="network_open",
                        help="retired network override (refused, use clear-allowlist at the root terminal)")
    add_yes(ent_bg)
    bgsub = ent_bg.add_subparsers(dest="break_glass_cmd", required=False)
    bg_cl = bgsub.add_parser("clear", help="remove the ignored Enterprise break-glass file (root)")
    add_yes(bg_cl)

    ent_au = entsub.add_parser("audit", help="export or verify the Enterprise PostgreSQL audit trail (root)")
    ausub = ent_au.add_subparsers(dest="audit_cmd", required=True)
    au_ex = ausub.add_parser("export",
                             help="export audit.event from PostgreSQL as root, even when Enterprise is off (root)")
    au_ex.add_argument("--out", default=None, metavar="FILE",
                       help="write the export to FILE (0600, root only); default writes to standard output")
    au_ex.add_argument("--format", dest="fmt", choices=("jsonl", "csv", "json"), default=None,
                       help="output format: jsonl (default), csv or json")
    au_ex.add_argument("--since", type=int, default=0, metavar="ID", help="export events with id greater than ID")
    au_ex.add_argument("--until", type=int, default=None, metavar="ID", help="export events up to and including ID")
    au_ex.add_argument("--kind", default=None, metavar="PREFIX", help="filter to kinds starting with PREFIX")
    au_ex.add_argument("--security-only", action="store_true", help="export security events only")
    au_ex.add_argument("--limit", type=int, default=None, metavar="N", help="maximum number of events to export")
    au_vf = ausub.add_parser("verify",
                             help="verify the whole kept audit hash chain in PostgreSQL as root, even when Enterprise "
                                  "is off (root)",
                             description="Verify the whole kept audit hash chain. Exit 0: verified; exit 1: "
                                         "verification failed. Without --anchors it still exits 0 when the chain is "
                                         "consistent, but warns that the start of the chain is unproven: only the "
                                         "SIEM's anchors (with the times the SIEM holds for them) prove the start "
                                         "and that a prune removed only events older than the retention period. "
                                         "Pass every anchor the SIEM holds. A partial export (audit export --since) "
                                         "checked on its own can report a false failure at an audit.chain_merge "
                                         "whose base event lies before the export's first event; this command "
                                         "checks the whole trail and has no such false failure.")
    au_vf.add_argument("--anchors", default=None, metavar="FILE",
                       help="also check the chain heads the SIEM received: JSON or JSON lines of head_id, head_hash "
                            "and the SIEM's time, or the forwarded siem.anchor events. Prefer received_at (the "
                            "SIEM's own receipt time; when present only it is used) over at; a time later than now "
                            "plus one day, or earlier than a lower anchor's, is not used")

    ent_pol = entsub.add_parser("policy", help="change Enterprise policy settings (root)")
    polsub = ent_pol.add_subparsers(dest="policy_cmd", required=True)
    pol_set = polsub.add_parser("set", help="set an Enterprise policy option (root)")
    pol_set.add_argument("setting", choices=("admins_local_only",), help="policy setting name")
    pol_set.add_argument("value", choices=("on", "off"), help="new value: on or off")
    add_yes(pol_set)
    pol_repair = polsub.add_parser(
        "repair", help="write a new whole policy when the stored one is damaged or blank (root)")
    pol_repair.add_argument("--allow-list", dest="allow_list", metavar="CIDRS", default=None,
                            help="the admin IP allow-list to put in the defaults when no earlier version can be restored "
                                 "(CIDR ranges, comma separated); without it the last known one is used")
    add_yes(pol_repair)


def recovery_applies() -> bool:
    """A forced sign-in policy takes precedence over disabled or unreadable module settings."""
    from .. import config, datastore_mode, modules

    return datastore_mode.enterprise_auth_forced() or "enterprise" in modules.enabled(config.load_bootstrap())


def _handle_store_error(exc: Exception, *, err_line: Callable[[str], None]) -> int:
    from .store.errors import RestorePendingError, StoreUnavailable

    if isinstance(exc, RestorePendingError):
        output.emit({"ok": False, "error": "restore_incomplete", "message": RESTORE_INCOMPLETE_MSG})
        err_line(RESTORE_INCOMPLETE_MSG)
        return 1
    if isinstance(exc, StoreUnavailable):
        message = unavailable_message(exc)
        output.emit({"ok": False, "error": "ent_db_unavailable", "message": message})
        err_line(message)
        return 1
    msg = str(exc) or type(exc).__name__
    output.emit({"ok": False, "error": msg})
    err_line(msg)
    return 1


def _start_fix() -> str:
    """What to do about a database that cannot be reached, by where the settings say it runs."""
    from .store import conninfo
    from .store.conversion_preflight import DATABASE_ACTIONS

    fix = "Start the database cluster: sudo spoolwarden enterprise db start"
    try:
        if conninfo.load_config().mode == "remote":
            fix = DATABASE_ACTIONS["remote"]
    except Exception:  # noqa: BLE001 - settings that cannot be read: words true for a local and a remote database
        fix = "Start PostgreSQL on the database's machine, then check again"
    return fix


def _cmd_db_status(*, err_line: Callable[[str], None]) -> int:
    from .store import audit_spool, break_glass, cluster, health
    from .store.errors import RestorePendingError, StoreError

    row: dict[str, Any]
    summary: dict[str, Any]
    try:
        row = dict(health.status_row())
    except RestorePendingError:
        row = {
            "state": "fail",
            "text": "An Enterprise database restore did not finish",
            "fix": "Finish or abandon the restore: sudo spoolwarden enterprise db restore --resume (or --abandon)",
            "key": "hub.enterprise-db",
        }
    except (StoreError, OSError) as exc:
        row = {
            "state": "fail",
            "text": f"Enterprise database unreachable: {exc}",
            "fix": _start_fix(),
            "key": "hub.enterprise-db",
        }

    from .store import admin_ops

    if row.get("state") != "ok" and admin_ops.upgrade_running():    # a start now could start the old cluster under it
        from ..station.page import catalogue_text
        row = {
            "state": "fail",
            "text": catalogue_text("check_busy_upgrade", "The database is being upgraded. Wait for it to end, then "
                                   "look again."),
            "fix": "",
            "key": "hub.enterprise-db",
        }

    try:
        summary = dict(health.db_panel_summary())
    except (StoreError, OSError):
        summary = {"connected": False}

    try:
        cinfo = cluster.cluster_info()
    except (StoreError, OSError):
        cinfo = None

    try:
        bg_active = bool(break_glass.is_active())
    except OSError:
        bg_active = bool(summary.get("break_glass", False))

    try:
        backlog = int(audit_spool.backlog_count(source="all"))
    except OSError:
        backlog = int(summary.get("spool_backlog", 0) or 0)
    try:
        refused = int(audit_spool.refused_count(source="all"))
    except OSError:
        refused = int(summary.get("spool_refused", 0) or 0)

    cluster_doc: dict[str, Any] | None = None
    if cinfo is not None:
        cluster_doc = {
            "major": cinfo.major,
            "name": cinfo.name,
            "socket_dir": str(cinfo.socket_dir),
            "port": cinfo.port,
            "data_dir": str(cinfo.data_dir),
            "running": bool(cinfo.running),
            "installed_by_kit": bool(cinfo.installed_by_kit),
        }

    doc = {
        "ok": row.get("state") != "fail",
        "status": row,
        "summary": summary,
        "cluster": cluster_doc,
        "break_glass": bg_active,
        "spool_backlog": backlog,
        "spool_refused": refused,
    }
    output.emit(doc)

    for one in (row, *(row.get("notes") or ())):     # the database row, then the notes beside it
        state_word = {"ok": "OK", "warn": "needs a look", "fail": "failed", "info": "note"}.get(
            str(one.get("state") or "info"), "note"
        )
        output.out_lines(output.status_row(state_word, str(one.get("text") or ""), str(one.get("fix") or "")))
    mode = summary.get("mode") or ("local" if cinfo is not None else "unknown")
    output.out(f"Mode: {mode}")
    if summary.get("pg_major") is not None:
        output.out(f"PostgreSQL: {summary['pg_major']}")
    if summary.get("schema_version") is not None:
        output.out(f"Schema version: {summary['schema_version']}")
    if cinfo is not None:
        output.out(
            f"Local cluster: {cinfo.name} (PostgreSQL {cinfo.major}, port {cinfo.port}, "
            f"{'running' if cinfo.running else 'stopped'})"
        )
    output.out("Emergency access requires a root terminal on the Hub.")
    output.out(f"Audit spool backlog: {backlog}")
    if refused:
        output.out(f"Audit spool files the database refused (not in the trail): {refused}")
    if summary.get("restore_incomplete"):
        output.out("Restore: incomplete (run sudo spoolwarden enterprise db restore --resume or --abandon)")
    if summary.get("last_drill"):
        output.out(f"Last restore drill: {summary['last_drill']}")

    return 1 if row.get("state") == "fail" else 0


def _cmd_db_start(*, err_line: Callable[[str], None], audit_fn: Callable[[str, dict], None]) -> int:
    from .store import admin_ops, cluster
    from .store.errors import StoreError

    cfg = admin_ops.read_database_config()
    if cfg is not None and cfg["mode"] == "remote":
        err_line("Remote PostgreSQL servers cannot be started from this Hub; start the remote server on its host.")
        return 1
    try:
        cluster.start_cluster()
    except subprocess.SubprocessError:
        from ..locations_cli import text as say

        unit = cluster.cluster_unit(cluster.cluster_info().major)
        message = say("cli_ent_db_start_failed", unit=unit, command="spoolwarden")
        return _handle_store_error(RuntimeError(message), err_line=err_line)
    except (StoreError, OSError, RuntimeError) as exc:
        return _handle_store_error(exc, err_line=err_line)
    info = cluster.cluster_info()
    audit_fn("enterprise.db_state", {"state": "started", "detail": info.name if info else "spoolwarden"})
    output.emit(
        {
            "ok": True,
            "started": True,
            "cluster": info.name if info else "spoolwarden",
            "major": info.major if info else None,
        }
    )
    output.result("Enterprise PostgreSQL cluster started.")
    return 0


def _cmd_db_dba_script(*, err_line: Callable[[str], None]) -> int:
    """Print the script a remote database's administrator runs, and runs again after an update. It holds no secret."""
    from ..apply.station_sync import default_resolve
    from .store import admin_ops, remote
    from .store.errors import StoreError

    try:
        cfg = admin_ops.read_database_config()
        if cfg is None or cfg["mode"] != "remote":
            msg = "The Enterprise database is on this Hub. Its roles are set up by: sudo spoolwarden modules apply"
            output.emit({"ok": False, "error": "not_remote", "message": msg})
            err_line(msg)
            return 1
        if not cfg["server"].get("hostaddr") and cfg["server"].get("host"):
            # as apply does: the address is looked up once and pinned
            addresses = default_resolve(str(cfg["server"]["host"]))
            if addresses:
                cfg["server"]["hostaddr"] = addresses[0]
        script = remote.render_dba_script({"server": cfg["server"], "roles": cfg["roles"]})
    except (StoreError, admin_ops.AdminOpError, OSError) as exc:
        return _handle_store_error(exc, err_line=err_line)
    output.emit({"ok": True, "script": script})
    output.out_lines(script.splitlines())
    return 0


def _cmd_db_migrate(args: Any, *, err_line: Callable[[str], None], audit_fn: Callable[[str, dict], None]) -> int:
    from .store import admin_ops
    from .store.errors import StoreError

    to_ver = getattr(args, "to_version", None)
    no_render = bool(getattr(args, "no_render", False))
    try:
        version = admin_ops.run_db_migrate(
            to_version=to_ver,
            render=not no_render,
            pre_dump=not no_render,
        )
    except (StoreError, admin_ops.AdminOpError, OSError) as exc:
        return _handle_store_error(exc, err_line=err_line)

    audit_fn(
        "enterprise.db_state",
        {"state": "migrated", "schema": str(version), "detail": f"rendered={'false' if no_render else 'true'}"},
    )
    output.emit({"ok": True, "migrated": True, "schema_version": version, "rendered": not no_render})
    output.result(f"Enterprise database schema is at version {version}.")
    return 0


def _cmd_db_maintain(args: Any, *, err_line: Callable[[str], None]) -> int:
    from .store import health
    from .store.errors import StoreError

    include_drill = bool(getattr(args, "drill", False))
    try:
        rep = health.run_maintenance(include_drill=include_drill)
    except (StoreError, OSError) as exc:
        return _handle_store_error(exc, err_line=err_line)

    drill_doc = None
    if rep.drill is not None:
        drill_doc = {
            "ok": bool(rep.drill.ok),
            "at": _iso_or_none(rep.drill.at),
            "duration_s": float(rep.drill.duration_s),
            "failures_in_a_row": int(rep.drill.failures_in_a_row),
            "removed_by_never_wider": dict(rep.drill.removed_by_never_wider),
            "reason": rep.drill.reason,
        }
    ok = rep.drill is None or bool(rep.drill.ok)
    output.emit(
        {
            "ok": ok,
            "spool_drained": int(rep.spool_drained),
            "spool_broken": int(rep.spool_broken),
            "partitions_dropped": list(rep.partitions_dropped),
            "flows_cleaned": int(rep.flows_cleaned),
            "bloat_percent": float(rep.bloat_percent),
            "disk_percent": float(rep.disk_percent),
            "analyzed": bool(rep.analyzed),
            "drill": drill_doc,
        }
    )
    output.result(
        f"Maintenance complete: drained {rep.spool_drained} spooled event(s), "
        f"dropped {len(rep.partitions_dropped)} partition(s), cleaned {rep.flows_cleaned} expired flow(s), "
        f"bloat {rep.bloat_percent:.1f}%, disk {rep.disk_percent:.1f}%."
    )
    if rep.spool_broken:
        output.note(f"{rep.spool_broken} spooled event(s) had a broken local chain (recorded as audit.spool_broken).")
    if rep.drill is not None and not rep.drill.ok:
        err_line(f"restore drill failed: {rep.drill.reason or 'unknown error'}")
        return 1
    return 0


def _cmd_db_restore(
    args: Any,
    *,
    confirm: Callable[..., int | None],
    err_line: Callable[[str], None],
    backup: Path | None = None,       # the backup zip the dump was taken out of
) -> int:
    from .store import restore
    from .store.errors import StoreError
    from .store.restore import never_wider
    from .store.restore.live_state import LiveNotInitialised

    dump_arg = getattr(args, "dump", None)
    allow_wider = bool(getattr(args, "allow_wider", False))
    resume = bool(getattr(args, "resume", False))
    abandon = bool(getattr(args, "abandon", False))
    disaster = bool(getattr(args, "disaster", False))
    yes = bool(getattr(args, "yes", False))
    password_file = getattr(args, "password_file", None)

    if allow_wider and abandon:
        output.error("--allow-wider cannot be combined with --abandon.",
                     "use --abandon alone to roll back an interrupted restore.")
        return output.USAGE
    if disaster and (allow_wider or resume or abandon):
        output.error("--disaster applies to a fresh restore only and cannot be combined with --allow-wider.",
                     "see: spoolwarden enterprise db restore -h")
        return output.USAGE
    if not resume and not abandon and not dump_arg:
        output.error("give a database dump file, or pass --resume or --abandon.",
                     "see: spoolwarden enterprise db restore -h")
        return output.USAGE

    dump_path = Path(dump_arg) if dump_arg else None
    if dump_path is not None and not resume and not abandon and not dump_path.is_file():
        err_line(f"{dump_path}: no such file")
        return 1

    if backup is None:          # not the inner call, which runs on a work folder of its own
        from .store.restore import leftovers

        leftovers.remove_work_folders()      # what a killed `db restore ZIP` or restore left
    if dump_path is not None and not resume and not abandon:
        from .store.restore import from_backup

        if from_backup.is_backup(dump_path):
            try:
                with from_backup.dump_of(dump_path, password_file=Path(password_file) if password_file else None,
                                         yes=yes, ask=input) as dump:
                    inner = argparse.Namespace(**{**vars(args), "dump": str(dump), "password_file": None})
                    return _cmd_db_restore(inner, confirm=confirm, err_line=err_line, backup=dump_path)
            except StoreError as exc:
                return _handle_store_error(exc, err_line=err_line)
    if password_file:
        output.error("--password-file goes with a backup file.", "see: spoolwarden enterprise db restore -h")
        return output.USAGE

    wider_rows: tuple[str, ...] | None = None
    pinned_sha: str | None = None       # the dump the --allow-wider preview listed: the restore refuses any other
    if resume:
        # an unfinished restore started with --allow-wider resumes only with it, after the list is shown again,
        # drilled on the dump that restore saved (not on any file given here)
        try:
            pending = restore.pending_marker()
        except StoreError as exc:
            return _handle_store_error(exc, err_line=err_line)
        if pending is not None and pending["allow_wider"] and not allow_wider:
            err_line("this restore was started with --allow-wider: resume it with --allow-wider, "
                     "which lists again what would come back")
            return 1
        if allow_wider:
            if pending is None:
                err_line("no unfinished restore to resume")
                return 1
            dump_path = Path(pending["dump_path"])
            try:
                resume_live = restore.resume_live_state(pending)
            except StoreError as exc:
                return _handle_store_error(exc, err_line=err_line)
    if abandon:
        question = "Abandon the interrupted Enterprise database restore and roll back to the pre-restore state?"
        doing = "abandoning the Enterprise database restore"
    elif allow_wider:
        # what would widen, listed before the question (revision 5 §11.5): the drill on the same dump applies the
        # never-wider rules to the live state; the rows they remove there are the ones --allow-wider may bring back
        from .store import drill

        if dump_path is None:
            output.error("--allow-wider needs the database dump file, to list what would come back.",
                         "see: spoolwarden enterprise db restore -h")
            return output.USAGE
        if resume:
            preview, wider_rows, pinned_sha = drill.never_wider_preview_pinned(
                dump_path, live_state_xml=resume_live, resuming=True)
        else:
            preview, wider_rows, pinned_sha = drill.never_wider_preview_pinned(dump_path)
        if not preview.ok:
            err_line(f"the --allow-wider preview drill failed ({preview.reason}); nothing was changed")
            return 1
        if wider_rows:
            output.out("With --allow-wider these may come back (the never-wider rules would remove them):")
            for row in wider_rows:
                output.out(f"  {row}")
        else:
            output.out("With --allow-wider nothing comes back that the never-wider rules would remove.")
        question = (
            "Restore the Enterprise database WITH --allow-wider? Accounts, credentials and service accounts "
            "deleted or revoked since the backup may return (live policy and roles are still carried)."
        )
        doing = ("resuming the Enterprise database restore with --allow-wider" if resume
                 else "restoring the Enterprise database with --allow-wider")
    elif resume:
        question = "Resume the interrupted Enterprise database restore?"
        doing = "resuming the Enterprise database restore"
    elif disaster:
        output.out("Disaster mode still requires a readable destination for the cutover check. It skips:")
        output.out("  the never-wider rules: accounts, credentials, service accounts, roles and policy come back as "
                   "the backup has them")
        output.out("  the pre-restore dump: there is no way back to the database as it is now")
        output.out("  every service-account key and the SCIM token: they are invalidated and must be issued again")
        question = (
            f"Restore the Enterprise database from {backup or dump_path} in DISASTER MODE? "
            "All active sessions will end and nothing of the live database is kept."
        )
        doing = "restoring the Enterprise database in disaster mode"
    else:
        question = (
            f"Restore the Enterprise database from {backup or dump_path}? "
            "All active sessions will end and never-wider rules will apply."
        )
        doing = "restoring the Enterprise database"

    stop = confirm(question, doing, yes=yes)
    if stop is not None:
        return stop

    try:
        res = restore.run(
            None if resume else dump_path,
            allow_wider=allow_wider,
            resume=resume,
            abandon=abandon,
            disaster=disaster,
            expect_sha256=pinned_sha,
        )
    except (StoreError, ValueError, OSError) as exc:
        if backup is not None and str(exc) == never_wider._EMPTY_LIVE_REFUSAL:
            exc = StoreError(f"{never_wider.empty_live_backup_refusal(shlex.quote(str(backup)))}. Nothing was changed.")
        elif backup is not None and isinstance(exc, LiveNotInitialised):
            exc = StoreError(f"{never_wider.missing_live_backup_refusal(shlex.quote(str(backup)))}. Nothing was changed.")
        return _handle_store_error(exc, err_line=err_line)

    output.emit(
        {
            "ok": bool(res.ok),
            "mode": res.mode,
            "restore_id": res.restore_id,
            "removed_accounts": list(res.removed_accounts),
            "role_changes": list(res.role_changes),
            "kept_live_keys": list(res.kept_live_keys),
            "policy_carried": bool(res.policy_carried),
            "details": res.details,
            **({"allow_wider_preview": list(wider_rows)} if wider_rows is not None else {}),
        }
    )
    if not res.ok:
        err_line(res.details or "Enterprise database restore failed")
        return 1
    _remember_restored_network_policy()
    output.result(res.details or f"Enterprise database restore complete (mode: {res.mode}, id: {res.restore_id}).")
    if res.removed_accounts:
        output.out(f"Removed accounts (never-wider): {', '.join(res.removed_accounts)}")
    if res.role_changes:
        output.out(f"Role changes (never-wider): {', '.join(res.role_changes)}")
    if res.kept_live_keys:
        output.out(f"Keys kept from live state: {', '.join(res.kept_live_keys)}")
    if res.policy_carried:
        output.out("Live Enterprise policy carried forward.")
    if res.mode == "disaster":
        _name_lost_codes()
    return 0


def _name_lost_codes() -> None:
    """The accounts whose authenticator codes this Hub's key does not open, on the screen and in the system log."""
    from .store.restore import lost_key, models

    try:
        conninfo_str = models._build_conninfo_for_role("owner")[0]
        with contextlib.closing(models._connect(conninfo_str)) as conn, conn.cursor() as cur:
            lines = lost_key.codes_lost(cur)
    except Exception as exc:  # noqa: BLE001 - the restore stands; only this list is missing
        output.note(f"Which authenticator codes still work could not be checked ({type(exc).__name__}). For an "
                    "account whose code is refused: sudo spoolwarden enterprise reset-mfa USERNAME")
        return
    for line in lines:
        output.out(line)
    lost_key.log_codes_lost(lines)


def _remember_restored_network_policy() -> None:
    """After a restore (a --disaster one brings the dump's policy back): network-lkg.xml follows the policy now in
    force, the copy the Hub uses while the database is down. A read that fails leaves the file and says so."""
    from . import policy

    try:
        pol = policy.load_policy(apply_break_glass=False)
    except Exception as exc:  # noqa: BLE001 - the restore stands; the next policy save or modules apply writes it
        output.note(f"The last known Enterprise network policy was not rewritten ({type(exc).__name__}); the next "
                    "policy save or `sudo spoolwarden modules apply` writes it.")
        return
    policy.remember_network_policy(pol)


def _cmd_db_drill(args: Any, *, err_line: Callable[[str], None]) -> int:
    from .store import drill
    from .store.errors import StoreError

    dump_arg = getattr(args, "dump", None)
    dump_path = Path(dump_arg) if dump_arg else None
    if dump_path is not None and not dump_path.is_file():
        err_line(f"{dump_path}: no such file")
        return 1
    try:
        res = drill.run_drill(dump_path=dump_path)
    except (StoreError, ValueError, OSError) as exc:
        return _handle_store_error(exc, err_line=err_line)

    output.emit(
        {
            "ok": bool(res.ok),
            "at": _iso_or_none(res.at),
            "duration_s": float(res.duration_s),
            "failures_in_a_row": int(res.failures_in_a_row),
            "removed_by_never_wider": dict(res.removed_by_never_wider),
            "reason": res.reason,
        }
    )
    if not res.ok:
        err_line(f"Enterprise restore drill failed ({res.failures_in_a_row} in a row): {res.reason}")
        return 1
    output.result(f"Enterprise restore drill passed in {res.duration_s:.1f}s.")
    if res.removed_by_never_wider:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(res.removed_by_never_wider.items()))
        output.out(f"Never-wider removals simulated: {summary}")
    return 0


def _cmd_db_upgrade(
    args: Any,
    *,
    confirm: Callable[..., int | None],
    err_line: Callable[[str], None],
) -> int:
    from .store import admin_ops
    from .store.errors import StoreError

    drop_old = bool(getattr(args, "drop_old", False))
    target_major = getattr(args, "target_major", None)
    yes = bool(getattr(args, "yes", False))

    if drop_old:
        question = (
            "Upgrade the local Enterprise PostgreSQL cluster (if needed) and drop the old stopped cluster?"
        )
        doing = "upgrading the Enterprise PostgreSQL cluster and dropping the old cluster"
    else:
        question = (
            "Stop Spoolwarden services, take a pre-upgrade dump, and upgrade the local Enterprise PostgreSQL cluster?"
        )
        doing = "upgrading the Enterprise PostgreSQL cluster"

    stop = confirm(question, doing, yes=yes)
    if stop is not None:
        return stop

    try:
        res = admin_ops.db_upgrade(
            target_major=target_major,
            drop_old=drop_old,
            say=output.out,
            actor=_cli_actor_dict(),
        )
    except (admin_ops.AdminOpError, StoreError, OSError) as exc:
        return _handle_store_error(exc, err_line=err_line)

    output.emit(
        {
            "ok": bool(res.ok),
            "old_major": res.old_major,
            "new_major": res.new_major,
            "cluster_name": res.cluster_name,
            "dump_path": str(res.dump_path) if res.dump_path else None,
            "dropped_old": bool(res.dropped_old),
            "details": res.details,
        }
    )
    output.result(res.details)
    return 0 if res.ok else 1


def _cmd_db_rotate_context_key(
    args: Any,
    *,
    confirm: Callable[..., int | None],
    err_line: Callable[[str], None],
) -> int:
    from .store import admin_ops
    from .store.errors import StoreError

    stop = confirm(
        "Rotate the Enterprise database context HMAC key? Running transactions finish cleanly; new transactions use the new key.",
        "rotating the database context key",
        yes=bool(getattr(args, "yes", False)),
    )
    if stop is not None:
        return stop

    try:
        res = admin_ops.rotate_context_key(actor=_cli_actor_dict())
    except (admin_ops.AdminOpError, StoreError, OSError) as exc:
        return _handle_store_error(exc, err_line=err_line)

    output.emit({"ok": True, **res})
    output.result("Enterprise database context key rotated.")
    return 0


def refuse_login_override(err_line: Callable[[str], None], *, network: bool = False) -> int:
    """Old recovery flags remain parseable so scripts get an actionable refusal."""
    message = ("Emergency access requires the root terminal. Run sudo spoolwarden enterprise reset-password "
               "<username> or, if no administrator exists, sudo spoolwarden enterprise create-admin <username>.")
    if network:
        message += " To remove the administrator allow-list, run sudo spoolwarden enterprise clear-allowlist."
    err_line(message)
    return 1


def _cmd_break_glass_network_open(
    args: Any,
    *,
    confirm: Callable[..., int | None],
    err_line: Callable[[str], None],
) -> int:
    return refuse_login_override(err_line, network=True)


def _cmd_break_glass_clear(
    args: Any,
    *,
    confirm: Callable[..., int | None],
    err_line: Callable[[str], None],
) -> int:
    from .store import break_glass

    stop = confirm(
        "Remove the ignored Enterprise break-glass file?",
        "removing the ignored break-glass file",
        yes=bool(getattr(args, "yes", False)),
    )
    if stop is not None:
        return stop

    who = _cli_actor_name()
    try:
        cleared = bool(break_glass.clear(actor=who, audit=recovery_applies()))
    except OSError as exc:
        err_line(f"could not remove the break-glass file: {exc}")
        return 1

    output.emit({"ok": True, "cleared": cleared, "break_glass": False})
    output.result(
        "Enterprise break-glass file removed."
        if cleared
        else "No Enterprise break-glass file was present."
    )
    return 0


def _cmd_audit_export(args: Any, *, err_line: Callable[[str], None]) -> int:
    from .store import admin_ops
    from .store.errors import StoreError

    out_arg = getattr(args, "out", None)
    out_path = Path(out_arg) if out_arg and out_arg != "-" else None
    fmt = getattr(args, "fmt", None)
    if fmt is None:
        if out_path is not None and out_path.suffix.lower() == ".csv":
            fmt = "csv"
        elif out_path is not None and out_path.suffix.lower() == ".json":
            fmt = "json"
        else:
            fmt = "jsonl"

    try:
        res = admin_ops.audit_export(
            out_path=out_path,
            fmt=fmt,
            since_id=int(getattr(args, "since", 0) or 0),
            until_id=getattr(args, "until", None),
            kind_prefix=getattr(args, "kind", None),
            security_only=bool(getattr(args, "security_only", False)),
            limit=getattr(args, "limit", None),
        )
    except (admin_ops.AdminOpError, StoreError, ValueError, OSError) as exc:
        return _handle_store_error(exc, err_line=err_line)

    if res.out_path is not None:
        output.emit(
            {
                "ok": True,
                "count": res.count,
                "format": res.format,
                "out": str(res.out_path),
                "chain_head": res.chain_head,
            }
        )
        output.result(f"Exported {res.count} audit event(s) to {res.out_path} ({res.format}).")
        return 0

    if output.json_mode():
        output.emit({"ok": True, "count": res.count, "events": res.events, "chain_head": res.chain_head})
        return 0

    sys.stdout.write(res.text)
    sys.stdout.flush()
    return 0


def _cmd_audit_verify(args: Any, *, err_line: Callable[[str], None]) -> int:
    from .store import admin_ops
    from .store.errors import StoreError

    anchors_arg = getattr(args, "anchors", None)
    try:
        anchors = admin_ops.read_anchors_file(Path(anchors_arg)) if anchors_arg else []
        res = admin_ops.audit_verify(anchors=anchors)
    except (admin_ops.AdminOpError, StoreError, ValueError, OSError) as exc:
        return _handle_store_error(exc, err_line=err_line)

    output.emit(
        {
            "ok": res.ok,
            "count": res.count,
            "first_id": res.first_id,
            "last_id": res.last_id,
            "anchors": res.anchors,
            "pruned_below": res.pruned_below,
            "prune_log_unmatched": res.prune_log_unmatched,
            "start_proven": res.start_proven,
            "notes": list(res.notes),
        }
    )
    span = f"ids {res.first_id} to {res.last_id}" if res.count else "no chained events"
    if not res.ok:
        where = (f"The trail does not verify at event {res.broken_id}: an event before it" if res.broken_id
                 else "An event")
        why = (f"{where} is missing with nothing that accounts for it, an event was changed or added "
               "outside the chain, or an anchor does not match.")
        if res.prune_log_unmatched:
            why += f" {res.prune_log_unmatched} prune record(s) have no chained audit.pruned event."
        err_line(
            f"Audit chain verification FAILED: {res.count} chained event(s) ({span}), {res.anchors} anchor(s). {why}"
        )
        from .store import trail_word

        for found in res.breaks:
            err_line(f"  {trail_word.line_of(found)}")
        for note in res.notes:
            err_line(f"  Note: {note}")
        return 1
    output.result(f"Audit chain verified: {res.count} chained event(s) ({span}), {res.anchors} anchor(s) matched.")
    for note in res.notes:
        output.result(f"  Note: {note}")
    if not res.start_proven:
        # exit 0, but never silent (not even with --quiet): only the SIEM's anchors prove the start and every prune
        output.err(
            "Warning: no SIEM anchors were checked, so the start of the chain is UNPROVEN: the oldest events (or the "
            "whole trail) may have been removed with a forged prune. Run again with --anchors FILE."
        )
    return 0


def _cmd_policy_set(
    args: Any,
    *,
    confirm: Callable[..., int | None],
    err_line: Callable[[str], None],
) -> int:
    from . import policy, users
    from .auth import helper_client
    from .store import get as get_store
    from .store.repos import policy as policy_repo
    from .store.errors import ConstraintViolation, StoreError

    setting = args.setting
    want = args.value == "on"
    yes = bool(getattr(args, "yes", False))

    if setting == "admins_local_only":
        question = (
            "Require all Enterprise administrators to be local accounts? Federated accounts holding admin roles are blocked."
            if want
            else "Allow federated (LDAP, SAML, OIDC) accounts to hold Enterprise administrator roles again?"
        )
        stop = confirm(question, f"setting {setting} {args.value}", yes=yes)
        if stop is not None:
            return stop
        try:
            helper_client.require_root("setting the Enterprise policy")     # the helper's role is root's only
            with get_store("helper").write.helper() as tx:
                policy_repo.lock_saves(tx)   # before the read this save builds on (RTA-X0009)
                # read the stored policy before saving changes
                pol = policy.load_policy(tx=tx, apply_break_glass=False)
                current_toggles = dict(pol.get("toggles") or {})
                was = bool(pol.get("toggles", {}).get("admins_local_only", pol.get("admins_local_only", False)))
                pol.setdefault("toggles", {})["admins_local_only"] = want
                if "admins_local_only" in pol:
                    pol["admins_local_only"] = want
                user_list = users.list_users(tx=tx)
                policy.validate_policy_change(pol, user_list, tx=tx, current_toggles=current_toggles)
                saved = policy.save_policy(pol, tx=tx)
                tx.event(
                    "enterprise.policy_changed",
                    {"type": "hub", "id": "enterprise", "name": "Enterprise"},
                    _cli_actor_dict(),
                    {
                        "setting": "admins_local_only",
                        "state": "on" if want else "off",
                        "changes": f"toggles.admins_local_only: {str(was).lower()} -> {str(want).lower()}",
                    },
                    has_state_change=True,
                )
        except (policy.PolicyError, ConstraintViolation, ValueError) as exc:
            err_line(f"{exc}; nothing was changed")
            return 1
        except StoreError as exc:
            return _handle_store_error(exc, err_line=err_line)
        policy.remember_network_policy(saved)       # committed: the last known network policy follows

        output.emit({"ok": True, "setting": "admins_local_only", "value": want})
        output.result(
            "Enterprise policy updated: administrators must be local accounts."
            if want
            else "Enterprise policy updated: federated accounts may hold administrator roles."
        )
        return 0

    return output.USAGE


def _cmd_policy_repair(
    args: Any,
    *,
    confirm: Callable[..., int | None],
    err_line: Callable[[str], None],
) -> int:
    from ..cli.common import _cli_text
    from . import policy
    from .auth import helper_client
    from .policy import repair
    from .store import get as get_store
    from .store.errors import StoreError
    from .store.repos import policy as policy_repo

    command = _cli_text("command_name")
    try:
        helper_client.require_root("repairing the Enterprise policy")       # the helper's role is root's only
        allowlist = repair.parse_allowlist(getattr(args, "allow_list", None))
        with get_store("helper").read.helper() as rtx:
            current = policy_repo.current(rtx)
        if repair.readable(current):
            output.emit({"ok": True, "repaired": False})
            output.result(_cli_text("cli_policy_repair_readable"))
            return 0
        stop = confirm(_cli_text("cli_policy_repair_question"), "policy repair", yes=bool(getattr(args, "yes", False)))
        if stop is not None:
            return stop
        done = repair.run(allowlist=allowlist, actor=_cli_actor_dict())
    except repair.NoAllowList:
        output.emit({"ok": False, "error": "no_allow_list"})
        output.error(_cli_text("cli_policy_repair_no_allowlist"),
                     output.fill(_cli_text("cli_policy_repair_no_allowlist_fix"), command=command))
        return 1
    except (policy.PolicyError, ValueError) as exc:
        err_line(f"{exc}; nothing was changed")
        return 1
    except StoreError as exc:
        return _handle_store_error(exc, err_line=err_line)
    if done.state == "readable":        # repaired by another command meanwhile
        output.emit({"ok": True, "repaired": False})
        output.result(_cli_text("cli_policy_repair_readable"))
        return 0
    listed = ", ".join(done.allowlist) or _cli_text("cli_policy_repair_allowlist_none")
    output.emit({"ok": True, "repaired": True, "source": done.source, "version": done.version,
                 "admin_allowlist": list(done.allowlist)})
    output.result(output.fill(
        _cli_text("cli_policy_repair_version" if done.source == "version" else "cli_policy_repair_defaults"),
        version=done.version, allowlist=listed))
    return 0


def dispatch(
    args: Any,
    *,
    is_root: Callable[[], bool],
    sudo_command: Callable[[str], str],
    confirm: Callable[..., int | None],
    err_line: Callable[[str], None],
    audit_fn: Callable[[str, dict], None],
) -> int:
    """Dispatch `enterprise {db, break-glass, audit, policy}` subcommands."""
    sub = args.enterprise_cmd
    if not is_root():
        return output.need_sudo(sudo_command(f"sudo spoolwarden enterprise {sub}"))

    if sub == "db":
        db_cmd = args.db_cmd
        if db_cmd == "status":
            return _cmd_db_status(err_line=err_line)
        if db_cmd == "start":
            return _cmd_db_start(err_line=err_line, audit_fn=audit_fn)
        if db_cmd == "migrate":
            return _cmd_db_migrate(args, err_line=err_line, audit_fn=audit_fn)
        if db_cmd == "maintain":
            return _cmd_db_maintain(args, err_line=err_line)
        if db_cmd == "restore":
            from .store.restore import leftovers

            with leftovers.keeping(getattr(args, "dump", None)):     # no cleaning on the way removes what was given
                return _cmd_db_restore(args, confirm=confirm, err_line=err_line)
        if db_cmd == "drill":
            return _cmd_db_drill(args, err_line=err_line)
        if db_cmd == "upgrade":
            return _cmd_db_upgrade(args, confirm=confirm, err_line=err_line)
        if db_cmd == "rotate-context-key":
            return _cmd_db_rotate_context_key(args, confirm=confirm, err_line=err_line)
        if db_cmd == "dba-script":
            return _cmd_db_dba_script(err_line=err_line)
        return output.USAGE

    if sub == "break-glass":
        if args.break_glass_cmd == "clear":
            return _cmd_break_glass_clear(args, confirm=confirm, err_line=err_line)
        if not recovery_applies():
            err_line("Enterprise is off on this Hub, so there is no login to break glass on; nothing was changed")
            return 1
        if getattr(args, "network_open", False) and not args.break_glass_cmd:
            return _cmd_break_glass_network_open(args, confirm=confirm, err_line=err_line)
        return output.USAGE

    if sub == "audit":
        if args.audit_cmd == "export":
            return _cmd_audit_export(args, err_line=err_line)
        if args.audit_cmd == "verify":
            return _cmd_audit_verify(args, err_line=err_line)
        return output.USAGE

    if sub == "policy":
        if args.policy_cmd == "set":
            return _cmd_policy_set(args, confirm=confirm, err_line=err_line)
        if args.policy_cmd == "repair":
            return _cmd_policy_repair(args, confirm=confirm, err_line=err_line)
        return output.USAGE

    return output.USAGE
