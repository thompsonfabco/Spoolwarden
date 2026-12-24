"""Module registry and install modes (spec sections 2-3).

A module is a switchable part of the kit. `config.json` may carry
`"modules": {"<name>": true, ...}`; a missing key means the *server* mode,
which is exactly the kit as it was before modules existed.
"""
from __future__ import annotations

import copy
import ipaddress
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlparse

from . import hubport, pg_release
from .core.plugins import ModuleMeta, discover_plugins


class ModuleError(Exception):
    """The module/station settings are inconsistent."""


class DrainError(ModuleError):
    """Print management cannot be switched off or narrowed yet."""

    def __init__(self, message: str, stage: str):
        super().__init__(message)
        self.stage = stage      # "needed": not started; "pending": work left; "unknown": the database did not answer


@dataclass(frozen=True)
class Module:
    name: str
    title: str
    description: str
    units: tuple[str, ...]
    depends: tuple[str, ...]
    apt: tuple[str, ...]
    apt_lean: tuple[str, ...] = ()  # installed with --no-install-recommends (apply's apt_lean action)
    needs_text: str = ""            # extra "needs:" shown in the checklist that is not another module
    optional_ai: bool = False       # marked OPTIONAL AI in the checklist


def _m(name, title, description, units=(), depends=(), apt=(), apt_lean=(),
       needs_text="", optional_ai=False) -> Module:
    return Module(name, title, description, tuple(units), tuple(depends), tuple(apt), tuple(apt_lean),
                  needs_text, optional_ai)


def _from_meta(meta: ModuleMeta) -> Module:
    return Module(
        name=meta.name,
        title=meta.title,
        description=meta.description,
        units=tuple(meta.units),
        depends=tuple(meta.depends),
        apt=tuple(meta.apt),
        apt_lean=tuple(meta.apt_lean),
        needs_text=meta.needs_text,
        optional_ai=meta.optional_ai,
    )


_CORE_MODULES: tuple[Module, ...] = (  # the Hub service; the inventory is built in, not a module
    _m("server", "Hub service", "App server: pairing, inventory, API, avahi announcement",
       units=("filament-kit.service", "filament-kit-setup.socket"), apt=("avahi-daemon", "libnss-mdns")),
)

_BUILTIN_FALLBACK_MODULES: tuple[Module, ...] = (
    _m("ai_intake", "Label Reader: Cloud (Claude)", "Claude reads spool labels from photos (needs an Anthropic API key)",
       depends=("server",), needs_text="an Anthropic API key", optional_ai=True),
    _m("web", "Web access", "Browser UI and the MCP endpoint, on top of the server",
       units=("filament-kit-web.service",), depends=("server",)),
    _m("remote", "Remote access", "Public https name for the web UI (nginx, certbot)",
       depends=("web",), apt=("nginx", "certbot")),
    # orders needs Claude (ai_intake) even when the local reader is on: the order history goes only into Claude's
    # prompt; the local reader never gets it (reader contract v1). The decision of 2026-11-12.
    _m("orders", "Order history", "Order history file for the shop tools",
       depends=("ai_intake",), needs_text="order matching needs the Claude reader"),
    _m("updates", "Automatic updates", "Daily check for a new signed release; installs it and keeps the one before",
       units=("filament-kit-update.timer",)),
    # The reader itself is a separate program (its own repository and release, installed on request, or already
    # running on another machine); the kit only talks to it over HTTP (local_reader.py). Appended last: numbers
    # 1-13 keep their meaning in the checklist.
    _m("local_intake", "Label Reader: On this Hub", "A label reader on your own network reads spool photos, no cloud",
       depends=("server",), needs_text="the local reader service", optional_ai=True),
    _m("enterprise", "Enterprise", "Multi-user logins, custom roles, LDAP/LDAPS and SAML SSO, user activity tracking, and certificate management.",
       units=("filament-kit-egress.timer", "filament-kit-db-maint.timer", "filament-kit-ldap-sync.timer"), depends=("server",),
       apt=pg_release.BASE_PACKAGES),   # apply.plan adds the versioned ones
)

_CANONICAL_ORDER = (  # the order the checklist and the numbers in it keep
    "server", "ai_intake", "printers", "presets", "library", "backup",
    "station", "web", "remote", "orders", "updates", "klipper", "local_intake", "enterprise",
)


