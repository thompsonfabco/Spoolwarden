"""`inventory api-clients list|add|remove|role`: the tools on the home network that may reach the compatible inventory API
(plan 3.3, D12). The list is `inventory_api_clients`' file; every change goes through its `change()` (root).
"""
from __future__ import annotations

from .. import config, inventory_api_clients as clients, moonraker_takeover, output
from . import context
from .registry import ArgSpec, CommandSpec

NO_CREDENTIALS = "These tools send no credentials, so this address list is the access control."   # said by list and add
READ_ONLY_FIRST = "A new client can only read until its role is changed (sudo spoolwarden inventory api-clients role ADDRESS read-write)."   # said by list and add
PRINTER_RULE = clients.PRINTER_RULE   # said by list, add and role: what a network entry does for a registered printer
ROLE_ARG = ArgSpec(("role",), {"choices": clients.ROLES, "help": "read or read-write"})    # the role argument of `role`
ADDRESS_ARG = ArgSpec(("address",), {"help": "an IPv4 address or a private network, such as 192.168.1.40 or 192.168.1.0/24"})   # the address argument


def cmd_list() -> int:
    """Print the entries (any user). A list that cannot be read or is broken is said, never shown as empty."""
    try:
        current = clients.load()
    except (OSError, clients.ClientsError) as e:
        output.error(f"The client list could not be read ({e}). Run it with sudo.")
        return output.FAILED
    output.emit(current.as_json())
    if not current.clients:
        output.out("No tools are listed. Add one with: sudo spoolwarden inventory api-clients add ADDRESS --name NAME")
    else:
        output.out_lines([f"{c.address}  {c.role}  {c.name}" for c in current.clients])
    output.out(NO_CREDENTIALS)
    output.out(READ_ONLY_FIRST)
    output.out(PRINTER_RULE)
    return 0


def _change(op: str, address: str, done: str, audit: str, *, name: str = "", role: str | None = None) -> int:
    """Run one change as root; a refusal prints its sentence, a listener that could not follow says the list was saved."""
    if not context._require_root():
        return output.NEEDS_SUDO
    try:
        after = clients.change(op, address, name=name, role=role)
    except clients.ClientsError as e:
        output.error(str(e))
        return output.FAILED
    except moonraker_takeover.TakeoverError as e:
        context._hub_audit(audit)
        output.error(f"The list was saved, but the listener could not follow: {e}")
        return output.FAILED
    context._hub_audit(audit)
    output.emit({"ok": True, **after.as_json()})
    output.result(done)
    note = clients.pending_note(after, config.load())
    if note:
        output.out(note)
    return 0


def cmd_add(address: str, name: str) -> int:
    rc = _change("add", address, f"Added {address} ({name}) as read.", f"API client {address} added", name=name)
    if rc == 0:
        output.out(NO_CREDENTIALS)
        output.out(READ_ONLY_FIRST)
        output.out(PRINTER_RULE)
    return rc


def cmd_remove(address: str) -> int:
    return _change("remove", address, f"Removed {address}.", f"API client {address} removed")


def cmd_role(address: str, role: str) -> int:
    rc = _change("role", address, f"{address} is now {role}.", f"API client {address} set to {role}", role=role)
    if rc == 0:
        output.out(PRINTER_RULE)
    return rc


COMMANDS: tuple[CommandSpec, ...] = (   # the api-clients commands this module registers
    CommandSpec(path=("inventory", "api-clients"), help="the tools allowed to use the compatible inventory API: list, add, remove, role"),
    CommandSpec(path=("inventory", "api-clients", "list"), help="the tools on the list, with their role",
                handler=lambda _a, **_kw: cmd_list()),
    CommandSpec(path=("inventory", "api-clients", "add"), help="allow a tool by address (root); it can only read until its role is changed",
                args=(ADDRESS_ARG, ArgSpec(("--name",), {"required": True, "help": "what you call the tool"})),
                requires_root=True, handler=lambda a, **_kw: cmd_add(a.address, a.name)),
    CommandSpec(path=("inventory", "api-clients", "remove"), help="stop allowing a tool (root)", args=(ADDRESS_ARG,),
                requires_root=True, handler=lambda a, **_kw: cmd_remove(a.address)),
    CommandSpec(path=("inventory", "api-clients", "role"), help="change what a listed tool may do (root); a network entry never lets a registered printer write", args=(ADDRESS_ARG, ROLE_ARG),
                requires_root=True, handler=lambda a, **_kw: cmd_role(a.address, a.role)),
)
