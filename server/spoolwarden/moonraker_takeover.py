"""Policy and managed unit for stock Moonraker's Spoolman compatibility port."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import ipaddress
import contextvars
import http.client
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import threading
import time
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
UNIT_USER = "spoolwarden-inventory"     # the user the unit runs as, so the owner of its listening socket
PROC = Path("/proc")                    # where the kernel lists the sockets and the processes that hold them
LISTEN = "0A"                           # the state of a listening socket in /proc/net/tcp
PORT_LOOKS = 10                         # how often the root check looks again while what it sees is not settled
READY_KEY = Path("/run/spoolwarden-listener/ready-key")  # the unit's secret of this start, made by root before it starts
READY_KEY_HEX = re.compile(r"[0-9a-f]{64}")     # what the secret looks like: 32 random bytes in hex
READY_NONCE_HEX = re.compile(r"[0-9a-f]{1,64}")  # what a challenge looks like: up to 32 random bytes in hex
NAT_TOOLS = (("nft", "list", "ruleset"), ("iptables", "-t", "nat", "-S"), ("ip6tables", "-t", "nat", "-S"))   # the programs that list the NAT rules
ROW_LOOKUP_WAIT_S = 1.0                 # how long the Checks row waits for the printers' name look-ups, all together, in seconds
LOOKUP_KEEP_S = 60.0                    # how long the Checks row keeps a name's last look-up, in seconds
_looks: dict = {}                       # (name, port) -> the Checks row's last look-up of it (`_row_look`)
_looks_lock = threading.Lock()          # one request at a time decides whether a name is looked up anew
NAT_TIMEOUT_S = 5                       # how long each of them may take, in seconds
NAT_VERBS = ("dnat", "redirect", "tproxy")  # what a NAT rule that sends traffic elsewhere is called (any case)
READY_PROOF_TIMEOUT_S = 2               # how long the root check waits for the proving answer, in seconds
GENERATION_ENV = "SPOOLWARDEN_LISTENER_GENERATION"     # the drop-in's variable naming the policy generation the unit starts with (ENTERPRISE_PG)
GENERATION_HEX = re.compile(r"[0-9a-f]{32}")            # what a policy generation looks like
GENERATION_LINE = re.compile(rf"Environment={GENERATION_ENV}=([0-9a-f]{{32}})")     # the drop-in line that carries it
GENERATION_TIMEOUT_S = 2                # how long the Hub's readiness waits for the listener's answer, in seconds
_proving = contextvars.ContextVar("port_proving", default=False)    # set while a check before the arming runs: `_look` then proves the answer too
PORT_LOOK_WAIT_S = 0.3                  # the pause between two of those looks, in seconds
PORT_REASONS = ("foreign", "unseen", "unreadable", "stopped", "unproven", "unconfirmed")    # why the port is not proven to be the unit's
PORT_REASON_TEXT = {                    # the same as the owner reads it; {port} and {program} are filled in
    "foreign": "Another program is using port {port}{program}. Stop it before switching the listener on.",
    "unseen": ("Port {port} is in use, but the Hub cannot see which program holds it; it may run in another container. "
               "Free the port before switching the listener on."),
    "unreadable": ("The Hub could not check which program uses port {port}, because /proc or systemd did not answer. "
                   "No printer was admitted. Check the Hub system log, then try again."),
    "stopped": "The listener stopped right after it started. Check the Hub system log, then try again.",
    "unproven": ("The listener holds port {port}, but what answers there did not prove that it comes from the listener: "
                 "something may redirect the port to another program. Remove the redirect (a container publishing the port, "
                 "or a firewall rule), restart the listener, then try again. The check does not see every redirect, for example not one "
                 "without a port number in its rule, one matched through an ipset, or one made on another device."),
    "unconfirmed": ("The Hub cannot confirm that its own listener has port {port}: the program on it could not be seen from "
                    "here. Check the Hub system log, then try again."),
}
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
FOLLOWING_NOTE = ("The Klipper compatibility listener is being changed to admit this printer; it takes a few seconds. "
                  f"To see what to set on the printer, run: {FOLLOW_COMMAND}")        # the answer when the root job does the work
UNFOLLOWING_NOTE = ("The Klipper compatibility listener is being changed to stop admitting this printer; it takes a few seconds. "
                    f"If another printer cannot be found just then, the address stays admitted until you run: {FOLLOW_COMMAND}")   # the answer when the root job stops admitting the printer
FORGET_WAIT_S = 3             # seconds a removal that asks the helper looks for the change, counted from the forget
FORGET_GRACE_S = 0.5          # what its answer waits beyond that for a look that is under way, so it comes within 4 s
FORGET_LOOK_S = 0.5           # the pause between two looks at the policy while it waits
FORGET_STEP = f"when every registered Klipper printer can be found at one address, run: {FOLLOW_COMMAND}"    # the only step a forget advises: it cuts no printer off
FORGET_UNSEEN = (f"The forgotten printer's address may still have access to the spools on port {PORT}. "
                 f"If so, {FORGET_STEP}")     # a forget's sentence when the policy could not be looked at in time
NOTHING_OPEN = "The printer list of the Klipper compatibility listener holds only registered printers and NFC readers."    # said when a forget left nothing open
LAST_GONE = "The last Klipper printer is gone, so the Klipper compatibility listener keeps no printer."   # said when the listener keeps none
LOCAL = ipaddress.IPv4Address("127.0.0.1")
MARK_LEN = 16     # hex digits of the mark of the printer that proves a tag reader's address
READER_LOOKUP_WAIT = 4.0      # seconds Checks waits for the printers' names, all look-ups together
MARK_HEX = re.compile(rf"[0-9a-f]{{{MARK_LEN}}}")     # a whole mark as the policy file holds it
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

    def policy_action(self, *, armed: bool, printer_edits: bool = False, readers: Mapping | None = None,
                      cfg: Mapping | None = None):
        """`readers` is `reader_keys`: what the file holds for the tag readers. `cfg` as in `_port_entry`."""
        from .apply import Action

        extra = {"printer_edits": True} if printer_edits else {}    # written only when on: off is 0.7.7's bytes
        payload = json.dumps({"armed": armed, **extra, **(readers or {}), **_port_entry(cfg), **self.config()},
                             sort_keys=True) + "\n"
        return Action("install_file", (str(POLICY), payload, "0644", "root:root"))

    def install_actions(self, *, printer_edits: bool = False, api_clients=None, readers: Mapping | None = None,
                        cfg: Mapping | None = None):
        """The unit, its drop-in (this policy's printers joined with the D12 client list, 3.3) and the policy file,
        closed."""
        from .apply import Action

        dropin = dropin_text(self, api_clients)
        return [Action("install_unit", UNIT), Action("install_file", (DROPIN, dropin, "0644", "root:root")),
                self.policy_action(armed=False, printer_edits=printer_edits, readers=readers, cfg=cfg)]


def check_listener_credential() -> None:
    """Root pre-start check for the client list handed to the listener by systemd.

    The listener cannot enter the settings folder to see the seal next to the original.
    Check that source on every start, including restarts with an existing drop-in.
    """
    from . import datastore_mode, inventory_api_clients, moved_store

    if moved_store.in_database("I06") or inventory_api_clients.listener_path() is None:
        return
    try:
        datastore_mode.guard_store("I06", inventory_api_clients.path(), backend="file")
    except datastore_mode.DatastoreRefused as exc:
        raise SystemExit(f"{exc.reason}: {exc}. {exc.action}") from None


def prepare_ready_key(path: Path | None = None) -> None:
    """Root pre-start step: a new secret for this start, readable by the unit's user and root only. The unit proves with it
    that an answer on the port comes from the unit; a program that only redirects the port never sees it."""
    import pwd      # POSIX only

    path = READY_KEY if path is None else path
    user = pwd.getpwnam(UNIT_USER)
    staging = path.with_name(path.name + ".new")
    staging.unlink(missing_ok=True)
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    try:
        os.fchown(fd, user.pw_uid, user.pw_gid)
        os.write(fd, secrets.token_hex(32).encode("ascii"))
    finally:
        os.close(fd)
    os.replace(staging, path)


def read_ready_key(path: Path | None = None) -> str | None:
    """The secret of this start, None when there is none or it is not well formed."""
    try:
        text = (READY_KEY if path is None else path).read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None
    return text if READY_KEY_HEX.fullmatch(text) else None


def ready_proof(key: str, nonce: str) -> str:
    """The answer to a challenge: only the holder of the secret can make it, and a captured one is of no use for another."""
    return hmac.new(key.encode("ascii"), nonce.encode("ascii"), hashlib.sha256).hexdigest()


def _challenge(host: str, key: str) -> bool:
    """Whether the program that answers at `host`:PORT proves with `key` that it is the unit. The request comes from
    127.0.0.1, which the unit's readiness answer accepts, also when `host` is one of this computer's own addresses."""
    nonce = secrets.token_hex(16)
    conn = http.client.HTTPConnection(host, PORT, timeout=READY_PROOF_TIMEOUT_S, source_address=(str(LOCAL), 0))     # no proxy of the environment is used
    try:
        conn.request("GET", f"{READY}?nonce={nonce}")
        reply = conn.getresponse()
        body = json.loads(reply.read(512)) if reply.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        conn.close()
    proof = body.get("proof") if isinstance(body, dict) else None
    return isinstance(proof, str) and hmac.compare_digest(proof, ready_proof(key, nonce))


def _lan_hosts() -> list[str]:
    """The addresses of this computer that printers come in by, when the listener binds all of them; else none (it is then
    reached on 127.0.0.1 only). The bind is the listener's own (`listener_bind`: a client list makes it the network); when
    the policy cannot be read, the addresses are challenged."""
    from . import pairing

    try:
        policy, _ = read_admission(POLICY)
    except (OSError, ValueError):
        return pairing.local_ips()[:8]
    if listener_bind(policy, _api_clients()) not in (None, "0.0.0.0"):
        return []
    return pairing.local_ips()[:8]


def _holds(spec: str) -> bool:
    """Whether a rule's port list (a number, a range or a list of them, as nft or iptables write it) holds PORT."""
    for word in re.split(r",| \. ", spec.strip("{} ")):
        found = re.fullmatch(r"\s*([0-9]*)\s*([-:]?)\s*([0-9]*)\s*", word)
        if found is None or not (found[1] or found[3]):
            continue
        low = int(found[1] or 0)
        high = int(found[3] or 65535) if found[2] else low     # an open range (`7000:`) goes to the last port
        if low <= PORT <= high:
            return True
    return False


_JOINED = r"(?:\s+\.\s+\w+(?:\s+\w+){0,2})*"  # nft: what a concatenation joins after `dport` (`. ip daddr`)


# the comment a firewall rule carries, in either listing's spelling
_COMMENT = re.compile(r'(?<![\w.-])(?:--comment\s+(?:"(?:[^"\\\n]|\\.)*"|\S+)|comment\s+"(?:[^"\\\n]|\\.)*")')


def _matches_port(head: str) -> bool:
    """Whether the matching part of a rule (all before its action) names PORT as the destination port. The action's own
    address and port are not part of it."""
    found = re.findall(r"(!\s*)?--(?:dport|dports|destination-port|destination-ports)\s+([0-9:,]+)", head)
    found += re.findall(rf"(?<![\w-])dport{_JOINED}\s+(!=\s*)?(\{{[^}}]*\}}|[0-9][0-9-]*)", head)
    return any(_holds(spec) != bool(negated) for negated, spec in found)


def _entries(spec: str, named: dict[str, str]) -> list[tuple[str, str]]:
    """The (key, value) pairs of a set or map as a rule names it: written in place, or `@name` of the listing."""
    text = named.get(spec[1:], "") if spec.startswith("@") else spec.strip("{}")
    pairs = [entry.partition(" : ")[::2] for entry in text.split(",")]
    # an element of a named set may carry a counter or a time: `47922 counter packets 0 bytes 0`
    return [(re.split(r"\s+(?:counter|timeout|expires)\b", key)[0], value) for key, value in pairs]


def _rules(listing: str):
    """Each line of a listing with the chain it is in (`-A <chain>` of iptables, `chain <name> {` of nft)."""
    chain = ""
    for line in (raw.strip() for raw in listing.splitlines()):
        opened = re.match(r"chain ([\w.-]+) \{", line)
        if opened:
            chain = opened[1]
        elif line == "}":
            chain = ""
        elif line.startswith("-a "):
            yield line.split()[1], line
        else:
            yield chain, line


def _redirects_port(listing: str) -> bool:
    """Whether a listing of NAT rules (nft or iptables) holds a rule that sends traffic for PORT elsewhere: in the rule
    itself, through a chain it jumps to, or through a named or written set, map or verdict map of ports. Not seen: a rule
    with no destination-port match, a port matched another way (an ipset, raw payload bytes, `>` or `<`, a service name),
    and whatever these listings do not hold (another table kind such as mangle, tc or IPVS, another device)."""
    listing = _COMMENT.sub("", listing.lower())      # a rule's own words must not be read as its action or port
    named = {name: " ".join(elements.split()) for name, elements in
             re.findall(r"\b(?:set|map)\s+([\w.-]+)\s*\{[^{}]*?elements\s*=\s*\{([^{}]*)\}", listing)}
    redirect = r"(?<![\w.-])(?:dnat|redirect|tproxy)(?![\w.-])"
    jump = r"(?<![\w.-])(?:-j|-g|jump|goto)\s+([\w.-]+)"
    rules = list(_rules(listing))
    sending = {chain for chain, line in rules if re.search(redirect, line)}     # the chains that redirect, or lead to one
    while True:
        more = {chain for chain, line in rules
                if chain not in sending and any(to in sending for to in re.findall(jump, line))}
        if not more:
            break
        sending |= more
    for _, line in rules:
        for kind, spec in re.findall(rf"dport{_JOINED}\s+(v?map)\s+(\{{[^}}]*\}}|@[\w.-]+)", line):
            for key, value in _entries(spec, named):
                leads = (re.search(redirect, line) if kind == "map"
                         else any(to in sending for to in re.findall(jump, value)))
                if leads and _holds(key):
                    return True
        action = re.search(redirect, line) or next((m for m in re.finditer(jump, line) if m[1] in sending), None)
        if action is None:
            continue
        head = line[:action.start()]
        for negated, spec in re.findall(rf"(?<![\w-])dport{_JOINED}\s+(!=\s*)?(@[\w.-]+)", head):
            if any(_holds(key) for key, _ in _entries(spec, named)) != bool(negated):
                return True
        if _matches_port(head):
            return True
    return False


def _nat_redirects() -> bool:
    """Whether the NAT rules of this computer send traffic for PORT elsewhere. A rule on traffic that comes in from the
    network cannot be met by a request from this computer, so the rules are read too. A tool that is not there, or does not
    answer, shows nothing."""
    for command in NAT_TOOLS:
        try:
            listing = subprocess.run(command, capture_output=True, text=True, timeout=NAT_TIMEOUT_S, check=False).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if _redirects_port(listing):
            return True
    return False


def _answer_is_ours() -> bool:
    """Whether what answers on PORT proves, with the unit's secret, that it is the unit, on 127.0.0.1 and on this computer's
    own network addresses (root reads the secret), and no NAT rule sends the port's traffic elsewhere."""
    key = read_ready_key()
    if key is None:
        return False
    if not all(_challenge(host, key) for host in (str(LOCAL), *_lan_hosts())):
        return False
    return not _nat_redirects()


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
    from . import moved_store

    if moved_store.in_database("I06"):
        # The list has moved: the listener reads it from PostgreSQL and gets no file. The drop-in names the policy
        # generation instead; the unit reports it, and the Hub's readiness waits for it (listener_pending).
        return dropin + f"Environment={GENERATION_ENV}={listener_generation(dropin, policy, api_clients)}\n"
    if api_clients is not None and api_clients.clients:
        # The listener's user cannot enter the settings folder (root:group 2750): systemd hands it the root-owned
        # file at start. A change restarts the unit (sync_clients), so it always reads the current list.
        from . import inventory_api_clients

        dropin += f"LoadCredential={inventory_api_clients.CREDENTIAL}:{inventory_api_clients.path()}\n"
    return dropin


def listener_generation(allowed: str, policy: Policy | None, api_clients) -> str:
    """The policy generation of a listener started with the drop-in text `allowed`, the printer `policy` and the client
    list `api_clients`: any change to one of them gives another value."""
    clients = api_clients.as_json() if api_clients is not None else None
    text = json.dumps({"allowed": allowed, "policy": policy.config() if policy is not None else None,
                       "clients": clients}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def started_generation() -> str:
    """The policy generation this listener process was started with (its drop-in's variable), "" when none."""
    value = os.environ.get(GENERATION_ENV, "")
    return value if GENERATION_HEX.fullmatch(value) else ""


def wanted_generation(path: Path | str | None = None) -> str | None:
    """The policy generation the installed drop-in starts the listener with; None when there is no drop-in or it names
    none (the listener is off, or a file-mode drop-in). Raises OSError when the drop-in cannot be read."""
    try:
        text = Path(DROPIN if path is None else path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    for line in text.splitlines():
        found = GENERATION_LINE.fullmatch(line.strip())
        if found:
            return found[1]
    return None


def reported_generation() -> str | None:
    """The policy generation the running listener reports in its readiness answer; None when it does not answer as the
    listener (stopped, starting, refusing). No proxy of the environment is used."""
    conn = http.client.HTTPConnection(str(LOCAL), PORT, timeout=GENERATION_TIMEOUT_S)
    try:
        conn.request("GET", READY)
        reply = conn.getresponse()
        body = json.loads(reply.read(512)) if reply.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    if not isinstance(body, dict) or body.get("name") != NAME:
        return None
    value = body.get("generation")
    return value if isinstance(value, str) and GENERATION_HEX.fullmatch(value) else None


def listener_pending() -> bool:
    """Whether the installed drop-in asks for a policy generation the running listener has not reported yet. A drop-in
    that cannot be read counts as pending: nothing shows the listener serves the new policy."""
    try:
        wanted = wanted_generation()
    except OSError:
        return True
    return wanted is not None and reported_generation() != wanted


def _port_entry(cfg: Mapping | None = None) -> dict:
    """The Hub's port for the listener's policy file, only while `security.mdns` is off: the listener cannot enter the
    settings folder, and with the advert on it reads the port there. A caller that has the settings hands them in as
    `cfg`; else they are read."""
    from . import config
    from .apply.systemd_units import mdns_on

    from . import hubport

    cfg = config.load() if cfg is None else cfg
    return {} if mdns_on(cfg) else {"hub_port": cfg.get("port", hubport.FALLBACK_PORT)}


def port_in_policy(data: bytes | None, cfg: Mapping | None = None) -> bytes | None:
    """The policy file's bytes `data` with the port entry as the settings `cfg` have it; None when there is no file,
    it cannot be read as one, or nothing changes."""
    try:
        info = None if data is None else json.loads(data)
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None
    new = {key: value for key, value in info.items() if key != "hub_port"} | _port_entry(cfg)
    return None if new == info else (json.dumps(new, sort_keys=True) + "\n").encode()


def clients_policy_action(*, armed: bool, cfg: Mapping | None = None):
    """The policy file of a Hub with D12 clients but no Klipper printer: no printer admitted, bind from the client
    file. `Policy.parse` would refuse it (it needs a printer); `read_admission` reads it. 0.7.7 never reads it: with
    no `native_moonraker` in the settings its apply disables the unit (plan 3.3, V9)."""
    from .apply import Action

    payload = json.dumps({"armed": armed, "bind": "0.0.0.0", "clients": [], **_port_entry(cfg)}, sort_keys=True) + "\n"
    return Action("install_file", (str(POLICY), payload, "0644", "root:root"))


def read_policy(path: Path) -> tuple[Policy, bool]:
    return _read_policy_file(path)[:2]


def _read_policy_file(path: Path) -> tuple[Policy, bool, dict, bool]:
    """(policy, armed, the proven tag readers as address -> mark, whether the others are limited)."""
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
    info.pop("hub_port", None)    # the port page's (`_port_entry`)
    if type(info.pop("printer_edits", False)) is not bool:
        raise ValueError("invalid Moonraker printer-edits switch")
    proofs, limit = info.pop("reader_printers", {}), info.pop("reader_only", True)
    if (type(limit) is not bool or not isinstance(proofs, dict)
            or any(not isinstance(mark, str) or not MARK_HEX.fullmatch(mark) for mark in proofs.values())):
        raise ValueError("invalid Moonraker tag-reader entry")
    return Policy.parse(info), armed, proofs, limit


def limited_readers(path: Path = POLICY) -> frozenset:
    """The tag readers' addresses that only look up: those no registered printer is proven to have, unless the switch is
    off. Raises OSError or ValueError."""
    policy, _, proofs, limit = _read_policy_file(path)
    return frozenset(r for r in policy.nfc_readers if r not in proofs) if limit else frozenset()


def read_admission(path: Path = POLICY) -> tuple[Policy | None, bool]:
    """The listener's reader of its policy file: (printer policy, armed). The policy is None for a clients-only Hub's
    file (`clients_policy_action`); anything else reads as `read_policy` does. Raises OSError or ValueError."""
    with path.open("rb") as file:
        data = file.read(MAX_POLICY_BYTES + 1)
    if len(data) > MAX_POLICY_BYTES:
        raise ValueError("Moonraker policy too large")
    info = json.loads(data)
    if isinstance(info, dict) and info.get("clients") == [] and set(info) - {"hub_port"} == {"armed", "bind", "clients"}:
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
        edits, readers = printer_edits(cfg), reader_keys(cfg, bridge)
        return (bridge.install_actions(printer_edits=edits, api_clients=clients, readers=readers, cfg=cfg),
                [*ready, bridge.policy_action(armed=True, printer_edits=edits, readers=readers, cfg=cfg)])
    if clients is not None and cfg.get("inventory_backend") == "native":
        dropin = dropin_text(None, clients)
        return ([Action("install_unit", UNIT), Action("install_file", (DROPIN, dropin, "0644", "root:root")),
                 clients_policy_action(armed=False, cfg=cfg)],
                [*ready, clients_policy_action(armed=True, cfg=cfg)])
    return [], []


def sync_clients(cfg: dict, api_clients) -> None:
    """Bring the listener in line after the client list changed (root): rewrite the drop-in and restart the listener
    when either list has entries, else switch it off (only when no printer policy is set). Raises TakeoverError.
    Writes under the listener lock; a caller that has not read `cfg` and the list inside it uses `follow_clients`."""
    from . import apply, config

    with config.listener_change():
        install, start = listener_actions(cfg, api_clients)
        if not install:
            if cfg.get("native_moonraker") is None:
                apply.execute([apply.Action("disable", UNIT), apply.Action("remove_file", str(POLICY)),
                               apply.Action("remove_file", DROPIN), apply.Action("daemon_reload")])
            return
        *ready, arm = start
        _bring_up([*install, apply.Action("daemon_reload"), *ready], arm, retry="run: sudo spoolwarden modules apply")


def follow_clients(file: Path | None = None) -> None:
    """`sync_clients` on what is stored now (root): the settings and the client list (`file`: in place of the usual
    one) are read under the listener lock, so of a printer change and a client change at once the later one keeps
    what the earlier wrote."""
    from . import config

    with config.listener_change():
        sync_clients(config.load(), _api_clients_to_write(file))


def _bring_up(start: list, arm, *, retry: str) -> None:
    """Start the closed listener and admit its clients (root): `start` ends with the wait for its answer, `arm` is the
    policy file that opens it. An answer proves nothing about who gave it, so the port has to be the unit's own before
    the start and again before `arm`. Raises TakeoverError with nothing armed; `retry` ends the general sentence."""
    from . import apply

    require_port_owner()
    try:
        apply.execute(start)
        require_port_owner(serving=True)
        apply.execute([arm])
    except apply.ApplyError:
        raise TakeoverError(port_taken() or f"The listener did not start. Check the Hub system log, then {retry}") from None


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


def reader_only(cfg: dict) -> bool:
    """The switch `inventory_reader_only` in the settings: on unless it is the bool false."""
    return cfg.get("inventory_reader_only") is not False


def _mark(pid: str, printer) -> str:
    """What names the registry entry that proved an address: it changes with the printer's id, host or port."""
    return hashlib.sha256(json.dumps([pid, *_target(printer)]).encode()).hexdigest()[:MARK_LEN]


def _reader_proofs(readers: Sequence[str]) -> dict:
    """address -> mark for the tag readers a registered Klipper printer resolves to, and to nothing else. When a printer
    cannot be looked up now, the proof the policy file holds for its unchanged entry is kept."""
    from .bridge import registry

    try:
        known = _klipper_printers(registry.peek())
    except Exception:  # noqa: BLE001 - no registry, no proof: the limits hold
        return {}
    try:
        earlier = _read_policy_file(POLICY)[2]
    except (OSError, ValueError):
        earlier = {}
    kept, found = {}, {}
    for pid, printer in sorted(known.items()):
        mark, ips = _mark(pid, printer), _addresses(printer)
        if len(ips) == 1:
            address = str(next(iter(ips)))
            if address in readers:
                found.setdefault(address, mark)
        elif not ips:
            kept.update({address: was for address, was in earlier.items() if was == mark and address in readers})
    return {**kept, **found}


def reader_keys(cfg: dict, policy: Policy) -> dict:
    """What the policy file holds for the tag readers: nothing without one (the file is then as it always was)."""
    if not policy.nfc_readers:
        return {}
    keys: dict = {"reader_printers": _reader_proofs(policy.nfc_readers)}
    if not reader_only(cfg):
        keys["reader_only"] = False
    return keys


def reader_switch_differs(cfg: dict) -> bool:
    """True when the listener has a tag reader and its policy file does not say what the saved switch says."""
    policy = for_config(cfg)
    if policy is None or not policy.nfc_readers:
        return False
    try:
        return _read_policy_file(POLICY)[3] != reader_only(cfg)
    except (OSError, ValueError):
        return True


def _reprove(cfg: dict) -> None:
    """Write the policy file again when what it holds for the tag readers is not what the registry gives now (root)."""
    from . import apply

    policy = for_config(cfg)
    if policy is None or not policy.nfc_readers:
        return
    try:
        _, armed, proofs, limit = _read_policy_file(POLICY)
    except (OSError, ValueError):
        return
    keys = reader_keys(cfg, policy)
    if (keys["reader_printers"], keys.get("reader_only", True)) != (proofs, limit):
        apply.execute([policy.policy_action(armed=armed, printer_edits=printer_edits(cfg), readers=keys, cfg=cfg)])


def reader_rights(cfg: dict) -> dict | None:
    """What the policy file lets the tag readers admitted by address do, for Checks; None without one. `open`: every
    reader while the switch is off; else `limited` (they only look up), `shared` ([address, the names of the printers
    that proved it]) and `listed` (readers whose own client-list entry says read and write). Raises when a part cannot be
    read."""
    from . import inventory_api_clients
    from .bridge import registry

    saved = for_config(cfg)
    if saved is None or not saved.nfc_readers:
        return None
    policy, _, proofs, limit = _read_policy_file(POLICY)
    readers = policy.nfc_readers
    if not readers:
        return None
    if not limit:
        return {"open": list(readers), "limited": [], "shared": [], "listed": []}
    api = inventory_api_clients.load()      # not `read`: a list that cannot be read is not an empty one
    listed = [r for r in readers if api.exact_role(r) == inventory_api_clients.READ_WRITE]
    known = _klipper_printers(registry.peek()) if proofs else {}
    shared = [[r, [_name(pid, p) for pid, p in sorted(known.items()) if _mark(pid, p) == proofs[r]]]
              for r in readers if r in proofs]
    return {"open": [], "limited": [r for r in readers if r not in proofs and r not in listed], "shared": shared,
            "listed": listed}


def reader_refused(limited: Sequence[str]) -> list[str]:
    """The names of the registered Klipper printers that resolve now to one of the `limited` addresses, so their usage
    reports are refused. The look-ups run beside each other and are given up after READER_LOOKUP_WAIT; a name with no
    answer by then is left out."""
    from .bridge import registry

    known = _klipper_printers(registry.peek())
    found: dict = {}     # printer id -> the addresses its name gave

    def look(pid, printer):
        found[pid] = _addresses(printer)

    threads = [threading.Thread(target=look, args=item, daemon=True) for item in known.items()]
    for thread in threads:
        thread.start()
    end = time.monotonic() + READER_LOOKUP_WAIT
    for thread in threads:
        thread.join(max(0.0, end - time.monotonic()))
    return [_name(pid, printer) for pid, printer in sorted(known.items())
            if len(ips := found.get(pid, ())) == 1 and str(next(iter(ips))) in limited]


def printer_edits_action(cfg: dict):
    """Rewrite the policy file with its current armed state and the settings' switches (run as root), or None when the
    native listener is not set up."""
    policy = for_config(cfg)
    if policy is None:
        return None
    try:
        armed = read_policy(POLICY)[1]
    except (OSError, ValueError):
        return None
    return policy.policy_action(armed=armed, printer_edits=printer_edits(cfg), readers=reader_keys(cfg, policy),
                                cfg=cfg)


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


class PortOwnerError(TakeoverError):
    """PORT is not proven to be the listener unit's own, so nobody is admitted."""

    def __init__(self, look: PortLook):
        super().__init__(look.text())
        self.reason = look.reason       # one of PORT_REASONS


@dataclass(frozen=True)
class PortLook:
    holder: str         # listener (every socket on PORT is held by the unit only), other or free
    reason: str = ""    # why the holder is other: a PORT_REASONS entry
    program: str = ""   # the program outside the unit, as "name, process 12"

    def text(self) -> str:
        """The reason as the owner reads it."""
        return PORT_REASON_TEXT[self.reason].format(port=PORT, program=f" ({self.program})" if self.program else "")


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
    reason: str = ""    # why it was not set here: a REASONS entry, "not_admitted" or "not_written"; "" for the console


@dataclass(frozen=True)
class EnableResult:
    policy: Policy                              # what the listener now admits
    skipped: tuple[Skipped, ...]                # printers left out, with the reason
    written: tuple[str, ...]                    # ids of the printers whose settings were changed here
    instructions: tuple[Instruction, ...]       # printers the owner sets by hand
    tell: tuple[str, ...] = ()                  # names of the written printers whose Klipper was not restarted


@dataclass(frozen=True)
class ListenerState:
    on: bool                    # the policy is in the settings and the unit is enabled
    armed: bool                 # the policy file admits clients
    bind: str | None            # the address the listener binds, None when there is no policy
    clients: tuple[str, ...]    # the printer addresses it admits
    port_holder: str            # listener, other or free
    printer_edits: bool         # printer web pages may edit spools (the D7 switch)
    api_clients: int = 0        # the entries of the D12 API client list, which keep the listener on without a printer
    port_reason: str = ""       # when port_holder is other: what is known (a PORT_REASONS entry, foreign only when a program was seen); "" if not known
    api_unread: bool = False    # the API client list could not be read, so api_clients says nothing


@dataclass(frozen=True)
class OffHub:
    printer_id: str     # the registry key of the printer
    name: str           # what the owner calls it
    server: str | None  # host:port the printer reports to, None when it has none
    reason: str         # elsewhere, none (no section), unreachable, or listener_off (reports to this Hub's port, nothing serves it)


def _klipper_printers(printers: Mapping) -> dict:
    return {pid: p for pid, p in printers.items() if p.family == "klipper" and p.configured}


def _name(pid: str, printer) -> str:
    return printer.name or pid


def kept_note(names: Sequence[str]) -> str:
    """What the follow job says when it dropped nothing because a registered printer could not be reached: true for an add,
    a move and a remove alike."""
    return (f"The Klipper compatibility listener kept every address it had: {', '.join(names)} could not be reached just now, so "
            "the Hub cannot tell which addresses are stale. An address that no printer uses any more may still be admitted. "
            f"When that printer is on, run: {FOLLOW_COMMAND}")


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


def _target(printer) -> tuple:
    """What a look-up of `printer` asks for: (name or address, port)."""
    return printer.host or printer.ip, printer.port


@contextmanager
def _changing():
    """Held from the read of the registry and the policy to the write of the new one: of two changes at once, the later
    one sees what the earlier wrote (D829). Yields the registered Klipper printers; the settings are read again inside.
    The printers are looked up before the lock is taken (one registered or moved meanwhile: the lock is given back for
    its look-up), and `_addresses` answers from those looks while it is held: a slow name holds nobody else."""
    from . import config
    from .bridge import registry

    prior = getattr(_NOTES, "found", None)
    found = {} if prior is None else prior      # _target -> addresses; an inner `_changing` shares the outer one's
    try:
        while True:
            for printer in _klipper_printers(registry.load()).values():
                if _target(printer) not in found:
                    found[_target(printer)] = _addresses(printer)
            with config.listener_change():
                known = _klipper_printers(registry.load())
                if all(_target(printer) in found for printer in known.values()):
                    _NOTES.found = found
                    yield known
                    return
    finally:
        _NOTES.found = prior


def _addresses(printer) -> set:
    found = getattr(_NOTES, "found", None)     # the looks `_changing` made
    if found is not None and _target(printer) in found:
        return found[_target(printer)]
    try:
        answers = socket.getaddrinfo(*_target(printer), socket.AF_INET, socket.SOCK_STREAM)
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


def _unit_cgroup() -> str:
    """The control group systemd runs the listener unit in, "" while it does not run. Raises OSError when systemd does
    not answer. Asked rather than built from the unit's name: a user's own service manager can run a unit of that name."""
    try:
        done = subprocess.run(["systemctl", "show", "--property=ControlGroup", "--value", UNIT], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=10)
    except subprocess.SubprocessError as exc:
        raise OSError(f"systemctl show: {exc}") from None
    if done.returncode:
        raise OSError(f"systemctl show: exit {done.returncode}")
    return done.stdout.strip()


def _unit_enabled() -> bool:
    try:
        return subprocess.run(["systemctl", "is-enabled", "--quiet", UNIT], stdin=subprocess.DEVNULL,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _port_sockets() -> dict[str, int]:
    """inode -> owner's user id of every socket that listens on PORT, IPv4 and IPv6. Raises OSError."""
    found = {}
    for name in ("tcp", "tcp6"):
        try:
            rows = (PROC / "net" / name).read_text(encoding="ascii").splitlines()[1:]
        except FileNotFoundError:
            if name == "tcp6":      # a kernel without IPv6 has no such table
                continue
            raise
        for row in rows:
            cols = row.split()
            if len(cols) > 9 and cols[3] == LISTEN and int(cols[1].rpartition(":")[2], 16) == PORT:
                found[cols[9]] = int(cols[7])
    return found


def _socket_links(inodes) -> tuple[list[tuple[int, str, Path]], bool]:
    """([(process id, inode, its descriptor)], whether a process could not be read) for the sockets `inodes`, each process
    once per socket. Every thread is read, because a thread can have descriptors of its own. Something that ends
    meanwhile is passed over."""
    links, hidden = {}, False
    for proc in PROC.iterdir():
        if not proc.name.isdigit():
            continue
        try:
            threads = list((proc / "task").iterdir())
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            hidden = True
            continue
        for thread in threads:
            try:
                for fd in (thread / "fd").iterdir():
                    try:
                        target = os.readlink(fd)
                    except (FileNotFoundError, ProcessLookupError):
                        continue
                    inode = target.removeprefix("socket:[").removesuffix("]")
                    if inode in inodes and target != inode:
                        links.setdefault((int(proc.name), inode), fd)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                hidden = True
    return [(pid, inode, fd) for (pid, inode), fd in links.items()], hidden


def _process_cgroup(pid: int) -> str:
    """The control group systemd sees the process in. Raises OSError."""
    paths = {}
    for row in (PROC / str(pid) / "cgroup").read_text(encoding="utf-8", errors="replace").splitlines():
        _, controllers, path = row.split(":", 2)
        paths[controllers] = path
    return paths.get("name=systemd", paths.get("", ""))     # systemd's own tree on cgroup v1, else the one of v2


def _outside_unit(links: list[tuple[int, str, Path]], unit: str) -> tuple[str, set[str]]:
    """(the first program outside the control group `unit` that holds one of the sockets or "", the sockets seen held)."""
    held = set()
    for pid, inode, fd in links:
        try:
            group = _process_cgroup(pid)
            name = (PROC / str(pid) / "comm").read_text(encoding="utf-8", errors="replace")
            if os.readlink(fd) != f"socket:[{inode}]":
                continue
        except (FileNotFoundError, ProcessLookupError):
            continue        # it ended after it was seen: its number may be another process by now
        held.add(inode)
        if not unit or not (group == unit or group.startswith(unit + "/")):
            shown = "".join(c for c in name if c.isprintable()).strip() or "unnamed"     # the program chose this name
            return f"{shown}, process {pid}", held
    return "", held


def _look() -> PortLook:
    """Who holds PORT, proven from the kernel's tables (root): `listener` only when every listening socket on it was
    seen and is held by processes of the unit's control group alone. What answers on the port is never asked."""
    try:
        sockets = _port_sockets()
        if not sockets:
            return PortLook("free")
        links, hidden = _socket_links(sockets)
        stranger, held = _outside_unit(links, _unit_cgroup())
        if stranger:
            return PortLook("other", "foreign", stranger)
        if hidden:
            return PortLook("other", "unreadable")
        if held != set(sockets) or _port_sockets().keys() != sockets.keys():
            return PortLook("other", "unseen")
    except (OSError, ValueError):
        return PortLook("other", "unreadable")
    # The unit holds the only socket, but a redirect of the port (NAT) sends the traffic elsewhere: only an answer that
    # carries the proof of this start shows that the port leads to the unit. Asked only before an arming.
    if _proving.get() and not _answer_is_ours():
        return PortLook("other", "unproven")
    return PortLook("listener")


def require_port_owner(*, serving: bool = False) -> None:
    """Refuse unless PORT belongs to the listener unit alone (root). Before the start it may be free; with `serving` the
    unit has to hold it. A process that ends during a look leaves it unsettled, so it looks again for a few seconds; a
    program outside the unit is refused at once. With `serving` the answer on the port has to carry the unit's proof too, so a
    redirect of the port to another program is refused (reason `unproven`). Raises PortOwnerError."""
    token = _proving.set(serving)
    try:
        for left in reversed(range(PORT_LOOKS)):
            look = _look()
            if look.holder == "free" and serving:
                look = PortLook("other", "stopped")
            if look.holder != "other":
                return
            if look.reason in ("foreign", "unproven") or not left:
                raise PortOwnerError(look)
            time.sleep(PORT_LOOK_WAIT_S)
    finally:
        _proving.reset(token)


def port_taken() -> str:
    """The sentence for a program outside the unit that holds PORT now (root), "" when none is seen."""
    look = _look()
    return look.text() if look.reason == "foreign" else ""


def _answers_as_listener() -> bool:
    try:
        with urllib.request.urlopen(f"{URL}{READY}", timeout=3) as reply:
            return json.loads(reply.read(512)).get("name") == NAME
    except (OSError, ValueError, AttributeError):
        return False


def _port_look() -> PortLook:
    """Who holds PORT, for showing it, with what is known when it is `other`. Root proves it. Another user cannot see the
    unit's process, so it goes by the socket's owner and the answer, which is why nothing is armed on this: a socket of
    another user is a program seen (`foreign`); the unit's own user whose answer did not come in time is `unconfirmed`."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return _look()
    try:
        sockets = _port_sockets()
    except (OSError, ValueError):
        return PortLook("free")     # no such table, as on Windows
    if not sockets:
        return PortLook("free")
    unit = _unit_uid()
    if unit is not None and set(sockets.values()) == {unit}:
        return PortLook("listener") if _answers_as_listener() else PortLook("other", "unconfirmed")
    return PortLook("other", "foreign" if unit is not None else "unconfirmed")


def _port_holder() -> str:
    """Who holds PORT, for showing it: `listener`, `other` or `free` (see `_port_look`)."""
    return _port_look().holder


def _port_reason(holder: str) -> str:
    """What is known about a `holder` of `other`: a PORT_REASONS entry, "" when it is not (looked at again, once)."""
    if holder != "other":
        return ""
    look = _port_look()
    return look.reason if look.holder == "other" else ""


def _unit_uid() -> int | None:
    """The user id of the unit's user, None when there is no such user."""
    import pwd      # POSIX only

    try:
        return pwd.getpwnam(UNIT_USER).pw_uid
    except KeyError:
        return None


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
    holder = _port_holder()
    from . import inventory_api_clients
    return ListenerState(wanted and _unit_enabled(), armed, listener_bind(policy, api),
                         policy.clients if policy else (), holder, read_printer_edits(POLICY), len(api.clients),
                         _port_reason(holder), api is inventory_api_clients.UNREAD)


def hand_line(printer) -> str:
    """The setting that points `printer` at this Hub, for the owner to paste: the Hub's address on the printer's /24 when
    the printer resolves (its lowest address when it resolves to several), else the Hub's first address."""
    from . import pairing

    ips = sorted(_addresses(printer))
    try:
        if ips:
            url = _hub_url(ips[0])
        else:
            mine = pairing.local_ips()
            url = f"http://{mine[0]}:{PORT}" if mine else f"http://<this Hub's address>:{PORT}"
    except TakeoverError:
        url = f"http://<this Hub's address>:{PORT}"
    return f"[{SECTION}] server: {url}"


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


# Moonraker v0.10.0 and v0.11.0 forget how far the filament had been fed when they restart and Klipper does not.
RESTART_NOTE = ("After Moonraker has restarted, also after an update, restart Klipper (`RESTART` in the console) when no "
                "print is running and before you choose another spool. Otherwise that spool is charged for all filament "
                "fed since Klipper started.")
HOME_NOTE = "An idle printer's Klipper restarts with its Moonraker, so the printer has to home again."  # said before the user confirms
IDLE_PRINT_STATES = ("standby", "complete", "cancelled", "error")  # print_stats.state with no print running or paused
IDLE_TIMEOUT_STATES = ("Idle", "Ready")  # idle_timeout.state while no gcode runs


def _printer_idle(client) -> bool:
    """Whether Klipper may be restarted now: no print, no gcode and no heater with a target. False also when the state
    cannot be read."""
    from .bridge.klipper.moonraker import MoonrakerError

    try:
        status = client.query({"print_stats": ["state"], "idle_timeout": ["state"], "heaters": ["available_heaters"]})
        heaters = status.get("heaters", {}).get("available_heaters") or []
        targets = client.query({name: ["target"] for name in heaters}) if heaters else {}
        return (status["print_stats"]["state"] in IDLE_PRINT_STATES
                and status["idle_timeout"]["state"] in IDLE_TIMEOUT_STATES
                and not any(targets[name]["target"] > 0 for name in heaters))
    except (MoonrakerError, OSError, ValueError, KeyError, TypeError):
        return False


MOONRAKER_NOT_RESTARTED = "but Moonraker did not restart"    # in what the owner is told when it runs on unchanged


def _write_printer(printer, ip: ipaddress.IPv4Address, url: str) -> str:
    """Set the printer's server line through Moonraker's file API, read it back, and only then restart Moonraker, with
    Klipper first when the printer is idle. "" when the line could not be set and read back; "restarted" when both
    restarted. Otherwise the line stays written and the answer is what the owner is told."""
    from .bridge.klipper.moonraker import Moonraker, MoonrakerError

    client = Moonraker(str(ip), printer.port, printer.api_key, timeout=8)
    try:
        old = client.read_config_file(MOONRAKER_CONF)
        if _section_span(old.split("\n")) is None and SECTION in client.server_config():
            return ""               # the section comes from an included file: not this file's to edit
        new = _with_server(old, url)
        client.write_config_file(MOONRAKER_CONF, new)
        if client.read_config_file(MOONRAKER_CONF) != new:
            client.write_config_file(MOONRAKER_CONF, old)
            return ""
    except (MoonrakerError, OSError, ValueError):
        return ""
    klipper = False
    if _printer_idle(client):
        try:
            client.restart_klipper()
            klipper = True
        except (MoonrakerError, OSError, ValueError):
            pass                    # the setting stays written; the owner is told
    try:
        client.restart_server()
    except (MoonrakerError, OSError, ValueError):
        return (f"the setting is written and Klipper {'restarted' if klipper else 'was not restarted'}, "
                f"{MOONRAKER_NOT_RESTARTED}. Restart Moonraker when no print is running. {RESTART_NOTE}")
    return "restarted" if klipper else RESTART_NOTE


def enable(cfg: dict, printer_ids: Sequence[str], *, write_printer_config: bool) -> EnableResult:
    """Start the listener for these registered Klipper printers (root). With `write_printer_config` each printer's
    own Moonraker is set to this Hub; the others come back as instructions. Raises TakeoverError."""
    from . import apply, config
    from .bridge import registry

    if cfg.get("inventory_backend") not in (None, "native"):
        raise TakeoverError("The listener serves the Spoolwarden inventory only.")
    require_port_owner()
    with _changing() as known:
        chosen = {}
        for pid in printer_ids:
            if pid not in known:
                raise TakeoverError("That is not a registered Klipper printer.")
            chosen[pid] = known[pid]
        policy, skipped = for_printers(cfg, chosen)
        if policy is None:
            raise TakeoverError("None of the chosen printers has one private address inside the Hub's local network.")
        policy = _apply_policy(cfg, policy)
    written, instructions, tell = point_at_hub(chosen, policy, write=write_printer_config)
    return EnableResult(policy, skipped, written, instructions, tell)


def _apply_policy(cfg: dict, policy: Policy) -> Policy:
    """Write `policy` into the settings and bring the listener up on it (root): the NFC readers that are still admitted are
    kept, the old settings come back when the listener does not start or the port is not its own. Returns the policy as written."""
    from . import apply, config

    with config.editing():
        before = config.load_raw()
        keep = [r for r in (before.get("native_moonraker") or cfg.get("native_moonraker") or {}).get("nfc_readers", [])
                if r in policy.clients]
        if keep:
            policy = Policy.parse({**policy.config(), "nfc_readers": keep})
        written = {**before, "native_moonraker": policy.config()}
        saved = config.load()      # the port as it is now; read before the save, so a failed read leaves nothing changed
        config.save(written)
    try:
        readers = reader_keys(cfg, policy)
        _bring_up([*policy.install_actions(printer_edits=printer_edits(cfg), api_clients=_api_clients_to_write(),
                                           readers=readers, cfg=saved),
                   apply.Action("daemon_reload"), apply.Action("enable", UNIT), apply.Action("wait_http", URL + READY)],
                  policy.policy_action(armed=True, printer_edits=printer_edits(cfg), readers=readers, cfg=saved),
                  retry="try again.")
    except TakeoverError:
        config.put_back(written, before)
        raise
    return policy


def _not_admitted(cfg: dict, pid: str, printer, policy: Policy | None) -> str:
    """Why `policy` does not admit `printer`: a REASONS entry, else "not_admitted"; "" when it is admitted."""
    ips = _addresses(printer)
    if len(ips) == 1 and policy is not None and str(next(iter(ips))) in policy.clients:
        return ""
    skipped = {s.printer_id: s.reason for s in for_printers(cfg, {pid: printer})[1]}
    return skipped.get(pid, "not_admitted")


def point_at_hub(chosen: Mapping, policy: Policy | None, *, write: bool,
                 every: bool = False) -> tuple[tuple[str, ...], tuple[Instruction, ...], tuple[str, ...]]:
    """Set the registered Klipper printers `chosen` (each with the one address `policy` admits) to report to this Hub: with
    `write` through its own Moonraker file API, otherwise (or when that cannot be done) as an instruction for the owner.
    A printer `policy` does not admit is left out (the console lists it as skipped, with its reason); with `every` it comes
    back as an instruction too, with its reason, so no printer is left unnamed. Returns (the keys written, the instructions,
    the lines to tell the owner about written printers)."""
    from . import config

    written, instructions, tell = [], [], []
    for pid, printer in chosen.items():
        why = _not_admitted(config.load(), pid, printer, policy) if every else ""
        ips = _addresses(printer)
        if why or len(ips) != 1 or policy is None or str(next(iter(ips))) not in policy.clients:
            if every:
                instructions.append(Instruction(pid, _name(pid, printer), hand_line(printer), why or "not_admitted"))
            continue
        ip = next(iter(ips))
        url = _hub_url(ip)
        outcome = _write_printer(printer, ip, url) if write else ""
        if outcome:
            written.append(pid)
            if outcome != "restarted":
                tell.append(f"On {_name(pid, printer)}: {outcome}")
        else:
            instructions.append(Instruction(pid, _name(pid, printer), f"[{SECTION}] server: {url}", "not_written" if every else ""))
    return tuple(written), tuple(instructions), tuple(tell)


def disable(cfg: dict) -> None:
    """Switch the listener off and forget its policy (root). Safe to run again."""
    from . import config

    with config.listener_change():
        _disable(cfg)


def _disable(cfg: dict) -> None:
    from . import apply, config

    clients = _api_clients_to_write()     # before any change: an unknown list stops the call
    try:
        policy, _ = read_policy(POLICY)
        apply.execute([policy.policy_action(armed=False, cfg=cfg)])      # closed first, so nothing is admitted while it stops
    except (OSError, ValueError):
        pass
    with config.editing():
        raw = config.load_raw()
        if "native_moonraker" in raw:
            config.save({k: v for k, v in raw.items() if k != "native_moonraker"})
    if clients.clients:     # the D12 clients keep the listener: it stays up for them alone (plan 3.3)
        sync_clients({k: v for k, v in config.load().items() if k != "native_moonraker"}, clients)
        return
    apply.execute([apply.Action("disable", UNIT), apply.Action("remove_file", str(POLICY)),
                   apply.Action("remove_file", DROPIN), apply.Action("daemon_reload")])


def follow_now(cfg: dict) -> EnableResult | None:
    """Make the listener follow the registered Klipper printers (root): every one that qualifies is admitted, one that was
    removed is dropped, and with none left the printer policy goes (the D12 clients keep the listener). None when no
    printer is left. Raises TakeoverError."""
    from . import config

    with _changing() as known:
        cfg = config.load()         # as stored now: another change may have been written meanwhile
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
    """The sentences follow_registration left on this thread since the last call (the interface shows them). After a
    removal that asked the helper this waits for the answer, within the forget's time."""
    notes, _NOTES.items = getattr(_NOTES, "items", []), []
    look, _NOTES.look = getattr(_NOTES, "look", None), None
    if look:
        thread, said, end = look
        thread.join(max(0.0, end - time.monotonic()))
        notes += [FORGET_UNSEEN] if thread.is_alive() else said
    return notes


def _resolved(known: Mapping) -> dict:
    """pid -> the one address of each registered Klipper printer, None for one that has no address or several."""
    out = {}
    for pid, printer in known.items():
        ips = _addresses(printer)
        out[pid] = str(next(iter(ips))) if len(ips) == 1 else None
    return out


def _row_look(printer) -> dict:
    """The Checks row's look-up of `printer`'s name: the one still running, one that ended less than LOOKUP_KEEP_S ago
    (also one that found nothing), else a new one. So a name that does not answer holds one request and one thread."""
    target = _target(printer)
    with _looks_lock:
        held = _looks.get(target)
        now = time.monotonic()
        if held is None or not held["thread"].is_alive() and now - held["at"] >= LOOKUP_KEEP_S:
            held = {"ips": set(), "at": now, "end": now + ROW_LOOKUP_WAIT_S}
            held["thread"] = threading.Thread(     # getaddrinfo has no timeout
                target=lambda held=held: held.update(ips=_addresses(printer), at=time.monotonic()),
                name="row-lookup", daemon=True)
            held["thread"].start()
            _looks[target] = held
    return held


def admitted_names(printers: Mapping, clients: Sequence[str]) -> list[str]:
    """The names of the registered Klipper printers at the listener's addresses `clients` (their names are looked up, all
    at once, for ROW_LOOKUP_WAIT_S, and an answer is kept for LOOKUP_KEEP_S; one without an answer by then has no
    address); [] when one of the addresses is no such printer's."""
    known = _klipper_printers(printers)
    looks = {pid: _row_look(printer) for pid, printer in known.items()}
    for look in looks.values():
        look["thread"].join(max(0.0, look["end"] - time.monotonic()))
    seen = {}               # pid -> its one address, None for none or several
    for pid in known:
        ips = looks[pid]["ips"]
        seen[pid] = str(next(iter(ips))) if len(ips) == 1 else None
    if set(clients) - set(seen.values()):
        return []
    return [_name(pid, known[pid]) for pid, ip in seen.items() if ip in clients]


def follow_printer(cfg: dict, pid: str, *, added: bool, offer: bool = True) -> list[str]:
    """`follow_printers` for one change."""
    return follow_printers(cfg, [(pid, added)], offer=offer)


def follow_printers(cfg: dict, changes: Sequence[tuple[str, bool]], *, offer: bool = True) -> list[str]:
    """What the listener does when Klipper printers were registered, moved or scanned in (`(id, True)`) or removed
    (`(id, False)`) (root, with the network: the names are looked up here): the sentences for the owner. With the listener
    off, a new printer gets the one-line offer and nothing changes. The new policy is the current one, minus every address
    no registered printer has any more (a removed printer, the old address of a moved one), plus the addresses of the
    printers that came: ONE policy write and one restart for all the changes, none when it does not change. The addresses
    on the policy that are NFC readers stay. `offer` False (a printer that only moved) leaves the offer out. When a
    registered printer has no single address to compare, nothing is dropped. A batch of removals alone never switches the
    listener off while a Klipper printer is registered: no proof was asked for it. The addresses are read from the registry,
    never from the caller. An id that is not a registered Klipper printer (any more) is skipped with a note. The registry
    and the policy are read, and the new policy written, under one lock (`_changing`)."""
    from . import config

    if cfg.get("inventory_backend") != "native":
        return []
    came = [pid for pid, added in changes if added]
    if cfg.get("native_moonraker") is not None:
        with _changing() as known:
            cfg = config.load()         # as stored now: another change may have been written meanwhile
            if cfg.get("native_moonraker") is not None:
                return _follow(cfg, known, came)
    return [f"This printer can report its filament use to this Hub. To switch that on, run: {FOLLOW_COMMAND}"] if came and offer else []


def _follow(cfg: dict, known: Mapping, came: list[str]) -> list[str]:
    """`follow_printers` with the listener on, inside `_changing`: `came` are the ids that were added or moved."""
    notes: list[str] = []
    stale = [pid for pid in dict.fromkeys(came) if pid not in known]      # added, then gone before the job read the queue
    if stale:
        notes.append(f"{len(stale)} printer(s) that were queued are not registered any more; they were skipped.")
        came = [pid for pid in came if pid in known]
    current = tuple((cfg.get("native_moonraker") or {}).get("clients", ()))
    readers = set((cfg.get("native_moonraker") or {}).get("nfc_readers", ()))
    seen = _resolved(known)
    unknown = any(ip is None for ip in seen.values())
    if unknown:
        kept = list(current)        # an address that cannot be compared drops nothing; the stale one waits for --follow
        notes.append(kept_note([_name(pid, known[pid]) for pid, ip in seen.items() if ip is None]))     # never "no change"
    else:
        kept = [c for c in current if c in set(seen.values()) or c in readers]
    admitted = []       # the printers whose address the policy now holds
    for pid in dict.fromkeys(came):
        policy, skipped = for_printers(cfg, {pid: known[pid]})
        notes += [f"{skip.name} is not admitted to the Klipper compatibility listener: {REASON_TEXT[skip.reason]}." for skip in skipped]
        if policy is not None:
            kept += [c for c in policy.clients if c not in kept]
            admitted.append(pid)
    if tuple(kept) == current:
        _reprove(cfg)       # a reader's address may have gained or lost its printer
        return notes
    if not kept:
        if known and not came:
            return notes + [f"The Klipper compatibility listener was left as it is: taking off {', '.join(current)} would switch "
                            f"it off while a Klipper printer is registered. To end that access, {FORGET_STEP}"]
        disable(cfg)
        return notes + [LAST_GONE]
    policy = _apply_policy(cfg, Policy.parse({"bind": "0.0.0.0", "clients": kept}))
    for pid in admitted:
        if seen.get(pid) in policy.clients:
            notes.append("The Klipper compatibility listener admits this printer now.")
            lines = [f"On {line.name}, set: {line.line}" for line in point_at_hub({pid: known[pid]}, policy, write=False)[1]]
            notes += [*lines, RESTART_NOTE] if lines else []
    if not admitted:
        notes.append("The Klipper compatibility listener no longer admits an address that is not a printer's now.")
    return notes


@contextmanager
def registering(proof: dict | None = None):
    """Around a registration in a console or app route: `proof` is what the helper's access check takes for this caller
    (`code`, `client`, `enterprise_session`), None for a caller that has none. The registry's changes inside it are
    gathered and the listener follows ONCE at the end, with this proof."""
    prior = (getattr(_NOTES, "proof", None), getattr(_NOTES, "batch", None))
    _NOTES.proof, _NOTES.batch = proof, []
    try:
        yield
    finally:
        pending, _NOTES.batch = _NOTES.batch, None
        try:
            if pending:
                follow_registration(added=pending[-1][0], printer_id=pending[-1][1], moved=all(p[2] for p in pending))
        finally:
            _NOTES.proof, _NOTES.batch = prior


def take_handoff() -> str | None:
    """The console screen (hash) to hand the owner to when the last follow could not change the listener without a proof,
    once; None otherwise."""
    path, _NOTES.handoff = getattr(_NOTES, "handoff", None), None
    return path


def follow_registration(*, added: bool, printer_id: str | None = None, moved: bool = False) -> None:
    """A Klipper printer was registered, moved (`moved`, with `added`), scanned in (`added`) or removed. As root the listener
    follows at once. A removal with the listener on goes to `_after_removal`: no proof is asked for it. For a new or
    moved printer a caller with a proof (the console's setup code, an Enterprise session: `registering`) asks the
    helper; one without (a paired app, the CLI as the Hub user) leaves the listener as it is and is handed to the
    console's Klipper screen and the CLI line. With the listener off a new printer gets the one-line offer. Never raises.
    The sentences go to `take_notes`, the hand-off to `take_handoff`."""
    from . import config

    batch = getattr(_NOTES, "batch", None)
    if batch is not None and printer_id is not None:
        batch.append((added, printer_id, moved))
        return
    notes = _NOTES.items = []     # only the latest change is reported: an earlier one nobody took is dropped
    _NOTES.handoff = None
    _NOTES.look = None
    try:
        cfg = config.load()
        if cfg.get("inventory_backend") != "native" or printer_id is None:
            return
        if not added and cfg.get("native_moonraker") is not None:
            _after_removal(cfg, printer_id)
            return
        proof = getattr(_NOTES, "proof", None)
        if hasattr(os, "geteuid") and os.geteuid() == 0 or cfg.get("native_moonraker") is None:
            notes.extend(follow_printer(cfg, printer_id, added=added, offer=not moved))     # root, or the offer: nothing to ask the helper
        elif not proof:
            from . import hub_view

            _NOTES.handoff = hub_view.CONSOLE_SCREENS["klipper"]
            notes.append("The Klipper compatibility listener has not followed this change: open the Hub console, Klipper "
                         f"screen, or run: {FOLLOW_COMMAND}")
        else:
            from .enterprise.auth import helper_client

            fields = {"id": printer_id, "change": "add" if added else "remove"}
            if proof.get("code"):
                fields["code"] = proof["code"]
            reply = helper_client.call("klipper_listener", fields, client=proof.get("client") or "",
                                       enterprise_session=proof.get("enterprise_session") or "")
            notes.extend(n for n in reply.get("notes") or [] if isinstance(n, str))
    except Exception as exc:  # noqa: BLE001 - a listener that cannot follow never fails the registration
        notes.append(f"The Klipper compatibility listener did not follow ({exc}). Run: {FOLLOW_COMMAND}"
                     if added else FORGET_UNSEEN)


def _after_removal(cfg: dict, pid: str) -> None:
    """A forget with the listener on. Root changes the listener here. Anyone else asks the root helper in a thread of its
    own and returns at once, so the Hub leaves the printer meanwhile; `take_notes` waits for the answer."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        failed = ""     # why the listener did not follow, as the sentence says it
        try:
            follow_printer(cfg, pid, added=False)
        except Exception as exc:  # noqa: BLE001 - a listener that cannot follow never fails the removal
            failed = f" (the Klipper compatibility listener did not follow: {exc})"
        _NOTES.items.extend(_forgotten(failed, 0))
        return
    said: list[str] = []     # filled by the thread
    end = time.monotonic() + FORGET_WAIT_S
    thread = threading.Thread(target=contextvars.copy_context().run, args=(_ask_and_look, pid, said, end), daemon=True)
    thread.start()
    _NOTES.look = (thread, said, end + FORGET_GRACE_S)


def _ask_and_look(pid: str, said: list[str], end: float) -> None:
    """Ask the helper to follow the removal of `pid`, then put what `_forgotten` says into `said`."""
    failed = None     # None: the helper took the change
    try:
        from .enterprise.auth import helper_client

        helper_client.call("klipper_listener", {"id": pid, "change": "remove"})
    except Exception as exc:  # noqa: BLE001 - a listener that cannot follow never fails the removal
        failed, end = f" (the Klipper compatibility listener did not follow: {exc})", 0
    said.extend(_forgotten(failed, end))


def _forgotten(failed: str | None, end: float) -> list[str]:
    """What a forget says, from the listener's policy and the registry, looked at until `end`: the same for root and not.
    A registered printer that cannot be found may hold any of the addresses left over, so then none is named. `failed` is
    why the listener did not follow, None while the helper's job may still be at it. Never raises."""
    from .bridge import registry

    try:
        while True:
            try:
                policy, _ = read_admission(POLICY)
            except (OSError, ValueError):
                policy = None       # no policy the listener would serve from: no address has access
            known = _klipper_printers(registry.load())     # again at each look: a printer added meanwhile is one of them
            if policy is None:
                return [] if known else [LAST_GONE]
            seen = _resolved(known)
            left = [c for c in policy.clients if c not in seen.values() and c not in policy.nfc_readers]
            if not left:
                return [NOTHING_OPEN]
            lost = [_name(pid, known[pid]) for pid, ip in seen.items() if ip is None]
            if lost:
                return [f"{', '.join(lost)} could not be found at one address just now, so the Klipper compatibility listener "
                        f"keeps every address it had{failed or ''}; one that only the forgotten printer used may still have access "
                        f"to the spools on port {PORT}. To end that, {FORGET_STEP}"]
            if time.monotonic() >= end:
                break
            time.sleep(FORGET_LOOK_S)
        if failed is None:
            return [f"The Klipper compatibility listener is still being changed: {', '.join(left)} can reach the spools on port "
                    f"{PORT} until that is done. If it stays so, {FORGET_STEP}"]
        return [f"Still with access to the spools on port {PORT}: {', '.join(left)}{failed}. To end it, {FORGET_STEP}"]
    except Exception:  # noqa: BLE001 - a check that cannot be made never fails the removal
        return [FORGET_UNSEEN]


def _api_clients():
    """The D12 client list as the listener sees it (a broken file admits nobody)."""
    from . import inventory_api_clients

    return inventory_api_clients.read()


def _api_clients_to_write(file: Path | None = None):
    """The list for a caller that writes the listener's settings. One the database does not give raises TakeoverError:
    an empty one would drop its clients."""
    from . import inventory_api_clients, moved_store

    if not moved_store.in_database("I06"):
        return _api_clients() if file is None else inventory_api_clients.read(file)
    try:
        return inventory_api_clients.load()
    except (OSError, inventory_api_clients.ClientsError) as exc:
        raise TakeoverError("The client list could not be read, so the listener was not changed. Check that "
                            "PostgreSQL is running, then try again.") from exc


def _listener_is_on(cfg: dict) -> bool:
    """True when the listener runs (or when that cannot be told: a printer is then not named wrongly)."""
    try:
        return state(cfg).on
    except Exception:  # noqa: BLE001 - an unreadable state never lists a printer
        return True


def printers_off_hub(cfg: dict, *, timeout: float = 4) -> list[OffHub]:
    """The registered Klipper printers whose Moonraker does not report to this Hub's port, in registry order.
    A printer that cannot be asked is listed as unreachable; one printer never stops the others. A printer that reports to
    this Hub's port while the listener is off is listed too (`listener_off`): its usage goes nowhere (F-06b-3)."""
    from .bridge import registry
    from .bridge.klipper.moonraker import Moonraker
    from .bridge.klipper.usage import compare_spoolman, spoolman_address

    try:
        known = _klipper_printers(registry.load())
    except (OSError, ValueError, registry.RegistryError):
        return []
    off = []
    listener_on: bool | None = None  # asked once, and only when a printer points at this Hub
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
            else:
                if listener_on is None:
                    listener_on = _listener_is_on(cfg)
                if not listener_on:
                    off.append(OffHub(pid, name, spoolman_address(value), "listener_off"))
        except Exception:  # noqa: BLE001 - one printer that fails in any way is listed, never raised
            off.append(OffHub(pid, name, None, "unreachable"))
    return off
