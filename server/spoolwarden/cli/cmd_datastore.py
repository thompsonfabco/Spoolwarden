"""`spoolwarden datastore`: show and verify the database mode, and the boot check (root).

`migrate` converts an installation to PostgreSQL (MIGRATING, then ENTERPRISE_PG). `check-start` only writes what the root rules
give (HOME, LEGACY_SPLIT, RECOVERY_REQUIRED) or restores the mode a dead migration left, and `clear` only removes a
leftover record from an earlier installation. `revalidate` leaves RECOVERY_REQUIRED only for HOME or LEGACY_SPLIT,
when the root rules give that again. `rebind` takes a RECOVERY_REQUIRED record back to ENTERPRISE_PG, after a
confirmation; `migrate --resume` does so too for a `migration_interrupted` record when the cutover row exists.
"""
from __future__ import annotations

import contextlib
import os
import signal

from .. import datastore_mode, datastore_status, demo, output
from .common import _err_line
from .registry import ArgSpec, CommandSpec

NAMED = 3  # how many save records of one reason the question names


def _require_root() -> bool:
    from . import context
    return context._require_root()


def _handle_show(args, **_kw) -> int:
    state = datastore_status.told()     # as /api/ready: a seal beside a file mode's stores is told
    status = datastore_status.view(ready=datastore_status.ask_hub)
    lines = datastore_mode.show_lines(state)
    if status["reason"] == datastore_status.STOPPED:    # the mode's own "wait" is untrue of a run that has stopped
        lines = [line for line in lines if not line.startswith("fix: ")]
    print("\n".join(lines + datastore_status.detail_lines(status)))
    return 0 if state.ok and not status["reason"] and not status.get("busy") else 1


def _handle_verify(args, **_kw) -> int:
    demo.stop()  # the record and the host's settings are never the demo's
    if not _require_root():
        return output.NEEDS_SUDO
    ok, lines = datastore_mode.verify()
    print("\n".join(lines))
    return 0 if ok else 1


def _handle_check_start(args, **_kw) -> int:
    """The oneshot's command: always exits 0, so the boot is never blocked. With the demo on it
    writes nothing: the demo does not change the installation's mode."""
    if demo.is_on():
        print("datastore check-start: the demo is on; the installation's mode was not checked or written", flush=True)
        return 0
    if not _require_root():
        return 0
    _follow_server_ca()    # a boot between an update's program install and its record step
    _status, line = datastore_mode.check_start()
    print(f"datastore check-start: {line}", flush=True)
    return 0


def _refusal_error(exc: datastore_mode.DatastoreRefused, prefix: str = "") -> None:
    """Keep local paths in the diagnostic detail out of the terminal and JSON error."""
    fields = datastore_status.refusal_fields(exc)
    output.error(f"{prefix}{fields['message']} ({fields['reason']})", fields["action"])


def _follow_server_ca() -> None:
    """Make the copy of a remote server's CA before anything here connects: an update has none yet, and a changed CA
    must be taken over where apply cannot run first (rebind). A failure is said here; apply refuses on it."""
    if os.name == "nt":     # the Windows Hub has no database server settings
        return
    try:
        from ..enterprise.store import cluster, server_ca
        cfg = cluster.read_database_config()
        if cfg is not None and cfg.get("mode") == "remote":
            server_ca.sync(str(cfg.get("sslrootcert") or ""))
    except (RuntimeError, OSError, ImportError) as e:
        _err_line(f"warning: {e}")


def establish_first(what: str) -> int:
    """The shared root record function, run first by a root entry (install.sh, `update-migrate run`, the
    restore entry): 0 when the record is in place; 1 after printing the refusal with its reason and action."""
    try:
        _follow_server_ca()
        out = datastore_mode.establish()
    except datastore_mode.DatastoreRefused as e:
        _refusal_error(e, f"{what} was refused: ")
        return 1
    except datastore_mode.RecordWriteError as e:
        _err_line(f"{what} was refused: the database mode record was not written: {e}")
        return 1
    if out.written:
        print(f"Database mode: {out.message}", flush=True)
    return 0


