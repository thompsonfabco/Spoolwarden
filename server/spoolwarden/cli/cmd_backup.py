"""Backup and restore CLI commands."""
from __future__ import annotations

import os
import time
from pathlib import Path

from .. import config, firstrun, history_cli, hostlayout, output, steps
from . import context
from .common import _err_line, _iso
from .registry import ArgSpec, CommandSpec

_BACKUP_KIND = {"made": "made here", "pre-restore": "before a restore", "daily": "nightly"}    # backup kind to the word the list shows


def _backup_keep(days: int | None) -> int:
    from .. import helper
    from ..helper import ops_backup

    try:
        r = ops_backup._backup_keep({"days": days})
    except helper.Refused as e:
        output.error(str(e).rstrip(".") + ".")
        return output.USAGE
    context._hub_audit(f"backups kept for {r['days']} days")
    output.emit({"ok": True, "days": r["days"]})
    output.result(f"Backups are kept for {r['days']} days.")
    return 0


def _backup_list() -> int:
    from .. import backup

    rows = backup.listing()
    keep = backup.keep_days(config.load())
    output.emit(
        {
            "backups": [
                {"name": e.name, "download": e.download, "size": e.size, "kind": e.kind, "at": _iso(e.at)}
                for e in rows
            ],
            "keep_days": keep,
            "folder": str(backup.backups_dir()),
        }
    )
    if not rows:
        output.out(f"No backups in {backup.backups_dir()} yet.")
        output.out("Back up now: sudo spoolwarden backup create")
        return 0
    output.out(f"Nightly backups are kept {keep} days.")
    output.out()
    output.out_lines(
        output.table(
            ["Made", "Kind", "Size", "Name"],
            [
                [
                    time.strftime("%Y-%m-%d %H:%M", time.localtime(e.at)),
                    _BACKUP_KIND.get(e.kind, e.kind),
                    f"{e.size // 1024:,} KiB",
                    e.name,
                ]
                for e in rows
            ],
            long=3,
            right=(2,),
            whole=True,
        )
    )
    output.out()
    output.out(f"Folder: {backup.backups_dir()}")
    return 0


def _backup_create(out: str | None) -> int:
    from .. import backup

    try:
        with output.wait("Backing up…", programs=True):
            path = backup.create(Path(out) if out else None, step=steps.Steps(3).next)
    except (OSError, backup.BackupError) as e:
        _err_line(f"the backup was not written: {e}")
        return 1
    output.emit({"ok": True, "path": str(path)})
    output.result(f"Backup written: {path}")
    if path.name.endswith(".enc"):
        output.note("the backup is encrypted with your backup password: keep the password safe to restore it.")
    else:
        output.note("the zip is not encrypted and holds the setup secrets: store it somewhere safe.")
    return 0


def cmd_backup(
    action: str,
    out: str | None,
    days: int | None = None,
    *,
    remove: bool = False,
    show: bool = False,
    yes: bool = False,
) -> int:
    """``backup create``, ``list``, ``keep <days>`` and ``password``."""
    if not context._is_root():
        return output.need_sudo(
            context._sudo_command(f"sudo spoolwarden backup {action}" + (f" {days}" if days else ""))
        )
    if action == "password":
        return history_cli.run_backup_password(remove=remove, show=show, yes=yes)
    if action == "keep":
        return _backup_keep(days)
    if action == "list":
        return _backup_list()
    return _backup_create(out)


def _restore_out(text: str) -> None:
    """Format ``backup.restore`` output lines."""
    if text.startswith("error: "):
        output.error(text[len("error: ") :])
    elif text.startswith("Restored."):
        output.out_lines(output.status_row("done", text))
    else:
        output.out(text)


