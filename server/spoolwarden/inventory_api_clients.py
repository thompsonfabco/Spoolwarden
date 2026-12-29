"""The compatible inventory API's client list (plan 3.3, D12): `inventory-api-clients.xml` in the Hub settings folder.

Other tools on the home network that speak the v1 inventory API (Home Assistant, OctoPrint, label tools) reach the printer
listener only from an address or private network listed here. Those tools send no credentials, so this list is
the access control. Each entry has a name and a role: `read` (every new entry, owner decision N3) or `read-write`, which only a role change gives.

The file is root-owned and separate from the listener policy (`native_moonraker` and the policy file keep exactly the
printer addresses 0.7.7's `Policy.parse` accepts). `<clients bind="0.0.0.0">` is where a Hub with clients but no
Klipper printer keeps its bind address.

    <clients bind="0.0.0.0">
      <client address="192.168.1.40" name="Home Assistant" role="read"/>
      <client address="192.168.1.0/28" name="Label tools" role="read-write"/>
    </clients>
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import ipaddress
import os
from pathlib import Path
import tempfile
import xml.etree.ElementTree as ET

from . import moved_store, datastore_mode, inventory_access

FILE_NAME = "inventory-api-clients.xml"    # the file's name in the Hub's settings folder
ROLES = ("read", "read-write")             # what a client may do; the first is the default for a new entry (N3)
READ, READ_WRITE = ROLES                   # the two roles by name
BIND = "0.0.0.0"                           # the only bind a client list asks for: clients are on the home network
CREDENTIAL = "inventory-api-clients"       # the systemd credential name the listener's drop-in hands the file over by
MAX_CLIENTS = 64                           # most entries the file may hold
MAX_NAME = 64                              # longest client name, in characters
MAX_BYTES = 32768                          # largest file the readers accept
PRINTER_RULE = ("A network entry never lets a registered printer write; "
                "a printer gets full write only through a read-write entry for its exact address."
                )    # said where an entry is made (the CLI and console show it as is)
NOT_SERVED = "The list is saved; it takes effect once the Hub uses the built-in inventory."    # said when no listener follows yet
OUTSIDE_LAN = "Only addresses inside your home network (the web.lan setting) can be listed."    # refusal of an entry off the LAN
ADD_TAKES_NO_ROLE = "A new client always starts read-only; change its role afterwards."    # refusal of a role given at add
PRIVATE = tuple(ipaddress.IPv4Network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
))                                         # the networks an entry must lie inside (the listener's own private ranges)


class ClientsError(ValueError):
    """The file or a change to it is not valid; the message is one sentence for the owner."""


@dataclass(frozen=True)
class Client:
    address: str    # one IPv4 address ("192.168.1.40") or a private network ("192.168.1.0/28"), in normal form
    name: str       # what the owner calls the tool
    role: str       # one of ROLES

    @property
    def network(self) -> ipaddress.IPv4Network:
        return ipaddress.IPv4Network(self.address)


@dataclass(frozen=True)
class ClientList:
    bind: str | None                  # BIND when the file asks the listener to listen on the network, else None
    clients: tuple[Client, ...] = ()  # the entries, in the file's order

    def role_for(self, peer: str) -> str | None:
        """The role of the entry that admits `peer`: the most specific network wins, and between equally specific
        entries the narrower role (read). None when no entry admits it or `peer` is no IPv4 address."""
        try:
            ip = ipaddress.IPv4Address(peer)
        except ValueError:
            return None
        found = [c for c in self.clients if ip in c.network]
        if not found:
            return None
        best = max(c.network.prefixlen for c in found)
        roles = {c.role for c in found if c.network.prefixlen == best}
        return READ if READ in roles else READ_WRITE

    def exact_role(self, peer: str) -> str | None:
        """The role of the entry for exactly this one address (a /32), else None: a network entry never counts."""
        try:
            ip = ipaddress.IPv4Address(peer)
        except ValueError:
            return None
        return next((c.role for c in self.clients if c.network == ipaddress.IPv4Network(ip)), None)

    def allow_entries(self) -> list[str]:
        """The entries as systemd IPAddressAllow values (an address as /32)."""
        return [str(c.network) for c in self.clients]

    def find(self, address: str) -> Client | None:
        key = normal_address(address)
        return next((c for c in self.clients if c.address == key), None)

    def as_json(self) -> dict:
        return {"bind": self.bind, "clients": [{"address": c.address, "name": c.name, "role": c.role}
                                                for c in self.clients]}


EMPTY = ClientList(None, ())    # no file, or a file with no entries
UNREAD = ClientList(None, ())   # what `read` gives for a list it could not read: equal to EMPTY, told apart by identity


def path() -> Path:
    """Where the file lives: the Hub's settings folder (`config.paths().etc`)."""
    from . import config

    return config.paths().etc / FILE_NAME