def _handle_establish(args, **_kw) -> int:
    """install.sh's first step after the program install: the record, before any guarded write."""
    demo.stop()  # the record is the host's, never the demo's
    if not _require_root():
        return output.NEEDS_SUDO
    return establish_first("the install")


def _handle_revalidate(args, **_kw) -> int:
    """Leave RECOVERY_REQUIRED once the facts allow it."""
    demo.stop()  # the record is the host's, never the demo's
    if not _require_root():
        return output.NEEDS_SUDO
    try:
        out = datastore_mode.revalidate()
    except datastore_mode.DatastoreRefused as e:
        _refusal_error(e)
        return 1
    except datastore_mode.RecordWriteError as e:
        _err_line(f"the record was not written: {e}")
        return 1
    print(f"Database mode: {out.message}")
    return 0


def _handle_rebind(args, **_kw) -> int:
    """Bind the record to its PostgreSQL database again, once the owner confirms what was found."""
    demo.stop()  # the record is the host's, never the demo's
    if not _require_root():
        return output.NEEDS_SUDO
    from ..enterprise.store import datastore_rebind
    from . import context

    _follow_server_ca()    # features apply is refused while the record needs this rebind
    if getattr(args, "archive", None):      # the older form has no archive
        return _rebind_archive(args)
    if getattr(args, "disaster", False) or getattr(args, "password_file", None):
        _err_line("--disaster and --password-file go with --archive")
        return 2
    try:
        seen = datastore_rebind.inspect(args.database or "")
        print(f"Server: {seen.server}, port {seen.port}")
        print(f"Database: {seen.database_name}" + (f" (the record names {seen.record.database_name})"
                                                   if seen.database_name != seen.record.database_name else ""))
        print(f"Epoch: {seen.epoch} in the database, {seen.record.epoch} in the record; the new one is above both.")
        if seen.epoch < seen.record.epoch:
            print("This copy is older than the one last used: what was written after it is not in it.")
        stop = context._confirm("Bind this installation to this database?", "Re-binding the database", yes=args.yes)
        if stop is not None:
            return stop
        with datastore_mode.transition_lock():
            record = datastore_rebind.rebind(seen)
    except datastore_mode.DatastoreRefused as e:
        _refusal_error(e)
        return 1
    except datastore_mode.RecordWriteError as e:
        _err_line(f"the record was not written: {e}")
        return 1
    except Exception as e:  # noqa: BLE001 - a database that does not answer, or settings that cannot be written
        _err_line(f"the database was not re-bound: {type(e).__name__}: {e}")
        return 1
    print(f"Database mode: {record.mode} written (epoch {record.epoch}). Run `sudo spoolwarden modules apply`.")
    return 0


def _remote_step(step, failed) -> int:
    """`step` (of enterprise.store.remote_restore), its refusals told to the owner; `failed()` says, after any other
    error, what was not done."""
    from ..enterprise.store.restore.journal import Refused

    try:
        return step()
    except Refused as e:
        _err_line(e.message)
    except datastore_mode.DatastoreRefused as e:
        _refusal_error(e)
    except Exception as e:  # noqa: BLE001 - a refusal of the restore's steps, or a database that does not answer
        _err_line(f"{failed()}: {type(e).__name__}: {e}")
    return 1


def _rebind_failed(database: str) -> str:
    """What a failed `rebind --archive` says first: which database the Hub is bound to now."""
    from ..enterprise.store import conninfo, remote_restore

    record = datastore_mode.read_mode().record
    bound = record.database_name if record else ""
    with contextlib.suppress(Exception):      # settings that cannot be read leave what the record says
        if remote_restore.bound_by_a_run(database):
            return f"the Hub uses {database} now, but the command did not finish: run it again"
        if bound != database and conninfo.load_config().dbname == database:
            return f"database.xml names {database} now but the record still names {bound}: run the same command again"
    if record and bound == database:      # the name does not tell the two servers apart
        return (f"the database was not re-bound, the Hub is still bound to {bound} of the PostgreSQL server with "
                f"cluster identifier {record.system_identifier}")
    return f"the database was not re-bound, the Hub still uses {bound}"


