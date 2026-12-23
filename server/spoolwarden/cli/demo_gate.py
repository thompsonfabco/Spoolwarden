"""The commands that change or read this machine once they have root: refused while the demo is on.

As an ordinary user each of them stops at "run it with sudo"; run as root in the demo it has to stop too. One list,
asked before the command is started, so that nothing of the command runs first. A command that works on the demo's own
data, or on a phone or PC that pairs with the demo, is not here.
"""
from __future__ import annotations

import argparse

from .. import demo, enterprise
from . import context

_ALWAYS: dict[str, frozenset[str | None] | None] = {   # command -> the subcommands refused; None = every one of them
    "report": None,
    "logs": None,
    "uninstall": None,
    "backup": None,
    "restore": None,
    "web": frozenset({"passphrase"}),
    "config": frozenset({None, "set"}),
    "features": frozenset({"apply", "setup", "on", "off", "menu"}),
    "remote": frozenset({"get-certificate"}),
    "catalog": frozenset({"token"}),
    "local-intake": frozenset({"install", "update", "remove", "token"}),
    "tag-reader": frozenset({"flash", "revoke"}),
    "weigh-station": frozenset({"flash-display", "panel-wifi"}),
    "inventory": frozenset({"api-clients add", "api-clients remove", "api-clients role", "old-data remove"}),
}
_ENTERPRISE_READS: frozenset[str] = frozenset({"status", "devices"})   # answered from the demo's own state, without root
_WHEN: dict[tuple[str, str | None], str] = {   # refused only with this argument; without it the command only shows
    ("setup-code", None): "new revoke_trusted",
    ("port", None): "number",
    ("config", "theme"): "theme",
    ("certificate", None): "renew",
    ("local-intake", "share-corrections"): "value",
}


def _acts_on_the_machine(c: str | None, sub: str | None, args: argparse.Namespace) -> bool:
    if c == "enterprise":
        # Enterprise refuses to start the demo, so a marker on an Enterprise Hub must not stand in the way of its recovery
        return sub not in _ENTERPRISE_READS and not enterprise.is_enabled()
    if c == "inventory":                                # its commands are two words deep: "api-clients add"
        sub = " ".join(getattr(getattr(args, "_spec", None), "path", ())[1:])
    needs = _WHEN.get((c, sub))
    if needs is not None:
        return any(getattr(args, name, None) for name in needs.split())
    if c not in _ALWAYS:
        return False
    subs = _ALWAYS[c]
    return subs is None or sub in subs


def stop(c: str | None, sub: str | None, args: argparse.Namespace) -> None:
    """Raise `demo.NotInDemo` for a command of the list run with root in the demo; nothing otherwise."""
    if (context._is_root() or context._no_systemd()) and demo.is_on() and _acts_on_the_machine(c, sub, args):
        demo.stop()
