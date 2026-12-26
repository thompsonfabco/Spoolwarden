"""The Security group of `spoolwarden config`: the rows of security_table.xml, read as `security_view` reads them."""
from __future__ import annotations

from .. import helper, modules, security_view, trusted
from .common import _cli_text


def stored(it, cfg: dict):
    """The value of a Security item as the Hub uses it: the table's default for a key that is not stored. For the
    trusted-computers switch, which is in no setting, None means it cannot be read."""
    if it.id == "trusted":
        return trusted.known_enabled()
    value = helper.general_value(cfg, it.key)
    if value is not None:
        return value
    row = security_view.row(it.security)
    return {"bool": row.get("default") == "true", "list": []}.get(row["kind"], row.get("default"))


def known(it, value) -> bool:
    if it.id == "trusted":
        return isinstance(value, bool)
    return security_view.known(security_view.row(it.security), value)


def applies(it, on) -> bool:
    """Whether the menu shows `it` with the modules `on`. The passphrase is always offered."""
    return not it.security or it.id == "passphrase" or security_view.applies(security_view.row(it.security), on)


def state(it, value, cfg: dict) -> str:
    """"ok", "unknown" or "governed" for the Security item holding `value`."""
    row = security_view.row(it.security)
    if row.get("enterprise"):
        toggles = security_view.policy_toggles(modules.enabled(cfg))
        if toggles is None:
            return "unknown"
        if security_view.governed(row, toggles):
            return "governed"
    return "ok" if known(it, value) else "unknown"


def words(state_: str) -> str:
    """What a row that is not "ok" says instead of its value."""
    return _cli_text("settings_security_governed" if state_ == "governed" else "hub_not_known")


def question(it, new: bool) -> str | None:
    """What the menu asks before it stages `new`, or None: asked for what the table says lowers protection, and before
    every trusted computer is forgotten."""
    row = security_view.row(it.security)
    if it.id == "trusted" and not new:
        return f"{_cli_text('devices_off_title')} {_cli_text('devices_off_body')}"
    if row.get("lowers") != ("true" if new else "false"):
        return None
    if it.id == "push":
        return f"{_cli_text('settings_security_push_confirm_title')} {_cli_text(row['explain'])}"
    return f"Turn on {it.label}? {_cli_text(row['explain'])}"
