"""Core system CLI commands: status, logs, web, setup-code, update, uninstall."""
from __future__ import annotations

import argparse as _argparse
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .. import address_cli, config, database_ask, getting_started, history_cli, hostlayout, modules, moved_store, output, progress, secret_input
from .. import status as status_rows
from . import cmd_features, context
from .common import GroupMissing, _err_line, _input_ended
from .registry import ArgSpec, CommandSpec


def cmd_status(client_factory, station_pairing: str | None = None, master_key: str | None = None) -> int:
    """Check services, inventory, key, certificate, and hardware."""
    with database_ask.once():
        database_ask.ask()
        return _status(client_factory, station_pairing, master_key)


def _status(client_factory, station_pairing: str | None, master_key: str | None) -> int:
    with output.wait("Checking…", programs=True):
        cfg, database_away = status_rows.checks_settings()
        rows = list(status_rows.rows(cfg=cfg, client_factory=client_factory, station_pairing=station_pairing,
                                     device_names=not output.json_mode() and context._is_root(), master_key=master_key))
    hub = "server" in modules.enabled(cfg)
    # the start steps are read from what the database holds: none are claimed without it
    steps_known = hub and not database_away and not status_rows._restoring()    # nor while a restore replaces it
    backup_done: bool | None = None
    if steps_known and not context._is_root() and not context._no_systemd():
        from .. import setup_page

        try:
            backup_done = bool(setup_page.HelperClient()({"op": "backup_last"}).get("last"))
        except (OSError, setup_page.Refused):
            backup_done = None
    started = getting_started.view(backup_done=backup_done) if steps_known else None
    if not (output.json_mode() or output.quiet()):
        output.out(status_rows.header_line(cfg))
        output.out()
        if started:
            block = address_cli.started_lines(started)
            first = started.get("first_run")
            if block and first:       # an empty inventory: the ways to start, inside the Getting started block (plan 5.1(5))
                block = block + ["  " + o["line"] + ": " + output.fill(o["command"], command=address_cli.COMMAND) for o in first["options"]]
            if block:
                output.out_lines(block + [""])
    extra = {**status_rows.numbers(cfg), "getting_started": started} if output.json_mode() and hub else None
    return 0 if status_rows.print_rows(rows, summary=True, extra=extra) else output.FAILED


def cmd_logs(service: str | None, lines: int = 100) -> int:
    """Print the end of a service's journal."""
    from .. import helper
    from ..helper import ops_system

    if not context._no_systemd() and not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden logs" + (f" {service}" if service else "")))
    units = ops_system.journal_units(config.load())
    if service is None:
        unit = "filament-kit.service" if "filament-kit.service" in units else None
    else:
        word = service.strip().lower()
        hits = [u for u in units if u.lower() in (word, word + ".service")]
        hits = hits or [u for u in units if u.lower().startswith(word)]
        unit = hits[0] if len(hits) == 1 else None
    if unit is None:
        which = (
            f'"{service}" is not one of the services the switched-on features run.'
            if service
            else "the Hub's service does not run here."
        )
        output.error(
            which,
            "name one of: " + (", ".join(u.removesuffix(".service") for u in units) or "none is running here") + ".",
        )
        return output.USAGE
    try:
        r = ops_system._journal({"unit": unit, "lines": lines})
    except helper.Refused as e:
        output.error(str(e).rstrip(".") + ".")
        return output.FAILED
    context._hub_audit(f"log of {r['unit']} read")
    output.emit({"unit": r["unit"], "text": r["text"], "truncated": r["truncated"]})
    shown = r["text"].splitlines()
    if not shown:
        output.out("Nothing logged.")
        return 0
    output.out_lines(shown)
    if r["truncated"] or len(shown) >= lines:
        output.out(f"Only the last {lines} lines are shown.")
        output.out(f"Fix: for more, run journalctl -u {r['unit'].removesuffix('.service')}")
    return 0