def _rebind_archive(args) -> int:
    """`datastore rebind --database NAME --archive FILE`: bind a database a backup was loaded into."""
    from ..enterprise.store import remote_restore
    from . import context

    if not args.database:
        _err_line("--archive needs --database, the database the backup was loaded into")
        return 2

    def confirm(found) -> int | None:
        print(f"Database: {found.database} holds what the backup records (the record names {found.bound}).")
        print("Accounts and devices: as the backup had them." if found.disaster else
              "Accounts and devices: no wider than the bound database has them now.")
        if found.disaster:
            from ..enterprise.store.restore.command import DISASTER_KEYS_LINE
            print(DISASTER_KEYS_LINE)
        return context._confirm("Bind this installation to the restored database? Type bind to go on:",
                                "Re-binding the database", yes=args.yes, word="bind")

    def step() -> int:
        code, lines, record = remote_restore.rebind(
            args.database, args.archive, confirm, disaster=args.disaster, yes=args.yes,
            password_file=args.password_file)
        for line in lines:
            print(line)
        if record is not None:
            print(f"Database mode: {record.mode} written (epoch {record.epoch}). Run `sudo spoolwarden modules apply`.")
        return code

    return _remote_step(step, lambda: _rebind_failed(args.database))


def _handle_migrate_schema(args, **_kw) -> int:
    """Prepare an empty database for the data of a backup, and write out what is loaded into it."""
    demo.stop()  # the record is the host's, never the demo's
    if not _require_root():
        return output.NEEDS_SUDO
    from ..enterprise.store import remote_restore

    _follow_server_ca()

    def step() -> int:
        remote_restore.prepare(args.database, args.archive, args.out, to_version=args.to,
                               password_file=args.password_file)
        print(f"Database {args.database} is ready for the data. Copy the folder {args.out} to the database server, and "
              "have a PostgreSQL superuser run in it:")
        print(f"  {remote_restore.pg_restore_command(args.database)}")
        print(f"Then run `sudo spoolwarden datastore rebind --database {args.database} --archive {args.archive}`. The "
              "folder holds the database unencrypted: remove every copy after the load.")
        return 0

    return _remote_step(step, lambda: "the database was not prepared")


def _handle_clear(args, **_kw) -> int:
    demo.stop()  # the record is the host's, never the demo's
    if not _require_root():
        return output.NEEDS_SUDO
    state = datastore_mode.read_mode()
    if not datastore_mode.is_leftover_record(state.record):    # the same test as the apply's refusal
        _err_line(f"nothing to clear: the record says {state.mode}{' (' + state.reason + ')' if state.reason else ''}")
        return 1
    from . import context
    stop = context._confirm(f"Remove the database mode record ({state.mode}, generation {state.record.generation}) "
                            "left by an earlier installation?", "Removing the record", yes=args.yes)
    if stop is not None:
        return stop
    try:
        datastore_mode.clear_leftover()
    except datastore_mode.DatastoreRefused as e:
        _refusal_error(e)
        return 1
    except OSError as e:
        _err_line(f"the record was not removed: {e}")
        return 1
    print("The record was removed; `sudo spoolwarden modules apply` writes a new one.")
    return 0


def _handle_discard_rename(args, **_kw) -> int:
    demo.stop()  # the stores and the backup are the host's, never the demo's
    from .. import rename_discard
    from . import context

    if not _require_root():
        return output.NEEDS_SUDO
    found = rename_discard.unfinished()
    if not found:
        print("No rename is unfinished.")
        return 0
    for item in found:
        print(f"Unfinished: {item.text}.")
        for line in (*item.left, *item.moved):
            print(f"  {line}")
    stop = context._confirm("Discard what is listed? The spools stay where they are and it cannot be resumed.",
                            "Discarding the rename", yes=args.yes)
    if stop is not None:
        return stop
    for item in found:
        try:
            _, copy = rename_discard.discard(item.kind, item.token)
        except datastore_mode.DatastoreRefused as e:
            _refusal_error(e)
            return 1
        except Exception as e:  # noqa: BLE001 - the plan stays; say why
            _err_line(f"the {item.text} was not discarded: {e}")
            return 1
        print(f"Discarded the {item.text}." + ("" if copy is None else f" The unreadable file is kept as {copy}."))
    return 0