def _build_modules() -> tuple[dict[str, Module], frozenset[str]]:
    discovered = discover_plugins(include_entry_points=True)
    pool: dict[str, Module] = {m.name: m for m in _CORE_MODULES}
    for m in _BUILTIN_FALLBACK_MODULES:
        pool.setdefault(m.name, m)
    for name, plugin in discovered.items():
        pool[name] = _from_meta(plugin.meta)

    ordered: dict[str, Module] = {}
    for name in _CANONICAL_ORDER:
        if name in pool:
            ordered[name] = pool[name]
    for name, mod in pool.items():
        if name not in ordered:
            ordered[name] = mod

    base_opt_in = {"ai_intake", "web", "remote", "orders", "library", "updates", "klipper", "local_intake", "enterprise"}
    plugin_opt_in = {name for name, plugin in discovered.items() if plugin.meta.opt_in}
    return ordered, frozenset(base_opt_in | plugin_opt_in)


MODULES, OPT_IN = _build_modules()

MODES: dict[str, frozenset[str]] = {
    "server": frozenset(MODULES) - {"station"} - OPT_IN,
    "station": frozenset({"station"}),
    "all-in-one": frozenset(MODULES) - OPT_IN,
}

# The setup names of the Hub page and the command line (the design, command line, N27) beside the old words; the old
# word stays the canonical one (what the code and every stored value use).
MODE_ALIASES = {"hub": "server", "weigh-station": "station", "hub-with-weigh-station": "all-in-one"}


def canonical_mode(mode):
    """The old word for a setup given by either name; anything else comes back unchanged."""
    return MODE_ALIASES.get(mode, mode) if isinstance(mode, str) else mode


# A config without `modules` is an install from before modules: the server mode as it was then, AI intake and the library timer on.
LEGACY = MODES["server"] | {"ai_intake", "library"}
# On in addition to a mode's set without making the mode "custom" (the legacy set is still the server mode).
ADD_ONS = frozenset({"ai_intake", "library"})

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def enabled(cfg: dict) -> frozenset[str]:
    """Names switched on; missing/None `modules` is the server mode as it was before modules (`LEGACY`)."""
    mods = cfg.get("modules")
    if mods is None:
        return LEGACY
    return frozenset(n for n, v in mods.items() if v and n in MODULES)


def enterprise_disable_blocked(state) -> bool:
    """A missing record is allowed for the first settings save before installation."""
    from . import datastore_mode

    return (state.mode in (datastore_mode.ENTERPRISE_PG, datastore_mode.MIGRATING)
            or (state.mode == datastore_mode.RECOVERY_REQUIRED and state.reason != "record_missing"))


def check_enterprise_disable(cfg: dict, saved: dict | None = None) -> None:
    """Check a proposed settings change, leaving previews and already-saved settings alone."""
    from . import config, datastore_mode

    if "enterprise" in enabled(cfg):
        return
    state = datastore_mode.read_mode()
    if not enterprise_disable_blocked(state):
        return
    if "enterprise" in enabled(config.load() if saved is None else saved):
        if state.mode == datastore_mode.RECOVERY_REQUIRED:
            raise ModuleError(f"cannot turn Enterprise off during recovery ({state.reason}). {state.action}")
        message = "turning Enterprise off after the move to PostgreSQL is the uninstall flow"
        if state.reason:
            message += f" ({state.reason}). {state.action}"
        raise ModuleError(message)


def save_enterprise(on: bool) -> None:
    """Save the Enterprise module as on or off and nothing else: for a switch on that stops and is taken up again."""
    from . import config

    with config.editing():
        cfg = config.load()
        names = enabled(cfg)
        cfg["modules"] = module_map(names | {"enterprise"} if on else names - {"enterprise"}, cfg)
        config.save(cfg)


# Modules newer than an earlier release, with the version that added them. That release's `validate` refuses the
# name even when false, and `update --rollback` ends in its `modules apply`.
NEWER: dict[str, tuple[int, int, int]] = {"klipper": (0, 4, 0), "local_intake": (0, 5, 3), "enterprise": (0, 7, 0),
                                         "environment_monitoring": (0, 7, 6), "print_management": (0, 7, 6)}  # Omit new opt-ins on rollback.


