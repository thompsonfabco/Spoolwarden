"""Spoolwarden CLI package.

What lives here & how to add a CLI command:
    - ``registry.py``: ``CommandSpec`` and ``ArgSpec`` dataclasses, plus ``build_parser`` / ``dispatch_spec``.
    - ``context.py``: Runtime seams (``_is_root``, ``_server_api``, ``_run_apply``, ``_tty``, etc.).
    - ``common.py``: Shared CLI formatting, prompts, error helpers, and bounded timeouts.
    - ``help_text.py``: Grouped top-level help, command table, and alias documentation.
    - ``cmd_*.py``: Domain command modules, each exposing its handlers and ``COMMANDS``.

    To add a new CLI command:
    1. Implement the handler in the appropriate ``cmd_<domain>.py`` module (functions <= 60 LOC).
    2. Add a ``CommandSpec`` entry to that module's ``COMMANDS`` tuple.
    3. Update ``help_text.py`` if the command appears in the grouped help or command table.
"""
from __future__ import annotations

import argparse
import contextlib
import os

from .. import (
    __version__,
    address_cli,
    alerts_cli,
    cli_credentials,
    config,
    database_ask,
    datastore_mode,
    datastore_status,
    demo,
    event_sink,
    history_cli,
    klipper_cli,
    library,
    locations_cli,
    modules,
    moved_store,
    output,
    pairing,
    safe_fs,
    spools_cli,
)
from ..core.plugins import discover_plugins
from ..spoolman import Spoolman, SpoolmanError
from ..station_client import StationClient, StationUnreachable
from ..station.page import catalogue_text
from . import (
    cmd_backup,
    cmd_certs,
    cmd_config,
    cmd_core,
    cmd_datastore,
    cmd_devices,
    cmd_enterprise,
    cmd_intake,
    cmd_inventory,
    cmd_inventory_api_clients,
    cmd_printers,
    cmd_reader,
    cmd_spools,
    cmd_station,
    cmd_update_migrate,
    demo_gate,
    context,
    event_handover,
    help_text,
    registry,
)
from .cmd_catalog_presets import set_parent_checked
from .cmd_certs import cmd_cert
from .cmd_config import _storage_menu
from .cmd_intake import cmd_local_intake_install
from .cmd_printers import (
    cmd_printer_add,
    cmd_printer_api_key,
    cmd_printer_detect,
    cmd_printer_lane_data,
    cmd_printer_scan,
)
from .common import GroupMissing, KEY_FILE, WEB_PASSPHRASE, _attempt_failed, _cli_text, _fmt_time
from .context import check_key, remove_key, services_for, write_key, write_passphrase
from .registry import ArgSpec, CommandSpec


def _api_answers(*a, **kw):
    return context._api_answers(*a, **kw)


def _apply_selection(*a, **kw):
    return context._apply_selection(*a, **kw)


def _confirm(*a, **kw):
    return context._confirm(*a, **kw)


def _default_spoolman(*a, **kw):
    return context._default_spoolman(*a, **kw)


def _hub_audit(*a, **kw):
    return context._hub_audit(*a, **kw)


def _hub_catalogue(*a, **kw):
    return context._hub_catalogue(*a, **kw)


def _is_root(*a, **kw):
    return context._is_root(*a, **kw)


def _no_systemd(*a, **kw):
    return context._no_systemd(*a, **kw)


def _plan_error(*a, **kw):
    return context._plan_error(*a, **kw)


def _reads_today(*a, **kw):
    return context._reads_today(*a, **kw)


def _server_api(*a, **kw):
    return context._server_api(*a, **kw)


def _sudo_command(*a, **kw):
    return context._sudo_command(*a, **kw)


def _web_health(*a, **kw):
    return context._web_health(*a, **kw)

def _qr_text(*a, **kw):
    return cmd_devices._qr_text(*a, **kw)

