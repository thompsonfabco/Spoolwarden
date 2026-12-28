"""Phone pairing: self-signed cert, pairing tokens/codes, device registry."""
from __future__ import annotations

import contextvars
import copy
import datetime as dt
import errno
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

# cryptography is imported where a certificate is read or made, so the file helpers below (_write_atomic,
# open_lock ...) import without it: the release job's library build uses them with a plain Python.

from . import config, event_sink, nofollow, safe_fs

log = logging.getLogger(__name__)

try:
    import fcntl
except ImportError:  # Windows dev PCs: no cross-process lock (the service only runs on Linux)
    fcntl = None

TOKEN_TTL = 600
MAX_ATTEMPTS = 5
LAST_SEEN_STALE = 60
SPENT_KEEP = max(3600, TOKEN_TTL)   # how long a spent code is remembered, to tell "used up" from "never issued"
CODE_TRIES = 50   # draws made to find a pairing code no live or recently spent pairing has
IDLE_LOOK = 24 * 60 * 60   # seconds between two counted looks at one device (security.device_idle_days)
_IDLE_KEYS = ("idle_days", "idle_seen", "idle_at")   # what expire_idle keeps in a device's record
_lock = threading.Lock()


_TX: contextvars.ContextVar = contextvars.ContextVar("pairing_tx", default=None)  # the database transaction _locked() holds


@contextmanager
def _locked():
    """Serialize pairing state between threads and with the CLI (`pair`/`unpair`) in another process. In ENTERPRISE_PG
    one write transaction that holds a table lock on devices.paired_device (the Hub's role has no advisory locks);
    the reads and writes made inside it join it. A refusal raised in it after a write (a wrong code counted, a claim
    retired) keeps that write, as the files do; any other error rolls everything back."""
    with _lock:
        if _db():
            from . import moved_store
            kept: BaseException | None = None
            with moved_store.write() as tx:
                tx.cur.execute("LOCK TABLE devices.paired_device IN SHARE ROW EXCLUSIVE MODE")
                token = _TX.set(tx)
                try:
                    yield
                except _KEEP_WRITES as exc:
                    kept = exc          # committed below, then raised
                finally:
                    _TX.reset(token)
            if kept is not None:
                raise kept
            return
        if fcntl is None:
            yield
            return
        state = config.paths().state
        state.mkdir(parents=True, exist_ok=True)
        with open_lock(state / "pairing.lock") as fh:
            safe_fs.flock(fh.fileno(), fcntl.LOCK_EX, state / "pairing.lock")     # root: bounded (F-077, E9)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _lockless() -> bool:
    """ENTERPRISE_PG, in a process that reads these tables without the lock. Not the web unit: it has no right on them,
    and `_locked()` tells it Unreachable. Not inside an open write: `_locked()` joins it and sees what it changed."""
    from . import moved_store
    return _db() and moved_store._process(None) != "web" and moved_store.event_tx() is None


@contextmanager
def _looking():
    """For a caller that only reads. ENTERPRISE_PG: no table lock, so it waits for no writer, and its reads share one
    read transaction. The files and the web unit: `_locked()`, as for a writer."""
    if _lockless():
        from . import moved_store
        with moved_store.shared():
            yield
        return
    with _locked():
        yield


class PairingError(Exception):
    pass


class CertUnreadable(PairingError):
    """The certificate exists but this user may not read it (the CLI run without sudo)."""


class AmbiguousStation(PairingError):
    """Two Weigh Station pairings have told the Hub a certificate: the Hub has one `station.url`, so it cannot tell
    which pin belongs to it (it would call one station with the other's certificate)."""


class CodeSpent(PairingError):
    """The code was valid a short while ago: expired, redeemed, or dropped at the attempt limit."""


_KEEP_WRITES: tuple[type[BaseException], ...] = (PairingError,)  # errors under _locked() whose earlier writes stay


def keep_writes_on(error: type[BaseException]) -> None:
    """Let `error`, raised under _locked() in ENTERPRISE_PG, keep the writes made before it (station_requests)."""
    global _KEEP_WRITES
    if error not in _KEEP_WRITES:
        _KEEP_WRITES = (*_KEEP_WRITES, error)


@dataclass
class Pairing:
    token: str
    code: str
    expires: float
    qr: str
    device_id: str = ""  # issued device id for durable station-claim tracking


def fingerprint(cert_pem: bytes) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    cert = x509.load_pem_x509_certificate(cert_pem)
    return cert.fingerprint(hashes.SHA256()).hex()


def _root_safe() -> bool:
    """Root on POSIX: the writers below then go through safe_fs, so no link or hard link the service user put in its
    folders is followed (X-02)."""
    return (getattr(os, "geteuid", lambda: -1)() == 0 and safe_fs.supported() and hasattr(os, "fchown")
            and hasattr(os, "fchmod"))


def give_to_state_owner(path) -> None:
    """Run as root (`sudo spoolwarden config`), a new state file would belong to root and the service user
    could not read it: hand it to the owner of the state directory instead. A no-op for everyone else."""
    if getattr(os, "geteuid", lambda: -1)() != 0:
        return
    try:
        st = os.stat(config.paths().state)
    except FileNotFoundError:
        return
    if _root_safe():                # through descriptors from the trusted root: no link on the way, no hard link
        safe_fs.change(path, uid=st.st_uid, gid=st.st_gid)
        return
    os.chown(path, st.st_uid, st.st_gid, follow_symlinks=False)      # never through a planted link


def make_state_dir(path) -> None:
    """`mkdir -p` for a directory in the state directory; each directory it creates is handed to the state
    directory's owner (as `give_to_state_owner` does for files), so a root-run CLI that creates
    `printers/<serial>/` first does not lock the service user out of it."""
    path = Path(path)
    if _root_safe():                # each part opened without following a link; the ones made here handed over
        state = Path(config.paths().state)
        try:
            owner = os.stat(state)
        except FileNotFoundError:
            owner = None

        def own(fd: int, where: Path) -> None:
            if owner is not None and safe_fs.below(where, state) and Path(os.path.abspath(where)) != Path(
                    os.path.abspath(state)):
                rfd = safe_fs.reopen_dir(fd, where)
                try:
                    os.fchown(rfd, owner.st_uid, owner.st_gid)
                finally:
                    os.close(rfd)
        os.close(safe_fs.open_dir_of(path, create=True, on_made=own))
        return
    missing = []
    p = path
    while not p.exists() and p.parent != p:
        missing.append(p)
        p = p.parent
    path.mkdir(parents=True, exist_ok=True)
    state = Path(config.paths().state)
    for d in reversed(missing):
        if state in d.parents:
            give_to_state_owner(d)


_REFUSED = (errno.EACCES, errno.EPERM, errno.EROFS)


class LockUnavailable(OSError):
    """A lock this process may not create, and that does not exist yet (made by the kit's install as root)."""


