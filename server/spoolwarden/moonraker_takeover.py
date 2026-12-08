"""Policy and managed unit for stock Moonraker's Spoolman compatibility port."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import urllib.request

UNIT = "filament-kit-moonraker-inventory.service"
PORT = 7912
URL = f"http://127.0.0.1:{PORT}"
POLICY = Path("/etc/filament-kit-moonraker-inventory.json")
DROPIN = f"/etc/systemd/system/{UNIT}.d/50-printers.conf"
READY = "/_spoolwarden_ready"
NAME = "Spoolwarden Moonraker compatibility"
MAX_CLIENTS = 128
MAX_POLICY_BYTES = 8192
MOONRAKER_CONF = "moonraker.conf"       # the file of Moonraker's config root that holds the compatibility section
SECTION = "spoolman"                    # Moonraker's own name for the section that points at the inventory
REASONS = ("no_address", "several_addresses", "not_private", "outside_lan")     # why for_printers skips a printer
REASON_TEXT = {     # why a printer is not admitted, as the owner reads it
    "no_address": "its address could not be found",
    "several_addresses": "its name has more than one address",
    "not_private": "its address is not a private network address",
    "outside_lan": "its address is outside the Hub's local network (web.lan)",
}
FOLLOW_COMMAND = "sudo spoolwarden klipper-compat --follow"    # the root command that makes the listener follow the registry
LOCAL = ipaddress.IPv4Address("127.0.0.1")
_NOTES = threading.local()      # the sentences follow_registration left for the interface that is registering or removing
# This legacy HTTP ingress is not an internet-facing authentication mechanism.
PRIVATE = tuple(ipaddress.IPv4Network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
))


@dataclass(frozen=True)
class Policy:
    bind: str
    clients: tuple[str, ...]
    nfc_readers: tuple[str, ...] = ()

    @classmethod
    def parse(cls, value: dict) -> Policy:
        if not isinstance(value, dict) or set(value) not in ({"bind", "clients"}, {"bind", "clients", "nfc_readers"}):
            raise ValueError("invalid Moonraker compatibility settings")
        bind, clients = value["bind"], value["clients"]
        if bind not in ("127.0.0.1", "0.0.0.0") or not isinstance(clients, list) or not 1 <= len(clients) <= MAX_CLIENTS:
            raise ValueError("Moonraker takeover needs an existing local bind and a bounded printer allowlist")
        if any(not isinstance(item, str) for item in clients):
            raise ValueError("Moonraker clients must be individual IPv4 addresses")
        addrs = [ipaddress.IPv4Address(item) for item in clients]
        if len(set(addrs)) != len(addrs):
            raise ValueError("Moonraker client addresses must be unique")
        if any(ip != LOCAL and (bind == "127.0.0.1" or not any(ip in net for net in PRIVATE)) for ip in addrs):
            raise ValueError("Moonraker takeover accepts only local or private printer addresses")
        readers = value.get("nfc_readers", [])
        if (not isinstance(readers, list) or len(readers) > len(addrs)
                or any(not isinstance(r, str) or r not in clients or r == str(LOCAL) for r in readers)
                or len(set(readers)) != len(readers)):
            raise ValueError("NFC readers must be distinct remote printers already admitted to the Moonraker listener")
        return cls(bind, tuple(sorted(map(str, addrs))), tuple(sorted(readers)))

    def config(self) -> dict:
        result = {"bind": self.bind, "clients": list(self.clients)}
        if self.nfc_readers:
            result["nfc_readers"] = list(self.nfc_readers)
        return result

    def policy_action(self, *, armed: bool, printer_edits: bool = False):
        from .apply import Action

        extra = {"printer_edits": True} if printer_edits else {}    # written only when on: off is 0.7.7's bytes
        payload = json.dumps({"armed": armed, **extra, **self.config()}, sort_keys=True) + "\n"
        return Action("install_file", (str(POLICY), payload, "0644", "root:root"))

    def install_actions(self, *, printer_edits: bool = False, api_clients=None):
        """The unit, its drop-in (this policy's printers joined with the D12 client list, 3.3) and the policy file,
        closed."""
        from .apply import Action

        dropin = dropin_text(self, api_clients)
        return [Action("install_unit", UNIT), Action("install_file", (DROPIN, dropin, "0644", "root:root")),
                self.policy_action(armed=False, printer_edits=printer_edits)]


def dropin_text(policy: Policy | None, api_clients=None) -> str:
    """The listener's systemd IPAddressAllow drop-in: localhost, the policy's printers (/32) and the client list's
    addresses and networks (plan 3.3: written from both lists)."""
    allowed = [address + "/32" for address in (policy.clients if policy else ()) if address != str(LOCAL)]
    for entry in (api_clients.allow_entries() if api_clients is not None else ()):
        if entry not in allowed:
            allowed.append(entry)
    dropin = "[Service]\nIPAddressAllow=localhost\n"
    if allowed:
        dropin += f"IPAddressAllow={' '.join(allowed)}\n"
    if api_clients is not None and api_clients.clients:
        # The listener's user cannot enter the settings folder (root:group 2750): systemd hands it the root-owned
        # file at start. A change restarts the unit (sync_clients), so it always reads the current list.
        from . import inventory_api_clients

        dropin += f"LoadCredential={inventory_api_clients.CREDENTIAL}:{inventory_api_clients.path()}\n"
    return dropin


def clients_policy_action(*, armed: bool):
    """The policy file of a Hub with D12 clients but no Klipper printer: no printer admitted, bind from the client
    file. `Policy.parse` would refuse it (it needs a printer); `read_admission` reads it. 0.7.7 never reads it: with
    no `native_moonraker` in the settings its apply disables the unit (plan 3.3, V9)."""
    from .apply import Action

    payload = json.dumps({"armed": armed, "bind": "0.0.0.0", "clients": []}, sort_keys=True) + "\n"
    return Action("install_file", (str(POLICY), payload, "0644", "root:root"))


def read_policy(path: Path) -> tuple[Policy, bool]:
    with path.open("rb") as file:
        data = file.read(MAX_POLICY_BYTES + 1)
    if len(data) > MAX_POLICY_BYTES:
        raise ValueError("Moonraker policy too large")
    info = json.loads(data)
    if not isinstance(info, dict):
        raise ValueError("invalid Moonraker policy")
    armed = info.pop("armed", None)
    if type(armed) is not bool:
        raise ValueError("invalid Moonraker admission state")
    if type(info.pop("printer_edits", False)) is not bool:
        raise ValueError("invalid Moonraker printer-edits switch")
    return Policy.parse(info), armed


def read_admission(path: Path = POLICY) -> tuple[Policy | None, bool]:
    """The listener's reader of its policy file: (printer policy, armed). The policy is None for a clients-only Hub's
    file (`clients_policy_action`); anything else reads as `read_policy` does. Raises OSError or ValueError."""
    with path.open("rb") as file:
        data = file.read(MAX_POLICY_BYTES + 1)
    if len(data) > MAX_POLICY_BYTES:
        raise ValueError("Moonraker policy too large")
    info = json.loads(data)
    if isinstance(info, dict) and info.get("clients") == [] and set(info) == {"armed", "bind", "clients"}:
        if type(info["armed"]) is not bool or info["bind"] != "0.0.0.0":
            raise ValueError("invalid listener policy")
        return None, info["armed"]
    return read_policy(path)


def listener_bind(policy: Policy | None, api_clients) -> str | None:
    """The address the listener binds: the network when the client list has entries, else the policy's own bind;
    None when neither list has entries."""
    if api_clients is not None and api_clients.clients:
        return api_clients.bind or "0.0.0.0"
    return policy.bind if policy is not None else None


def listener_actions(cfg: dict, api_clients) -> tuple[list, list]:
    """(install actions, start actions) for the listener, or ([], []) when neither list has entries. The listener is
    on when the printer policy or the D12 client list has entries (plan 3.3, B R7-2); a clients-only Hub's policy
    file admits no printer."""
    from .apply import Action

    bridge = for_config(cfg)
    clients = api_clients if api_clients is not None and api_clients.clients else None
    ready = [Action("enable", UNIT), Action("wait_http", f"http://127.0.0.1:{PORT}{READY}")]
    if bridge is not None:
        edits = printer_edits(cfg)
        return (bridge.install_actions(printer_edits=edits, api_clients=clients),
                [*ready, bridge.policy_action(armed=True, printer_edits=edits)])
    if clients is not None and cfg.get("inventory_backend") == "native":
        dropin = dropin_text(None, clients)
        return ([Action("install_unit", UNIT), Action("install_file", (DROPIN, dropin, "0644", "root:root")),
                 clients_policy_action(armed=False)],
                [*ready, clients_policy_action(armed=True)])
    return [], []


def sync_clients(cfg: dict, api_clients) -> None:
    """Bring the listener in line after the client list changed (root): rewrite the drop-in and restart the listener
    when either list has entries, else switch it off (only when no printer policy is set). Raises TakeoverError."""
    from . import apply

    install, start = listener_actions(cfg, api_clients)
    if not install:
        if cfg.get("native_moonraker") is None:
            apply.execute([apply.Action("disable", UNIT), apply.Action("remove_file", str(POLICY)),
                           apply.Action("remove_file", DROPIN), apply.Action("daemon_reload")])
        return
    if _port_holder() == "other":
        raise TakeoverError(f"Another program is using port {PORT}. Stop it before switching the listener on.")
    try:
        apply.execute([*install, apply.Action("daemon_reload"), *start])
    except apply.ApplyError:
        raise TakeoverError("The listener did not start. Check the Hub system log, then run: "
                            "sudo spoolwarden modules apply") from None


def read_printer_edits(path: Path = POLICY) -> bool:
    """The D7 switch as the listener sees it: true only for a readable, valid policy file with it on. Never raises."""
    try:
        with path.open("rb") as file:
            data = file.read(MAX_POLICY_BYTES + 1)
        info = json.loads(data) if len(data) <= MAX_POLICY_BYTES else None
        if not isinstance(info, dict) or info.get("printer_edits") is not True:
            return False
        read_policy(path)
        return True
    except (OSError, ValueError):
        return False


def printer_edits(cfg: dict) -> bool:
    """The D7 switch in the settings (`inventory_printer_edits`); the one place that reads the key. On when the key is
    absent (allowed for your printers, with an off switch); a bool is its value; any other value is off. The listener's
    own readers (`read_printer_edits`, the service's policy reader) stay fail-closed: no key in the policy file is off."""
    value = cfg.get("inventory_printer_edits", True)
    return value if isinstance(value, bool) else False


def printer_edits_action(cfg: dict):
    """Rewrite the policy file with its current armed state and the settings' switch (run as root), or None when the
    native listener is not set up."""
    policy = for_config(cfg)
    if policy is None:
        return None
    try:
        armed = read_policy(POLICY)[1]
    except (OSError, ValueError):
        return None
    return policy.policy_action(armed=armed, printer_edits=printer_edits(cfg))


def for_config(cfg: dict) -> Policy | None:
    value = cfg.get("native_moonraker")
    if cfg.get("inventory_backend") != "native" or value is None:
        return None
    return Policy.parse(value)


def reporting_url(cfg: dict, backend_url: str | None) -> str | None:
    """What stock Moonraker reaches, distinct from the Hub's write endpoint."""
    from .inventory_backends import NATIVE_URL

    return URL if backend_url == NATIVE_URL and for_config(cfg) is not None else backend_url


class TakeoverError(RuntimeError):
    """The listener cannot be switched on; the message is one sentence for the owner."""


@dataclass(frozen=True)
class Skipped:
    printer_id: str     # the registry key of the printer left out
    name: str           # what the owner calls it
    reason: str         # one of REASONS


@dataclass(frozen=True)
class Instruction:
    printer_id: str     # the printer whose Moonraker settings the owner changes by hand
    name: str           # what the owner calls it
    line: str           # the one-line setting to paste


@dataclass(frozen=True)
class EnableResult:
    policy: Policy                              # what the listener now admits
    skipped: tuple[Skipped, ...]                # printers left out, with the reason
    written: tuple[str, ...]                    # ids of the printers whose settings were changed here
    instructions: tuple[Instruction, ...]       # printers the owner sets by hand


@dataclass(frozen=True)
class ListenerState:
    on: bool                    # the policy is in the settings and the unit is enabled
    armed: bool                 # the policy file admits clients
    bind: str | None            # the address the listener binds, None when there is no policy
    clients: tuple[str, ...]    # the printer addresses it admits
    port_holder: str            # listener, other or free
    printer_edits: bool         # printer web pages may edit spools (the D7 switch)
    api_clients: int = 0        # the entries of the D12 API client list, which keep the listener on without a printer


@dataclass(frozen=True)
class OffHub:
    printer_id: str     # the registry key of the printer
    name: str           # what the owner calls it
    server: str | None  # host:port the printer reports to, None when it has none
    reason: str         # elsewhere, none (no section) or unreachable


def _klipper_printers(printers: Mapping) -> dict:
    return {pid: p for pid, p in printers.items() if p.family == "klipper" and p.configured}


def _name(pid: str, printer) -> str:
    return printer.name or pid


def _lan_networks(cfg: dict) -> list:
    """web.lan as networks, read the way the web module reads it; an entry that is no network is left out."""
    from . import config

    lan = config._merge(config.DEFAULTS["web"], cfg.get("web") or {}).get("lan")
    nets = []
    for entry in lan if isinstance(lan, list) else []:
        try:
            nets.append(ipaddress.ip_network(str(entry).strip(), strict=False))
        except ValueError:
            continue
    return nets


def _addresses(printer) -> set:
    try:
        answers = socket.getaddrinfo(printer.host or printer.ip, printer.port, socket.AF_INET, socket.SOCK_STREAM)
        return {ipaddress.IPv4Address(a[4][0]) for a in answers}
    except (OSError, UnicodeError, ValueError):
        return set()


def for_printers(cfg: dict, printers: Mapping) -> tuple[Policy | None, tuple[Skipped, ...]]:
    """The listener policy for registered Klipper printers: bind 0.0.0.0, each printer's one private IPv4 address that
    lies inside web.lan. A printer that does not qualify is listed with its reason, never raised. None when none do."""
    lan = _lan_networks(cfg)
    clients: list[str] = []
    skipped: list[Skipped] = []
    for pid, printer in _klipper_printers(printers).items():
        ips = _addresses(printer)
        if not ips:
            reason = "no_address"
        elif len(ips) > 1:
            reason = "several_addresses"
        else:
            ip = next(iter(ips))
            if ip != LOCAL and not any(ip in net for net in PRIVATE):
                reason = "not_private"
            elif ip != LOCAL and not any(ip in net for net in lan):
                reason = "outside_lan"
            else:
                reason = ""
                if str(ip) not in clients:      # two printers behind one address are admitted once
                    clients.append(str(ip))
        if reason:
            skipped.append(Skipped(pid, _name(pid, printer), reason))
    policy = Policy.parse({"bind": "0.0.0.0", "clients": clients}) if clients else None
    return policy, tuple(skipped)


def _main_pid() -> int:
    """The listener unit's main process, 0 when it does not run."""
    try:
        out = subprocess.run(["systemctl", "show", "--property=MainPID", "--value", UNIT], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return int(out or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def _unit_enabled() -> bool:
    try:
        return subprocess.run(["systemctl", "is-enabled", "--quiet", UNIT], stdin=subprocess.DEVNULL,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _listening() -> tuple[bool, int | None]:
    """(something listens on PORT, its process id or None when this user cannot see it); from /proc."""
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = Path(table).read_text(encoding="ascii").splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            if len(cols) > 9 and cols[3] == "0A" and int(cols[1].rpartition(":")[2], 16) == PORT:
                inodes.add(cols[9])
    if not inodes:
        return False, None
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            for fd in (proc / "fd").iterdir():
                if os.readlink(fd).removeprefix("socket:[").removesuffix("]") in inodes:
                    return True, int(proc.name)
        except OSError:
            continue
    return True, None


def _answers_as_listener() -> bool:
    try:
        with urllib.request.urlopen(f"{URL}{READY}", timeout=3) as reply:
            return json.loads(reply.read(512)).get("name") == NAME
    except (OSError, ValueError, AttributeError):
        return False


def _port_holder() -> str:
    """Who holds PORT: `listener` (this unit's main process), `other`, or `free`."""
    listening, pid = _listening()
    if not listening:
        return "free"
    if pid is not None:
        return "listener" if pid == _main_pid() else "other"
    return "listener" if _answers_as_listener() else "other"      # not visible to this user: ask who answers


def state(cfg: dict) -> ListenerState:
    """The listener as it stands: settings, policy file and unit only. It never contacts a printer."""
    try:
        policy = Policy.parse(cfg["native_moonraker"]) if cfg.get("native_moonraker") is not None else None
    except ValueError:
        policy = None
    try:
        armed = read_admission(POLICY)[1]
    except (OSError, ValueError):
        armed = False
    api =_api_clients()
    wanted = policy is not None or bool(api.clients)      # the listener runs for printers or for listed clients
    return ListenerState(wanted and _unit_enabled(), armed, listener_bind(policy, api),
                         policy.clients if policy else (), _port_holder(), read_printer_edits(POLICY), len(api.clients))


def _hub_url(ip: ipaddress.IPv4Address) -> str:
    """This Hub's address as the printer at `ip` reaches it: its address on the printer's /24, else its first one."""
    from . import pairing

    mine = pairing.local_ips()
    near = [a for a in mine if ipaddress.IPv4Address(a) in ipaddress.ip_network(f"{ip}/24", strict=False)]
    pick = near[0] if near else (mine[0] if mine else None)
    if pick is None:
        raise TakeoverError("This Hub has no network address a printer can reach.")
    return f"http://{pick}:{PORT}"


def _section_span(lines: list[str]) -> tuple[int, int] | None:
    """(header line, end) of the compatibility section in a Moonraker config, None when it has none."""
    start = next((i for i, ln in enumerate(lines) if re.fullmatch(rf"\[{SECTION}\]\s*(#.*)?", ln.strip())), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    return start, end


def _with_server(text: str, url: str) -> str:
    """`text` with the section's `server:` line set to `url` (the section added when it is missing)."""
    lines = text.split("\n")
    span = _section_span(lines)
    line = f"server: {url}"
    if span is None:
        return text + ("" if text.endswith("\n") or not text else "\n") + f"\n[{SECTION}]\n{line}\n"
    start, end = span
    for i in range(start + 1, end):
        if re.match(r"\s*server\s*[:=]", lines[i]):
            lines[i] = line
            break
    else:
        lines.insert(start + 1, line)
    return "\n".join(lines)


def _write_printer(printer, ip: ipaddress.IPv4Address, url: str) -> bool:
    """Set the printer's server line through Moonraker's file API, read it back, and only then restart Moonraker.
    False (nothing left changed) whenever any step cannot be done or does not read back."""
    from .bridge.klipper.moonraker import Moonraker, MoonrakerError

    client = Moonraker(str(ip), printer.port, printer.api_key, timeout=8)
    try:
        old = client.read_config_file(MOONRAKER_CONF)
        if _section_span(old.split("\n")) is None and SECTION in client.server_config():
            return False            # the section comes from an included file: not this file's to edit
        new = _with_server(old, url)
        client.write_config_file(MOONRAKER_CONF, new)
        if client.read_config_file(MOONRAKER_CONF) != new:
            client.write_config_file(MOONRAKER_CONF, old)
            return False
        client.restart_service("moonraker")
    except (MoonrakerError, OSError, ValueError):
        return False
    return True


def enable(cfg: dict, printer_ids: Sequence[str], *, write_printer_config: bool) -> EnableResult:
    """Start the listener for these registered Klipper printers (root). With `write_printer_config` each printer's
    own Moonraker is set to this Hub; the others come back as instructions. Raises TakeoverError."""
    from . import apply, config
    from .bridge import registry

    if cfg.get("inventory_backend") not in (None, "native"):
        raise TakeoverError("The listener serves the Spoolwarden inventory only.")
    if _port_holder() == "other":
        raise TakeoverError(f"Another program is using port {PORT}. Stop it before switching the listener on.")
    known = _klipper_printers(registry.load())
    chosen = {}
    for pid in printer_ids:
        if pid not in known:
            raise TakeoverError("That is not a registered Klipper printer.")
        chosen[pid] = known[pid]
    policy, skipped = for_printers(cfg, chosen)
    if policy is None:
        raise TakeoverError("None of the chosen printers has one private address inside the Hub's local network.")
    keep = [r for r in (cfg.get("native_moonraker") or {}).get("nfc_readers", []) if r in policy.clients]
    if keep:
        policy = Policy.parse({**policy.config(), "nfc_readers": keep})
    before = config.load_raw()
    config.save({**before, "native_moonraker": policy.config()})
    try:
        apply.execute([*policy.install_actions(printer_edits=printer_edits(cfg), api_clients=_api_clients()),
                       apply.Action("daemon_reload"), apply.Action("enable", UNIT),
                       apply.Action("wait_http", URL + READY), policy.policy_action(armed=True, printer_edits=printer_edits(cfg))])
    except apply.ApplyError:
        config.save(before)
        raise TakeoverError("The listener did not start. Check the Hub system log, then try again.") from None
    written, instructions = point_at_hub(chosen, policy, write=write_printer_config)
    return EnableResult(policy, skipped, written, instructions)


def point_at_hub(chosen: Mapping, policy: Policy, *, write: bool) -> tuple[tuple[str, ...], tuple[Instruction, ...]]:
    """Set the registered Klipper printers `chosen` (each with the one address `policy` admits) to report to this Hub: with
    `write` through its own Moonraker file API, otherwise (or when that cannot be done) as an instruction for the owner.
    Returns (the keys written, the instructions)."""
    written, instructions = [], []
    for pid, printer in chosen.items():
        ips = _addresses(printer)
        if len(ips) != 1 or str(next(iter(ips))) not in policy.clients:
            continue                    # skipped above, with its reason
        ip = next(iter(ips))
        url = _hub_url(ip)
        if write and _write_printer(printer, ip, url):
            written.append(pid)
        else:
            instructions.append(Instruction(pid, _name(pid, printer), f"[{SECTION}] server: {url}"))
    return tuple(written), tuple(instructions)


def disable(cfg: dict) -> None:
    """Switch the listener off and forget its policy (root). Safe to run again."""
    from . import apply, config

    try:
        policy, _ = read_policy(POLICY)
        apply.execute([policy.policy_action(armed=False)])      # closed first, so nothing is admitted while it stops
    except (OSError, ValueError):
        pass
    raw = config.load_raw()
    if "native_moonraker" in raw:
        config.save({k: v for k, v in raw.items() if k != "native_moonraker"})
    clients = _api_clients()
    if clients.clients:     # the D12 clients keep the listener: it stays up for them alone (plan 3.3)
        sync_clients({k: v for k, v in config.load().items() if k != "native_moonraker"}, clients)
        return
    apply.execute([apply.Action("disable", UNIT), apply.Action("remove_file", str(POLICY)),
                   apply.Action("remove_file", DROPIN), apply.Action("daemon_reload")])


def follow_now(cfg: dict) -> EnableResult | None:
    """Make the listener follow the registered Klipper printers (root): every one that qualifies is admitted, one that was
    removed is dropped, and with none left the printer policy goes (the D12 clients keep the listener). None when no
    printer is left. Raises TakeoverError."""
    from .bridge import registry

    known = _klipper_printers(registry.load())
    if not known:
        if cfg.get("native_moonraker") is not None:
            disable(cfg)
        return None
    try:
        return enable(cfg, list(known), write_printer_config=False)
    except TakeoverError:
        if cfg.get("native_moonraker") is not None and for_printers(cfg, known)[0] is None:
            disable(cfg)        # none of the printers left can be admitted: nothing stays admitted
        raise


def take_notes() -> list[str]:
    """The sentences follow_registration left on this thread since the last call (the interface shows them)."""
    notes, _NOTES.items = getattr(_NOTES, "items", []), []
    return notes


def _admitted_ids(known: Mapping, policy_clients) -> list[str]:
    """The ids of the registered Klipper printers whose one address is in the listener policy now."""
    ids = []
    for pid, printer in known.items():
        ips = _addresses(printer)
        if len(ips) == 1 and str(next(iter(ips))) in policy_clients:
            ids.append(pid)
    return ids


def follow_printer(cfg: dict, pid: str, *, added: bool) -> list[str]:
    """What the listener does about ONE printer that was registered (`added`) or removed (root): the sentences for the
    owner. With the listener off, a new printer gets the one-line offer and nothing changes. A new printer is admitted
    alone (the others stay as they are); a removed one leaves the policy, and with none left the printer policy goes. It
    reads the printer's address from the registry, never from the caller. Raises TakeoverError for an id that is not a
    registered Klipper printer."""
    from .bridge import registry

    if cfg.get("inventory_backend") != "native":
        return []
    if cfg.get("native_moonraker") is None:
        return [f"This printer can report its filament use to this Hub. To switch that on, run: {FOLLOW_COMMAND}"] if added else []
    known = _klipper_printers(registry.load())
    current = tuple((cfg.get("native_moonraker") or {}).get("clients", ()))
    ids = _admitted_ids({k: v for k, v in known.items() if k != pid}, current)
    if added:
        if pid not in known:
            raise TakeoverError("That is not a registered Klipper printer.")
        skipped = for_printers(cfg, {pid: known[pid]})[1]
        if skipped:
            return [f"{skip.name} is not admitted to the Klipper compatibility listener: {REASON_TEXT[skip.reason]}."
                    for skip in skipped]
        result = enable(cfg, [*ids, pid], write_printer_config=False)
        notes = ["The Klipper compatibility listener admits this printer now."]
        notes += [f"On {line.name}, set: {line.line}" for line in result.instructions if line.printer_id == pid]
        return notes
    if not ids:
        disable(cfg)
        return ["The last Klipper printer is gone, so the Klipper compatibility listener keeps no printer."]
    if _policy_after(cfg, known, ids) == current:
        return []                       # the printer was not admitted: nothing to take out
    enable(cfg, ids, write_printer_config=False)
    return ["The Klipper compatibility listener no longer admits the removed printer."]


def _policy_after(cfg: dict, known: Mapping, ids: Sequence[str]) -> tuple[str, ...]:
    """The addresses `enable` would admit for these ids."""
    policy, _ = for_printers(cfg, {pid: known[pid] for pid in ids})
    return policy.clients if policy is not None else ()


def follow_registration(*, added: bool, printer_id: str | None = None) -> None:
    """A Klipper printer was registered (`added`) or removed. As root the listener follows at once; otherwise the Hub asks
    the root helper (op klipper_listener), which does the same for that printer alone. With the listener off a new printer
    gets the one-line offer. Never raises: registering a printer does not depend on the listener. The sentences go to
    `take_notes`."""
    from . import config

    notes = _NOTES.items = []     # only the latest change is reported: an earlier one nobody took is dropped
    try:
        cfg = config.load()
        if cfg.get("inventory_backend") != "native" or printer_id is None:
            return
        if os.geteuid() == 0 if hasattr(os, "geteuid") else False:
            notes.extend(follow_printer(cfg, printer_id, added=added))
        elif cfg.get("native_moonraker") is None:
            notes.extend(follow_printer(cfg, printer_id, added=added))     # the offer: nothing to ask the helper
        else:
            from .enterprise.auth import helper_client

            reply = helper_client.call("klipper_listener", {"id": printer_id, "change": "add" if added else "remove"})
            notes.extend(n for n in reply.get("notes") or [] if isinstance(n, str))
    except Exception as exc:  # noqa: BLE001 - a listener that cannot follow never fails the registration
        notes.append(f"The Klipper compatibility listener did not follow ({exc}). Run: {FOLLOW_COMMAND}")


def _api_clients():
    """The D12 client list as the listener sees it (a broken file admits nobody)."""
    from . import inventory_api_clients

    return inventory_api_clients.read()


def printers_off_hub(cfg: dict, *, timeout: float = 4) -> list[OffHub]:
    """The registered Klipper printers whose Moonraker does not report to this Hub's port, in registry order.
    A printer that cannot be asked is listed as unreachable; one printer never stops the others."""
    from .bridge import registry
    from .bridge.klipper.moonraker import Moonraker
    from .bridge.klipper.usage import compare_spoolman, spoolman_address

    try:
        known = _klipper_printers(registry.load())
    except (OSError, ValueError, registry.RegistryError):
        return []
    off = []
    for pid, printer in known.items():
        name = _name(pid, printer)
        try:
            section = Moonraker(printer.host or printer.ip, printer.port, printer.api_key,
                                timeout=timeout).server_config().get(SECTION)
            value = section.get("server") if isinstance(section, dict) else None
            if not value or not isinstance(value, str):
                off.append(OffHub(pid, name, None, "none"))
            elif compare_spoolman(value, URL, printer.host or printer.ip) != "same":
                off.append(OffHub(pid, name, spoolman_address(value), "elsewhere"))
        except Exception:  # noqa: BLE001 - one printer that fails in any way is listed, never raised
            off.append(OffHub(pid, name, None, "unreachable"))
    return off