_RESULTS_ONLY = {
    ("locations", "add"),
    ("locations", "edit"),
    ("locations", "move"),
    ("locations", "remove"),
    ("locations", "default-overflow"),
    ("locations", "sealed"),
    ("weigh-station", "flash-display"),
    ("weigh-station", "voice-test"),
    ("backup", "create"),
    ("backup", "keep"),
    ("restore", None),
    ("recent", "edit"),
    ("recent", "undo"),
    ("devices", "forget"),
    ("spoolman", "fields"),
    ("spoolman", "address"),
    ("config", "set"),
    ("printer", "report"),
    ("printer", "unpin"),
    ("catalog", "update"),
    ("catalog", "rollback"),
    ("catalog", "adopt"),
    ("catalog", "add"),
    ("catalog", "token"),
    ("presets", "build"),
    ("presets", "set-parent"),
    ("presets", "restore-deleted"),
    ("presets", "accept-updates"),
    ("features", "apply"),
    ("features", "setup"),
    ("features", "on"),
    ("features", "off"),
    ("web", "passphrase"),
    ("local-intake", "install"),
    ("local-intake", "remove"),
    ("local-intake", "token"),
    ("tag-reader", "revoke"),
    ("remote", "get-certificate"),
    ("uninstall", None),
    ("update", None),
    ("klipper", "add"),
    ("klipper", "set"),
    ("klipper", "api-key"),
    ("printer", "forget-certificate"),
    ("printer", "add"),
    ("printer", "use"),
    ("printer", "dismiss"),
    ("printer", "forget"),
    ("printer", "rename"),
    ("printer", "address"),
    ("printer", "access-code"),
    ("printer", "api-key"),
    ("printer", "lane-data"),
}


def _add_locations(sub) -> None:
    lc = sub.add_parser("locations", help="the storage locations in fill order; add, edit, move, remove (root)")
    lcs = lc.add_subparsers(dest="loc_cmd")
    lcs.add_parser("list", help="the storage locations in fill order (also what locations alone shows)")

    def options(p) -> None:
        p.add_argument("--type", choices=("bulk", "containers"), help="bulk: a shelf, rack or drawer; containers: boxes or bags")
        p.add_argument("--limit", metavar="N", help="Bulk storage: the most spools it takes (1 to 9999; none: no limit)")
        p.add_argument("--count", metavar="N", help="Containers: how many (1 to 999)")
        p.add_argument("--takes", metavar="any|none|MATERIALS", help="what fills it automatically")

    la = lcs.add_parser("add", help="add a location at the end of the list (root)")
    la.add_argument("name", help="the new location's name")
    options(la)
    la.add_argument("--overflow", action="store_true", help="it takes spools when their own places are full")
    le = lcs.add_parser("edit", help="change a location; a new name also renames it on its spools (root)")
    le.add_argument("name", help="the location's name, capitals ignored")
    le.add_argument("--name", dest="new_name", metavar="NEW", help="rename it")
    options(le)
    over = le.add_mutually_exclusive_group()
    over.add_argument("--overflow", action="store_true", help="it takes spools when their own places are full")
    over.add_argument("--no-overflow", action="store_true", help="it is no longer an overflow location")
    lm = lcs.add_parser("move", help="change the fill order (root)")
    lm.add_argument("name", help="the location to move")
    where = lm.add_mutually_exclusive_group(required=True)
    where.add_argument("--first", action="store_true", help="put it first")
    where.add_argument("--last", action="store_true", help="put it last")
    where.add_argument("--before", metavar="OTHER", help="put it just before this location")
    lr_ = lcs.add_parser("remove", help="remove a location, after asking")
    lr_.add_argument("name", help="the location to remove")
    registry.add_yes_arg(lr_)
    lcs.add_parser("default-overflow", help="make it the default overflow (root)").add_argument("name", help="a Bulk storage location")
    lcs.add_parser("sealed", help="sealed spools go to this Bulk storage location (root)").add_argument("name", help="a Bulk storage location")


def _add_spools(sub) -> None:
    spools_cli.add_parser(sub)
    for action in sub.choices["spool"]._actions:
        if isinstance(action, argparse._SubParsersAction):
            action.required = False


def _to_arg_spec(raw) -> ArgSpec:
    if isinstance(raw, ArgSpec):
        return raw
    d = dict(raw)
    flags_val = d.pop("flags", None)
    if flags_val is None:
        flags_val = d.pop("names", None) or d.pop("name", ())
    flags = (flags_val,) if isinstance(flags_val, str) else tuple(flags_val)
    group = d.pop("group", None)
    group_required = bool(d.pop("group_required", False))
    kwargs = d.pop("kwargs", None)
    kwargs = d if kwargs is None else {**d, **kwargs}
    return ArgSpec(flags=flags, kwargs=kwargs, group=group, group_required=group_required)


def _wrap_plugin_handler(fn):
    def _wrapped(
        args,
        *,
        client_factory=None,
        manager_factory=None,
        sm_factory=None,
    ) -> int:
        rc = fn(args)
        return 0 if rc is None else int(rc)

    return _wrapped