def open_lock(path: Path):
    """Open (creating if needed) a lock file in the state directory, owned like the state directory."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if _root_safe():                # root: the folder walked and the lock opened without following a link
        dfd = safe_fs.open_dir_of(Path(path).parent)
        try:
            fh = os.fdopen(safe_fs.open_file(dfd, Path(path).name, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644,
                                             where=path), "a")
        finally:
            os.close(dfd)
        try:
            give_to_state_owner(path)
        except BaseException:
            fh.close()
            raise
        return fh
    try:
        fh = os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | nofollow, 0o644), "a")
    except OSError as e:
        if e.errno not in _REFUSED:
            raise
        # a lock this process may only read (the web unit's user on the kit's locks, or a read-only mount under
        # ProtectSystem=strict): flock works on a read-only descriptor all the same
        try:
            fh = os.fdopen(os.open(path, os.O_RDONLY | nofollow), "r")
        except FileNotFoundError:
            raise LockUnavailable(e.errno, f"the lock {path} is missing and this process may not create it; "
                                  "run `sudo spoolwarden modules apply` to make the shared locks", str(path)) from e
    try:
        give_to_state_owner(path)
    except BaseException:
        fh.close()
        raise
    return fh


def _write_atomic(path: Path, data: bytes, mode: int, state_owned: bool = False) -> None:
    """Write via a temp file and a rename. `state_owned`: a state file, handed to the state directory's owner
    before the rename when running as root. As root the folder is walked, the temp file made and the rename done through
    descriptors (safe_fs), never through a link or over a hard-linked file (X-02)."""
    if _root_safe():
        _write_atomic_root(Path(path), data, mode, state_owned)
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
            # mode and owner on the open file, not by name: a link swapped in at `tmp` is never followed
            if hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), mode)
            else:
                os.chmod(tmp, mode)
            if state_owned and hasattr(os, "fchown") and getattr(os, "geteuid", lambda: -1)() == 0:
                st = os.stat(config.paths().state)
                os.fchown(fh.fileno(), st.st_uid, st.st_gid)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _write_atomic_root(path: Path, data: bytes, mode: int, state_owned: bool) -> None:
    dfd = safe_fs.open_dir_of(path.parent)
    tmp = f"{path.name}.{secrets.token_hex(6)}.tmp"
    made = False
    try:
        fd = safe_fs.open_file(dfd, tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, where=path.parent / tmp)
        made = True
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
            os.fchmod(fh.fileno(), mode)
            if state_owned:
                st = os.stat(config.paths().state)
                os.fchown(fh.fileno(), st.st_uid, st.st_gid)
        seen = nofollow.lstat_at(path.name, dfd)
        if seen is not None and stat.S_ISLNK(seen.st_mode):
            os.unlink(path.name, dir_fd=dfd)        # a planted link: removed itself (never its target), then replaced
        safe_fs.replace(dfd, tmp, path.name, where=path)
        made = False
    finally:
        if made:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
        os.close(dfd)


_BRIDGE_IFACES = ("docker", "br-", "veth", "virbr", "cni", "flannel", "kube", "podman", "tun", "tap", "wsl", "vethernet")
_DOCKER_BRIDGE_NET = ipaddress.ip_network("172.17.0.0/16")


def _is_bridge_iface(name: str) -> bool:
    low = name.lower()
    return any(low.startswith(p) for p in _BRIDGE_IFACES)


def _is_docker_bridge_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in _DOCKER_BRIDGE_NET
    except ValueError:
        return False


def _read_proc_net_route() -> list[tuple[str, int, int]]:
    """Read Linux `/proc/net/route` as (iface, dest_host_order, mask_host_order)."""
    routes: list[tuple[str, int, int]] = []
    try:
        text = Path("/proc/net/route").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return routes
    for line in text.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 8:
            continue
        try:
            routes.append((cols[0], int(cols[1], 16), int(cols[7], 16)))
        except ValueError:
            continue
    return routes


def _iface_for_ip(ip: str, routes: list[tuple[str, int, int]]) -> str | None:
    try:
        addr = int.from_bytes(ipaddress.IPv4Address(ip).packed, sys.byteorder)
    except ValueError:
        return None
    best_iface: str | None = None
    best_bits = -1
    for iface, dest, mask in routes:
        if mask != 0 and (addr & mask) == (dest & mask):
            bits = mask.bit_count()
            if bits > best_bits:
                best_bits = bits
                best_iface = iface
    return best_iface


def _candidate_ips() -> list[str]:
    raw: list[str] = []
    if os.name != "nt":
        try:
            raw = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5).stdout.split()
        except (OSError, subprocess.SubprocessError):
            raw = []
    if not raw:
        try:
            raw = [i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
        except OSError:
            raw = []
    routes = _read_proc_net_route() if os.name != "nt" else []
    default_ifaces = {iface for iface, dest, mask in routes if dest == 0 and mask == 0}
    default_ips: list[str] = []
    other_ips: list[str] = []
    fallback: list[str] = []
    for ip in raw:
        if not _usable(ip):
            continue
        iface = _iface_for_ip(ip, routes) if routes else None
        if (iface and _is_bridge_iface(iface)) or (_is_docker_bridge_ip(ip) and iface not in default_ifaces):
            fallback.append(ip)
        elif iface and iface in default_ifaces:
            default_ips.append(ip)
        else:
            other_ips.append(ip)
    preferred = default_ips + other_ips
    return preferred if preferred else fallback


def _usable(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.version == 4 and not a.is_loopback and not a.is_link_local


def local_ips() -> list[str]:
    """This machine's IPv4 addresses a phone can reach: no loopback, no link-local (169.254.x.x)."""
    return list(dict.fromkeys(a for a in _candidate_ips() if _usable(a)))


def short_hostname() -> str:
    """The host's own name without any domain: what avahi publishes as <name>.local."""
    return socket.gethostname().split(".")[0]


def hub_id() -> str:
    """Stable random identifier for this Hub, persisted in state as XML (never an owner name or hostname)."""
    from . import datastore_mode, moved_store
    from .profiles import statexml
    if moved_store.in_database("C12"):
        return _db_hub_id()
    f = config.paths().state / "pairing_hub_id.xml"
    datastore_mode.guard_store("C12", f, backend="file")
    with _locked():
        datastore_mode.guard_store("C12", f, backend="file")
        names = (f,)
        _refuse_links(names)
        data = statexml.read(f, tag="hub", mode=0o600, state_owned=True)
        _refuse_links(names)
        if isinstance(data, dict) and isinstance(data.get("id"), str) and data["id"]:
            return data["id"]
        hid = uuid.uuid4().hex
        datastore_mode.guard_store("C12", f, backend="file")
        config.paths().state.mkdir(parents=True, exist_ok=True)
        statexml.write(f, {"id": hid}, 0o600, tag="hub", state_owned=True)
        return hid


