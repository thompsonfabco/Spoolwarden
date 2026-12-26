"""The database-held settings that only `spoolwarden config set` changes (D754, F97).

In ENTERPRISE_PG a settings file's value of a database key is not read (`config.load_raw`), so every such key needs a
way in: a page, a command of its own, or an entry here. Each entry checks a value the way the code that loads it reads
it, and names what has to happen before the change is in effect. `OTHER_WAYS` names the keys changed elsewhere."""
from __future__ import annotations

import json
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlparse

from .hostlayout import HUB_UNIT, WEB_UNIT

_REPO = re.compile(r"(?!\.\.?/)[A-Za-z0-9_.-]+/(?!\.\.?$)[A-Za-z0-9_.-]+")   # an "owner/name" repository, no "." or ".." part

# what a saved change still needs, as the sentence printed after it
NOW = "It is in effect now."   # nothing to do
NEXT_CHECK = "It is used at the next check."   # read by the next update check
RESTART_HUB = f"To have it take effect, run: sudo systemctl restart {HUB_UNIT.removesuffix('.service')}"   # read when the Hub starts
RESTART_WEB = f"To have it take effect, run: sudo systemctl restart {WEB_UNIT.removesuffix('.service')}"   # read when the web unit starts
APPLY = "To have it take effect, run: sudo spoolwarden features apply"   # written into the system by the apply
BUILD_COMMAND = "sudo spoolwarden presets build"   # builds the Slicer presets now
BUILD = f"To have it take effect, run: {BUILD_COMMAND}"   # read by the preset build
RESTART_PUSH = ("To have it take effect, install the push package (pip install 'spoolwarden[push]'), let the web service "   # web.push on
                f"reach the push services (sudo systemctl edit {WEB_UNIT.removesuffix('.service')}, then under [Service] add "
                f"IPAddressAllow=any), and run: sudo systemctl restart {WEB_UNIT.removesuffix('.service')}")
TARES = f"Label reads use it now. For the connector's text, run: sudo systemctl restart {WEB_UNIT.removesuffix('.service')}"   # intake.tare_hints
CLEANUP = ("It counts from the next daily cleanup; with Enterprise on, audit records in the database are kept for at least "   # events.keep_days
           "365 days.")
POLICY_DECIDES = ("a saved Enterprise policy decides how long records are kept; change it on the page Enterprise > SIEM "   # events.keep_days refused
                  "Forwarding.")
WARNING = ("Warning: this setting changes where the Hub gets program files from, or what can reach it from outside; "   # printed for source and exposure keys
           "check that this is what you want.")


CODE_OFF_WARNING = ("Warning: with the setup code off, anyone who reaches the Hub page from the home network can change "   # require_code off
                    "this Hub without signing in.")


class Refused(ValueError):
    """A value refused with a whole sentence, not with what was expected."""


@dataclass(frozen=True)
class SettingKey:
    """One key: how its value is typed, the check it must pass and what a saved change still needs."""

    kind: str                              # "bool", "int", "text" or "json": how the typed value is read
    check: Callable[[object, dict], None]  # raises ValueError saying what is expected; gets the value and the settings
    expected: str                          # what a value of this key is, for the refusal of one that cannot be read
    after: str                             # the sentence after a saved change (one of the above)
    optional: bool = False                 # "null" takes the key back to its default
    off_after: str = ""                    # the sentence after turning it off, when it differs from `after`
    warn: bool = False                     # the value points at a program source or opens the Hub outwards
    off_warning: str = ""                  # the warning printed when it is turned off
    warn_off: bool = False                 # it is turning the key off that opens the Hub outwards


def _need(ok: bool, expected: str) -> None:
    if not ok:
        raise ValueError(expected)


def _is_bool(value, _cfg) -> None:
    _need(type(value) is bool, "on or off")


def _private_only(value, cfg) -> None:
    from . import hostaddr
    _is_bool(value, cfg)
    if value is False and hostaddr.enterprise_holds(cfg):
        raise Refused("it cannot be turned off while Enterprise is on.")


def _text(expected: str, ok: Callable[[str], bool]) -> Callable[[object, dict], None]:
    def check(value, _cfg) -> None:
        _need(isinstance(value, str) and bool(value.strip()) and ok(value), expected)

    return check


def _web_url(value: str, schemes: tuple[str, ...] = ("http", "https")) -> bool:
    try:
        u = urlparse(value)
        return u.scheme in schemes and bool(u.hostname)
    except ValueError:
        return False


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
    _need(isinstance(value, str) and remote.window_ok(value),
          "a time, HH:MM or HH:MM Zone/Name, with a time zone this system knows")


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


