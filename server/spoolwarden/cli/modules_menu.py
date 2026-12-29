"""Interactive Features checklist and module dependency/setting helpers."""
from __future__ import annotations

import copy
import json
import sys

from .. import address_cli, config, menu_ui, modules, output, secret_input
from . import common, context
from .common import _Ended, _and_list, _changes_word, _titles

_FEATURE_ASKS = {  # per setting: why it is needed, the prompt, and the retry hint
    "web.public_url": (
        "{who} needs the address people use.",
        "Public https address of the web app (e.g. https://hub.example/filament): ",
        "give the https address people use, e.g. https://hub.example/filament.",
    ),
    "orders.file": (
        "Order history needs its file.",
        "Path of the order history file: ",
        "give the path of the order history file.",
    ),
    "station.allow": (
        "Weigh Station only needs the Hub's address.",
        "The Hub's address (IP address or name): ",
        "enter one address or name, not a range or wildcard.",
    ),
}
_FEATURES_HINT = "Type numbers to switch (several: 2 5 7); h, w, b choose a setup; s applies; q leaves; ? help."
_SETTING_OWNERS = {  # per setting: the feature that needs it
    "web.public_url": "web",
    "orders.file": "orders",
    "station.allow": "station",
}

# Public feature keys and their corresponding module registry names, in CLI display order.
_FEATURE_KEYS = {
    "hub": "server",
    "label-reader": "ai_intake",
    "label-reader-local": "local_intake",
    "printers": "printers",
    "klipper": "klipper",
    "presets": "presets",
    "catalog": "library",
    "backups": "backup",
    "weigh-station": "station",
    "web": "web",
    "remote": "remote",
    "orders": "orders",
    "updates": "updates",
    "enterprise": "enterprise",
    "environment-monitoring": "environment_monitoring",
    "print-management": "print_management",
}
_KEY_OF = {old: new for new, old in _FEATURE_KEYS.items()}
_NEEDS_SHOWN = {"ai_intake": ["API key"]}  # needs shown beside a feature that are not other features


def _with_modules(cfg: dict, on) -> dict:
    out = copy.deepcopy(cfg)
    out["modules"] = modules.module_map(on, cfg)
    try:
        modules.choose_inventory(out, on, cfg)
    except modules.ModuleError:
        pass  # settings that name Spoolman stay as they are: the caller's `modules.validate` refuses them with the recovery line
    return out


def _link_station(cfg: dict) -> None:
    st = cfg.setdefault("station", {})
    st["allow"] = ["127.0.0.1"]
    st["url"] = "http://127.0.0.1:5003"


def _station_link(new: dict, on) -> None:
    if not {"server", "station"} <= set(on):
        modules.drop_local_station_link(new)


def _server_addr_missing(cfg: dict) -> bool:
    allow = (cfg.get("station") or {}).get("allow") or []
    return not any(str(e).strip() not in ("127.0.0.1", "localhost", "::1") for e in allow)


def _server_addr_error(addr: str) -> str | None:
    try:
        modules.validate({"modules": {"station": True}, "station": {"allow": [addr]}})
    except modules.ModuleError as e:
        return str(e)
    return None


def _feature_named(arg: str) -> str | None:
    a = arg.strip().lower()
    for name, mod in modules.MODULES.items():
        if a in (name, _KEY_OF[name], mod.title.lower()):
            return name
    output.error(f'"{arg}" is not a Feature.', "use a key from the KEY column of:", cmd="sudo spoolwarden features")
    return None


def _feature_needs(name: str) -> str:
    return ", ".join([modules.MODULES[d].title for d in modules.MODULES[name].depends] + _NEEDS_SHOWN.get(name, []))


def _feature_note(name: str, chosen) -> str:
    needs = [modules.MODULES[n].title if n in modules.MODULES else n for n in modules.needs_of(name)]
    gone = modules.dependents_closure(name, chosen)
    return (f"Needs {_and_list(needs)}." if needs else "Needs nothing else.") + (
        f" Off also turns off: {_titles(gone) if gone else 'nothing else'}."
    )