def cmd_restore(
    zip_path: str | None,
    *,
    uploaded: bool = False,
    yes: bool = False,
    password_file: str | None = None,
    with_host_files: bool = False,
    import_old: bool = False,
    check: bool = False,
    resume: bool = False,
    abandon: bool = False,
    without_sealed_secrets: bool = False,
    disaster: bool = False,
    drop_kept: bool = False,
) -> int:
    """Restore the Hub from a backup zip. A backup of a Hub with the old external inventory is imported (D18): with
    --yes it needs --import, so a script never imports by accident."""
    from .. import backup

    if not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden restore <backup.zip>"))
    if disaster and (resume or abandon or check or drop_kept):
        output.error("--disaster applies to a fresh restore only.", "see: spoolwarden restore -h")
        return output.USAGE
    if drop_kept:               # the database a finished restore kept
        from ..enterprise.store.restore import command
        return command.drop_kept(yes=yes, out=_restore_out)
    if resume or abandon:       # an unfinished restore of a Hub on PostgreSQL
        from ..enterprise.store.restore import command
        return (command.resume if resume else command.abandon)(out=_restore_out)
    if check:
        from .. import inventory_migration
        if zip_path is None or not Path(zip_path).is_file():
            _err_line(f"{zip_path}: no such file")
            return 1
        return inventory_migration.check_archive(Path(zip_path), _restore_out)
    if not yes and not output.terminal():
        return output.no_terminal(
            "restoring a backup", context._sudo_command("sudo spoolwarden restore <backup.zip>") + " --yes"
        )
    if uploaded:
        try:
            path = backup.take_upload()
        except (OSError, backup.BackupError) as e:
            _err_line(str(e))
            return 1
    else:
        path = Path(zip_path)  # type: ignore[arg-type]
        if not path.is_file():
            _err_line(f"{zip_path}: no such file")
            return 1
    try:
        return _run_restore(path, backup, yes=yes, password_file=password_file, with_host_files=with_host_files,
                            import_ok=import_old or uploaded or not yes,
                            without_sealed_secrets=without_sealed_secrets, disaster=disaster)
    finally:
        if uploaded:
            path.unlink(missing_ok=True)


def _run_restore(path: Path, backup_mod, *, yes: bool, password_file: str | None, with_host_files: bool,
                 import_ok: bool = True, without_sealed_secrets: bool = False,
                 disaster: bool = False) -> int:
    waiting = output.wait("Restoring…", programs=True)
    held: list[str] = []

    def say(text: str) -> None:
        if output.quiet() and not text.startswith("error: "):
            held.append(text)
        else:
            _restore_out(text)

    def ask(prompt: str) -> str:
        with waiting.paused(), output.shown():
            for text in held:
                _restore_out(text)
            held.clear()
            return input(prompt)

    with waiting:
        kw = {
            "yes": yes,
            "ask": ask,
            "out": say,
            "step": steps.Steps(backup_mod.restore_steps()).next,
            "password_file": Path(password_file) if password_file else None,
            "actor": context._cli_actor(),
        }
        if with_host_files:
            kw["with_host_files"] = True
        if not import_ok:
            kw["import_ok"] = False
        rc = None
        # database.xml: only a Hub set up for PostgreSQL has one, and only there is the database restore looked at
        if without_sealed_secrets or disaster or (os.name != "nt" and (config.paths().etc / "enterprise" / "database.xml").is_file()):
            from ..enterprise.store.restore import command
            rc, opened_with = command.restore(
                path, yes=yes, ask=ask, out=say, password_file=kw["password_file"], with_host_files=with_host_files,
                without_sealed_secrets=without_sealed_secrets, disaster=disaster)
            if opened_with is not None:
                kw["password"] = opened_with        # asked once
        if rc is None:
            rc = backup_mod.restore(path, **kw)
    if rc == 0:
        firstrun.hide_after_restore()
    return rc


def _handle_backup_create(args, **_kw) -> int:
    return cmd_backup("create", args.out)


def _handle_backup_list(_args, **_kw) -> int:
    return cmd_backup("list", None)


def _handle_backup_keep(args, **_kw) -> int:
    return cmd_backup("keep", None, days=args.days)


def _handle_backup_password(args, **_kw) -> int:
    return cmd_backup(
        "password",
        None,
        remove=getattr(args, "remove", False),
        show=getattr(args, "show", False),
        yes=getattr(args, "yes", False),
    )


def _is_root() -> bool:
    return os.name != "nt" and os.geteuid() == 0


def _handle_restore(args, **_kw) -> int:
    unfinished = {name: True for name in ("resume", "abandon", "drop_kept") if getattr(args, name, False)}
    if not (unfinished or getattr(args, "check", False)) and _is_root():
        from .cmd_datastore import establish_first
        if establish_first("the restore") != 0:     # the record first, before anything is swapped
            return 1
    return cmd_restore(
        args.zip,
        uploaded=args.uploaded,
        yes=args.yes,
        password_file=getattr(args, "password_file", None),
        with_host_files=bool(getattr(args, "with_host_files", False)),
        import_old=bool(getattr(args, "import_old", False)),
        check=bool(getattr(args, "check", False)),
        without_sealed_secrets=bool(getattr(args, "without_sealed_secrets", False)),
        disaster=bool(getattr(args, "disaster", False)),
        **unfinished,
    )