def module_map(on, before: dict | None = None) -> dict[str, bool]:
    """The `modules` map to write for the set `on`, replacing the one in config `before`: every module true or
    false, as always, except that a module in NEWER that is off and was never named in `before` stays out, so a
    rollback to a release without it can still read the config."""
    on = set(on)
    mods = (before or {}).get("modules") if isinstance(before, dict) else None
    named = set(mods) if isinstance(mods, dict) else set()
    return {n: n in on for n in MODULES if n in on or n not in NEWER or n in named}


def mode_of(on: frozenset[str]) -> str:
    for name, members in MODES.items():
        if on == members or (on - ADD_ONS == members and "server" in members):
            return name
    return "custom"


def drop_local_station_link(cfg: dict) -> None:
    """Unset station.url (in place) when it is the loopback link to a local station; a remote url stays.

    Without both server and station on, that link points at a station that is stopped: status would
    FAIL and /api/station answer 503, where spec section 3 wants the url unset (409 module_off)."""
    st = cfg.get("station")
    if isinstance(st, dict) and st.get("url") and urlparse(str(st["url"])).hostname in _LOCAL_HOSTS:
        st["url"] = None


def set_mode(cfg: dict, mode: str, say: Callable[[str], None] | None = print) -> dict:
    """Copy of cfg with `mode`'s module set (and the station link for all-in-one). Opt-in modules switched on by
    hand stay on (C-I3: a mode never turns them on or off), except those whose dependencies the new mode removes;
    those are named through `say`."""
    mode = canonical_mode(mode)
    if mode not in MODES:
        raise ModuleError(f"unknown mode {mode!r}")
    out = copy.deepcopy(cfg)
    # An empty cfg is a new install (nothing was on); a filled one without `modules` is a legacy install.
    legacy = cfg.get("modules") is None and bool(cfg)
    was = enabled(cfg) if cfg.get("modules") is not None or cfg else frozenset()
    if legacy and mode == "station":
        was = was - {"library"}
    on = set(MODES[mode])
    dropped = []
    for n in MODULES:                       # registry order: web before remote, so remote sees web's outcome
        if n in OPT_IN and n in was:
            if all(d in on for d in MODULES[n].depends):
                on.add(n)
            else:
                dropped.append(n)
    out["modules"] = module_map(on, cfg)
    choose_inventory(out, on, cfg)
    if dropped and say is not None:
        say(f"Mode {mode}: turned off {', '.join(dropped)} (they need features this mode does not have).")
    if mode == "all-in-one":
        st = out.setdefault("station", {})
        st["allow"] = ["127.0.0.1"]
        st["url"] = "http://127.0.0.1:5003"
    else:
        drop_local_station_link(out)
    return out


def choose_inventory(cfg: dict, on, before: dict | None = None) -> None:
    """Set (in place) the inventory the settings need for the features `on`: a Hub with none chosen gets the built-in
    one (a new install, or a Weigh Station that gains the Hub service), and a Weigh Station alone drops it, so the
    settings stay valid. `before` is the settings as they were before the features changed (`cfg` itself when not
    given): settings that name Spoolman are never rewritten to the built-in inventory (nothing would import the stock),
    the change is refused with the recovery line."""
    from .inventory_backends import RECOVERY_LINE, names_spoolman

    if "server" in on:
        if names_spoolman(cfg if before is None else before):
            raise ModuleError(RECOVERY_LINE)
        if cfg.get("inventory_backend") is None:
            native_settings(cfg)
    elif cfg.get("inventory_backend") == "native":
        del cfg["inventory_backend"]


def native_settings(cfg: dict) -> None:
    """Set (in place) the settings of the built-in inventory: the backend and both address keys with one value, so a
    rollback to 0.7.x finds the key it reads (D10)."""
    from .inventory_backends import NATIVE_URL

    cfg["inventory_backend"] = "native"
    cfg["spoolman_url"] = NATIVE_URL
    cfg["inventory_url"] = NATIVE_URL


def dependents(name: str, on: frozenset[str]) -> list[str]:
    """Enabled modules (registry order) that depend on `name`."""
    return [n for n, m in MODULES.items() if n in on and name in m.depends]


def _bad_allow(entry) -> bool:
    s = str(entry).strip()
    if not s or "/" in s or "*" in s:
        return True
    try:
        return ipaddress.ip_address(s).is_unspecified
    except ValueError:
        return False  # a host name; resolved to a single address at apply time


