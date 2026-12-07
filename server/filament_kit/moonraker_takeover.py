"""Policy and managed unit for stock Moonraker's Spoolman compatibility port."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
from pathlib import Path
import socket
from urllib.parse import urlsplit

UNIT = "filament-kit-moonraker-inventory.service"
PORT = 7912
URL = f"http://127.0.0.1:{PORT}"
POLICY = Path("/etc/filament-kit-moonraker-inventory.json")
DROPIN = f"/etc/systemd/system/{UNIT}.d/50-printers.conf"
READY = "/_spoolwarden_ready"
NAME = "Spoolwarden Moonraker compatibility"
MAX_CLIENTS = 128
MAX_POLICY_BYTES = 8192
LOCAL = ipaddress.IPv4Address("127.0.0.1")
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

    def policy_action(self, *, armed: bool):
        from .apply import Action

        payload = json.dumps({"armed": armed, **self.config()}, sort_keys=True) + "\n"
        return Action("install_file", (str(POLICY), payload, "0644", "root:root"))

    def install_actions(self):
        from .apply import Action

        allowed = " ".join(address + "/32" for address in self.clients if address != str(LOCAL))
        dropin = "[Service]\nIPAddressAllow=localhost\n"
        if allowed:
            dropin += f"IPAddressAllow={allowed}\n"
        return [Action("install_unit", UNIT), Action("install_file", (DROPIN, dropin, "0644", "root:root")),
                self.policy_action(armed=False)]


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
    return Policy.parse(info), armed


def for_config(cfg: dict) -> Policy | None:
    value = cfg.get("native_moonraker")
    if cfg.get("inventory_backend") != "native" or value is None:
        return None
    return Policy.parse(value)


def reporting_url(cfg: dict, backend_url: str | None) -> str | None:
    """What stock Moonraker reaches, distinct from the Hub's write endpoint."""
    from .inventory_backends import NATIVE_URL

    return URL if backend_url == NATIVE_URL and for_config(cfg) is not None else backend_url


def _check_printer_origin(printer, ip):
    from .bridge.klipper.moonraker import Moonraker, MoonrakerError
    from .bridge.klipper.usage import compare_spoolman, spoolman_connected

    # Use the same exact private peer that will be admitted after cutover.
    client = Moonraker(str(ip), printer.port, printer.api_key, timeout=4)
    try:
        section = client.server_config().get("spoolman")
        value = section.get("server") if isinstance(section, dict) else None
        if not value or not isinstance(value, str):
            raise ValueError("A registered Klipper printer has no Spoolman server to preserve.")
        parsed = urlsplit(value if "://" in value else "http://" + value)
        if (parsed.scheme != "http" or parsed.port != PORT or parsed.path.rstrip("/")
                or parsed.query or parsed.fragment or parsed.username is not None
                or compare_spoolman(parsed.geturl(), URL, str(ip)) != "same"):
            raise ValueError("A registered Klipper printer does not use the Hub's direct Spoolman port.")
        if spoolman_connected(client) is not True:
            raise ValueError("A registered Klipper printer is not connected to Spoolman.")
    except MoonrakerError:
        raise ValueError("Couldn't verify a registered printer's Moonraker settings before migration.") from None


def for_migration(cfg: dict, printers, *, nfc_readers=()) -> Policy | None:
    """Pin prior, registered printer peers. Never inherit a whole LAN allowlist."""
    from .apply.systemd_units import spoolman_allow, spoolman_bind

    known = [p for p in printers.values() if p.family == "klipper" and p.configured]
    readers = list(nfc_readers)
    if not known:
        if readers:
            raise ValueError("NFC lookup requires a registered Klipper printer")
        return None
    bind = spoolman_bind()
    old = [ipaddress.ip_network(net) for net in spoolman_allow(cfg)]
    clients = []
    for printer in known:
        answers = socket.getaddrinfo(printer.host or printer.ip, printer.port, socket.AF_INET, socket.SOCK_STREAM)
        ips = {ipaddress.IPv4Address(a[4][0]) for a in answers}
        if len(ips) != 1:
            raise ValueError("Each registered Klipper printer needs one stable IPv4 address before migration.")
        ip = ips.pop()
        if ip != LOCAL and not any(ip in net for net in old):
            raise ValueError("A registered Klipper printer is outside the old Spoolman allowlist.")
        # Refuse unexpected network settings before contacting any printer.
        Policy.parse({"bind": bind, "clients": [str(ip)]})
        _check_printer_origin(printer, ip)
        clients.append(str(ip))
    return Policy.parse({"bind": bind, "clients": clients, "nfc_readers": readers})