def _code_tries(value, _cfg) -> None:
    from . import security_limits as limits
    _need(limits.code_tries_ok(value), f"0, or a whole number from {limits.CODE_TRIES_MIN} to {limits.CODE_TRIES_MAX}")


def _trusted_days(value, _cfg) -> None:
    from . import security_limits as limits
    _need(limits.trusted_days_ok(value),
          f"a whole number of days from {limits.TRUSTED_DAYS_MIN} to {limits.TRUSTED_DAYS_MAX}")


def _login_tries(value, _cfg) -> None:
    from . import security_limits as limits
    _need(limits.login_tries_ok(value), f"0, or a whole number from {limits.LOGIN_TRIES_MIN} to {limits.LOGIN_TRIES_MAX}")


def _connector_days(value, _cfg) -> None:
    from . import security_limits as limits
    _need(limits.connector_days_ok(value),
          f"a whole number of days from {limits.CONNECTOR_DAYS_MIN} to {limits.CONNECTOR_DAYS_MAX}")


def _policy_decides(cfg: dict) -> bool:
    """Whether a saved Enterprise policy sets how long records are kept: one is saved, and the settings are in the
    database, or in files beside it with the Enterprise module on."""
    from . import datastore_mode, enterprise
    mode = datastore_mode.read_mode().mode
    if mode != datastore_mode.ENTERPRISE_PG and not (mode == datastore_mode.LEGACY_SPLIT and enterprise.is_enabled(cfg)):
        return False
    from .enterprise import policy
    from .enterprise.store.errors import StoreUnavailable
    try:
        return policy.public_policy(apply_break_glass=False).version > 0
    except StoreUnavailable as e:
        if e.reason == "policy_missing":      # no policy was ever saved
            return False
        raise


def _require_code(value, cfg) -> None:
    """With Enterprise on the setup code is not turned off, as on the page: the policy decides, and a value saved now
    would count once Enterprise is removed."""
    from . import enterprise, modules
    _is_bool(value, cfg)
    if value is False and enterprise.auth_enabled(on="enterprise" in modules.enabled(cfg)):
        raise Refused("is set by Enterprise policy")


def _keep_days(value, cfg) -> None:
    from . import config
    if _policy_decides(cfg):
        raise Refused(POLICY_DECIDES)
    low, high = config.KEEP_DAYS_MIN, config.KEEP_DAYS_MAX
    _need(type(value) is int and low <= value <= high, f"a whole number of days from {low} to {high}")


def _device_idle_days(value, _cfg) -> None:
    _need(type(value) is int and (value == 0 or 7 <= value <= 730), "0 (off) or a number of days from 7 to 730")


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


def _library_url(value, _cfg) -> None:
    from . import library
    _need(isinstance(value, str) and bool(value.strip()), "an address")
    try:
        library._check_url(value)             # the reader's own rule
    except library.LibraryError as e:
        raise ValueError(f"an address the library accepts ({e})") from None


def _orders_file(value, _cfg) -> None:
    from . import modules
    problem = modules.orders_file_error(value) if isinstance(value, str) else "orders.file must be a full path"
    _need(not problem, str(problem).split("must be ", 1)[-1])


def _updates_schedule(value, cfg) -> None:
    from . import updates
    _schedule(tuple(updates.SCHEDULES))(value, cfg)


_ABSOLUTE = _text("the full path of a file, such as /srv/orders.json", lambda v: v.startswith("/"))   # check of a file path
_HTTPS = _text("an https address", lambda v: _web_url(v, ("https",)))   # check of an https address
_REPOSITORY = _text("a repository, owner/name", lambda v: bool(_REPO.fullmatch(v)))   # check of a repository name


def _key(kind: str, check, expected: str, after: str, optional: bool = False, *, off_after: str = "",
         warn: bool = False, off_warning: str = "", warn_off: bool = False) -> SettingKey:
    return SettingKey(kind, check, expected, after, optional, off_after, warn, off_warning, warn_off)