def _validate_module_config(cfg: dict, on: frozenset[str]) -> None:
    """Only trusted built-in modules may contribute configuration validation."""
    plugins = discover_plugins(include_entry_points=False)
    for name in MODULES:
        plugin = plugins.get(name)
        if name in on and plugin is not None and plugin.trusted:
            for validator in plugin.config_validators:
                validator(copy.deepcopy(cfg))


def validate(cfg: dict) -> None:
    """Raise ModuleError naming the first problem."""
    from .inventory_backends import RECOVERY_LINE, names_spoolman

    # a remote spoolman_url alone matters only where the Hub runs (a Weigh Station never reads it); an explicit Spoolman always refuses
    hub = "server" in enabled(cfg)  # whether the remote-address rule applies
    if names_spoolman(cfg, remote_counts=hub):
        raise ModuleError(RECOVERY_LINE)    # first: the 0.8 program cannot run Spoolman (plan 2.7), whatever else is set
    mods = cfg.get("modules")
    if mods:
        for n in mods:
            if n not in MODULES and not (n == "spoolman" and not mods[n]):  # an old settings file names it as off
                raise ModuleError(f"unknown feature {n!r}")
    on = enabled(cfg)
    for n in MODULES:
        if n in on:
            for dep in MODULES[n].depends:
                if dep not in on:
                    why = f" ({MODULES[n].needs_text})" if n == "orders" else ""
                    raise ModuleError(f"{n} needs {dep}{why}")
    if "remote" in on and hubport.remote_conflict(cfg):       # refused before anything is changed
        raise ModuleError(f"{hubport.TEXT_REMOTE_REFUSAL_SHORT}; fix: {hubport.TEXT_REMOTE_FIX}")
    if "web" in on or "remote" in on:  # the web unit is the OAuth issuer, remote or not
        pu = urlparse(str((cfg.get("web") or {}).get("public_url") or ""))
        if pu.scheme != "https" or not pu.hostname:
            who = "web" if "web" in on else "remote"
            raise ModuleError(f"{who} needs web.public_url set to the https address people will use "
                              "(e.g. https://mcp.example.com/filament)")
    if "web" in on:                             # A-M5: a bad entry would crash the web unit on every start
        lan = (cfg.get("web") or {}).get("lan")
        if not isinstance(lan, list):
            raise ModuleError("web.lan must be a list of networks such as 192.168.1.0/24")
        for entry in lan:
            try:
                ipaddress.ip_network(str(entry) if isinstance(entry, str) else "", strict=False)
            except ValueError:
                raise ModuleError(f"web.lan entry {entry!r} is not a network such as 192.168.1.0/24") from None
    _validate_module_config(cfg, on)
    from . import rules

    try:
        if cfg.get("operational_rules"):
            actions = rules.configured_registry(cfg)
            rules.decode_rules(cfg["operational_rules"], actions)
            from .rule_execution import configured_registry
            configured_registry(cfg, actions)
        from .core.maintenance import configured_checks, configured_tasks
        configured_checks(cfg)
        configured_tasks(cfg)
        telemetry_options = cfg.get("telemetry", {})
        if not isinstance(telemetry_options, dict) or ("humidity_history" in telemetry_options and type(telemetry_options["humidity_history"]) is not bool):
            raise ValueError("telemetry.humidity_history must be true or false")
    except ValueError as exc:
        raise ModuleError(str(exc)) from None
    from .inventory_backends import validate_selection

    try:
        validate_selection(cfg, remote_counts="server" in on)
        if cfg.get("inventory_backend") == "native" and "server" not in on:
            raise ValueError("native inventory requires the server feature on")
    except ValueError as exc:
        raise ModuleError(str(exc)) from None
    allow = (cfg.get("station") or {}).get("allow") or []
    for entry in allow:
        if _bad_allow(entry):
            raise ModuleError(
                f"station.allow entry {entry!r} must be a single address or host name")
    # A station without a local server answers the server's machine; loopback alone would answer nobody.
    if "station" in on and "server" not in on:
        if not any(str(e).strip() not in _LOCAL_HOSTS for e in allow):
            raise ModuleError(
                "station without the server feature needs the server's address in station.allow; "
                "fix: pass --server <name-or-IP> (modules set station --server X)")


# ---------- the checklist menu (spec R section 2.3) ----------

