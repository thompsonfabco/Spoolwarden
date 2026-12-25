"""The two limits of the setup code that the owner can change (Settings > Security, `config set`), their ranges and how
they are read. A value that is missing, of the wrong type or out of range counts as its default (security_table.xml
holds the same numbers)."""
from __future__ import annotations

from . import config

CODE_TRIES_OFF = 0                        # no limit for one address; the ceiling over all addresses stays
CODE_TRIES_MIN, CODE_TRIES_MAX = 3, 20    # wrong setup codes one address may try in the window, when it is counted
TRUSTED_DAYS_MIN, TRUSTED_DAYS_MAX = 1, 365   # days after its last use that a computer stays trusted


def code_tries_ok(value) -> bool:
    return type(value) is int and (value == CODE_TRIES_OFF or CODE_TRIES_MIN <= value <= CODE_TRIES_MAX)


def trusted_days_ok(value) -> bool:
    return type(value) is int and TRUSTED_DAYS_MIN <= value <= TRUSTED_DAYS_MAX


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


def code_tries(cfg: dict | None = None) -> int:
    """Wrong setup codes one address may try; 0 means no limit for one address. Settings that cannot be read: the
    default."""
    cfg = _saved() if cfg is None else cfg
    return config.DEFAULTS["security"]["code_tries"] if cfg is None else _value(cfg, "security", "code_tries", code_tries_ok)


def trusted_days(cfg: dict | None = None) -> int | None:
    """The days a computer stays trusted after its last use, or None while the settings cannot be read: a computer is
    then judged by the end stored for it and not renewed."""
    cfg = _saved() if cfg is None else cfg
    return None if cfg is None else _value(cfg, "trusted", "days", trusted_days_ok)


def shown_trusted_days() -> int:
    """The days the page names: the default while the settings cannot be read."""
    days = trusted_days()
    return config.DEFAULTS["trusted"]["days"] if days is None else days