def _all_specs() -> tuple[CommandSpec, ...]:
    core_specs: list[CommandSpec] = [
        *cmd_core.COMMANDS,
        *cmd_config.COMMANDS,
        *cmd_devices.COMMANDS,
        *cmd_certs.COMMANDS,
        *cmd_printers.COMMANDS,
        *cmd_spools.COMMANDS,
        *cmd_station.COMMANDS,
        *cmd_reader.COMMANDS,
        *cmd_backup.COMMANDS,
        *cmd_enterprise.COMMANDS,
        *cmd_intake.COMMANDS,
        *cmd_inventory.COMMANDS,
        *cmd_inventory_api_clients.COMMANDS,
        *cmd_update_migrate.COMMANDS,
        *cmd_datastore.COMMANDS,
        CommandSpec(
            path=("help",),
            help="help for a command; help aliases lists the old spellings; help --markdown the command table",
            args=(
                ArgSpec(("topic",), {"nargs": "?", "help": "a command, or aliases"}),
                ArgSpec(("--markdown",), {"action": "store_true", "help": "the command table for the user guide"}),
            ),
        ),
    ]
    seen_paths = {spec.path for spec in core_specs}
    try:
        discovered = discover_plugins(include_entry_points=False)
    except Exception:  # noqa: BLE001
        discovered = {}
    for plugin in discovered.values():
        if not plugin.trusted:
            continue
        for cmd in plugin.commands:
            path = tuple(cmd.path)
            if path in seen_paths:
                continue
            seen_paths.add(path)
            core_specs.append(
                CommandSpec(
                    path=path,
                    help=cmd.help,
                    args=tuple(_to_arg_spec(a) for a in cmd.args),
                    requires_root=cmd.requires_root,
                    handler=_wrap_plugin_handler(cmd.handler) if cmd.handler is not None else None,
                )
            )
    return tuple(core_specs)


def _build_parser():
    return registry.build_parser(
        _all_specs(),
        version=__version__,
        top_help_fn=help_text._top_help,
        external_registrars=(
            _add_locations,
            alerts_cli.add_parsers,
            address_cli.add_parser,
            _add_spools,
            klipper_cli.add_parser,
            history_cli.add_parser,
        ),
    )


def _cmd_and_sub(a) -> tuple[str | None, str | None]:
    spec = getattr(a, "_spec", None)
    if spec is not None:
        c = spec.path[0]
        sub = spec.path[1] if len(spec.path) > 1 else None
        if c == "station":
            c = "weigh-station"
            sub = "flash-display" if sub == "flash-panel" else sub
        elif c == "profiles":
            c = "presets"
        elif c == "modules":
            c = "features"
            sub = {"enable": "on", "disable": "off", "set": "setup"}.get(sub, sub)
        elif c == "reader":
            c = "tag-reader"
            sub = {"tokens": "list", "token": "new-token", "setup": "flash"}.get(sub, sub)
        elif c == "library":
            c = "catalog"
        elif c == "cert":
            c = "certificate"
        elif c == "intake":
            c = "recent"
        elif c == "unpair":
            c, sub = "devices", ("forget" if getattr(a, "device", None) else "list")
        elif c == "ensure-fields":
            c, sub = "spoolman", "fields"
        elif c == "remote" and sub == "issue":
            sub = "get-certificate"
        return c, sub
    for name in ("klipper_cmd", "loc_cmd", "alerts_cmd", "spool_cmd"):
        if hasattr(a, name):
            return a.cmd, getattr(a, name)
    return a.cmd, None