def make_cert(hostname: str, ips: list[str], dest: Path, extra_dns: list[str] = (), days: int = 3650) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    dns = list(dict.fromkeys([hostname, f"{hostname}.local", "localhost", *extra_dns]))
    sans: list[x509.GeneralName] = [x509.DNSName(n) for n in dns]
    sans += [x509.IPAddress(ipaddress.ip_address(ip)) for ip in dict.fromkeys(ips) if _usable(ip)]
    now = dt.datetime.now(dt.timezone.utc)
    lifetime_days = max(1, min(3650, int(days)))
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=lifetime_days))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    _write_atomic(dest / "cert.pem", cert_pem, 0o644)
    _write_atomic(dest / "key.pem", key_pem, 0o600)
    return fingerprint(cert_pem)


def _old_json(obj: list) -> bytes:
    """The JSON file as v0.6.2 wrote it: indent 2, no newline after."""
    return json.dumps(obj, indent=2).encode("utf-8")


_STORE_CODES = {                    # GL guard code per pairing/station state list file
    "devices.json": "C13",
    "pending.json": "C14",
    "spent.json": "C14",
    "pc-sync-bindings.json": "C16",
    "station-requests.json": "C15",
}


def _guard_list(name: str) -> Path:
    """Guard a state list file by its XML store path before any read, write, or directory creation."""
    from . import datastore_mode
    from .profiles import statexml
    f = config.paths().state / name
    if _list_in_db(name):
        return f
    datastore_mode.guard_store(_STORE_CODES[name], statexml.xml_path(f), backend="file")
    return f


def _list_in_db(name: str) -> bool:
    """True when the state list `name` lives in PostgreSQL (the guard is made there)."""
    from . import moved_store
    code = _STORE_CODES.get(name)
    if code is None:
        raise ValueError(f"unknown pairing store {name!r}")
    return moved_store.in_database(code)


def _db() -> bool:
    """True when the pairing stores live in PostgreSQL (ENTERPRISE_PG, no demo)."""
    from . import moved_store
    return moved_store.in_database("C13")


def _guard_lists(*names: str) -> None:
    """Guard one or more state list stores before acquiring _locked() or creating state directories."""
    for name in names:
        _guard_list(name)


def _read(name: str) -> list:
    """A state list file (`devices.json`, `pending.json`, `spent.json`, `station-requests.json`), given by its JSON name:
    its XML form when there is one, else the JSON form (moved to XML on the way); a JSON that an older release
    changed after this code wrote it wins once."""
    from .profiles import statexml
    if _list_in_db(name):
        return _db_read(name)
    f = _guard_list(name)
    # never through a link: root (modules apply) reads these too, in a folder the service user owns
    names = (f, statexml.xml_path(f), f.with_name(f.name + ".sha256"))
    _refuse_links(names)
    out = statexml.read_list(f, mode=0o600, state_owned=True)
    _refuse_links(names)        # the helper reads through a no-follow descriptor, so a link swapped in while it read is
                                # not followed; a link seen now is an error here, not a quiet fall back to the JSON form
    return [] if out is None else out


def _refuse_links(paths) -> None:
    """OSError(ELOOP) when any of `paths` is a link. Through safe_fs.lstat: nothing is opened (a name swapped for a
    device is never opened), and as root the folder is walked from its trusted root, never through a link (P1, E16);
    one branch for every process, so no by-path open is left to fall back to."""
    for p in paths:
        try:
            st = safe_fs.lstat(p)
        except safe_fs.Refused:
            raise OSError(errno.ELOOP, "a state file is a link", str(p)) from None
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, "a state file is a link", str(p))


def _write(name: str, obj: list) -> None:
    """Save the list as its XML form (0600, the state's owner), then as the JSON file an older release reads (the same
    shape as v0.6.2, a hash beside it): `update --rollback` keeps the pairings and the open codes. An older
    release's change to the JSON wins once on the next read."""
    from .profiles import statexml
    if _list_in_db(name):
        _db_write(name, obj)
        return
    f = _guard_list(name)
    f.parent.mkdir(parents=True, exist_ok=True)
    statexml.write_list(f, obj, 0o600, state_owned=True, old_format=_old_json)


# ---- ENTERPRISE_PG: the same lists in the devices schema (migration 0057), one transaction under _locked()

_DEVICE_COLUMNS = {"id": "device_id", "name": "name", "hash": "token_hash", "scope": "scope", "role": "role"}  # record key: column
_DEVICE_TIMES = {"paired": "paired_at", "last_seen": "last_seen_at", "expires": "expires_at",
                 "claimed": "claimed_at"}  # record time (epoch seconds): timestamptz column
_REQUEST_SECRETS = ("secret", "token")  # station request fields sealed in ops.sealed_secret (store C15)
_SEALED_BY = "hub"  # `updated_by` of the sealed station request secrets when no person or device acts


def _at(t) -> dt.datetime | None:
    """Epoch seconds as a timestamptz value."""
    return None if t is None else dt.datetime.fromtimestamp(float(t), dt.timezone.utc)


def _epoch(v) -> float | None:
    """A timestamptz value as epoch seconds, as the files hold times."""
    return None if v is None else v.timestamp()


def _tables():
    """The Records of each state list in the database."""
    from . import moved_store
    forms = moved_store.forms()
    return {
        "devices.json": forms.Records("devices.paired_device", ("device_id",), json_columns=("body",)),
        "pending.json": forms.Records("devices.pairing_invite", ("code_hmac",)),
        "spent.json": forms.Records("devices.pairing_spent_code", ("code_hmac", "spent_at")),
        _PC_SYNC_BINDINGS: forms.Records("devices.pc_sync_binding", ("session_hash",)),
        "station-requests.json": forms.Records("devices.station_request", ("row_id",), json_columns=("body",)),
    }


@contextmanager
def _db_tx(write: bool):
    """The transaction of _locked() when one is open, else one of its own (a read outside the lock: the CLI)."""
    from . import moved_store
    held = _TX.get()
    if held is not None:
        yield held
        return
    with (moved_store.write() if write else moved_store.read()) as tx:
        yield tx


def _device_row(d: dict) -> dict:
    row = {col: d.get(k) for k, col in _DEVICE_COLUMNS.items()}
    row.update({col: _at(d.get(k)) for k, col in _DEVICE_TIMES.items()})
    row["body"] = {k: v for k, v in d.items() if k not in _DEVICE_COLUMNS and k not in _DEVICE_TIMES}
    return row


def _device_of(row: dict) -> dict:
    d = {"id": row["device_id"], "name": row["name"], "hash": row["token_hash"]}
    for k, col in _DEVICE_TIMES.items():
        if row[col] is not None or k != "expires":      # the files hold None for these, but never an absent expiry
            d[k] = _epoch(row[col])
    for k in ("scope", "role"):
        if row[k] is not None:
            d[k] = row[k]
    d.update(row["body"] or {})
    return d


