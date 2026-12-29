"""Features (modules) CLI commands: list, menu, on/off, setup, apply, units."""
from __future__ import annotations

import copy

from .. import address_cli, apply, config, datastore_mode, demo, hostlayout, modules, output
from ..backup import policy as backup_policy
from ..inventory_backends import NATIVE_UNIT
from ..moonraker_takeover import UNIT as MOONRAKER_UNIT
from . import context
from .common import _and_list, _bare, _err_line
from .modules_menu import (
    _FEATURE_KEYS,
    _KEY_OF,
    _ask_module_settings,
    _ask_station_server,
    _change_module,
    _feature_named,
    _feature_needs,
    _feature_plan,
    _server_addr_error,
    _server_addr_missing,
    cmd_modules_menu,
)
from .registry import ArgSpec, CommandSpec


def cmd_modules_units() -> int:
    """Every unit of every module, with companion services (uninstall.sh reads this)."""
    units = [u for mod in modules.MODULES.values() for unit in mod.units for u in apply._unit_files(unit)]
    units.extend((NATIVE_UNIT, MOONRAKER_UNIT, hostlayout.DATASTORE_CHECK_UNIT,    # installed whatever the modules
                  *apply._unit_files(hostlayout.ARCHIVE_EXPIRE_TIMER)))
    output.emit({"units": units})
    for u in units:
        print(u)
    return 0


def cmd_modules_apply(pair: bool = True) -> int:
    return context._run_apply(pairing=pair)


def cmd_modules_list() -> int:
    """Print the current setup and every Feature."""
    on = modules.enabled(config.load())
    output.emit(
        {
            "modules": [
                {
                    "name": n,
                    "key": _KEY_OF[n],
                    "title": m.title,
                    "description": m.description,
                    "needs": modules.needs_of(n),
                    "optional_ai": m.optional_ai,
                    "on": n in on,
                }
                for n, m in modules.MODULES.items()
            ],
            "setup": modules.mode_of(on),
        }
    )
    mode = modules.mode_of(on)
    output.out(f"Setup: {context._SETUP_SENTENCE.get(mode, 'custom')}")
    output.out()
    names = [_FEATURE_KEYS[k] for k in _FEATURE_KEYS]
    word = lambda n: "on" if n in on else "off"
    lines = output.table(
        ["Feature", "Key", "State", "Needs"],
        [[modules.MODULES[n].title, _KEY_OF[n], _bare(output.state(word(n))), _feature_needs(n)] for n in names],
        long=3,
    )
    if len(lines) == len(names) + 1:
        for i, n in enumerate(names, 1):
            had = _bare(output.state(word(n)))
            cut = lines[i].find(had)
            if cut >= 0:
                lines[i] = lines[i][:cut] + output.state(word(n)) + lines[i][cut + len(had) :]
    output.out_lines(lines)
    ai = [modules.MODULES[n].title for n in names if modules.MODULES[n].optional_ai]
    output.out()
    output.out(f"Uses AI: {', '.join(ai)}.")
    return 0


def _features_report(cfg: dict, before, explicit, notes=(), *, read: dict, plan_shown: bool = False) -> int:
    after = modules.enabled(cfg)
    plan, short = _feature_plan(before, after, explicit)
    if short and not plan_shown:
        output.out(plan)
    rc = context._save_and_apply(cfg, [*notes, *backup_policy.enterprise_backup_note(before, after)], before=read)
    if rc == 0:
        step = address_cli.reader_next(before, after)
        output.emit(
            {
                "ok": True,
                "changed": bool(short),
                "on": [_KEY_OF[n] for n in modules.MODULES if n in after and n not in before],
                "off": [_KEY_OF[n] for n in modules.MODULES if n in before and n not in after],
                **({"next": step} if step else {}),
            }
        )
        output.result(f"Features applied: {short}." if short else "Unchanged.")
        # the apply keeps the nightly of a moved Hub on whatever this Feature says (apply.plan.BOUND_MODULES)
        if "backup" in before and "backup" not in after and datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG:
            output.out("The nightly backup stays on: the Hub's data is in PostgreSQL, and a Hub there always has its "
                       "nightly backup.")
        address_cli.after_features(before, after, bool(short))
    return rc