def cmd_web_passphrase() -> int:
    """Set the passphrase for the web unit's /login (Claude's connector; the phone web app has no sign-in)."""
    from ..web import auth

    if not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden web passphrase"))
    try:
        first = secret_input.ask(f"New passphrase, at least {auth.MIN_PASSPHRASE} characters: ")
        second = secret_input.ask("New passphrase again: ")
    except EOFError:
        return _input_ended()
    if first != second:
        _err_line("the two passphrases do not match.")
        return 1
    try:
        context.write_passphrase(first)
    except GroupMissing as e:
        _err_line(
            f"{e}; nothing was changed\n"
            f"fix: install the kit first (it creates the {hostlayout.HUB_USER} user and group), "
            f"or: sudo groupadd --system {hostlayout.HUB_GROUP}"
        )
        return 1
    except ValueError as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    output.result("Passphrase saved.")
    return 0


def cmd_web_status() -> int:
    rows = status_rows.hub_web_rows() if output.json_mode() else list(status_rows.web_rows())
    return 0 if status_rows.print_rows(rows) else 1


def cmd_setup_code(new: bool, revoke_trusted: bool = False, yes: bool = False) -> int:
    """Show or regenerate the Hub setup code and manage trusted computers."""
    from .. import enterprise, security_limits, setup_code, trusted

    if not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden setup-code"))
    for asked, question, doing in (
        (new, "Make a new setup code? The old one stops working.", "making a new setup code"),
        (revoke_trusted, "Revoke every trusted computer? Each one needs the setup code again.", "revoking every trusted computer"),
    ):
        if asked:
            stop = context._confirm(question, doing, yes=yes)
            if stop is not None:
                return stop
    if new:
        code = setup_code.generate()
        setup_code.write(code)
    else:
        code = setup_code.ensure()
    cfg = config.load()
    url = setup_code.page_url(cfg)
    asked = security_limits.code_asked(enterprise.auth_enabled(on="enterprise" in modules.enabled(cfg)), cfg)
    if output.json_mode():
        reply = {"ok": True, "address": url, "code": setup_code.shown(code)} if new else {"address": url, "code": {"set": True}}
        if revoke_trusted:
            reply = {"ok": True, **reply, "trusted_revoked": trusted.revoke_all()}
        if not asked:
            reply["code_asked"] = False
        output.emit(reply)
        return 0
    if new or context._tty():
        print(f"Open {url}  (setup code: {setup_code.shown(code)})")
    else:
        output.out(f"Open {url}")
        output.note("the setup code is shown at a terminal only.")
    if not asked and not output.quiet():
        print("The Hub page does not ask for the setup code at present: sudo spoolwarden config set "
              "security.require_code on")
    if new and not output.quiet():
        print("The old setup code no longer works.")
    if revoke_trusted:
        n = trusted.revoke_all()
        if not output.quiet():
            print(f"{n} trusted computer{'' if n == 1 else 's'} revoked. Each needs the setup code again.")
    elif new and not output.quiet():
        n = len(trusted.listing())
        if n:
            output.out(
                f"Trusted computers stay trusted ({n}): revoke them in Devices on the setup page, or with "
                "sudo spoolwarden setup-code --revoke-trusted."
            )
    return 0


def _kept_release() -> tuple[str, Path] | None:
    from .. import release, updates

    store = updates.store()
    cur = updates.current_version()
    others = []
    if store.is_dir():
        for d in store.iterdir():
            try:
                if d.is_dir() and not d.name.startswith(".") and d.name != cur:
                    others.append((release.parse_version(d.name), d.name))
            except (release.ReleaseError, ValueError):
                continue
    for ver in [cur] + [v for _, v in sorted(others, reverse=True)]:
        try:
            return ver, release.verify_dir(store / ver, ver)
        except (release.ReleaseError, OSError):
            continue
    return None


