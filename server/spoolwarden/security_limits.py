"""The setup code switch, the limits of the setup code and of the connector's sign-in that the owner can change (Settings > Security,
`config set`), their ranges and how they are read. A value that is missing, of the wrong type or out of range counts as its default (security_table.xml
holds the same numbers)."""
from __future__ import annotations

from . import config

CODE_TRIES_OFF = 0                        # no limit for one address; the ceiling over all addresses stays
CODE_TRIES_MIN, CODE_TRIES_MAX = 3, 20    # wrong setup codes one address may try in the window, when it is counted
TRUSTED_DAYS_MIN, TRUSTED_DAYS_MAX = 1, 365   # days after its last use that a computer stays trusted
LOGIN_TRIES_OFF = 0                       # no limit on wrong connector passphrases
LOGIN_TRIES_MIN, LOGIN_TRIES_MAX = 1, 20  # wrong connector passphrases in the window, when they are counted
CONNECTOR_DAYS_MIN, CONNECTOR_DAYS_MAX = 1, 365   # days without use after which a connector must be approved again


def code_tries_ok(value) -> bool:
    return type(value) is int and (value == CODE_TRIES_OFF or CODE_TRIES_MIN <= value <= CODE_TRIES_MAX)


def trusted_days_ok(value) -> bool:
    return type(value) is int and TRUSTED_DAYS_MIN <= value <= TRUSTED_DAYS_MAX


def login_tries_ok(value) -> bool:
    return type(value) is int and (value == LOGIN_TRIES_OFF or LOGIN_TRIES_MIN <= value <= LOGIN_TRIES_MAX)


def passphrase_required_ok(value) -> bool:
    return type(value) is bool


def connector_days_ok(value) -> bool:
    return type(value) is int and CONNECTOR_DAYS_MIN <= value <= CONNECTOR_DAYS_MAX


def _value(cfg: dict, section: str, key: str, ok) -> int:
    part = cfg.get(section)
    value = part.get(key) if isinstance(part, dict) else None
    return value if ok(value) else config.DEFAULTS[section][key]


def _saved() -> dict | None:
    """The settings, or None while they cannot be read (the database is away, the files are damaged)."""
    try:
        return config.load()
    except Exception:    # noqa: BLE001 - whatever stops the read, the limits still have to answer
        return None


PUBLIC_CHANGES_KEY = "web.public_changes"    # the Security switch "changes from the public address": printers, alerts, voice
PRINTER_CHANGES_KEY = "web.printer_changes"  # the flag older releases read: printers are open on it alone


def _web(cfg) -> dict:
    part = cfg.get("web") if isinstance(cfg, dict) else None
    return part if isinstance(part, dict) else {}


def public_changes(cfg):
    """The value of `web.public_changes`: alerts and voice are open only when both flags are true. A stored value that is
    no bool is given as it is, so that it reads as "not known"."""
    both = (_web(cfg).get("public_changes"), _web(cfg).get("printer_changes"))
    for value in both:
        if value is not None and not isinstance(value, bool):
            return value
    return both == (True, True)


def public_state(cfg) -> str:
    """What the public address may change: "on" (printers, alerts, voice), "printers" (printers only) or "off"."""
    if public_changes(cfg) is True:
        return "on"
    return "printers" if _web(cfg).get("printer_changes") is True else "off"


def put_public_changes(cfg: dict, key: str, on: bool) -> None:
    """Writes both flags into `cfg`. PUBLIC_CHANGES_KEY: both as `on`. PRINTER_CHANGES_KEY (the old name): `on` means
    printers only, off means both off."""
    if not isinstance(cfg.get("web"), dict):
        cfg["web"] = {}
    cfg["web"]["printer_changes"] = on
    cfg["web"]["public_changes"] = on and key == PUBLIC_CHANGES_KEY


def code_asked(ent_on: bool, cfg: dict | None = None) -> bool:
    """Whether the Hub page asks for the setup code. Only a saved `false` with Enterprise off says no: with Enterprise on,
    or while the settings cannot be read, it is asked."""
    if ent_on:
        return True
    cfg = _saved() if cfg is None else cfg
    part = cfg.get("security") if isinstance(cfg, dict) else None
    return not (isinstance(part, dict) and part.get("require_code") is False)


def code_tries(cfg: dict | None = None) -> int:
    """Wrong setup codes one address may try; 0 means no limit for one address. Settings that cannot be read: the
    default."""
    cfg = _saved() if cfg is None else cfg
    return config.DEFAULTS["security"]["code_tries"] if cfg is None else _value(cfg, "security", "code_tries", code_tries_ok)


def _security(cfg: dict | None, key: str, ok) -> int:
    """One key of `security`: as saved, or its default when it or the settings cannot be read."""
    cfg = _saved() if cfg is None else cfg
    return config.DEFAULTS["security"][key] if cfg is None else _value(cfg, "security", key, ok)


def login_tries(cfg: dict | None = None) -> int:
    """Wrong connector passphrases allowed in the window; 0 means no limit."""
    return _security(cfg, "login_tries", login_tries_ok)


def passphrase_required(cfg: dict | None = None) -> bool:
    """Whether allowing a connector needs the passphrase. Anything unreadable: it does."""
    return _security(cfg, "passphrase_required", passphrase_required_ok)


def connector_days(cfg: dict | None = None) -> int:
    """The days without use after which a connector must be approved again."""
    return _security(cfg, "connector_days", connector_days_ok)


def trusted_days(cfg: dict | None = None) -> int | None:
    """The days a computer stays trusted after its last use, or None while the settings cannot be read: a computer is
    then judged by the end stored for it and not renewed."""
    cfg = _saved() if cfg is None else cfg
    return None if cfg is None else _value(cfg, "trusted", "days", trusted_days_ok)


def shown_trusted_days() -> int:
    """The days the page names: the default while the settings cannot be read."""
    days = trusted_days()
    return config.DEFAULTS["trusted"]["days"] if days is None else days