def _handle_discard_damaged(args, **_kw) -> int:
    """D519: list every damaged record of the five compared stores, ask, then remove them file by file, each after a
    copy of the whole file. A file this command does not change is named with what to do instead."""
    demo.stop()  # the stores and the backup are the host's, never the demo's
    from ..enterprise.store import damaged_discard as dd
    from . import context

    if not _require_root():
        return output.NEEDS_SUDO
    try:
        plans = dd.survey()
    except datastore_mode.DatastoreRefused as e:
        _refusal_error(e)
        return 1
    except dd.Refused as e:
        _err_line(f"nothing was removed: {e}")
        return 1
    if not plans:
        print("No damaged record was found.")
        return 0
    for plan in plans:
        print(f"{plan.shown_path}:")
        for line in (*(r.line for r in plan.records), *plan.blocked):
            print(f"  {dd._safe(line)}")
        if plan.blocked or plan.fix:
            print(f"  Not changed: {plan.advice}.")
    todo = [p for p in plans if p.records and not p.blocked]
    if not todo:
        return 1
    count = sum(len(p.records) for p in todo)
    stop = context._confirm(f"Remove these {count} damaged records from {len(todo)} files? A copy of each whole file "
                            "is kept first; the sound records stay as they are.", "Removing the damaged records",
                            yes=args.yes)
    if stop is not None:
        return stop
    status = 0 if len(todo) == len(plans) else 1
    for plan in todo:
        try:
            kept = dd.discard(plan)
        except datastore_mode.DatastoreRefused as e:
            _refusal_error(e)
            return 1
        except Exception as e:  # noqa: BLE001 - this file is as the text says; go on with the next
            _err_line(dd._clean(f"{plan.path}: {e}".replace(str(plan.path), plan.shown_path)))
            status = 1
            continue
        print(f"Removed {len(plan.records)} damaged records from {plan.shown_path}. The whole file as it was is kept in "
              f"{kept}; when you no longer need it: sudo rm -rf -- {kept}")
    return status


def _handle_prepare_backup(args, **_kw) -> int:
    demo.stop()  # the stores and the backup are the host's, never the demo's
    from ..enterprise.store import conversion_preflight

    if not _require_root():
        return output.NEEDS_SUDO
    try:
        made = conversion_preflight.prepare_backup()
    except Exception as e:  # noqa: BLE001 - the backup's own words say what is missing
        _err_line(f"no backup was made: {e}")
        return 1
    print(f"Backup with the database: {made}")
    print("While Enterprise is off it can be restored only after Enterprise is set up again.")
    return 0


def _migrate_stopped(why: str, *, resume: bool = True) -> int:
    """Say why a conversion command ended, and what brings the Hub back: the run's two commands while there is one."""
    from ..enterprise.store import conversion_recovery
    from ..enterprise.store.conversion_freeze import load_run, run_file

    _err_line(why)
    if datastore_status.is_running():     # another command's run: neither --resume nor --abandon is for this one
        _err_line("Another command is carrying the move to PostgreSQL on: wait for it to end, then look at "
                  "`sudo spoolwarden datastore show`.")
        return 1
    record = datastore_mode.read_mode()
    committed = record.mode == datastore_mode.ENTERPRISE_PG
    if not committed and os.path.lexists(run_file()):
        try:        # the commit may have succeeded and the record not: the database has the last word
            committed = load_run().phase == "activate" and conversion_recovery._cutover(None) != datastore_mode.DB_NO_ROW
        except Exception:  # noqa: BLE001 - this only chooses the advice
            pass
    if os.path.lexists(run_file()) and committed:
        _err_line("The conversion is activated, or may be: `sudo spoolwarden datastore migrate --resume` finishes it.")
    elif os.path.lexists(run_file()) and resume:
        _err_line("The conversion is unfinished: `sudo spoolwarden datastore migrate --resume` goes on, "
                  "`sudo spoolwarden datastore migrate --abandon` returns the Hub to how it was.")
    elif not os.path.lexists(run_file()):
        _err_line("The Hub is as it was.")
    return 1