def _db_read(name: str) -> list:
    """The state list `name` from its table, in the shape the file holds (a pending code as its `digest`)."""
    table = _tables()[name]
    with _db_tx(False) as tx:
        if name == "devices.json":
            return [_device_of(r) for r in table.rows(tx, order=("expires_at", "device_id"))]
        if name == "pending.json":
            return [{"digest": r["code_hmac"], "device": r["device_id"], "expires": _epoch(r["expires_at"]),
                     "attempts": r["attempts"]} for r in table.rows(tx, order=("expires_at", "code_hmac"))]
        if name == "spent.json":
            return [{"hash": r["code_hmac"], "at": _epoch(r["spent_at"])} for r in table.rows(tx)]
        if name == _PC_SYNC_BINDINGS:
            return [{"session": r["session_hash"], "device": r["device_id"], "at": _epoch(r["verified_at"])}
                    for r in table.rows(tx, order=("verified_at", "session_hash"))]
        from . import moved_store
        sealed = moved_store.forms().Sealed("C15")
        out = []
        for r in table.rows(tx):
            item = dict(r["body"])
            for field in _REQUEST_SECRETS:
                value = sealed.get(tx, f"{r['row_id']}:{field}")
                if value is not None:
                    item[field] = value
            out.append(item)
        return out


def _sync(tx, table, rows: list[dict]) -> None:
    """Make `table` hold exactly `rows`: drop the rows not given, write the new and the changed ones."""
    old = {tuple(r[c] for c in table.key): r for r in table.rows(tx)}
    new = {tuple(r[c] for c in table.key): r for r in rows}
    for key in old.keys() - new.keys():
        table.delete(tx, dict(zip(table.key, key)))
    for key, row in new.items():
        if key not in old or any(old[key].get(c) != v for c, v in row.items()):
            table.put(tx, row)


def _db_write(name: str, obj: list) -> None:
    """Store the state list `name` as `obj`, in the open transaction of _locked()."""
    table = _tables()[name]
    with _db_tx(True) as tx:
        if name == "devices.json":
            _sync(tx, table, [_device_row(d) for d in obj])
        elif name == "pending.json":
            def digest(code: str) -> str:      # only a code in clear needs the key; read entries hold their digest
                return _digester()(code)
            _sync(tx, table, [{"code_hmac": _pending_digest(p, digest), "device_id": p["device"],
                               "expires_at": _at(p["expires"]), "attempts": p["attempts"]} for p in obj])
        elif name == "spent.json":
            _sync(tx, table, [{"code_hmac": e["hash"], "spent_at": _at(e["at"])} for e in obj])
        elif name == _PC_SYNC_BINDINGS:
            _sync(tx, table, [{"session_hash": r["session"], "device_id": r.get("device"), "verified_at": _at(r["at"])}
                              for r in obj])
        else:
            # a handful of rows: written whole, their secrets sealed again under the new row numbers
            from . import moved_store
            sealed = moved_store.forms().Sealed("C15")
            kept = _sealed_requests(tx, table, sealed)
            for key in sealed.keys(tx):
                sealed.delete(tx, key)
            table.delete(tx, {})
            for r in obj:
                body = {k: v for k, v in r.items() if k not in _REQUEST_SECRETS}
                row_id = table.add(tx, {"id": r["id"], "request_id": r["request_id"], "state": r["state"],
                                        "expires_at": _at(r.get("expires", 0)), "body": body}, returning="row_id")
                for field in _REQUEST_SECRETS:
                    if r.get(field) is not None:
                        old = kept.get((r["id"], r["request_id"], field))
                        # an unchanged secret keeps who sealed it; only a changed one names this change's actor
                        by = old[1] if old is not None and old[0] == str(r[field]) else \
                            event_sink.actor_ref(default=_SEALED_BY)
                        sealed.put(tx, f"{row_id}:{field}", str(r[field]), actor=by)


def _sealed_requests(tx, table, sealed) -> dict:
    """The station requests' sealed secrets as stored: (id, request id, field) -> (value, updated_by)."""
    out = {}
    for row in table.rows(tx):
        for field in _REQUEST_SECRETS:
            key = f"{row['row_id']}:{field}"
            stored = sealed.records.get(tx, key)
            if stored is not None:
                out[(row["id"], row["request_id"], field)] = (sealed.get(tx, key), stored["updated_by"])
    return out


def _db_hub_id() -> str:
    """C12 in devices.hub: made once, by the first caller; a second caller that loses the race reads the winner's."""
    from . import moved_store
    table = moved_store.forms().Records("devices.hub", ("singleton",))
    if _lockless():    # the web unit and an open write go straight to the write below
        with moved_store.read() as tx:
            row = table.get(tx, True)
        if row is not None:
            return row["hub_id"]
    with moved_store.write() as tx:
        row = table.get(tx, True)
        if row is None:
            table.add_new(tx, {"singleton": True, "hub_id": uuid.uuid4().hex})
            row = table.get(tx, True)
    return row["hub_id"]


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _spent_read(now: float) -> list:
    """spent.json without entries past SPENT_KEEP. It holds the digest of a code, never the code."""
    return [e for e in _read("spent.json") if e["at"] > now - SPENT_KEEP]


def _spent_add(spent: list, digests: list, at: float) -> list:
    """`spent` with the code digests `digests` (see _digester) added as spent at `at`."""
    return spent + [{"hash": d, "at": at} for d in digests]


def _digester():
    """The digest of a pairing code as the store keeps it: its SHA-256 in the files; in ENTERPRISE_PG the HMAC
    (master key) of that SHA-256 (devices.pairing_invite and pairing_spent_code hold no code in clear)."""
    if not _list_in_db("pending.json"):
        return _hash
    from .enterprise import secrets_store
    keyed = secrets_store.keyed_digester(b"spoolwarden pairing code\n")

    def digest(code: str) -> str:
        return keyed(_hash(code).encode("ascii"))
    return digest


def _pending_digest(p: dict, digest) -> str:
    """The digest of a pending entry's code: the files keep the code, the database only its digest."""
    return p["digest"] if "digest" in p else digest(p["code"])


def _stored_digest(p: dict) -> str:
    """`_pending_digest` that needs the master key only for a code in clear."""
    return _pending_digest(p, lambda code: _digester()(code))


def _pending_entry(code: str, digest) -> dict:
    """The stored part of a new pending code: the code itself in the files, its digest in the database."""
    return {"code": code} if digest is _hash else {"digest": digest(code)}


def _same_at(a, b) -> bool:
    """Two stored times are the same; the database keeps microseconds, so a time read back may differ below that."""
    if a == b:
        return True
    return isinstance(a, (int, float)) and isinstance(b, (int, float)) and abs(a - b) < 1e-6