def _handle_inventory_migrate(args, **_kw) -> int:
    """The managed migration is gone with the managed Spoolman; the command stays only to say what to run instead."""
    output.error("inventory-migrate no longer exists: this version has only the built-in inventory.",
                 "to bring in an old Spoolman inventory, run: sudo spoolwarden inventory import --from-url URL --yes "
                 "(or --from-file PATH)")
    return output.USAGE


COMMANDS: tuple[CommandSpec, ...] = (  # the `backup` commands this module registers
    CommandSpec(
        path=("inventory-migrate",),
        help="removed: it says what to run instead",
        args=(ArgSpec(("--yes",), {"action": "store_true", "help": "no longer used"}),
              ArgSpec(("--legacy-nfc-reader",), {"action": "append", "default": [], "metavar": "IP",
                      "help": "no longer used"})),
        handler=_handle_inventory_migrate,
    ),
    CommandSpec(path=("backup",), help="a whole-kit backup as one zip: make one, list them (root)"),
    CommandSpec(
        path=("backup", "create"),
        help=f"write a backup zip (default: into {hostlayout.BACKUPS_DIR})",
        args=(ArgSpec(("--out",), {"help": "the folder to write it into"}),),
        requires_root=True,
        handler=_handle_backup_create,
    ),
    CommandSpec(path=("backup", "list"), help=f"the backups in {hostlayout.BACKUPS_DIR}", requires_root=True, handler=_handle_backup_list),
    CommandSpec(
        path=("backup", "keep"),
        help="keep the nightly backups for this many days (1 to 365)",
        args=(ArgSpec(("days",), {"type": int}),),
        requires_root=True,
        handler=_handle_backup_keep,
    ),
    CommandSpec(
        path=("backup", "password"),
        help="set, show, or remove the backup encryption password (root)",
        args=(
            ArgSpec(("--remove",), {"action": "store_true", "help": "remove the backup password"}, group="pw"),
            ArgSpec(("--show",), {"action": "store_true", "help": "print the backup password"}, group="pw"),
            ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"}),
        ),
        requires_root=True,
        handler=_handle_backup_password,
    ),
    CommandSpec(
        path=("restore",),
        help="bring this machine to the state in a backup file (root)",
        args=(
            ArgSpec(("zip",), {"nargs": "?", "help": "the backup file: a zip, or a nightly .tar.gz"}, group="what", group_required=True),
            ArgSpec(("--uploaded",), {"action": "store_true", "help": "the zip the setup page received"}, group="what", group_required=True),
            ArgSpec(("--resume",), {"action": "store_true", "help": "finish an interrupted Enterprise database restore"}, group="what", group_required=True),
            ArgSpec(("--abandon",), {"action": "store_true", "help": "take an interrupted Enterprise database restore back"}, group="what", group_required=True),
            ArgSpec(("--drop-kept",), {"action": "store_true", "help": "remove the database a finished restore kept from before"}, group="what", group_required=True),
            ArgSpec(("--password-file",), {"default": None, "help": "read the backup password from this file"}),
            ArgSpec(
                ("--with-host-files",),
                {
                    "action": "store_true",
                    "help": "also restore this Hub's host-bound files (for moving to a new host)",
                },
            ),
            ArgSpec(("--import",), {"action": "store_true", "dest": "import_old",
                                     "help": "with --yes: allow a backup of a Hub with the old external inventory to be imported"}),
            ArgSpec(("--check",), {"action": "store_true",
                                   "help": "with --import: print what importing the backup would bring, change nothing"}),
            ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "ask nothing, the typed word included (--disaster and --without-sealed-secrets still ask)"}),
            ArgSpec(("--without-sealed-secrets",), {"action": "store_true",
                    "help": "the enterprise master key is lost: restore without the secrets it sealed"}),
            ArgSpec(("--disaster",), {"action": "store_true",
                    "help": "Hub on PostgreSQL: take the backup's accounts, policy, devices, inventory client list and "
                            "phone notification subscriptions as they are, without the never-wider rules (typed "
                            "confirmation)"}),
        ),
        requires_root=True,
        handler=_handle_restore,
    ),
)