def _left_out(lines) -> list[str]:
    """The question's list of what is left out: many saves left out for one reason are one line."""
    saves: dict[str, list[str]] = {}    # reason -> the names of the save files
    shown = []
    for line in lines:
        place, _, reason = line.partition(": ")
        if place.startswith("I30 "):
            saves.setdefault(reason, []).append(place[4:])
        else:
            shown.append(line)
    for reason, names in saves.items():
        if len(names) <= NAMED:
            shown += [f"I30 {name}: {reason}" for name in names]
        else:
            shown.append(f"I30 {len(names)} save records, such as {', '.join(names[:NAMED])}: {reason}")
    return shown


def _handle_migrate(args, **_kw) -> int:
    from ..enterprise.store import trail_word

    return trail_word.during(getattr(args, "trail_word", None), lambda: _migrate(args))


def _migrate(args, **_kw) -> int:
    demo.stop()  # first: the store's imports load psycopg, which starts processes to find libpq
    from .. import config, enterprise_removal, modules
    from ..enterprise.store import activation_archive, conversion_recovery
    from ..enterprise.store.conversion_freeze import FreezeRefused, Interrupted
    from ..enterprise.store.conversion_import import ImportStopped
    from ..import_adapters.core import SourceChanged
    from . import context

    if not _require_root():
        return output.NEEDS_SUDO
    if args.abandon:
        stop = context._confirm("Abandon the unfinished conversion? Imported rows are removed and the Hub goes back to "
                                "how it was.", "Abandoning the conversion", yes=args.yes)
        if stop is not None:
            return stop
    if sum(map(bool, (args.resume, args.abandon, args.resolve))) > 1 or bool(args.resolve) != bool(args.keep):
        _err_line("use one of --resume, --abandon or --resolve <report> --keep existing|source")
        return 2
    if not args.abandon and not args.resolve:
        from ..enterprise import secrets_store
        try:
            secrets_store.check_may_make_key()      # before anything stops or changes (D778)
        except (secrets_store.SecretsError, OSError) as e:
            _err_line(f"{e}. Nothing was changed.")
            if args.resume:
                _err_line("While the move is unfinished those commands refuse: first run sudo spoolwarden datastore "
                          "migrate --abandon, then one of them, then sudo spoolwarden datastore migrate again.")
            return 1
    unsettled = enterprise_removal.settle()    # first: nothing is converted over an unfinished Enterprise removal
    if unsettled:
        _err_line(unsettled)
        return 1
    unanswered: list[int] = []      # the exit status when "Go on without them?" was not answered with yes
    try:
        if args.resolve:
            chosen = conversion_recovery.resolve(args.resolve, args.keep, args.row)
            for table, key in chosen:
                print(f"  keep {args.keep}: {table} {key}")
            print(f"Recorded {len(chosen)} choices. `sudo spoolwarden datastore migrate --resume` checks again.")
            return 0
        if args.abandon:
            for line in conversion_recovery.abandon():
                print(line)
            return 0
        declined: list[int] = []        # the exit status when the question was not answered with yes

        def confirm(lines) -> bool:
            print(f"These {len(lines)} records will be left out, and you were not asked about them yet:")
            for line in _left_out(lines):
                print(f"  {line}")
            stop = context._confirm("Go on without them?", "Converting", yes=args.yes)
            if stop is not None:
                unanswered.append(stop)
            return stop is None

        def accept(report) -> bool:
            print("These units stop until the conversion ends: " + ", ".join(report.writers))
            if report.listed:
                print(f"These {len(report.listed)} records will be left out:")
                for line in _left_out(report.listed):
                    print(f"  {line}")
            for line in report.notes:
                print(f"Note: {line}")
            print("Once the work is checked the database is activated. That cannot be undone; the old files are moved "
                  "into a root-only archive.")
            stop = context._confirm("Stop the Hub and convert it to PostgreSQL?", "Converting", yes=args.yes)
            if stop is not None:
                declined.append(stop)
            return stop is None

        try:
            done = (conversion_recovery.resume(confirm=confirm, activate=activation_archive.activate) if args.resume
                    else conversion_recovery.start(accept=accept, confirm=confirm, activate=activation_archive.activate))
        except FreezeRefused:
            if declined:
                return declined[0]
            raise
        for r in done.refused:
            print(f"Left out: {r.code} {r.place}: {r.reason}")
        if done.pruned:
            print(f"Removed by retention, so not imported: {len(done.pruned)} events, ids {min(done.pruned)} to "
                  f"{max(done.pruned)}.")
        for line in done.holes:
            print(f"Recorded in the event trail: {line}.")
        print(f"Activated: the Hub is on PostgreSQL; {len(done.refused)} entries were left out. Starting it.")
        # With Enterprise switched off no unit has the database's settings (drop-ins, credentials, the cluster's
        # start). The apply writes them, whatever the saved switch says, and finishes the move itself
        if "enterprise" not in modules.enabled(config.load()) and context._run_apply(pairing=False):
            return _migrate_stopped("the Hub could not be set up on its database")
        for line in activation_archive.finish():
            print(line)
    except datastore_mode.DatastoreRefused as e:
        _refusal_error(e)
        return _migrate_stopped("The database mode did not allow it.")
    except FreezeRefused as e:
        stopped = _migrate_stopped(e.message, resume=e.code not in ("dropping", "not_checked")
                                   and not getattr(e, "says_next", False))   # rows are gone
        return unanswered[0] if unanswered else stopped
    except SourceChanged:
        return _migrate_stopped("a source changed during the import")
    except ImportStopped as e:
        return _migrate_stopped(f"the import stopped: {e}")
    except (Interrupted, KeyboardInterrupt) as e:
        return _migrate_stopped(f"stopped by {e or 'SIGINT'}")
    except Exception as e:  # noqa: BLE001 - a full disk or a restarting database: the owner needs the way out
        return _migrate_stopped(f"the conversion failed: {type(e).__name__}: {e}")
    return 0