def _fresh_code(taken: set, digest) -> str:
    """A six-digit code whose digest no live pairing holds and no recent one spent; after CODE_TRIES draws the last one
    stands (a pairing is never refused for the code's sake)."""
    for _ in range(CODE_TRIES):
        code = f"{secrets.randbelow(1_000_000):06d}"
        if digest(code) not in taken:
            break
    return code


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def _load_devices() -> list:
    """Read devices, purging QR tokens never claimed within their window. Caller holds _locked()."""
    now = time.time()
    devs = _read("devices.json")
    kept = [d for d in devs if d.get("claimed") is not None or d.get("expires", 0) > now]
    if len(kept) != len(devs):
        log.debug("pairing token expired: count=%d", len(devs) - len(kept))
        _write("devices.json", kept)
    return kept


def _devices_seen() -> list:
    """The devices for a caller that writes nothing, inside `_looking()`. ENTERPRISE_PG: an expired unclaimed token is
    left out and the next writer purges it."""
    if not _db():
        return _load_devices()
    now = time.time()
    records = config.once("devices.json", lambda: _read("devices.json"))    # a Checks request lists them twice
    return [d for d in records if d.get("claimed") is not None or d.get("expires", 0) > now]


_NAMES: contextvars.ContextVar = contextvars.ContextVar("pairing_names", default=None)  # {device id: name} of a request


@contextmanager
def one_request():
    """Around a request that only reads (GET, HEAD): `authorize` may answer without the lock there, and the name it saw
    serves `device_name` too."""
    token = _NAMES.set({})
    try:
        yield
    finally:
        _NAMES.reset(token)


def device_name(device_id: str) -> str | None:
    """The name of claimed device `device_id` (None: no such device)."""
    seen = _NAMES.get()
    if seen is not None and device_id in seen:
        return seen[device_id]
    return next((d.get("name") for d in devices() if d.get("id") == device_id), None)


def _saw(d: dict) -> None:
    seen = _NAMES.get()
    if seen is not None:
        seen[d["id"]] = d.get("name")


def _client_change(d: dict, parsed_client) -> tuple | None:
    """The (kind, version) the record of `d` must take from this caller, else None."""
    if parsed_client is None:
        return None
    ckind, cver = parsed_client
    if device_type(d) == "station":
        ckind = "station"
    return None if (d.get("kind"), d.get("version")) == (ckind, cver) else (ckind, cver)


def _unchanged_answer(h: str, parsed_client) -> tuple | None:
    """ENTERPRISE_PG, no lock: the answer of `authorize` for a known device with nothing to write; None for every other
    token, and `authorize` takes the lock and reads again. An unknown one goes there too: what it gets while the database
    takes no writes is a refusal, not "no such device"."""
    now = time.time()
    d = next((d for d in _devices_seen() if hmac.compare_digest(d["hash"], h)), None)
    if (d is None or d.get("claimed") is None or d["last_seen"] is None or now - d["last_seen"] > LAST_SEEN_STALE
            or _client_change(d, parsed_client) is not None):
        return None
    _saw(d)
    result = (d["id"], _authorization_scope(d))
    log.debug("pairing token verified: device_id=%s kind=%s", result[0], result[1] or "phone")
    return result


def issue(device_hint: str = "", role: str | None = None, scope: str | None = None) -> Pairing:
    """A new pairing for a device named `device_hint`. `scope` ("station") limits its token to that scope's routes; it is
    given here, never read from the name. `role` marks what the device is for routes that serve only
    one kind of device ("web": the web unit's pairing, made by `modules apply` as root; see role_of)."""
    _guard_lists("devices.json", "pending.json", "spent.json")
    cert = config.paths().etc / "cert.pem"
    try:
        cert_pem = cert.read_bytes()
    except FileNotFoundError:
        raise PairingError(f"no server certificate at {cert}; create it first") from None
    except PermissionError:
        raise CertUnreadable(f"cannot read the server certificate {cert}: permission denied") from None
    fp = fingerprint(cert_pem)
    port = config.load()["port"]
    with _locked():
        now = time.time()
        token = _new_token()
        digest = _digester()
        pending = _read("pending.json")
        spent = _spent_read(now)
        code = _fresh_code({_pending_digest(p, digest) for p in pending if p["expires"] > now} | {e["hash"] for e in spent},
                           digest)
        expires = now + TOKEN_TTL
        device_id = uuid.uuid4().hex[:12]

        devs = _load_devices()
        devs.append({
            "id": device_id,
            "name": device_hint or "phone",
            "hash": _hash(token),
            "paired": None,
            "last_seen": None,
            "expires": expires,
            "claimed": None,
            # the intake station's token reaches only /api/station/* (api._authed); phones and the PC sync: all
            **({"scope": scope} if scope else {}),
            **({"role": role} if role else {}),
        })
        _write("devices.json", devs)

        spent = _spent_add(spent, [_pending_digest(p, digest) for p in pending if p["expires"] <= now], now)
        pending = [p for p in pending if p["expires"] > now]
        _write("spent.json", spent)
        pending.append({**_pending_entry(code, digest), "device": device_id, "expires": expires, "attempts": 0})
        _write("pending.json", pending)

    log.debug("pairing issued: device_id=%s kind=%s", device_id, scope or role or "phone")
    # server_name is only a display name; the phone finds the server by mDNS hostname or one of its IPs
    query = urllib.parse.urlencode(
        {"h": f"{short_hostname()}.local", "p": port, "t": token, "fp": fp, "ip": local_ips()},
        doseq=True,
    )
    return Pairing(token=token, code=code, expires=expires, qr=f"fkit://pair?{query}", device_id=device_id)