def _installed_removal() -> bytes | None:
    """The removal script install.sh keeps beside the program, only when it is this release's own and undamaged."""
    from .. import updates

    opt = config.paths().opt
    try:
        version, digest = (opt / "uninstall.sh.sha256").read_text(encoding="ascii").split()
        script = (opt / "uninstall.sh").read_bytes()
    except (OSError, ValueError):
        return None
    if version != updates.current_version() or hashlib.sha256(script).hexdigest() != digest:
        return None
    return script


def _confirm_update(cfg: dict, *, rollback: bool, yes: bool) -> int | None:
    from .. import release, updates

    if yes or (not context._no_systemd() and not context._is_root()):
        return None
    if rollback:
        target = updates._read_state().get("previous")
        if not isinstance(target, str) or not updates._kept(target):
            return None
        return context._confirm(
            f"Roll back to {target}? Spoolwarden stops while it installs and starts again by itself. Settings and data stay.",
            "rolling back",
            yes=False,
        )
    try:
        info = updates.check_info(cfg)
    except release.ReleaseError:
        return None
    if not info["newer"]:
        return None
    return context._confirm(
        f"Update to {info['latest']}? Spoolwarden stops while it installs and starts again by itself. "
        "Settings and data stay. The version before is kept, so you can roll back.",
        "updating",
        yes=False,
    )


def _run_removal(cmd: list[str], stdin_file: Path | None) -> tuple[int, str]:
    last = ""
    with output.wait("Removing the kit…", programs=True):
        stdin = open(stdin_file) if stdin_file else subprocess.DEVNULL
        try:
            proc = subprocess.Popen(
                cmd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
            )
        finally:
            if stdin_file:
                stdin.close()
        for line in proc.stdout:
            line = line.rstrip()
            if line.strip():
                last = line.strip()
                output.out_lines(["    " + output.paint(line, "muted", sys.stdout)])
        return proc.wait(), last


def cmd_uninstall(purge: bool, run=None, yes: bool = False, backup: str | None = None,
                  password_file: str | None = None, accept_older: str | None = None,
                  discard: list[str] | None = None) -> int:
    """Remove Spoolwarden from this machine."""
    from .. import release, updates

    proof = [word for name, value in (("--backup", backup), ("--backup-password-file", password_file))
             if value is not None for word in (name, os.path.abspath(value))]   # the script runs elsewhere
    if accept_older is not None:
        proof += ["--accept-older", accept_older]
    for cluster in discard or []:
        proof += ["--discard-database", cluster]
    if proof and not purge:
        output.error("--backup, --backup-password-file, --accept-older and --discard-database belong to --purge.")
        return output.USAGE
    if not context._no_systemd() and not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden uninstall"))
    from .. import datastore_mode
    held = datastore_mode.restore_held_text()     # an older release's removal script would not ask
    if held:
        output.error(held)
        return 1
    script = _installed_removal()                       # this release's own: it knows the proof a purge asks for
    kept = None if script is not None or purge else _kept_release()     # a plain uninstall removes no data
    if script is None and kept is None:
        ver = updates.current_version()
        fix = ("in the folder the installer was unpacked in, run:" if release.unpublished(ver)
               else f"download spoolwarden-{ver}.tar.gz from the releases page, unpack it, then in its folder run:")
        output.error(
            "the removal script of this release is missing or damaged beside the program, so nothing was removed."
            if purge else "no copy of a release is kept, so there is no removal script to run.",
            fix,
            cmd=shlex.join(["sudo", "./uninstall.sh", *(["--purge"] if purge else []), *proof]),
        )
        return 1
    msg = (
        "This also deletes everything Spoolwarden keeps on this machine. Type purge to go on: "
        if purge
        else "Remove Spoolwarden from this machine? Its data stays unless you add --purge."
    )
    doing = "removing Spoolwarden and deleting everything it keeps" if purge else "removing Spoolwarden"
    stop = context._confirm(msg, doing, yes=yes, word="purge" if purge else None)
    if stop is not None:
        return stop
    ver, tarball = kept if kept is not None else (updates.current_version(), None)
    running = updates.current_version()
    if ver != running:
        output.note(f"using the removal script of {ver}, the newest kept release; no copy of {running} is kept.")
    work = Path(tempfile.mkdtemp(prefix="filament-kit-uninstall-"))
    try:
        if script is not None:
            root = work
            (root / "uninstall.sh").write_bytes(script)
        else:
            root = release.extract(tarball, ver, work)
        cmd = ["bash", str(root / "uninstall.sh")] + (["--purge"] if purge else []) + proof
        if run is not None:
            rc, last = run(cmd), ""
        else:
            kept_word = None
            if purge:
                kept_word = work / "purge-answer"
                kept_word.write_text("purge\n")
            rc, last = _run_removal(cmd, kept_word)
    except (release.ReleaseError, OSError) as e:
        _err_line(f"cannot unpack the kept release {ver}: {e}")
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if rc != 0:
        output.out_lines(output.status_row("failed", f"The removal stopped: {last.rstrip('.') or f'exit code {rc}'}."))
        return rc if run is not None else output.FAILED
    output.out("Spoolwarden is removed from this machine.")
    return 0