def needs_of(name: str) -> list[str]:
    """What `name` needs, for display: its module dependencies, then its free-text needs."""
    m = MODULES[name]
    out = list(m.depends)
    if m.needs_text:
        out.append(m.needs_text)
    return out


def needs_closure(names, on=frozenset()) -> list[str]:
    """Modules (registry order) that must also be on for `names`, not counting those already in `on`/`names`."""
    chosen = set(names)
    want = set(chosen)
    todo = list(chosen)
    while todo:
        for d in MODULES[todo.pop()].depends:
            if d not in want:
                want.add(d)
                todo.append(d)
    return [n for n in MODULES if n in want and n not in on and n not in chosen]


def dependents_closure(name: str, on) -> list[str]:
    """Enabled modules (registry order) that need `name`, directly or through another module."""
    gone = {name}
    changed = True
    while changed:
        changed = False
        for n, m in MODULES.items():
            if n in on and n not in gone and gone & set(m.depends):
                gone.add(n)
                changed = True
    return [n for n in MODULES if n in gone and n != name]


def _plain_name(name: str) -> str:
    """A module's plain name with the key the commands take beside it (RTA-X0222)."""
    return f"{MODULES[name].title} ({name})" if name in MODULES else name


def change_note(name: str, turned_on: bool, others) -> list[str]:
    """The sentence every way of switching a module prints, when it took others with it."""
    if not others:
        return []
    listed = ", ".join(_plain_name(n) for n in others)
    return [f"Turned on {_plain_name(name)}; it needs {listed}, now on too." if turned_on
            else f"Turned off {_plain_name(name)}; that also turns off: {listed}."]


# what a switch-off keeps, per module: the stable text key the page translates and the English sentence after the
# module's title (apply/plan.py: an off module's units are disabled; Enterprise's cluster is stopped, not dropped;
# Remote access removes only the router route it made); a module not listed keeps its settings and data
_KEPT = {
    "enterprise": ("module_kept_enterprise", "the Enterprise database (users, roles, policy and audit history) is kept "
                                             "and stopped, not deleted; turning it back on uses it again."),
    "remote": ("module_kept_remote", "its settings, nginx and the certificates stay; only the router route this Hub "
                                     "made is removed; turning it back on uses them again."),
}
# what every module not in _KEPT keeps: its key and sentence
_KEPT_OTHER = ("module_kept_settings", "its settings and data stay on the Hub; turning it back on uses them again.")


def kept_note(names) -> list[dict]:
    """One entry per module in `names` (registry order) saying what stays on the Hub when it is turned off: the
    feature preview's `kept`, shown in the Turn-off drawer (RTA-X0226). `key` is stable for the page to translate;
    `text` is the English sentence with the module's title."""
    out = []
    for n, m in MODULES.items():
        if n in names:
            key, rest = _KEPT.get(n, _KEPT_OTHER)
            out.append({"module": n, "key": key, "text": f"{m.title}: {rest}"})
    return out


def toggle(on, name: str) -> tuple[frozenset[str], list[str]]:
    """Flip `name`. On: its needs go on too; off: whatever needs it goes off. Returns (new set, messages)."""
    if name not in MODULES:
        raise ModuleError(f"unknown feature {name!r}")
    on = frozenset(on)
    if name in on:
        gone = dependents_closure(name, on)
        return on - set(gone) - {name}, change_note(name, False, gone)
    extra = needs_closure([name], on)
    return on | {name} | set(extra), change_note(name, True, extra)


def preset(on, mode: str) -> tuple[frozenset[str], list[str]]:
    """The module set of install mode `mode`, keeping opt-ins already on (as set_mode does)."""
    mode = canonical_mode(mode)
    notes: list[str] = []
    cfg = set_mode({"inventory_backend": "native", "modules": {n: True for n in on}}, mode, say=notes.append)
    result = enabled(cfg)
    if mode == "station" and frozenset(on) == LEGACY:     # set_mode's rule for a legacy config going to station
        result = result - {"library"}
    return result, notes


def menu_lines(cfg: dict, on=None) -> list[str]:
    """The checklist, one line per module in registry order. `on` overrides the set read from cfg."""
    on = enabled(cfg) if on is None else frozenset(on)
    width = max(len(n) for n in MODULES)
    dw = max(len(m.description) for m in MODULES.values())
    lines = []
    for i, (n, m) in enumerate(MODULES.items(), 1):
        line = f" [{'x' if n in on else ' '}] {i:>2} {n:<{width}}  {m.description:<{dw}}"
        needs = needs_of(n)
        if needs:
            line += "  needs: " + ", ".join(needs)
        if m.optional_ai:
            line += "   OPTIONAL AI"
        lines.append(line.rstrip())
    return lines