def redeem_code(code: str | Pairing) -> str:
    """Redeem a submitted code or the Hub's own just-issued station pairing."""
    issued = code if isinstance(code, Pairing) else None
    if issued is not None:
        code = issued.code
    _guard_lists("pending.json", "spent.json", "devices.json")
    with _locked():
        now = time.time()
        digest = _digester()
        allp = _read("pending.json")
        raw_spent = _read("spent.json")
        expired_codes = [_pending_digest(p, digest) for p in allp if p["expires"] <= now]
        if expired_codes:
            log.debug("pairing code expired: count=%d", len(expired_codes))
        pending = [p for p in allp if p["expires"] > now]
        spent = _spent_add([e for e in raw_spent if e["at"] > now - SPENT_KEEP], expired_codes, now)
        _guard_lists("pending.json", "spent.json", "devices.json")
        well_formed = isinstance(code, str) and re.fullmatch(r"[0-9]{6}", code)
        match = None
        if well_formed:
            given = digest(code)
            match = next((p for p in pending if hmac.compare_digest(_pending_digest(p, digest), given)), None)
        if issued is not None and (match is None or match["device"] != issued.device_id):
            # The Hub already issued this code. A competing decision may have retired it
            # or it may now belong to somebody else. Neither case is a public guess.
            raise CodeSpent("station pairing code no longer active")
        if match is None:
            # A wrong guess counts against every live code; at the limit a code is dropped.
            for p in pending:
                p["attempts"] += 1
            dropped = [_pending_digest(p, digest) for p in pending if p["attempts"] >= MAX_ATTEMPTS]
            if dropped:
                log.debug("pairing code lockout: count=%d", len(dropped))
            spent = _spent_add(spent, dropped, now)
            _write("pending.json", [p for p in pending if p["attempts"] < MAX_ATTEMPTS])
            _write("spent.json", spent)
            if well_formed and any(hmac.compare_digest(e["hash"], given) for e in spent):
                log.debug("pairing code rejected: reason=spent")
                raise CodeSpent("pairing code expired or already used")
            log.debug("pairing code rejected: reason=invalid")
            raise PairingError("invalid, expired or locked pairing code")
        devs = _load_devices()
        target = next((d for d in devs if d["id"] == match["device"]), None)
        if target is None:
            log.debug("pairing code rejected: device_id=%s reason=device_missing", match["device"])
            raise PairingError("device for this code no longer exists")
        match_copy = copy.deepcopy(match)
        orig_target = {k: target.get(k) for k in ("hash", "paired", "claimed", "last_seen")}
        code_hash = _pending_digest(match, digest)
        pending.remove(match)
        _write("pending.json", pending)
        _write("spent.json", _spent_add(spent, [code_hash], now))
        token = _new_token()
        token_hash = _hash(token)
        target["hash"] = token_hash
        target["paired"] = target["claimed"] = target["last_seen"] = now
        _write("devices.json", devs)
        kind = device_type(target) or target.get("role") or "phone"
        log.debug("pairing code verified: device_id=%s kind=%s", target["id"], kind)
        emit_args = ("device.paired", {"type": "device", "id": target["id"], "name": target.get("name", "")}, {"kind": kind})
        if _db():
            # in the transaction of _locked() (T05-4): an event that cannot be inserted undoes the redeem with it
            event_sink.emit(*emit_args)
            return token
    try:
        event_sink.emit(*emit_args)
    except Exception as exc:
        from . import datastore_mode
        if isinstance(exc, datastore_mode.DatastoreRefused):
            try:
                with _locked():
                    _guard_lists("pending.json", "spent.json", "devices.json")
                    cur_devs = _read("devices.json")
                    cur_target = next((d for d in cur_devs if d.get("id") == match_copy["device"]), None)
                    # A concurrent revocation or token change wins. Its code must stay spent.
                    if cur_target is None or not hmac.compare_digest(str(cur_target.get("hash", "")), token_hash):
                        raise
                    cur_pending = _read("pending.json")
                    if not any(
                        isinstance(p, dict)
                        and p.get("device") == match_copy["device"]
                        and hmac.compare_digest(_pending_digest(p, digest), code_hash)
                        for p in cur_pending
                    ):
                        cur_pending.append(match_copy)
                        _write("pending.json", cur_pending)

                    cur_spent = _read("spent.json")
                    removed_spent = False
                    kept_spent = []
                    for entry in cur_spent:
                        if (
                            not removed_spent
                            and isinstance(entry, dict)
                            and hmac.compare_digest(str(entry.get("hash", "")), code_hash)
                            and _same_at(entry.get("at"), now)
                        ):
                            removed_spent = True
                            continue
                        kept_spent.append(entry)
                    if removed_spent:
                        _write("spent.json", kept_spent)

                    cur_target.update(orig_target)
                    _write("devices.json", cur_devs)
            except datastore_mode.DatastoreRefused:
                pass
        raise
    return token


CLIENT_KINDS = {"android": "phone", "slicer-sync": "pc", "weigh-station": "station", "web": "web",
                "home-assistant": "home-assistant", "phone": "phone", "pc": "pc", "station": "station"}


def parse_client_header(raw: str | None) -> tuple[str, str] | None:
    """Parse `X-Spoolwarden-Client: <kind>/<version>` into `(kind, version)` or None."""
    if not isinstance(raw, str) or "/" not in raw:
        return None
    raw_kind, _, raw_ver = raw.strip().partition("/")
    kind = CLIENT_KINDS.get(raw_kind.strip().lower())
    ver = raw_ver.strip()
    if kind is None or not (0 < len(ver) <= 40) or not ver.isprintable() or any(c.isspace() for c in ver):
        return None
    return kind, ver


def authorize(token: str, client: str | None = None) -> tuple[str, str | None] | None:
    """(device id, scope) for a live token, else None. Claims an unclaimed QR token (its first use). scope is
    "station" for a token from `pair --station`, "web" for the web unit's (from its role, so a pairing made before this
    needs nothing done), else None (every route but the web unit's own)."""
    h = _hash(token)
    parsed_client = parse_client_header(client)
    emit_args = None
    result = None
    _guard_lists("devices.json")
    # only for a request that reads (`one_request`): every other caller takes the lock, which also proves a write role.
    # Not for a session's or a service account's token: it is no device's, and the extra read buys nothing
    if _NAMES.get() is not None and not token.startswith(("fks_", "fka_", "fk_")) and _lockless():
        known = _unchanged_answer(h, parsed_client)
        if known is not None:
            return known
    with _locked():
        devs = _load_devices()
        for d in devs:
            if hmac.compare_digest(d["hash"], h):
                now = time.time()
                dirty = False
                change = _client_change(d, parsed_client)
                if change is not None:
                    d["kind"], d["version"] = change
                    dirty = True
                if d.get("claimed") is None:
                    _guard_lists("pending.json", "spent.json", "devices.json")
                    d["claimed"] = d["paired"] = d["last_seen"] = now
                    allp = _read("pending.json")
                    pend = [p for p in allp if p["device"] != d["id"]]
                    _write("pending.json", pend)   # the QR claim uses the code up
                    _write("spent.json", _spent_add(_spent_read(now), [_stored_digest(p) for p in allp
                                                                       if p["device"] == d["id"]], now))
                    _write("devices.json", devs)
                    kind = device_type(d) or d.get("role") or "phone"
                    emit_args = ("device.paired", {"type": "device", "id": d["id"], "name": d.get("name", "")},
                                 {"kind": kind})
                    if _db():       # in the transaction of _locked(): the claim and its event commit together
                        event_sink.emit(*emit_args)
                        emit_args = None
                elif d["last_seen"] is None or now - d["last_seen"] > LAST_SEEN_STALE:
                    d["last_seen"] = now
                    _write("devices.json", devs)
                elif dirty:
                    _write("devices.json", devs)
                _saw(d)
                result = (d["id"], _authorization_scope(d))
                log.debug("pairing token verified: device_id=%s kind=%s", result[0], result[1] or "phone")
                break
    if result is None:
        log.debug("pairing token rejected: reason=unknown_or_expired")
    if emit_args is not None:
        event_sink.emit(*emit_args)
    return result