def _feature_plan(on, chosen, explicit) -> tuple[str, str]:
    turned_on = [n for n in modules.MODULES if n in chosen and n not in on]
    turned_off = [n for n in modules.MODULES if n in on and n not in chosen]
    if not turned_on and not turned_off:
        return "Changes: none", ""
    parts, short = [], []
    if turned_on:
        words = []
        for n in turned_on:
            title = modules.MODULES[n].title
            who = [
                modules.MODULES[e].title
                for e in turned_on
                if e in explicit and e != n and n in modules.needs_closure([e], frozenset())
            ]
            words.append(
                f"{title} ({_and_list(who)} {'needs' if len(who) == 1 else 'need'} it)"
                if who and n not in explicit
                else title
            )
        parts.append(f"Turns on: {', '.join(words)}.")
        short += [f"{modules.MODULES[n].title} on" for n in turned_on]
    if turned_off:
        parts.append(f"Turns off: {_titles(turned_off)}.")
        short += [f"{modules.MODULES[n].title} off" for n in turned_off]
    return " ".join(parts), ", ".join(short)


def _features_checklist(on, chosen, explicit) -> menu_ui.Screen:
    names = list(modules.MODULES)
    rows = [
        menu_ui.Row(
            modules.MODULES[n].title,
            modules.MODULES[n].description,
            mark="x" if n in chosen else " ",
            note=_feature_note(n, chosen),
            detail=(
                "needs: " + ", ".join(modules.MODULES[d].title if d in modules.MODULES else d for d in modules.needs_of(n))
            )
            if modules.needs_of(n)
            else "",
        )
        for n in names
    ]
    plan, _ = _feature_plan(on, chosen, explicit)
    return menu_ui.Screen(
        "features",
        f"Features{output.sym('sep')}{context._SETUP_WORDS[modules.mode_of(chosen)]}",
        rows,
        kind="checklist",
        actions=(("h", "Hub setup"), ("w", "Weigh Station only"), ("b", "Hub with Weigh Station")),
        save="apply",
        plan=plan,
        after=(plan, _FEATURES_HINT),
        hint=_FEATURES_HINT,
    )


def _ask_setting(key: str, owner: str) -> str | None:
    line, prompt, wrong = _FEATURE_ASKS[key]
    output.out(line.format(who=modules.MODULES[owner].title))
    while True:
        raw = common._ask(prompt)
        if raw is None or not raw.strip():
            return None
        value = raw.strip()
        if key == "station.allow":
            if modules._bad_allow(value):
                err = wrong
            elif value in modules._LOCAL_HOSTS:
                err = "give the address of the machine the Hub runs on."
            else:
                err = None
        else:
            err = wrong if modules.check_setting(key, value) else None
        if err:
            output.error(err)
            continue
        return value


def _ask_feature_settings(on, new: dict) -> tuple[dict | None, str]:
    need = modules.missing_settings(on, new)
    keys = [k for k in ("web.public_url", "orders.file") if k in need]
    keys += ["station.allow"] if "station.allow" in need else []
    got: dict[str, str] = {}
    owners = {**_SETTING_OWNERS, "web.public_url": "web" if "web" in on else "remote"}
    for key in keys:
        value = _ask_setting(key, owners[key])
        if value is None:
            return None, modules.MODULES[owners[key]].title
        got[key] = value
    return got, ""


def _ask_module_settings(cfg: dict, on) -> str | None:
    got, owner = _ask_feature_settings(on, cfg)
    if got is None:
        return f"{owner} needs that setting; nothing was changed."
    for key, value in got.items():
        modules.set_setting(cfg, key, value)
    return None


def _ask_station_server() -> str | None:
    return _ask_setting("station.allow", "station")