def _export_backup(folder):
    """A verified encrypted backup with the database, in `folder`."""
    from .. import backup_io as bio
    from ..backup import archive, policy, verifier

    made = archive.create(folder, database=True, actor="cli")
    with bio.scratch_dir(folder, ".verify-") as scratch:
        plain = scratch / "plain.zip"
        bio.decrypt_file(made, plain, policy.read_password())
        verifier.verify(plain, with_host_files=True)
    return made


def _came_up(unit: str) -> bool:
    """Whether `unit` runs again; a service manager that does not answer in time counts as no, so the unit is named."""
    import subprocess

    from ..enterprise.store import conversion_freeze

    try:
        return conversion_freeze._is_active(unit)
    except subprocess.TimeoutExpired:
        return False


def _handle_export_legacy(args, **_kw) -> int:
    """Write a converted Hub's data out as local files, or check such a folder; the mode and the data stay."""
    demo.stop()  # first: the export is of the host's data, never the demo's
    if not _require_root():
        return output.NEEDS_SUDO
    from pathlib import Path

    from ..backup import policy
    from ..enterprise.store import admin_ops, conversion_freeze, reverse_export
    from ..import_adapters import core

    state = datastore_mode.read_mode()
    cutover = state.record.cutover_id if state.record is not None else ""
    folder = Path(os.path.abspath(args.DIR))
    try:
        if args.check:
            connection = None
            if state.mode == datastore_mode.ENTERPRISE_PG and state.ok:
                try:
                    connection = admin_ops.open_owner_connection()
                    connection.autocommit = True
                except Exception:  # noqa: BLE001 - the folder is checked without the database too
                    connection = None
            try:
                report = reverse_export.check(folder, cutover_id=cutover or None, connection=connection)
            finally:
                if connection is not None:
                    connection.close()
            print(f"The export is as its report says: {len(report['files'])} files, written {report['written_at']} "
                  f"({report['age_seconds'] // 3600} hours ago).")
            changed = report.get("written_since")
            if changed is None:
                print("Whether the database was written since could not be checked: it was not reached.")
            elif changed:
                print("The database was written since. Changed tables: " + ", ".join(changed))
            else:
                print("The database is as the export has it.")
            return 0
        if state.mode != datastore_mode.ENTERPRISE_PG or not state.ok:
            _err_line("only a Hub on PostgreSQL has data to export; see `sudo spoolwarden datastore verify`")
            return 1
        reverse_export.target(folder)
        if policy.read_password() is None:      # said before the Hub is stopped, not after
            _err_line("set a backup password first: the export starts with an encrypted backup")
            return 1
        print(f"Passwords, keys and tokens are written in clear files into {folder}, which only root can read. "
              "The Hub's database mode and data are not changed; the Hub stops until the export ends.")
        down: list = []     # units that ran before and did not start again
        with datastore_mode.transition_lock():
            busy = [unit for unit in conversion_freeze._JOBS if conversion_freeze._is_active(unit)]
            if busy:
                raise reverse_export.ExportRefused("a job is running, try again when it has ended: " + ", ".join(busy))
            units = datastore_mode.freeze_units()
            active = [unit for unit in units if conversion_freeze._is_active(unit)]
            # a lost terminal or a kill ends the export, never the Hub's start after it
            with conversion_freeze._handled(conversion_freeze._interrupt):
                try:
                    still = datastore_mode.stop_units(units, conversion_freeze._systemctl, conversion_freeze._is_active)
                    if still:
                        raise reverse_export.ExportRefused("still running after the stop: " + ", ".join(still))
                    connection = admin_ops.open_owner_connection()
                    try:
                        connection.autocommit = True
                        report = reverse_export.export(
                            folder, connection, core.Source.installed(), backup=_export_backup,
                            private=datastore_mode.record_path().parent / reverse_export.SIGNING_KEY,
                            public=reverse_export.public_path())
                    finally:
                        connection.close()
                finally:
                    with conversion_freeze._handled(signal.SIG_IGN):
                        for unit in active:
                            conversion_freeze._systemctl(["systemctl", "start", unit])
                        down = [unit for unit in active if not _came_up(unit)]
                        if down:
                            _err_line("these units did not start again, start them by hand: " + ", ".join(down))
    except datastore_mode.DatastoreRefused as e:
        _refusal_error(e)
        return 1
    except reverse_export.ExportRefused as e:
        _err_line(str(e))
        return 1
    except conversion_freeze.Interrupted as e:
        state_of = ("the folder says unfinished: remove it, then run this again"
                    if os.path.lexists(Path(folder) / reverse_export.MARKER) else "nothing was written: run this again")
        _err_line(f"the export was stopped by {e}; {state_of}")
        return 1
    except Exception as e:  # noqa: BLE001 - a full disk or a stopped database: say what, the folder says unfinished
        _err_line(f"the export failed: {type(e).__name__}: {e}")
        return 1
    print(f"Exported {len(report['files'])} files to {folder}. Check them at any time with "
          "`sudo spoolwarden datastore export-legacy --check` and the folder.")
    for note in report["notes"]:
        print(note)
    return 1 if down else 0


