"""Spool, Spoolman, Catalog, and Slicer Presets CLI commands."""
from __future__ import annotations

from filament_kit.inventory_backends import configured_client

import copy
import shlex

from .. import config, hubport, library, modules, output, pairing, spools_cli
from ..spoolman import Spoolman, SpoolmanError
from . import context
from .cmd_catalog_presets import (
    cmd_library_add,
    cmd_library_adopt,
    cmd_library_rollback,
    cmd_library_status,
    cmd_library_token,
    cmd_library_update,
    cmd_profiles_build,
    cmd_profiles_lines,
    cmd_profiles_restore_deleted,
    cmd_profiles_set_parent,
    cmd_profiles_status,
    cmd_profiles_updates,
)
from .common import GroupMissing, _Sentence, _cli_text, _err_line
from .config_items import _ITEMS
from .config_menu import _ConfigMenu
from .registry import ArgSpec, CommandSpec


def _intake_url() -> str:
    ips = pairing.local_ips()
    host = ips[0] if ips else f"{pairing.short_hostname()}.local"
    return f"https://{host}{hubport.url_port(config.load().get('port', 8710))}/intake"


def _pointer(where: str, sentence: str, url: str) -> int:
    output.emit({"available": False, "where": where, "url": url})
    if len(sentence) + 1 + len(url) <= output.width() - 1:
        output.out_lines([f"{sentence} {url}"])
    else:
        output.out_lines([sentence, url])
    return 0


def cmd_spool() -> int:
    return _pointer("web app", "Spools are opened and tagged in the web app or app:", _intake_url())


def cmd_add() -> int:
    return _pointer("web app", "Add spools in the web app, app or Weigh Station:", _intake_url())


def cmd_ensure_fields() -> int:
    """Ensure Spoolwarden's extra fields exist in Spoolman."""
    try:
        created = configured_client(config.load(), default=Spoolman).ensure_fields()
    except SpoolmanError as e:
        _err_line(f"Spoolman: {e}")
        return 1
    output.emit({"ok": True, "made": list(created)})
    output.result(
        "Spoolman: added the kit's extra fields: " + ", ".join(created) + "."
        if created
        else "Spoolman: the kit's extra fields are in place."
    )
    return 0


def cmd_spoolman_address(url: str | None) -> int:
    """Show or update the Spoolman URL in use."""
    cfg = config.load()
    if url is None:
        output.emit({"url": cfg.get("spoolman_url")})
        output.out(f"Spoolman in use: {cfg.get('spoolman_url')}.")
        return 0
    on = modules.enabled(cfg)
    if "server" not in on or "spoolman" in on:
        output.error(
            "this machine runs its own Spoolman, so its address is not set.",
            "turn the Spoolman Feature off first:",
            cmd="sudo spoolwarden features off spoolman",
        )
        return output.FAILED
    if not context._no_systemd() and not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden spoolman address " + shlex.quote(url)))
    menu = _ConfigMenu(copy.deepcopy(cfg), None)
    try:
        value = menu.check(_ITEMS["spoolman"], url)
    except _Sentence as e:
        output.error(str(e))
        return output.USAGE
    with output.wait(f"Checking {value}…"):
        menu.staged["spoolman"] = value
        new = copy.deepcopy(cfg)
        err = menu.build(new)
    if err:
        output.error(f"nothing was changed: {err.rstrip('.')}.")
        return output.FAILED
    try:
        config.save(new)
    except (GroupMissing, ValueError, library.LibraryError, OSError) as e:
        output.error(f"nothing was changed: {str(e).rstrip('.')}.")
        return output.FAILED
    context._hub_audit("Spoolman address changed")
    output.emit({"ok": True, "url": value})
    output.result(f"Saved. The kit now uses the Spoolman at {value}.")
    return context._run_apply(pairing=False)


def _handle_catalog_add(args, **_kw) -> int:
    if getattr(args, "ask", False):
        return spools_cli.cmd_catalog_add_ask(context._server_api(), yes=args.yes)
    if not args.file:
        output.error(
            _cli_text("cli_catalog_add_missing_arg"),
            output.fill(_cli_text("cli_catalog_add_missing_arg_fix"), command=spools_cli.COMMAND),
        )
        return output.USAGE
    return cmd_library_add(args.file)