def cmd_modules_set(mode: str, server: str | None = None) -> int:
    """Switch to a preset setup and apply."""
    demo.stop()
    mode = modules.canonical_mode(mode)
    if not context._require_root():
        return output.NEEDS_SUDO
    try:
        before_cfg = config.load()
        before = modules.enabled(before_cfg)
        read = copy.deepcopy(before_cfg)
        if mode == "station" and not server and _server_addr_missing(before_cfg) and (output.json_mode() or not context._tty()):
            output.error(
                "the Weigh Station only setup needs the Hub's address, and there is no terminal to ask.",
                "give it with --hub:",
                cmd=context._sudo_command("sudo spoolwarden features setup weigh-station") + " --hub <address>",
            )
            return output.USAGE
        output.out(f"Setup: {context._SETUP_SENTENCE[mode]}.")
        cfg = modules.set_mode(before_cfg, mode)
        if server:
            err = _server_addr_error(server)
            if err:
                raise modules.ModuleError(err)
            if mode == "station":
                cfg["station"]["allow"] = [server]
        elif mode == "station" and _server_addr_missing(cfg):
            addr = _ask_station_server()
            if addr is None:
                output.error("the Weigh Station only setup needs the Hub's address; nothing was changed.")
                return 1
            cfg["station"]["allow"] = [addr]
        modules.validate(cfg)
    except modules.ModuleError as e:
        _err_line(str(e))
        return 1
    return _features_report(cfg, before, set(modules.enabled(cfg)) ^ set(before), read=read)


def _toggle_unset_error(key: str, name: str, want_on: bool) -> int:
    from .cmd_config import _set_keys

    if key == "station.allow":
        output.error(
            "Weigh Station needs the Hub's address, and there is no terminal to ask.",
            "give it with --hub:",
            cmd=context._sudo_command(f"sudo spoolwarden features on {_KEY_OF[name]}") + " --hub <address>",
        )
    elif key in _set_keys():
        output.error(
            f"{modules.MODULES[name].title} needs {key}, and there is no terminal to ask.",
            "set it first, then run this again:",
            cmd=f"sudo spoolwarden config set {key} <value>",
        )
    else:
        output.error(
            f"{modules.MODULES[name].title} needs {key}, and there is no terminal to ask.",
            "run it again at a terminal without --json to answer it:",
            cmd=context._sudo_command(f"sudo spoolwarden features {'on' if want_on else 'off'} {_KEY_OF[name]}").replace(" --json", ""),
        )
    return output.USAGE


def _run_toggle(cfg: dict, name: str, want_on: bool, server: str | None, yes: bool) -> tuple[str | None, list, list, list, bool]:
    notes: list[str] = []
    tty = context._tty() and not output.json_mode()
    asked, declined, unset, planned = [], [], [], [False]

    def _cascade(text: str) -> bool:
        if yes:
            return True
        if not tty:
            asked.append(text)
            return True
        if context._tty_confirm(text + " [y/N] "):
            return True
        declined.append(text)
        return False

    def _json_settings(new_cfg: dict, on) -> None:
        also = ("spoolman_url",) if modules.needs_spoolman_url(on, new_cfg) else ()
        unset.extend(k for k in [*modules.missing_settings(on, new_cfg), *also] if k != "station.allow")

    def _show_plan(old, new) -> None:
        if not asked:
            planned[0] = True
            plan, short = _feature_plan(old, new, {name})
            if short:
                output.out(plan)

    json_ = output.json_mode()
    err = _change_module(
        cfg,
        name,
        want_on,
        confirm=_cascade,
        server=server,
        notes=notes,
        show_plan=_show_plan,
        ask_address=(lambda: unset.append("station.allow")) if json_ else _ask_station_server if tty else None,
        ask_settings=_json_settings if json_ else _ask_module_settings if tty else None,
    )
    return err, asked, declined, unset, planned[0]