def _authorization_scope(device: dict) -> str | None:
    if device.get("scope") or device_type(device) == "station":
        return device.get("scope") or "station"
    if device.get("role") in (WEB_ROLE, VIEWER_ROLE, HA_CONTROL_ROLE):
        return device["role"]
    return None


def _pc_sync_bindings(now: float) -> list[dict]:
    return [
        row for row in _read(_PC_SYNC_BINDINGS)
        if isinstance(row, dict)
        and isinstance(row.get("session"), str)
        and isinstance(row.get("at"), (int, float))
        and now - _PC_SYNC_BINDING_TTL < row["at"] <= now
    ]


def remember_pc_sync_binding(session_id: str, device_id: str) -> None:
    """Remember a link only after the caller verified both the session and the device credential."""
    if not session_id:
        return
    digest = _hash(session_id)
    now = time.time()
    _guard_lists(_PC_SYNC_BINDINGS, "devices.json")
    with _locked():
        if not any(d["id"] == device_id and d.get("claimed") is not None for d in _load_devices()):
            return
        rows = _pc_sync_bindings(now)
        existing = next((row for row in rows if row["session"] == digest), None)
        if existing is None and len(rows) >= _PC_SYNC_BINDING_LIMIT:
            return
        if existing is not None:
            # A copied session presented with two different paired credentials has
            # no device identity usable by a session-only request.
            if existing.get("device") == device_id:
                return
            device_id = None
            rows.remove(existing)
        rows.append({"session": digest, "device": device_id, "at": now})
        _write(_PC_SYNC_BINDINGS, rows)


def pc_sync_binding(session_id: str, legacy_owner: str | None) -> tuple[str, str | None] | None:
    """Resolve an already verified compatibility binding and check that its pairing still exists."""
    if not session_id:
        return None
    digest = _hash(session_id)
    _guard_lists(_PC_SYNC_BINDINGS, "devices.json")
    with _looking():
        binding = next((row for row in _pc_sync_bindings(time.time()) if row["session"] == digest), None)
        if not binding or not binding.get("device"):
            return None
        for device in _devices_seen():
            if device["id"] != binding["device"] or device.get("claimed") is None:
                continue
            scope = _authorization_scope(device)
            if scope == PC_SYNC_SCOPE or (scope is None and device["id"] == legacy_owner):
                break
        else:
            return None
    now = time.time()
    if device["last_seen"] is None or now - device["last_seen"] > LAST_SEEN_STALE:
        with _locked():         # read again: the list may have changed since the read above
            devs = _load_devices()
            seen = next((d for d in devs if d["id"] == device["id"] and d.get("claimed") is not None), None)
            if seen is None:
                return None
            seen["last_seen"] = now         # a PC that works by session only is in use
            _write("devices.json", devs)
    return device["id"], scope


def check(token: str) -> str | None:
    got = authorize(token)
    return got[0] if got else None


def _removed_events(gone: list, **data) -> list[tuple]:
    """The `device.removed` events for the claimed devices among `gone`, each with the values of `data`."""
    return [("device.removed", {"type": "device", "id": d["id"], "name": d.get("name", "")},
             {"kind": device_type(d) or d.get("role") or "phone", **data}) for d in gone if d.get("claimed") is not None]


def revoke(device_id: str, *, cancel_pending: bool = False) -> bool:
    _guard_lists("devices.json")
    if cancel_pending:
        _guard_lists("pending.json", "spent.json")
    with _locked():
        devs = _load_devices()
        if cancel_pending:
            # A competing station decision can win between issue and redeem. Retire its
            # predecessor's code under the same lock, including on a cleanup retry.
            pending = _read("pending.json")
            codes = [_stored_digest(p) for p in pending if p["device"] == device_id]
            if codes:
                now = time.time()
                spent = _spent_read(now)
                _guard_lists("devices.json", "pending.json", "spent.json")
                _write("spent.json", _spent_add(spent, codes, now))
                _write("pending.json", [p for p in pending if p["device"] != device_id])
        gone = [d for d in devs if d["id"] == device_id]
        kept = [d for d in devs if d["id"] != device_id]
        if len(kept) == len(devs):
            return False
        _write("devices.json", kept)
        to_emit = _removed_events(gone)
    for args in to_emit:
        event_sink.emit(*args)
    return True


def expire_idle(limit: int) -> None:
    """One look at the paired devices for `security.device_idle_days` (`limit` days; 0 is off, which drops the counts).
    Days are counted, never worked out from times: a device gets one look in IDLE_LOOK, which adds a day when its
    `last_seen` is the one of the look before and starts again when it is not. So a Hub that was off, a clock that jumped
    or an old backup adds one day at most. A device at the limit is removed. The Hub's own pairings are not counted."""
    from .web import slots
    own = (slots.INTAKE_DEVICE, slots.CLI_DEVICE)
    to_emit = []
    _guard_lists("devices.json")
    with _locked():
        now = time.time()
        kept, dirty = [], False
        for d in _load_devices():
            kept.append(d)
            if not limit:
                for key in _IDLE_KEYS:
                    if key in d:
                        del d[key]
                        dirty = True
                continue
            if d.get("claimed") is None or d.get("role") == WEB_ROLE or d.get("name") in own:
                continue
            seen, at = d.get("last_seen") or 0, d.get("idle_at")
            # a second of room: the database keeps `last_seen` to the microsecond only
            used = at is None or abs(seen - (d.get("idle_seen") or 0)) >= 1
            # seen later than now: the clock went back, and `authorize` leaves `last_seen` until the clock passes it
            ahead = seen - now > LAST_SEEN_STALE
            if at is None or now < at:
                d.update(idle_days=d.get("idle_days", 0), idle_seen=d.get("idle_seen", seen), idle_at=now)
                dirty = True
            elif now - at >= IDLE_LOOK:
                if used:
                    d.update(idle_days=0, idle_seen=seen)
                elif not ahead:
                    d["idle_days"] = d.get("idle_days", 0) + 1
                d["idle_at"] = now
                dirty = True
                used = False
            if not used and not ahead and d.get("idle_days", 0) >= limit:
                kept.pop()
                to_emit += _removed_events([d], reason="idle", days=d["idle_days"])
                dirty = True
        if dirty:
            _write("devices.json", kept)
    for args in to_emit:
        event_sink.emit(*args)


PC_SYNC_SCOPE = "pc-sync"  # Server-issued device scope for the PC sync API.
_PC_SYNC_BINDINGS = "pc-sync-bindings.json"  # State file for recently verified compatibility bindings.
_PC_SYNC_BINDING_TTL = 7 * 24 * 60 * 60  # Keep a verified compatibility binding for a week.
_PC_SYNC_BINDING_LIMIT = 256  # Maximum number of retained compatibility bindings.

