"""The database-held settings that only `spoolwarden config set` changes (D754, F97).

In ENTERPRISE_PG a settings file's value of a database key is not read (`config.load_raw`), so every such key needs a
way in: a page, a command of its own, or an entry here. Each entry checks a value the way the code that loads it reads
it, and names what has to happen before the change is in effect. `OTHER_WAYS` names the keys changed elsewhere."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlparse

from .hostlayout import HUB_UNIT, WEB_UNIT

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")    # an "owner/name" release repository

# what a saved change still needs, as the sentence printed after it
NOW = "It is in effect now."   # nothing to do
NEXT_CHECK = "It is used at the next check."   # read by the next update check
RESTART_HUB = f"To have it take effect, run: sudo systemctl restart {HUB_UNIT.removesuffix('.service')}"   # read when the Hub starts
RESTART_WEB = f"To have it take effect, run: sudo systemctl restart {WEB_UNIT.removesuffix('.service')}"   # read when the web unit starts
APPLY = "To have it take effect, run: sudo spoolwarden features apply"   # written into the system by the apply
BUILD = "To have it take effect, run: sudo spoolwarden presets build"   # read by the preset build


@dataclass(frozen=True)
class SettingKey:
    """One key: how its value is typed, the check it must pass and what a saved change still needs."""

    kind: str                              # "bool", "int", "text" or "json": how the typed value is read
    check: Callable[[object, dict], None]  # raises ValueError saying what is expected; gets the value and the settings
    expected: str                          # what a value of this key is, for the refusal of one that cannot be read
    after: str                             # the sentence after a saved change (one of the above)
    optional: bool = False                 # "null" takes the key back to its default


def _need(ok: bool, expected: str) -> None:
    if not ok:
        raise ValueError(expected)


def _is_bool(value, _cfg) -> None:
    _need(type(value) is bool, "on or off")


def _text(expected: str, ok: Callable[[str], bool]) -> Callable[[object, dict], None]:
    def check(value, _cfg) -> None:
        _need(isinstance(value, str) and bool(value.strip()) and ok(value), expected)

    return check


def _web_url(value: str, schemes: tuple[str, ...] = ("http", "https")) -> bool:
    u = urlparse(value)
    return u.scheme in schemes and bool(u.hostname)


def _schedule(names) -> Callable[[object, dict], None]:
    expected = "one of: " + ", ".join(names)      # the refusal's text

    def check(value, _cfg) -> None:
        _need(isinstance(value, str) and value in names, expected)

    return check


def _hostname(value, cfg) -> None:
    from . import remote
    _need(isinstance(value, str) and bool(remote._HOST.match(value.lower())), "a host name such as hub.example.com")
    public = urlparse(str((cfg.get("web") or {}).get("public_url") or "")).hostname
    _need(not public or value.lower() == public.lower(), f"the host of web.public_url, {public}")


def _email(value, _cfg) -> None:
    from . import remote
    _need(isinstance(value, str) and bool(remote._EMAIL.match(value)), "an email address")


def _acme_window(value, _cfg) -> None:
    from . import remote
    m = remote._WINDOW.match(value.strip()) if isinstance(value, str) else None
    _need(bool(m) and int(m.group(1)) <= 23 and int(m.group(2)) <= 59, "a time, HH:MM or HH:MM Zone/Name")


def _tag_sources(value, _cfg) -> None:
    expected = 'a list such as [{"name": "bench", "url": "http://bench.local/last-tag"}]'
    _need(isinstance(value, list) and all(
        isinstance(s, dict) and set(s) <= {"name", "url"} and isinstance(s.get("url"), str) and _web_url(s["url"])
        and isinstance(s.get("name", ""), str) for s in value), expected)


def _slicer_printers(value, _cfg) -> None:
    from .profiles import generate
    _need(isinstance(value, list), "a list of printers")
    problems = generate.orca_printers([], value)[1]      # the preset build's own reading of the list
    _need(not problems, "a list of printers; " + "; ".join(
        p.removeprefix("config ").removesuffix("; ignored") for p in problems))


def _nozzles(value, _cfg) -> None:
    from .profiles import generate
    _need(isinstance(value, list) and not generate.orca_printers([], [], bambu_nozzles=value)[1],
          'a non-empty list of sizes such as ["0.4", "0.6"]')


def _tare_hints(value, _cfg) -> None:
    _need(isinstance(value, dict) and all(
        type(g) in (int, float) and g >= 0 for g in value.values()),
        'an object of brand and empty-spool grams, such as {"Sunlu": 137}')


def _keep_days(value, _cfg) -> None:
    from . import config
    low, high = config.KEEP_DAYS_MIN, config.KEEP_DAYS_MAX
    _need(type(value) is int and low <= value <= high, f"a whole number of days from {low} to {high}")


def _operational_rules(value, cfg) -> None:
    from . import rule_execution, rules
    _need(isinstance(value, list), "a list of rules")
    try:
        actions = rules.configured_registry(cfg)
        rules.decode_rules(value, actions)
        rule_execution.configured_registry(cfg, actions)
    except ValueError as e:
        raise ValueError(f"a list of rules; {e}") from None


def _print_management(field: str) -> Callable[[object, dict], None]:
    def check(value, cfg) -> None:
        from .plugins.print_management import service
        from .modules import ModuleError
        try:
            service._options({**cfg, "print_management": {**(cfg.get("print_management") or {}), field: value}})
        except ModuleError as e:
            raise ValueError(f"a value print management accepts ({e})") from None

    return check


def _library_schedule(value, cfg) -> None:
    from . import library
    _schedule(tuple(library.SCHEDULES))(value, cfg)


def _updates_schedule(value, cfg) -> None:
    from . import updates
    _schedule(tuple(updates.SCHEDULES))(value, cfg)


_ABSOLUTE = _text("the full path of a file, such as /srv/orders.json", lambda v: v.startswith("/"))   # check of a file path
_HTTPS = _text("an https address", lambda v: _web_url(v, ("https",)))   # check of an https address
_REPOSITORY = _text("a repository, owner/name", lambda v: bool(_REPO.fullmatch(v)))   # check of a repository name


def _key(kind: str, check, expected: str, after: str, optional: bool = False) -> SettingKey:
    return SettingKey(kind, check, expected, after, optional)


KEYS: dict[str, SettingKey] = {       # every database key with no page or command of its own
    "web.push": _key("bool", _is_bool, "on or off", RESTART_WEB),
    "remote.hostname": _key("text", _hostname, "a host name", APPLY, True),
    "remote.email": _key("text", _email, "an email address", APPLY, True),
    "remote.acme_window": _key("text", _acme_window, "a time, HH:MM", APPLY, True),
    "library.url": _key("text", _text("an http or https address", _web_url), "an address", NEXT_CHECK, True),
    "library.schedule": _key("text", _library_schedule, "a schedule", NOW),
    "orders.file": _key("text", _ABSOLUTE, "a full path", NOW, True),
    "tag_sources": _key("json", _tag_sources, "a list of readers, as JSON", NOW),
    "slicer_printers": _key("json", _slicer_printers, "a list of printers, as JSON", BUILD),
    "presets_orca": _key("bool", _is_bool, "on or off", BUILD),
    "presets_orca_nozzles": _key("json", _nozzles, 'a list of sizes, as JSON such as ["0.4"]', BUILD, True),
    "auto_remap": _key("bool", _is_bool, "on or off", NOW),
    "intake.tare_hints": _key("json", _tare_hints, "an object of brand and grams, as JSON", NOW),
    "intake.model": _key("text", _text("a model name", lambda v: len(v) <= 100), "a model name", NOW, True),
    "local_intake.repo": _key("text", _REPOSITORY, "a repository", NOW, True),
    "local_intake.api": _key("text", _HTTPS, "an address", NOW, True),
    "local_intake.token_file": _key("text", _ABSOLUTE, "a full path", NOW, True),
    "web_instructions": _key("text", _text("the text to show", lambda v: True), "text", NOW, True),
    "events.keep_days": _key("int", _keep_days, "a whole number of days", NOW),
    "updates.schedule": _key("text", _updates_schedule, "a schedule", NEXT_CHECK),
    "updates.repo": _key("text", _REPOSITORY, "a repository", NEXT_CHECK, True),
    "updates.api": _key("text", _HTTPS, "an address", NEXT_CHECK, True),
    "updates.token_file": _key("text", _ABSOLUTE, "a full path", NEXT_CHECK, True),
    "telemetry.humidity_history": _key("bool", _is_bool, "on or off", RESTART_HUB),
    "operational_rules": _key("json", _operational_rules, "a list of rules, as JSON", RESTART_HUB),
    "print_management.profile": _key("text", _print_management("profile"), "a profile name", NOW),
    "print_management.draining": _key("bool", _print_management("draining"), "on or off", NOW),
    "print_management.extensions": _key("json", _print_management("extensions"), "a list, as JSON", NOW),
}

OTHER_WAYS: dict[str, str] = {        # database keys `config set` does not take: where each is changed instead
    "locations": "sudo spoolwarden locations",
    "placement": "sudo spoolwarden locations",
    "printers": "sudo spoolwarden printer",
    "web.lan": "the setup page",
}


def parse(key: str, raw: str) -> object:
    """`raw` as typed for `key` read into its value (None for "null" on an optional key); ValueError says what is
    expected."""
    spec = KEYS[key]
    word = raw.strip()
    if spec.optional and word.lower() == "null":
        return None
    if spec.kind == "bool":
        if word.lower() in ("on", "true", "yes", "1"):
            return True
        if word.lower() in ("off", "false", "no", "0"):
            return False
        raise ValueError("on or off")
    if spec.kind == "int":
        _need(bool(re.fullmatch(r"-?\d{1,9}", word)), spec.expected)
        return int(word)
    if spec.kind == "json":
        try:
            return json.loads(word)
        except (ValueError, RecursionError):
            raise ValueError(spec.expected) from None
    return word


def value_of(cfg: dict, key: str) -> object:
    """The value of the dotted `key` in `cfg`, None when it is not there."""
    cur: object = cfg
    for part in key.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return cur


def put(cfg: dict, key: str, value: object) -> None:
    """Set the dotted `key` (at most one level down) in `cfg`; None removes it, so its default applies."""
    *parents, name = key.split(".")
    cur = cfg
    for part in parents:
        if not isinstance(cur.get(part), dict):
            cur[part] = {}
        cur = cur[part]
    if value is None:
        cur.pop(name, None)
    else:
        cur[name] = value