def listener_path() -> Path | None:
    """Where the listener reads the file. Its own user cannot enter the settings folder, so systemd hands it a copy as
    a credential (`LoadCredential=`, which the drop-in carries while the list has entries). None when the unit was
    started without one: then no client is admitted."""
    folder = os.environ.get("CREDENTIALS_DIRECTORY")
    return Path(folder) / CREDENTIAL if folder else None


def _inside(address: str, lan: list) -> bool:
    """Whether the entry lies inside one of the `lan` networks (an empty `lan` holds nothing, as for printers)."""
    net = ipaddress.IPv4Network(address)
    return any(net.version == n.version and net.subnet_of(n) for n in lan)


def pending_note(clients: ClientList, cfg: dict | None = None) -> str | None:
    """NOT_SERVED when the list has entries but the Hub does not use the built-in inventory yet, else None."""
    from . import config

    cfg = config.load() if cfg is None else cfg
    return NOT_SERVED if clients.clients and cfg.get("inventory_backend") != "native" else None


def normal_address(text: str) -> str:
    """`text` as an entry address: a private IPv4 address, or a private network (host bits are refused).
    Raises ClientsError."""
    if not isinstance(text, str) or not text.strip() or len(text) > 32:
        raise ClientsError("Give an IPv4 address or a private network, such as 192.168.1.40 or 192.168.1.0/24.")
    try:
        net = ipaddress.IPv4Network(text.strip(), strict=True)
    except ValueError:
        raise ClientsError("Give an IPv4 address or a private network, such as 192.168.1.40 or 192.168.1.0/24.") from None
    if not any(net.subnet_of(p) for p in PRIVATE):
        raise ClientsError("Only addresses on the home network (private ranges) can be listed.")
    return str(net.network_address) if net.prefixlen == 32 else str(net)


def _name(text: str) -> str:
    if not isinstance(text, str):
        raise ClientsError("Give the client a name.")
    name = " ".join(text.split())
    if not name or len(name) > MAX_NAME or not name.isprintable():
        raise ClientsError(f"Give the client a name of 1 to {MAX_NAME} printable characters.")
    return name


def _role(text: str) -> str:
    if text not in ROLES:
        raise ClientsError("The role is read or read-write.")
    return text


def _check(clients: list[Client]) -> tuple[Client, ...]:
    if len(clients) > MAX_CLIENTS:
        raise ClientsError(f"The list holds at most {MAX_CLIENTS} clients.")
    seen = set()
    for c in clients:
        if c.address in seen:
            raise ClientsError(f"{c.address} is listed twice.")
        seen.add(c.address)
    return tuple(clients)