KEYS: dict[str, SettingKey] = {       # every database key with no command of its own (some also have a Hub row)
    "web.push": _key("bool", _is_bool, "on or off", RESTART_PUSH, off_after=RESTART_WEB, warn=True),
    "security.private_only": _key("bool", _private_only, "on or off", APPLY, warn_off=True),
    "security.mdns": _key("bool", _is_bool, "on or off", APPLY),
    "remote.hostname": _key("text", _hostname, "a host name", APPLY, True, warn=True),
    "remote.email": _key("text", _email, "an email address", APPLY, True, warn=True),
    "remote.acme_window": _key("text", _acme_window, "a time, HH:MM", APPLY, True, warn=True),
    "library.url": _key("text", _library_url, "an address", NEXT_CHECK, True),
    "library.schedule": _key("text", _library_schedule, "a schedule", NOW),
    "orders.file": _key("text", _orders_file, "a full path", NOW, True),
    "tag_sources": _key("json", _tag_sources, "a list of readers, as JSON", NOW),
    "slicer_printers": _key("json", _slicer_printers, "a list of printers, as JSON", BUILD),
    "presets_orca": _key("bool", _is_bool, "on or off", BUILD),
    "presets_orca_nozzles": _key("json", _nozzles, 'a list of sizes, as JSON such as ["0.4"]', BUILD, True),
    "auto_remap": _key("bool", _is_bool, "on or off", NOW),
    "intake.tare_hints": _key("json", _tare_hints, "an object of brand and grams, as JSON", TARES),
    "local_intake.repo": _key("text", _REPOSITORY, "a repository", NOW, True, warn=True),
    "local_intake.api": _key("text", _HTTPS, "an address", NOW, True, warn=True),
    "local_intake.token_file": _key("text", _ABSOLUTE, "a full path", NOW, True, warn=True),
    "web_instructions": _key("text", _text("the text to show", lambda v: True), "text", RESTART_WEB, True),
    "events.keep_days": _key("int", _keep_days, "a whole number of days", CLEANUP),
    "security.device_idle_days": _key("int", _device_idle_days, "0 (off) or a number of days from 7 to 730", NOW),
    "updates.schedule": _key("text", _updates_schedule, "a schedule", NEXT_CHECK),
    "updates.repo": _key("text", _REPOSITORY, "a repository", NEXT_CHECK, True, warn=True),
    "updates.api": _key("text", _HTTPS, "an address", NEXT_CHECK, True, warn=True),
    "updates.token_file": _key("text", _ABSOLUTE, "a full path", NEXT_CHECK, True, warn=True),
    "telemetry.humidity_history": _key("bool", _is_bool, "on or off", RESTART_HUB),
    "operational_rules": _key("json", _operational_rules, "a list of rules, as JSON", NOW),
    "print_management.profile": _key("text", _print_management("profile"), "a profile name", NOW),
    "print_management.extensions": _key("json", _print_management("extensions"), "a list, as JSON", NOW),
    "security.require_code": _key("bool", _require_code, "on or off", NOW, off_warning=CODE_OFF_WARNING),
    "security.code_tries": _key("int", _code_tries, "a whole number", NOW),
    "trusted.days": _key("int", _trusted_days, "a whole number of days", NOW),
    "security.passphrase_required": _key("bool", _is_bool, "on or off", NOW),
    "security.login_tries": _key("int", _login_tries, "a whole number", NOW),
    "security.connector_days": _key("int", _connector_days, "a whole number of days", NOW),
}

OTHER_WAYS: dict[str, str] = {        # database keys `config set` does not take: where each is changed instead
    "locations": "sudo spoolwarden locations",
    "placement": "sudo spoolwarden locations",
    "printers": "sudo spoolwarden printer",
    "intake.model": "sudo spoolwarden config set model NAME",              # nothing reads it: `model` is the label model
    "print_management.draining": ("sudo spoolwarden print-management drain\n"   # the command also closes intake
                                  "     sudo spoolwarden print-management end-drain"),   # indented as the line above is printed
}
READ_ONLY = ("print_management.draining",)   # keys of OTHER_WAYS that `config get` still shows


def unstorable(value: object, lines: bool = False) -> bool:
    """Whether `value` holds what the settings cannot keep alike in a file and a database: a control character (a line
    break or tab passes with `lines`), half a surrogate pair, or a number that is not finite."""
    if isinstance(value, str):
        return any(unicodedata.category(c) in ("Cc", "Cs") and not (lines and c in "\n\t") for c in value)
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(unstorable(v) for pair in value.items() for v in pair)
    if isinstance(value, list):
        return any(unstorable(v) for v in value)
    return False


_UNSTORABLE = "text without control characters, and finite numbers"   # the refusal of an unstorable value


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
            value = json.loads(word)
            _need(not unstorable(value), _UNSTORABLE)
        except RecursionError:
            raise ValueError(spec.expected) from None
        except json.JSONDecodeError:
            raise ValueError(spec.expected) from None
        return value
    if key == "web_instructions":
        word = word.replace("\r\n", "\n")
    _need(not unstorable(word, lines=key == "web_instructions"), _UNSTORABLE)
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