COMMANDS: tuple[CommandSpec, ...] = (  # the `datastore` commands this module registers
    CommandSpec(path=("datastore",), help="the database mode: which store is the authority (root)"),
    CommandSpec(path=("datastore", "show"), help="the database mode the record states", handler=_handle_show),
    CommandSpec(path=("datastore", "verify"), help="check the record and whether the root rules agree with it",
                requires_root=True, handler=_handle_verify),
    CommandSpec(path=("datastore", "check-start"), help="the boot check: write a missing record, end a dead migration",
                requires_root=True, handler=_handle_check_start),
    CommandSpec(path=("datastore", "establish"),
                help="write the database mode record when it is missing (install.sh runs it first)",
                requires_root=True, handler=_handle_establish),
    CommandSpec(path=("datastore", "revalidate"),
                help="read the facts again and leave RECOVERY_REQUIRED when they give HOME or LEGACY_SPLIT",
                requires_root=True, handler=_handle_revalidate),
    CommandSpec(path=("datastore", "rebind"), help="bind the record to its PostgreSQL database again (asks)",
                args=(ArgSpec(("--database",), {"metavar": "NAME", "help": "the database: after a change of name, or with --archive"}),
                      ArgSpec(("--archive",), {"metavar": "FILE", "help": "the backup that was loaded into NAME"}),
                      ArgSpec(("--password-file",), {"help": "read the backup password from this file"}),
                      ArgSpec(("--disaster",), {"action": "store_true",
                                                "help": "the accounts stay as the backup had them"}),
                      ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question"})),
                requires_root=True, handler=_handle_rebind),
    CommandSpec(path=("datastore", "migrate-schema"),
                help="bring an empty database to a backup's schema, for a restore on another server",
                args=(ArgSpec(("--database",), {"metavar": "NAME", "required": True, "help": "the empty database"}),
                      ArgSpec(("--archive",), {"metavar": "FILE", "required": True, "help": "the backup to restore"}),
                      ArgSpec(("--out",), {"metavar": "DIR", "required": True,
                                           "help": "a new folder for what is loaded"}),
                      ArgSpec(("--to",), {"type": int, "metavar": "VERSION",
                                          "help": "the schema version, checked against the backup's"}),
                      ArgSpec(("--password-file",), {"help": "read the backup password from this file"})),
                requires_root=True, handler=_handle_migrate_schema),
    CommandSpec(path=("datastore", "clear"), help="remove a record left by an earlier installation (asks)",
                args=(ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question"}),),
                requires_root=True, handler=_handle_clear),
    CommandSpec(path=("datastore", "discard-rename"), help="give up an unfinished location or printer rename (asks)",
                args=(ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question"}),),
                requires_root=True, handler=_handle_discard_rename),
    CommandSpec(path=("datastore", "discard-damaged"),
                help="remove the damaged records that stop a conversion, after a copy of each file (asks)",
                args=(ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question"}),),
                requires_root=True, handler=_handle_discard_damaged),
    CommandSpec(path=("datastore", "prepare-backup"), help="an encrypted backup with the database, for a conversion",
                requires_root=True, handler=_handle_prepare_backup),
    CommandSpec(path=("datastore", "migrate"), help="convert to PostgreSQL, or resume or abandon a conversion",
                args=(ArgSpec(("--trail-word",), {"metavar": "CODE", "help": "go on past the unexplained breaks in the event trail listed with this code"}),
                      ArgSpec(("--resume",), {"action": "store_true", "help": "go on with the unfinished run"}),
                      ArgSpec(("--abandon",), {"action": "store_true", "help": "give it up and go back (asks)"}),
                      ArgSpec(("--resolve",), {"metavar": "REPORT", "help": "choose for the collisions of a report"}),
                      ArgSpec(("--keep",), {"choices": ("existing", "source"), "help": "what --resolve keeps"}),
                      ArgSpec(("--row",), {"type": int, "action": "append",
                                           "help": "only this numbered finding (repeatable)"}),
                      ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question"})),
                requires_root=True, handler=_handle_migrate),
    CommandSpec(path=("datastore", "export-legacy"), help="write a PostgreSQL Hub's data out as local files (root)",
                args=(ArgSpec(("DIR",), {"help": "a new or empty folder that is root's alone"}),
                      ArgSpec(("--check",), {"action": "store_true",
                                             "help": "only check an export against its signed report"})),
                requires_root=True, handler=_handle_export_legacy),
)