def parse(raw: bytes) -> ClientList:
    """The list in `raw`. Raises ClientsError for a file that is broken or holds a value that is not allowed."""
    from defusedxml.ElementTree import ParseError, fromstring

    if len(raw) > MAX_BYTES:
        raise ClientsError("The client file is too large.")
    try:
        root = fromstring(raw, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except (ParseError, ValueError) as exc:
        raise ClientsError(f"The client file is not valid XML ({exc}).") from None
    if root.tag != "clients":
        raise ClientsError("The client file is not a client list.")
    bind = root.get("bind")
    if bind not in (None, BIND):
        raise ClientsError(f"The client list's bind can only be {BIND}.")
    clients = []
    for el in root:
        if el.tag != "client":
            raise ClientsError("The client file holds something other than clients.")
        clients.append(Client(normal_address(el.get("address", "")), _name(el.get("name", "")),
                              _role(el.get("role", READ))))
    return ClientList(bind, _check(clients))


def dump(clients: ClientList) -> bytes:
    root = ET.Element("clients", **({"bind": clients.bind} if clients.bind else {}))
    for c in clients.clients:
        ET.SubElement(root, "client", address=c.address, name=c.name, role=c.role)
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def _load_raw(file: Path | None = None) -> ClientList:
    file = path() if file is None else file
    try:
        with file.open("rb") as f:
            raw = f.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return EMPTY
    return parse(raw)


def _records():
    return moved_store.forms().Records("ops.api_client_list", ("singleton",), json_columns=("clients",),
                                       version="revision")


def _load_database(process: str | None = None) -> ClientList:
    with moved_store.reading(process) as tx:
        row = _records().get(tx, True)
    if row is None:
        return EMPTY
    return ClientList(row["bind"], _check([Client(c["address"], c["name"], c["role"]) for c in row["clients"]]))


def load(file: Path | None = None, *, process: str | None = None) -> ClientList:
    """The list in the file; EMPTY when there is no file. Raises ClientsError for a broken file, OSError when it
    cannot be read."""
    if moved_store.in_database("I06"):
        return _load_database(process)
    file = path() if file is None else file
    datastore_mode.guard_store("I06", file, backend="file")
    return _load_raw(file)


UNREADABLE = "The client list could not be read"   # said by the console op and the apps' route when `load` fails
BOOTSTRAP_READS = (
    ("spoolwarden.apply.plan._api_clients", "pre-record install planning before datastore_record is written"),
)   # bootstrap-only readers allowed when the mode record does not yet exist and the store is unsealed


def read_for_install() -> ClientList:
    """Only apply.plan._api_clients may plan a fresh installation before the first mode record exists."""
    file = path()
    try:
        datastore_mode.record_path().lstat()
    except FileNotFoundError:
        if not datastore_mode.is_sealed(file):
            try:
                return _load_raw(file)
            except (OSError, ClientsError):
                return EMPTY
    except OSError:
        pass    # let the guard report an unreadable record
    return read(file)


def read(file: Path | None = None, *, process: str | None = None) -> ClientList:
    """Unreadable client lists admit nobody (UNREAD). Mode and seal refusals propagate to the listener."""
    try:
        return load(file, process=process)
    except (OSError, ClientsError):
        return UNREAD


def save(clients: ClientList, file: Path | None = None) -> None:
    """Write the file atomically, mode 0644 (run as root, so it is root-owned); an empty list removes it."""
    if moved_store.in_database("I06"):
        with moved_store.transaction("I06") as tx:
            _records().put(tx, {"singleton": True, "bind": clients.bind, "clients": [
                {"address": c.address, "name": c.name, "role": c.role} for c in clients.clients]})
        return
    file = path() if file is None else file
    datastore_mode.guard_store("I06", file, backend="file")
    if not clients.clients:
        try:
            file.unlink()
        except FileNotFoundError:
            pass
        return
    file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".clients-", dir=file.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(dump(clients))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        inventory_access.shield(Path(tmp))    # the inventory account may search this folder (D642)
        os.replace(tmp, file)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def add(clients: ClientList, address: str, name: str, lan: list | None = None) -> ClientList:
    """`clients` with a new entry, always read-only (N3). With `lan` (networks), the entry must lie inside one of them,
    as a printer's address must. Raises ClientsError."""
    entry = Client(normal_address(address), _name(name), READ)
    if lan is not None and not _inside(entry.address, lan):
        raise ClientsError(OUTSIDE_LAN)
    if clients.find(entry.address) is not None:
        raise ClientsError(f"{entry.address} is already listed.")
    return ClientList(BIND, _check([*clients.clients, entry]))


def remove(clients: ClientList, address: str) -> ClientList:
    key = normal_address(address)
    if clients.find(key) is None:
        raise ClientsError(f"{key} is not listed.")
    left = tuple(c for c in clients.clients if c.address != key)
    return ClientList(BIND if left else None, left)


def set_role(clients: ClientList, address: str, role: str) -> ClientList:
    key, role = normal_address(address), _role(role)
    if clients.find(key) is None:
        raise ClientsError(f"{key} is not listed.")
    return replace(clients, clients=tuple(replace(c, role=role) if c.address == key else c for c in clients.clients))


def change(op: str, address: str, *, name: str = "", role: str | None = None, file: Path | None = None,
           sync: bool = True) -> ClientList:
    """The one root entry point for the console's helper op and the CLI: `op` is add, remove or role. It writes the
    file, then (with `sync`) brings the listener in line with it (`moonraker_takeover.follow_clients`). Raises ClientsError
    for a change that is not allowed (nothing written); `moonraker_takeover.TakeoverError` when the listener could not
    follow (the file is written; `sudo spoolwarden modules apply` finishes it). The page's helper passes sync=False: it
    may not write the listener's unit files, so it starts the apply job, which brings the listener in line as root."""
    from . import config, moonraker_takeover as takeover

    file = path() if file is None else file
    if moved_store.in_database("I06"):
        before = _load_database()
    else:
        datastore_mode.guard_store("I06", file, backend="file")
        before = _load_raw(file)
    cfg = config.load()
    if op == "add":
        if role is not None:
            raise ClientsError(ADD_TAKES_NO_ROLE)
        after = add(before, address, name, takeover._lan_networks(cfg))
    elif op == "remove":
        after = remove(before, address)
    elif op == "role":
        after = set_role(before, address, role or "")
    else:
        raise ClientsError("Unknown change: use add, remove or role.")
    save(after, file)
    if sync:
        takeover.follow_clients(file)
    return after
