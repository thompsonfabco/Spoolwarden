"""The Security settings as they are now: each built row of security_table.xml with the value the Hub uses.

GET /api/security answers from here, so what a client shows and what the Hub does cannot disagree. Read only: nothing
here changes a setting. No address, host name, device name, passphrase or code leaves this module: a list gives its
count, the passphrase set or not set. A value that cannot be read is "unknown", never off and never the default.
"""
from __future__ import annotations

import functools
import logging
from pathlib import Path

from defusedxml import ElementTree as SafeET

from . import config, datastore_mode, modules, security_limits, setting_keys

log = logging.getLogger("spoolwarden.security_view")  # says why a value could not be read
TABLE = Path(__file__).with_name("security_table.xml")  # the shared definition of the rows, package data
SETTING_KINDS = frozenset(("bool", "int", "choice", "list", "action"))  # the row kinds that hold a setting
UPDATES_ROW = "auto_updates"  # the one link row that is given: it says whether automatic updates are on
BUTTON_KEYS = frozenset(("op:setup_code_new",))  # actions that hold no setting: the answer leaves their rows out
CONSOLE_PATH = "#settings/security"  # the Hub page screen where the settings are changed
HELPER_WAIT = 5.0  # seconds the trusted switch is waited for
_UNKNOWN = object()  # a value that could not be read


@functools.lru_cache(maxsize=None)
def table() -> tuple[dict, ...]:
    """The rows of the table, in its order, as their attributes. Read once."""
    return tuple(dict(el.attrib) for el in SafeET.parse(TABLE).getroot().findall("setting"))


def governed(row: dict, toggles: dict) -> bool:
    """Whether Enterprise policy decides `row` whatever is stored. `toggles`: the policy toggles with break glass applied.
    The lane that builds another governed row adds the rule for its toggle here."""
    return row.get("enterprise") == "multiuser_login" and bool(toggles.get("multiuser_login"))


def _read(what: str, fn):
    try:
        return fn()
    except Exception:     # whatever the reason, the row says "not known" and the answer still comes
        log.debug("security view: cannot read %s", what, exc_info=True)
        return _UNKNOWN


def _toggles(on) -> dict:
    """The Enterprise policy toggles that apply now; {} where Enterprise sign-in rules do not apply."""
    from . import enterprise
    if not enterprise.auth_enabled(on=None if on is None else "enterprise" in on):
        return {}
    from .enterprise import policy
    return policy.get_toggles()     # reads with the helper's role as root; applies break glass


def row(rid: str) -> dict:
    """The row of the table with this id."""
    return next(r for r in table() if r["id"] == rid)


def policy_toggles(on) -> dict | None:
    """The Enterprise policy toggles that apply with the modules `on`; None when the policy cannot be read."""
    toggles = _read("the Enterprise policy", lambda: _toggles(on))
    return None if toggles is _UNKNOWN else toggles


def known(row: dict, value) -> bool:
    """Whether `value`, as stored under the key of `row` (None: not stored), can be read as that row's value."""
    cfg: dict = {}
    setting_keys.put(cfg, row["key"], value)
    return _setting(row, cfg) is not _UNKNOWN


def applies(row: dict, on) -> bool:
    """Whether `row` is built and applies with the modules `on`."""
    return _applies(row, on, {r["id"]: r for r in table()}, {})


def _trust_enabled():
    """The trusted-computers switch, from the setup helper: only root can read trusted.xml."""
    from . import demo
    from .enterprise.auth import helper_client
    if demo.is_on():     # the demo asks nothing outside itself: not known
        return _UNKNOWN
    return helper_client.call("trust_status", {"token": None}, timeout=HELPER_WAIT)["enabled"]


def _passphrase_set() -> bool:
    from .cli.common import WEB_PASSPHRASE
    try:
        return (config.paths().etc / WEB_PASSPHRASE).stat().st_size > 0
    except FileNotFoundError:
        return False


def _setting(row: dict, cfg):
    """The value of a row whose key is a setting of the Hub, in the shape the answer gives it."""
    from .helper import general_value

    if cfg is _UNKNOWN:
        return _UNKNOWN
    raw, kind, default = general_value(cfg, row["key"]), row["kind"], row.get("default")
    if kind == "bool":
        value = default == "true" if raw is None else raw
        return value if isinstance(value, bool) else _UNKNOWN
    if kind == "int":
        value = int(default) if raw is None and default is not None else raw
        if type(value) is not int:
            return _UNKNOWN
        within = int(row.get("min", value)) <= value <= int(row.get("max", value))
        return value if within or str(value) == row.get("off") else _UNKNOWN
    if kind == "choice":
        value = default if raw in (None, "") else raw
        return value if value in row.get("choices", "").split(",") else _UNKNOWN
    if kind == "list":
        if raw is None:
            raw = []
        if not isinstance(raw, list):
            return _UNKNOWN
        return {"count": len({v.lower() for v in raw if isinstance(v, str)})}
    return _UNKNOWN


def _value(row: dict, cfg, on):
    key = row["key"]
    if row["id"] == UPDATES_ROW:
        return _UNKNOWN if on is None else "updates" in on
    if key == "op:trust_enabled":
        value = _read("the trusted switch", _trust_enabled)
        return value if isinstance(value, bool) else _UNKNOWN
    if key == "op:passphrase_set":
        value = _read("the passphrase", _passphrase_set)
        return value if value is _UNKNOWN else {"set": value}
    if key.startswith(("op:", "link:", "app:")):     # a row this module has no reader for yet
        return _UNKNOWN
    return _read(row["id"], lambda: _setting(row, cfg))


def _applies(row: dict, on, by_id: dict, cfg) -> bool:
    """Whether the row is built for the Hub and its `needs_module` and `shown_when` hold."""
    if "hub" not in row.get("where", "").split() or not (row["kind"] in SETTING_KINDS or row["id"] == UPDATES_ROW):
        return False
    need = set(row.get("needs_module", "").split())
    if need and on is not None and not need & on:
        return False
    other = by_id.get(row.get("shown_when"))
    if other is None:
        return True
    value = _value(other, cfg, on)
    return value is _UNKNOWN or bool(value)


def rows() -> list[dict]:
    """The rows that are built and apply, each with `state` "ok" (with `value`), "unknown" or "governed"."""
    boot = _read("the modules", config.load_bootstrap)
    on = None if boot is _UNKNOWN else modules.enabled(boot)
    cfg = _read("the settings", lambda: datastore_mode.read_settings(config.load))
    toggles = _read("the Enterprise policy", lambda: _toggles(on))
    by_id = {r["id"]: r for r in table()}
    out = []
    for row in table():
        if row["key"] in BUTTON_KEYS or not _applies(row, on, by_id, cfg):
            continue
        item = {k: row.get(k) for k in ("id", "group", "kind", "label", "explain")}
        if "off" in row:
            item["off"] = int(row["off"])
        if toggles is not _UNKNOWN and governed(row, toggles):
            item.update(state="governed", governed_by="enterprise")
        else:
            value = _UNKNOWN if toggles is _UNKNOWN and row.get("enterprise") else _value(row, cfg, on)
            item.update({"state": "unknown"} if value is _UNKNOWN else {"state": "ok", "value": value})
            if (row["key"] == security_limits.PUBLIC_CHANGES_KEY and value is False
                    and security_limits.public_state(cfg) == "printers"):
                item["printers_only"] = True      # an earlier yes that covered printers only
        out.append(item)
    return out


def answer() -> dict:
    return {"rows": rows(), "console_path": CONSOLE_PATH}