def _json_refusal(a) -> int | None:
    c, sub = _cmd_and_sub(a)
    if c == "config" and sub is None:
        output.error("config is a menu.", "use spoolwarden config show --json")
        return output.USAGE
    if c == "features" and sub == "menu":
        output.error("features menu is a menu.", "use spoolwarden features --json")
        return output.USAGE
    if c == "printer" and sub == "menu":
        output.error("printer menu is a menu.", "use spoolwarden printer list --json")
        return output.USAGE
    asks = (
        (c == "weigh-station" and sub == "pair" and not getattr(a, "local", False), "weigh-station pair"),
        (c == "tag-reader" and sub == "flash" and not getattr(a, "pending", False), "tag-reader flash"),
        (c == "web" and sub == "passphrase", "web passphrase"),
        (c == "catalog" and sub == "token" and not getattr(a, "remove", False), "catalog token"),
        (c == "local-intake" and sub == "token" and not getattr(a, "remove", False), "local-intake token"),
        (c == "printer" and sub in ("unpin", "forget-certificate") and not getattr(a, "access_code", None), f"printer {sub}"),
        (c == "printer" and sub == "map" and getattr(a, "manual", False), "printer map --by-loading"),
        (c in ("printer", "klipper") and sub == "api-key" and not getattr(a, "api_key", None) and not getattr(a, "clear", False), "printer api-key"),
        (c == "weigh-station" and sub == "panel-wifi" and not getattr(a, "off", False), "weigh-station panel-wifi"),
        (c == "backup" and sub == "password" and not getattr(a, "remove", False) and not getattr(a, "show", False), "backup password"),
    )
    for yes, name in asks:
        if yes:
            output.error(f"{name} asks for typed answers, and --json does not ask.", "run it without --json.")
            return output.USAGE
    return None


def _reports_results(a) -> bool:
    if not output.quiet():
        return False
    c, sub = _cmd_and_sub(a)
    if c == "weigh-station" and sub == "pair":
        return bool(getattr(a, "local", False))
    if c == "printer" and sub == "map":
        return not getattr(a, "manual", False)
    if c == "update":
        return not getattr(a, "check", False)
    if c == "spoolman" and sub == "address":
        return getattr(a, "url", None) is not None
    return (c, sub) in _RESULTS_ONLY


def _dispatch_external(args, *, sm_factory=None) -> int | None:
    if args.cmd == "klipper":
        return klipper_cli.run(args)
    if args.cmd == "locations":
        return locations_cli.run(args, sm_factory or context._default_spoolman)
    if args.cmd == "alerts":
        return alerts_cli.run_alerts(args)
    if args.cmd == "events":
        return alerts_cli.run_events(args)
    if args.cmd == "spools" and args.words == ["low"] and args.filter is None:
        return alerts_cli.run_spools(args, sm_factory or context._default_spoolman)
    if args.cmd == "spool" and getattr(args, "spool_cmd", None) is None:
        return cmd_spools.cmd_spool()
    if args.cmd in ("spools", "spool"):
        return spools_cli.run(args, context._server_api())
    if args.cmd in ("activity", "undo", "usage", "export", "import", "report"):
        return history_cli.run(args, context._server_api(), sm_factory or context._default_spoolman)
    if args.cmd == "port":
        return address_cli.cmd_port(args.number, yes=args.yes)
    return None


# what an ordinary user may run on a Hub: a station computer's commands, which keep their own settings
_WITHOUT_HUB_DATA = frozenset({"station", "weigh-station"})


def _main(argv: list[str] | None = None, *, client_factory=None, manager_factory=None, sm_factory=None) -> int:
    ap, sub, _handlers = _build_parser()
    args = ap.parse_args(argv)
    if args.cmd is None:
        return help_text._print_help(ap.format_help())
    if args.cmd == "help":
        return help_text._help(args, ap, sub)
    if args.cmd == "station":
        args.old_spelling = True
    if output.json_mode():
        refused = _json_refusal(args)
        if refused is not None:
            return refused
    if args.cmd not in _WITHOUT_HUB_DATA and not context._reads_files_only(args.cmd) and context._hub_unreadable():
        output.error("this reads the Hub's data, which needs administrator rights.", "Put `sudo` before it:",
                     cmd=context._sudo_command())
        return output.NEEDS_SUDO
    demo_gate.stop(*_cmd_and_sub(args), args)    # root in the demo does no more than an ordinary user
    before = event_sink.sink()
    handover = None
    if context._is_root() or context._no_systemd():
        event_sink.set_sink(event_sink.StoreSink())
    elif hasattr(os, "geteuid"):
        # as the service user (the wrapper's usual way): the store is not this process's to write; the Hub takes the events
        handover = event_handover.HandoverSink()
        event_sink.set_sink(handover)
    try:
        with event_sink.acting(context._cli_actor(args)), output.muted() if _reports_results(args) else contextlib.nullcontext():
            rc = registry.dispatch_spec(args, client_factory=client_factory, manager_factory=manager_factory, sm_factory=sm_factory)
            if rc is not None:
                return rc
            ext = _dispatch_external(args, sm_factory=sm_factory)
            if ext is not None:
                return ext
            ap.error("a subcommand is required")
    finally:
        event_sink.set_sink(before)
        if handover is not None:
            event_handover.finish(handover, context._server_api)