def close_selection(names) -> tuple[frozenset[str], list[str]]:
    """A name list (e.g. --modules a,b) plus everything it needs; unknown names raise ModuleError."""
    names = [n.strip() for n in names if n.strip()]
    for n in names:
        if n not in MODULES:
            raise ModuleError(f"unknown feature {n!r}")
    extra = needs_closure(names)
    notes = [f"{', '.join(extra)} also turned on (needed by the features you chose)."] if extra else []
    return frozenset(names) | set(extra), notes


# ---------- settings a module needs before it can start (asked in the checklist) ----------

def _lookup(cfg: dict, key: str):
    cur = cfg
    for part in key.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return cur


def set_setting(cfg: dict, key: str, value: str) -> None:
    """Store a collected setting in cfg (in place). station.allow is a one-address list."""
    parts = key.split(".")
    cur = cfg
    for part in parts[:-1]:
        if not isinstance(cur.get(part), dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = [value] if key == "station.allow" else value


def _not_a_remote_url(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return not host or host in _LOCAL_HOSTS


def needs_spoolman_url(on, cfg: dict) -> bool:
    """Always False: the built-in inventory needs no address from the person (kept for callers that still ask)."""
    return False


def orders_file_error(value: str) -> str | None:
    """None when `value` is an existing .json file in the Hub's state folder, else what is wrong."""
    from pathlib import Path
    from . import config
    state = config.paths().state.resolve()
    p = Path(value)
    try:
        real = p.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        real = None
    if (not p.is_absolute() or p.suffix.lower() != ".json" or real is None or not real.is_file()
            or state not in real.parents):
        return f"orders.file must be an existing .json file in {state}"
    return None


def check_setting(key: str, value: str) -> str | None:
    """Error text for a bad value, or None."""
    value = value.strip()
    if key == "web.public_url":
        pu = urlparse(value)
        if pu.scheme != "https" or not pu.hostname:
            return "Give the https address people will use, e.g. https://mcp.example.com/filament"
    elif key == "orders.file":
        if not value:
            return "Give the path of the order history file."
    elif key == "station.allow":
        if _bad_allow(value):
            return "Enter a single address or host name, not a range or wildcard."
        if value in _LOCAL_HOSTS:
            return "A station without a local server needs the address of the machine the server runs on."
    return None


_SETTING_PROMPTS = {  # the question each missing setting is asked with
    "web.public_url": "web needs its public https address (e.g. https://mcp.example.com/filament): ",
    "orders.file": "orders needs the path of the order history file: ",
    "station.allow": "station without the server needs the server's address (IP or host name): ",
}


def missing_settings(on, cfg: dict) -> list[str]:
    """Setting keys (stable order) that modules in `on` need and cfg does not have yet."""
    out = []
    if ("web" in on or "remote" in on) and check_setting("web.public_url", str(_lookup(cfg, "web.public_url") or "")):
        out.append("web.public_url")
    if "orders" in on and not _lookup(cfg, "orders.file"):
        out.append("orders.file")
    if "station" in on and "server" not in on:
        allow = _lookup(cfg, "station.allow") or []
        if not any(str(e).strip() not in _LOCAL_HOSTS for e in allow):
            out.append("station.allow")
    return out


def collect_settings(on, cfg: dict, ask: Callable[[str], str | None],
                     say: Callable[[str], None] = print, skip=(), also=()) -> dict[str, str] | None:
    """Ask for each missing setting (not those in `skip`, and those in `also`), validating the answer; returns
    {key: value}. A blank answer (or EOF) gives None: the caller goes back to the checklist."""
    got: dict[str, str] = {}
    work = copy.deepcopy(cfg)
    for key in [*missing_settings(on, work), *also]:
        if key in skip:
            continue
        while True:
            raw = ask(_SETTING_PROMPTS[key])
            if raw is None or not raw.strip():
                return None
            err = check_setting(key, raw)
            if err:
                say(err)
                continue
            got[key] = raw.strip()
            set_setting(work, key, raw.strip())
            break
    return got