def _handle_status(args, *, client_factory=None, **_kw) -> int:
    if getattr(args, "history", False):
        return history_cli.run_status_history(context._server_api(), days=args.days)
    return cmd_status(client_factory or context._default_client, station_pairing=args.station_pairing,
                      master_key=args.master_key)


def _schema_older(exc: BaseException) -> bool:
    """The settings were not read because the database's schema is older than this program needs."""
    cause = exc.__cause__
    actual, required = getattr(cause, "actual", None), getattr(cause, "required", None)    # the two schema versions
    return actual is not None and required is not None and actual < required


def _database_behind(cfg: dict) -> bool:
    """Split stores with the Enterprise database older than this program needs: the settings are files and load, so
    nothing else stops `update` here."""
    from .. import datastore_mode
    from ..enterprise.store import migrate

    if "enterprise" not in modules.enabled(cfg):
        return False
    try:
        if datastore_mode.read_mode().mode != datastore_mode.LEGACY_SPLIT:
            return False
        state = migrate.read_schema_state()
    except Exception as exc:    # no answer from the database: `update` goes its usual way, unless the schema says why
        cause = exc if getattr(exc, "actual", None) is not None else exc.__cause__
        actual, required = getattr(cause, "actual", None), getattr(cause, "required", None)
        return actual is not None and required is not None and actual < required
    return state is not None and state[0] < migrate.schema_requirement()[0]


def _finish_update() -> int:
    from .. import updates

    with progress.while_working():
        return updates.finish(lambda: context._run_apply(pairing=False))


def _handle_update(args, **_kw) -> int:
    from .. import release, updates

    by_hand = not (args.check or args.feed or args.rollback or args.scheduled)    # a plain `update`, which can finish one
    try:
        cfg = config.load()
    except moved_store.Unreachable as exc:    # an update cut in the migrations: the schema is older than this program
        if not (by_hand and _schema_older(exc)):
            raise
        return _finish_update()
    if by_hand and (updates.cut_short() or _database_behind(cfg)):    # cut after the migrations, or an old dump
        return _finish_update()
    if args.check:
        if output.json_mode():
            try:
                updates.check_info(cfg)
                output.emit(updates.view(cfg))
            except release.ReleaseError as e:
                output.error(str(e))
                return output.FAILED
            return 0
        return updates.check(cfg)
    if args.feed:
        return updates.feed_now(cfg)
    if not args.scheduled:
        stop = _confirm_update(cfg, rollback=args.rollback, yes=args.yes)
        if stop is not None:
            return stop
    # the timer's unit has a limit of its own, which must not end an update whose backup is long
    with progress.while_working():
        return updates.rollback(cfg) if args.rollback else updates.update(cfg, scheduled=args.scheduled)