def _datastore_error(exc: datastore_mode.DatastoreRefused) -> int:
    """Keep the recovery action in both CLI formats without exposing local paths."""
    fields = datastore_status.refusal_fields(exc)
    message = f"{fields['message']} ({exc.reason})"
    mode = f"; database mode: {exc.mode}" if context._invoked[:1] == ["status"] else ""
    output.error(message + mode, fields["action"])
    output.emit({"ok": False, "error": message, "fix": fields["action"], **fields})
    return output.FAILED


def _remote_database() -> bool:
    try:
        from ..enterprise.store import conninfo
        return conninfo.load_config().mode == "remote"
    except Exception:  # noqa: BLE001 - no configured database: the Hub's own
        return False


def _database_unreachable(exc: BaseException) -> int:
    """A command needed something the Hub keeps in its database, and it was not read (D465). "Start PostgreSQL" is
    said only of a database that does not answer; a restore, a schema or a full pool is named with its own advice."""
    message = catalogue_text("cli_database_unreachable", "database unreachable: what the Hub keeps in it was not read")
    fix = catalogue_text("cli_database_unreachable_fix", "start PostgreSQL, then run the command again")
    if _remote_database():      # a server elsewhere is not one to start here
        fix = catalogue_text("cli_database_unreachable_fix_remote",
                             "check that the database server is running and can be reached from this Hub, then run "
                             "the command again")
    try:
        from ..enterprise.store import errors as store_errors, refused
        rights = store_errors.role_refusal(exc)
    except ImportError:
        rights = None
    if rights is not None:      # it answers: the role and the right, and what helps
        message, fix = refused.what_of(str(rights)), refused.fix_of(rights.check)
        output.error(message, fix)
        output.emit({"ok": False, "error": message, "fix": fix})
        return output.FAILED
    reason = str(getattr(exc, "reason", "") or "")
    if os.environ.get(cli_credentials.FILE_MISSING_ENV):     # the server may well be running
        reason = "credential_unreadable"
    if reason not in ("", "connect_failed", "no_answer"):
        why, fix = database_ask.say_unread(reason)
        message = f"{why}: what the Hub keeps in the database was not read"
    output.error(message, fix)
    output.emit({"ok": False, "error": message, "fix": fix})
    return output.FAILED


def main(argv: list[str] | None = None, *, client_factory=None, manager_factory=None, sm_factory=None) -> int:
    """Spoolwarden CLI entry point."""
    import sys

    args, switches = output.extract_switches(list(sys.argv[1:] if argv is None else argv))
    output.reset()
    output.configure(**switches)
    context._invoked[:] = args

    def run() -> int:
        if switches.get("color", "auto") not in ("auto", "always", "never"):
            output.error(
                f"--color takes always, never or auto, not {switches['color']!r}.",
                "use --color auto, --color always or --color never.",
            )
            return output.USAGE
        try:
            return _main(args, client_factory=client_factory, manager_factory=manager_factory, sm_factory=sm_factory)
        except datastore_mode.DatastoreRefused as exc:
            return _datastore_error(exc)
        except PermissionError as e:
            where = f"{e.filename}: " if e.filename else ""
            output.error(f"{where}permission denied.", "run it with sudo:", cmd=context._sudo_command("sudo spoolwarden"))
            return output.NEEDS_SUDO
        except modules.ModuleError as e:
            output.error(str(e))
            return 1
        except demo.NotInDemo as e:
            output.error(e.message)
            return 1
        except safe_fs.LockWaitExpired as e:
            output.error(str(e), "find the process that holds it (fuser -v), stop it, and run the command again.")
            return 1
        except KeyboardInterrupt:
            output.out("Stopped.")
            return output.INTERRUPTED
        except ValueError as e:
            if type(e).__name__ != "SecretsError":      # by name: its module loads the cryptography
                raise
            output.error(f"{str(e).rstrip('.')}.", "run sudo spoolwarden modules apply, which hands the Hub's keys out "
                                                   "again, then run the command again.")
            return output.FAILED
        except moved_store.Unreachable as exc:     # last: the name is looked up only when nothing above matched
            return _database_unreachable(exc)

    with output.children_to_stderr():
        follow = args[:1] == ["events"] and "--follow" in args
        return output.run_json(run) if output.json_mode() and not follow else run()