def _apply_features(ui, cfg: dict, chosen, explicit, on, raw_apply) -> tuple[bool, int]:
    if chosen == on and raw_apply is None:
        ui.say("Unchanged.")
        return False, 0
    plan, short = _feature_plan(on, chosen, explicit)
    with ui.suspended():
        output.out(plan)
        if raw_apply is None and not context._require_root():
            return False, output.NEEDS_SUDO
        new = _with_modules(cfg, chosen)
        _station_link(new, chosen)
        if "station" in chosen and "station" not in on and "server" in chosen:
            _link_station(new)
        got, owner = _ask_feature_settings(chosen, new)
        if got is None:
            output.out(f"Not applied: {owner} needs that setting.")
            return False, 0
        for key, value in got.items():
            modules.set_setting(new, key, value)
        try:
            modules.validate(new)
        except modules.ModuleError as e:
            output.error(f"{e}", "change the rows and apply again.")
            return False, 0
        if raw_apply is not None:
            return raw_apply(chosen, got), 0
        err = context._key_error(new, cfg)
        if err:
            output.error(f"{err}\nNothing was applied.")
            return False, 1
        try:
            with config.editing():      # only what this screen changed, over the settings as they are now
                new = config.with_changes(config.load(), cfg, new)
                err = context._plan_error(new)
                if err:
                    output.error(f"{err}\nNothing was applied.")
                    return False, 1
                config.save(new)
        except modules.ModuleError as exc:
            output.error(str(exc))
            return False, 1
        rc = context._run_apply(pairing=False)
        if rc == 0:
            output.out(f"Features applied: {short}.")
            address_cli.after_features(on, chosen, bool(short))
        return True, rc


def _features_screen(ui, cfg: dict, on=None, raw_apply=None, fresh=False) -> tuple[str, int]:
    on = frozenset(modules.enabled(cfg) if on is None else on)
    chosen, explicit, show = on, set(), True
    names = list(modules.MODULES)
    while True:
        ev = ui.choose(_features_checklist(on, chosen, explicit), show)
        show = True
        if ev[0] == "eof":
            raise _Ended
        if ev[0] == "toggle":
            for i in ev[1]:
                chosen, notes = modules.toggle(chosen, names[i])
                explicit.add(names[i])
                for note in notes:
                    ui.say(note)
                if names[i] == "enterprise" and "enterprise" in chosen - on:
                    ui.say(context._hub_catalogue()["features_enterprise_first_on"])
        elif ev[0] == "action":
            mode = {"h": "server", "w": "station", "b": "all-in-one"}[ev[1]]
            before = chosen
            chosen, notes = modules.preset(chosen, mode)
            explicit |= set(before) ^ set(chosen)
            for note in notes:
                ui.say(note)
        elif ev[0] == "save":
            done, rc = _apply_features(ui, config.load() if fresh else cfg, chosen, explicit, on, raw_apply)
            if done:
                return "applied", rc
            if rc:
                return "left", rc
        elif ev[0] == "leave":
            if chosen == on:
                return "left", 0
            _, short = _feature_plan(on, chosen, explicit)
            n = len([1 for x in names if (x in chosen) != (x in on)])
            yes = ui.yesno(f"Leave without applying {_changes_word(n)} ({short})?")
            if yes is None:
                raise _Ended
            if yes:
                return "discarded", 0


def _need_terminal(what: str) -> int | None:
    if output.numbered() or menu_ui._stdin_tty():
        return None
    output.error(
        f"{what} is a menu, and there is no terminal to ask on.",
        "run it again with --numbered, giving the answers on standard input.",
    )
    return output.USAGE


def _modules_menu(cfg: dict) -> int:
    with menu_ui.open_ui(common._ask, secret_input.ask) as ui:
        try:
            state, rc = _features_screen(ui, cfg)
        except _Ended:
            output.out("Input ended: nothing applied.")
            return output.CANCELLED
    if state == "discarded":
        output.out("Nothing applied.")
        return output.CANCELLED
    return rc