COMMANDS: tuple[CommandSpec, ...] = (    # this module's commands, in the order help lists them
    CommandSpec(
        path=("status",),
        help="check services, the built-in inventory, key, certificate",
        args=(
            ArgSpec(("--station-pairing",), {"help": _argparse.SUPPRESS}),
            ArgSpec(("--master-key",), {"help": _argparse.SUPPRESS}),
            ArgSpec(("--history",), {"action": "store_true", "help": "show check changes in the last 7 or 30 days"}),
            ArgSpec(("--days",), {"type": int, "default": 7, "choices": (7, 30), "help": "how many days back for --history (7 or 30)"}),
        ),
        handler=_handle_status,
    ),
    CommandSpec(
        path=("logs",),
        help="the end of a service's log (root)",
        args=(
            ArgSpec(("service",), {"nargs": "?", "help": "a service the switched-on features run (default: the Hub's)"}),
            ArgSpec(("--lines",), {"type": int, "choices": (50, 100, 200), "default": 100, "help": "how many lines (default 100)"}),
        ),
        requires_root=True,
        handler=lambda a, **_kw: cmd_logs(a.service, a.lines),
    ),
    CommandSpec(path=("web",), help="the MCP endpoint and phone web app: passphrase, status"),
    CommandSpec(path=("web", "passphrase"), help="set the sign-in passphrase (root; typed twice, hidden)", requires_root=True, handler=lambda _a, **_kw: cmd_web_passphrase()),
    CommandSpec(path=("web", "status"), help="check the web unit: public URL, passphrase, health, connectors", handler=lambda _a, **_kw: cmd_web_status()),
    CommandSpec(
        path=("setup-code",),
        help="show the setup page's address and its setup code (root); --new replaces the code",
        args=(
            ArgSpec(("--new",), {"action": "store_true", "help": "make a new setup code; the old one stops working"}),
            ArgSpec(("--revoke-trusted",), {"action": "store_true", "help": "forget every trusted computer, so each needs the setup code again"}),
            ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"}),
        ),
        requires_root=True,
        handler=lambda a, **_kw: cmd_setup_code(a.new, a.revoke_trusted, yes=a.yes),
    ),
    CommandSpec(
        path=("update",),
        help="install the latest signed release (root); --check only looks, --rollback goes back to the version before the last update",
        args=(
            ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question before installing"}),
            ArgSpec(("--check",), {"action": "store_true", "help": "say whether a newer release exists; change nothing"}, group="mode"),
            ArgSpec(("--rollback",), {"action": "store_true", "help": "reinstall the version the last update replaced"}, group="mode"),
            ArgSpec(("--feed",), {"action": "store_true", "help": _argparse.SUPPRESS}, group="mode"),
            ArgSpec(("--scheduled",), {"action": "store_true", "help": "the timer's run: only with the updates module on and a check due"}, group="mode"),
        ),
        requires_root=True,
        handler=_handle_update,
    ),
    CommandSpec(
        path=("uninstall",),
        help="remove the kit with the kept release's uninstall.sh (root); --purge also deletes the data",
        args=(
            ArgSpec(("--purge",), {"action": "store_true", "help": "also delete settings, spool data, paired phones, backups"}),
            ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to both questions, the typed word of --purge included"}),
            ArgSpec(("--backup",), {"metavar": "FILE", "help": "with --purge on a Hub on PostgreSQL: an encrypted backup with the database, or an export's export-report.json"}),
            ArgSpec(("--backup-password-file",), {"metavar": "FILE", "help": "the file that holds the backup's password; this command cannot ask for it"}),
            ArgSpec(("--accept-older",), {"metavar": "TIME", "help": "go on with a proof older than the database: the snapshot's time, as the refusal shows it"}),
            ArgSpec(("--discard-database",), {"metavar": "CLUSTER", "action": "append", "help": "where no new backup can be made any more: delete the database of this cluster unchecked (MAJOR/spoolwarden)"}),
        ),
        requires_root=True,
        handler=lambda a, **_kw: cmd_uninstall(a.purge, yes=a.yes, backup=a.backup,
                                               password_file=a.backup_password_file, accept_older=a.accept_older, discard=a.discard_database),
    ),
    *cmd_features.COMMANDS,
)