def cmd_modules_toggle(name: str, want_on: bool, server: str | None = None, yes: bool = False) -> int:
    """Turn a single Feature on or off and apply."""
    if not context._require_root():
        return output.NEEDS_SUDO
    named = _feature_named(name)
    if named is None:
        return output.USAGE
    cfg = config.load()
    if server:
        err = _server_addr_error(server)
        if err:
            _err_line(err)
            return 1
    before = modules.enabled(cfg)
    read = copy.deepcopy(cfg)
    if want_on and named == "enterprise" and named not in before:
        # said before anything is asked or applied, without reading the stores
        output.out(context._hub_catalogue()["features_enterprise_first_on"])
        if not yes and context._tty() and not output.json_mode() and not context._tty_confirm("Turn Enterprise on? [y/N] "):
            output.result("Nothing changed.")
            return output.CANCELLED
    err, asked, declined, unset, plan_shown = _run_toggle(cfg, named, want_on, server, yes)
    if asked:
        also = modules.needs_closure([named], before) if want_on else modules.dependents_closure(named, before)
        output.error(
            f"turning {modules.MODULES[named].title} {'on' if want_on else 'off'} also turns "
            f"{'on' if want_on else 'off'} {_and_list([modules.MODULES[n].title for n in also])}, which needs "
            "a yes, and there is no terminal to ask.",
            "add --yes to accept the cascade, or switch the others first.",
        )
        return output.USAGE
    if declined:
        output.result("Nothing changed.")
        return output.CANCELLED
    if unset:
        return _toggle_unset_error(unset[0], named, want_on)
    if err:
        _err_line(err)
        return 1
    return _features_report(cfg, before, {named}, read=read, plan_shown=plan_shown)


def _with_trail_word(word: str | None, run):
    """`run()` with the word for breaks in the event trail (`--trail-word`)."""
    from ..enterprise.store import trail_word

    return trail_word.during(word, run)


def _feature_specs(name: str, *, alias: bool) -> tuple[CommandSpec, ...]:
    hub_kw = {"dest": "server", "metavar": "ADDRESS", "help": "the Hub's address, for a Weigh Station with no Hub on this machine"}
    on_name, off_name, setup_name = ("enable", "disable", "set") if alias else ("on", "off", "setup")
    off_args = [ArgSpec(("name",), {"metavar": "feature", "help": "its key (see: features)"})]
    if not alias:
        off_args.append(ArgSpec(("--hub",), hub_kw))
    off_args.append(ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "also turn off the Features that depend on it"}))
    word_arg = ArgSpec(("--trail-word",), {"metavar": "CODE", "help": "go on past the unexplained breaks in the event trail that the last attempt listed with this code"})
    return (
        CommandSpec(path=(name,), help="the old spelling of features" if alias else "the switchable parts of the kit: list, switch on or off, set up, apply", handler=None if alias else (lambda _a, **_kw: cmd_modules_list())),
        CommandSpec(path=(name, "list"), help="every Feature, its key, whether it is on and what it needs", handler=lambda _a, **_kw: cmd_modules_list()),
        CommandSpec(path=(name, "menu"), help="the Features checklist", args=(ArgSpec(("--raw",), {"action": "store_true", "help": "print the chosen features as a comma list; change nothing"}),), handler=lambda a, **_kw: cmd_modules_menu(a.raw)),
        CommandSpec(path=(name, on_name), help="turn a Feature on and apply (root)", args=(ArgSpec(("name",), {"metavar": "feature", "help": "its key (see: features)"}), ArgSpec(("--server", "--hub"), hub_kw), ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "also turn on the Features it needs"}), word_arg), requires_root=True, handler=lambda a, **_kw: _with_trail_word(a.trail_word, lambda: cmd_modules_toggle(a.name, True, getattr(a, "server", None), yes=a.yes))),
        CommandSpec(path=(name, off_name), help="turn a Feature off and apply; its data is kept (root)", args=tuple(off_args), requires_root=True, handler=lambda a, **_kw: cmd_modules_toggle(a.name, False, getattr(a, "server", None), yes=a.yes)),
        CommandSpec(path=(name, setup_name), help="switch to a setup and apply (root)", args=(ArgSpec(("mode",), {"metavar": "setup", "choices": [*modules.MODES, *modules.MODE_ALIASES]}), ArgSpec(("--server", "--hub"), hub_kw)), requires_root=True, handler=lambda a, **_kw: cmd_modules_set(a.mode, a.server)),
        CommandSpec(path=(name, "apply"), help="install, start and stop what the settings say (root)", args=(ArgSpec(("--no-pair",), {"action": "store_true", "help": "show no pairing code at the end"}), word_arg), requires_root=True, handler=lambda a, **_kw: _with_trail_word(a.trail_word, lambda: cmd_modules_apply(pair=not a.no_pair))),
        CommandSpec(path=(name, "units"), help="print every systemd unit of every Feature, one per line", handler=lambda _a, **_kw: cmd_modules_units()),
    )


COMMANDS: tuple[CommandSpec, ...] = _feature_specs("features", alias=False) + _feature_specs("modules", alias=True)