def _config_has_content() -> bool:
    f = config.paths().etc / "config.json"
    try:
        return bool(json.loads(f.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False


def cmd_modules_menu(raw: bool) -> int:
    """The Features checklist on its own."""
    stop = _need_terminal("modules menu")
    if stop is not None:
        return stop
    cfg = config.load()
    on = modules.enabled(cfg)
    if not raw:
        return _modules_menu(cfg)
    if not _config_has_content():
        on = modules.MODES["server"]
    result: dict = {}

    def keep(chosen, got) -> bool:
        trial = _with_modules(cfg, chosen)
        _station_link(trial, chosen)
        if {"server", "station"} <= set(chosen):
            _link_station(trial)
        for key, value in got.items():
            modules.set_setting(trial, key, value)
        try:
            modules.validate(trial)
        except modules.ModuleError as e:
            output.error(str(e), "change the selection and apply again (q leaves).")
            return False
        result.update(chosen=chosen, got=got)
        return True

    out = sys.stdout
    sys.stdout = sys.stderr
    try:
        with menu_ui.open_ui(common._ask, secret_input.ask, raw=True) as ui:
            try:
                state, _ = _features_screen(ui, cfg, on, keep)
            except _Ended:
                output.out("Input ended: nothing applied.")
                return output.CANCELLED
        if state == "discarded":
            output.out("Nothing applied.")
            return output.CANCELLED
        if state != "applied":
            return 1
    except KeyboardInterrupt:
        output.out("Stopped.")
        return output.INTERRUPTED
    finally:
        sys.stdout = out
    print(",".join(n for n in modules.MODULES if n in result["chosen"]))
    for key, value in result["got"].items():
        print(f"set {key}={value}")
    return 0


def _resolve_module_deps(on: set[str], name: str, want_on: bool, confirm) -> tuple[list[str], str | None]:
    if want_on:
        missing = modules.needs_closure([name], on)
        if missing:
            listed = ", ".join(missing)
            for m in missing:
                who = next((n for n in (name, *missing) if m in modules.MODULES[n].depends), name)
                if confirm is None or not confirm(
                    f"Also turn on {modules.MODULES[m].title}? {modules.MODULES[who].title} needs it."
                ):
                    return [], f"{name} needs {listed}\nfix: enable {listed} first"
            on |= set(missing)
            said = modules.change_note(name, True, missing)
        else:
            said = []
        on.add(name)
        return said, None
    deps = modules.dependents_closure(name, on)
    if deps:
        listed = ", ".join(deps)
        for d in deps:
            parent = next((n for n in (name, *deps) if n in modules.MODULES[d].depends), name)
            if confirm is None or not confirm(
                f"Also turn off {modules.MODULES[d].title}? It needs {modules.MODULES[parent].title}."
            ):
                return [], f"{listed} depend on {name}\nfix: disable {', '.join(reversed(deps))} first"
        on -= set(deps)
        said = modules.change_note(name, False, deps)
    else:
        said = []
    on.discard(name)
    return said, None


def _change_module(
    cfg: dict,
    name: str,
    want_on: bool,
    *,
    confirm=None,
    ask_address=None,
    ask_settings=None,
    server: str | None = None,
    notes: list[str] | None = None,
    show_plan=None,
) -> str | None:
    if name not in modules.MODULES:
        return f"unknown module {name!r}"
    on = set(modules.enabled(cfg))
    said, err = _resolve_module_deps(on, name, want_on, confirm)
    if err:
        return err
    new = _with_modules(cfg, on)
    if not {"server", "station"} <= on:
        modules.drop_local_station_link(new)
    if show_plan is not None:
        show_plan(modules.enabled(cfg), frozenset(on))
    if want_on and name == "station":
        if "server" in on:
            _link_station(new)
        elif server:
            new.setdefault("station", {})["allow"] = [server]
        elif _server_addr_missing(new) and ask_address is not None:
            addr = ask_address()
            if addr is None:
                return "station needs the server's address; unchanged"
            new.setdefault("station", {})["allow"] = [addr]
    if want_on and ask_settings is not None:
        err = ask_settings(new, on)
        if err:
            return err
    try:
        modules.validate(new)
    except modules.ModuleError as e:
        return str(e)
    cfg.clear()
    cfg.update(new)
    if notes is not None:
        notes.extend(said)
    return None