WEB_ROLE = "web"     # the web unit's pairing: the kit API's web-only routes (GET /api/intake/orders) serve it
VIEWER_ROLE = "viewer"  # read-only integration pairing (Home Assistant)
HA_CONTROL_ROLE = "ha-control"  # opt-in Home Assistant integration pairing with printer/slot control


def role_of(device_id: str) -> str | None:
    """The `role` of a paired device's record (None: none set, or no such device)."""
    _guard_lists("devices.json")
    with _looking():
        for d in _devices_seen():
            if d.get("id") == device_id:
                r = d.get("role")
                return r if isinstance(r, str) else None
    return None


def set_role_by_name(name: str, role: str) -> int:
    """Give `role` to every device named `name` that has none (the upgrade of pairings made before roles
    existed). Returns how many changed."""
    _guard_lists("devices.json")
    with _locked():
        devs = _load_devices()
        n = 0
        for d in devs:
            if d.get("name") == name and not d.get("role"):
                d["role"] = role
                n += 1
        if n:
            _write("devices.json", devs)
        return n


def device_type(d: dict) -> str | None:
    """What a pairing is for: "station" (a Weigh Station), "home-assistant" (viewer), else None. A pairing made
    before scopes existed has no scope, only the name `pair --station` gave it, so the name counts as well."""
    if d.get("scope") == "station" or d.get("name") == "station":
        return "station"
    if d.get("role") in (VIEWER_ROLE, HA_CONTROL_ROLE):
        return "home-assistant"
    return None


def paired_in(tx, device_id: str) -> dict | None:
    """ENTERPRISE_PG: the claimed pairing of `device_id` as the open write transaction `tx` reads it, {id, name,
    scope, role}, or None once it was removed. The row is held (FOR SHARE) until `tx` ends, so an unpairing waits for
    the change made in `tx`: the check of a device's right made inside the transaction that uses it (T05-3)."""
    tx.cur.execute("SELECT name, scope, role FROM devices.paired_device"
                   " WHERE device_id = %s AND claimed_at IS NOT NULL FOR SHARE", (str(device_id),))
    row = tx.cur.fetchone()
    return None if row is None else {"id": str(device_id), "name": row[0], "scope": row[1], "role": row[2]}


def web_unit_in(tx, device_id: str) -> bool:
    """ENTERPRISE_PG: True when `device_id` is still the web unit's pairing, read in `tx` (`paired_in`)."""
    from .web.slots import INTAKE_DEVICE
    d = paired_in(tx, device_id)
    return d is not None and _authorization_scope(d) == WEB_ROLE and d["name"] != INTAKE_DEVICE


def devices(*, include_capabilities: bool = False) -> list[dict]:
    _guard_lists("devices.json")
    with _looking():
        rows = [
            {**{k: d[k] for k in ("id", "name", "paired", "last_seen")}, "type": device_type(d),
             **({"kind": d["kind"]} if d.get("kind") else {}),
             **({"version": d["version"]} if d.get("version") else {})}
            for d in _devices_seen()
            if d.get("claimed") is not None
        ]
    if include_capabilities:
        # Resolve metadata outside the credential-store lock; no token or hash is exposed.
        from .device_capabilities import configured_registry, for_device

        capabilities = configured_registry()
        for row in rows:
            row["capabilities"] = list(for_device(row, capabilities))
    return rows


def record_station_hello(device_id: str, fp, port, version, plain=None) -> bool:
    """What a Weigh Station says on `GET /api/station/hello`: the SHA-256 of its certificate, its HTTPS
    port and its software version, kept with that station's pairing in devices.json (`fp`, `port`, `version`,
    `hello_at` on its record; the file is JSON today, so these keys join it as they are). False, nothing stored, for a
    device that is no station or a value that is not what it should be (the older station sends none: it stays on plain
    HTTP). Called by the hello route; the Hub then calls the station over HTTPS, accepting only this certificate.
    `plain`: a station that could not make its certificate sends no `fp` but this reason (`plain=<why>`) with its port
    and version: it is kept as `plain_reason` (the Checks row says so) and an fp the Hub already holds is NEVER
    cleared by it: a pinned station is not downgraded to plain HTTP."""
    fp = str(fp or "").strip().lower()
    version = str(version or "").strip()
    reason = " ".join(str(plain or "").split())[:120]
    if not fp and reason:
        return _record_plain(device_id, port, version, reason)
    try:
        port = int(str(port).strip())
    except ValueError:
        return False
    if not re.fullmatch(r"[0-9a-f]{64}", fp) or not 1 <= port <= 65535 or len(version) > 40 or not version.isprintable():
        return False
    _guard_lists("devices.json")
    with _locked():
        devs = _load_devices()
        for d in devs:
            if d.get("id") == device_id and device_type(d) == "station":
                if (d.get("fp"), d.get("port"), d.get("version")) != (fp, port, version):
                    d.update(fp=fp, port=port, version=version)
                d.pop("plain_reason", None)
                d["hello_at"] = time.time()
                _write("devices.json", devs)
                return True
    return False


def _record_plain(device_id: str, port, version: str, reason: str) -> bool:
    try:
        port = int(str(port).strip())
    except ValueError:
        return False
    if not 1 <= port <= 65535 or len(version) > 40 or not version.isprintable():
        return False
    _guard_lists("devices.json")
    with _locked():
        devs = _load_devices()
        for d in devs:
            if d.get("id") == device_id and device_type(d) == "station":
                d.update(version=version, plain_reason=reason, hello_at=time.time())
                if not d.get("fp"):
                    d["port"] = port        # the plain port; a pinned station keeps its pinned HTTPS port
                _write("devices.json", devs)
                return True
    return False


def station_plain_reason() -> str | None:
    """Why the Weigh Station that said hello last has no certificate (`plain` of its hello), else None."""
    _guard_lists("devices.json")
    with _looking():
        found = [d for d in _devices_seen() if d.get("claimed") is not None and device_type(d) == "station" and d.get("plain_reason")]
    return max(found, key=lambda x: x.get("hello_at") or 0)["plain_reason"] if found else None


def station_info() -> dict | None:
    """`{"fp", "port", "version", "hello_at"}` for the Weigh Station pairing that said hello with a certificate, else
    None (no station paired, or only an older one that sends no fingerprint: plain HTTP). Raises AmbiguousStation when
    two pairings have one: the Hub has a single station address (unpair the one that is gone)."""
    _guard_lists("devices.json")
    with _looking():
        found = [d for d in _devices_seen() if d.get("claimed") is not None and device_type(d) == "station" and d.get("fp")]
    if not found:
        return None
    if len(found) > 1:
        raise AmbiguousStation("two Weigh Stations are paired and the Hub has one station address: unpair the one "
                               "that is gone (Settings > Devices)")
    d = found[0]
    return {"fp": d["fp"], "port": int(d["port"]), "version": d.get("version") or "", "hello_at": d.get("hello_at")}