def _catalog_specs(name: str, *, alias: bool) -> tuple[CommandSpec, ...]:
    yes = ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"})
    specs: list[CommandSpec] = [
        CommandSpec(path=(name,), help="the old spelling of catalog" if alias else "the Filament Catalog: status, update, roll back, add"),
        CommandSpec(path=(name, "status"), help="the catalog version, its local additions and the last update check", handler=lambda _a, **_kw: cmd_library_status()),
        CommandSpec(path=(name, "update"), help="download or update the catalog (library.url)", args=(ArgSpec(("--scheduled",), {"action": "store_true", "help": "only if config library.schedule says it is due"}),), handler=lambda a, **_kw: cmd_library_update(a.scheduled)),
        CommandSpec(path=(name, "rollback"), help="go back to the catalog version before the last update", args=(yes,), handler=lambda a, **_kw: cmd_library_rollback(yes=a.yes)),
        CommandSpec(path=(name, "adopt"), help="keep the catalog an older program version bundled", args=(ArgSpec(("folder",), {"help": "the old library_data folder (index.json and library/)"}),), handler=lambda a, **_kw: cmd_library_adopt(a.folder)),
        CommandSpec(path=(name, "add"), help="add or replace your own entry from a JSON file or with --ask", args=(ArgSpec(("file",), {"nargs": "?"}), ArgSpec(("--ask",), {"action": "store_true", "help": "ask for each field at the terminal"}), yes), handler=_handle_catalog_add),
        CommandSpec(path=(name, "local"), help="your own catalog entries: list or remove one", handler=lambda _a, **_kw: spools_cli.cmd_catalog_local(context._server_api())),
        CommandSpec(path=(name, "local", "list"), help="list your own entries", handler=lambda _a, **_kw: spools_cli.cmd_catalog_local(context._server_api())),
        CommandSpec(path=(name, "local", "remove"), help="remove one of your own entries (asks)", args=(ArgSpec(("id",), {"help": "the entry's id"}), yes), handler=lambda a, **_kw: spools_cli.cmd_catalog_local_remove(context._server_api(), a.id, yes=a.yes)),
    ]
    if not alias:
        specs.append(CommandSpec(path=(name, "token"), help="set, replace or remove the token the catalog downloads with (root)", args=(ArgSpec(("--remove",), {"action": "store_true", "help": "remove it (asks first)"}), yes), requires_root=True, handler=lambda a, **_kw: cmd_library_token(a.remove, yes=a.yes)))
    return tuple(specs)


def _presets_specs(name: str, *, alias: bool) -> tuple[CommandSpec, ...]:
    desc = "the generated Bambu Studio and Orca Slicer presets: build, status, lines, parents, updates"
    yes = ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "accept without asking"})
    specs: list[CommandSpec] = [
        CommandSpec(path=(name,), help="the old spelling of presets" if alias else desc, description=desc),
        CommandSpec(path=(name, "build"), help="build the presets now and wait for it", handler=lambda _a, sm_factory=None, **_kw: cmd_profiles_build(sm_factory or context._default_spoolman)),
        CommandSpec(path=(name, "status"), help="the last build, the Slicer Sync and the problems", handler=lambda _a, **_kw: cmd_profiles_status()),
        CommandSpec(path=(name, "lines"), help="the product lines and their Bambu Studio and Orca Slicer parents", handler=lambda _a, **_kw: cmd_profiles_lines()),
        CommandSpec(path=(name, "set-parent"), help="set the Bambu Studio parent, or with --orca the Orca Slicer library preset a line is built from", args=(ArgSpec(("line_id",), {}), ArgSpec(("parent",), {}), ArgSpec(("--orca",), {"action": "store_true", "help": "set the Orca Slicer library parent instead"})), handler=lambda a, **_kw: cmd_profiles_set_parent(a.line_id, a.parent, orca=a.orca)),
        CommandSpec(path=(name, "restore-deleted"), help="bring back the presets deleted in Bambu Studio at the next build", handler=lambda _a, **_kw: cmd_profiles_restore_deleted()),
    ]
    if alias:
        specs.append(CommandSpec(path=(name, "apply-updates"), help="the old spelling of updates (--dry-run) and accept-updates", args=(ArgSpec(("--line",), {"dest": "line_id", "help": "the updates of one product line"}, group="scope", group_required=True), ArgSpec(("--all",), {"dest": "all_", "action": "store_true", "help": "every listed update"}, group="scope", group_required=True), ArgSpec(("--dry-run",), {"action": "store_true", "help": "only show what would be accepted"}), yes), handler=lambda a, **_kw: cmd_profiles_updates(None if a.all_ else a.line_id, accept=not a.dry_run, yes=a.yes)))
    else:
        scope_args = (ArgSpec(("--line",), {"dest": "line_id", "help": "only the updates of one product line"}, group="scope"), ArgSpec(("--all",), {"dest": "all_", "action": "store_true", "help": "every listed update"}, group="scope"))
        specs.append(CommandSpec(path=(name, "updates"), help="list the updates that accept-updates would accept; changes nothing", args=scope_args, handler=lambda a, **_kw: cmd_profiles_updates(a.line_id, accept=False, yes=False)))
        specs.append(CommandSpec(path=(name, "accept-updates"), help="write the listed updates over presets already in your slicers", args=scope_args + (yes,), handler=lambda a, **_kw: cmd_profiles_updates(a.line_id, accept=True, yes=a.yes)))
    return tuple(specs)


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(path=("add",), help="where spools are added", handler=lambda _a, **_kw: cmd_add()),
    CommandSpec(path=("ensure-fields",), help="the old spelling of spoolman fields", handler=lambda _a, **_kw: cmd_ensure_fields()),
    CommandSpec(path=("spoolman",), help="Spoolman: its address and Spoolwarden's extra fields"),
    CommandSpec(path=("spoolman", "fields"), help="make Spoolwarden's extra fields in Spoolman", handler=lambda _a, **_kw: cmd_ensure_fields()),
    CommandSpec(
        path=("spoolman", "address"),
        help="show the Spoolman in use, or check an address and use it (root)",
        args=(ArgSpec(("url",), {"nargs": "?", "help": "the new address, e.g. http://spoolman.example:7912"}),),
        handler=lambda a, **_kw: cmd_spoolman_address(a.url),
    ),
    *_catalog_specs("catalog", alias=False),
    *_catalog_specs("library", alias=True),
    *_presets_specs("presets", alias=False),
    *_presets_specs("profiles", alias=True),
)
