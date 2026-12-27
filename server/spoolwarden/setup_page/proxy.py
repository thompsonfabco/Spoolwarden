"""Network boundary, trusted proxy resolution, host validation, and root helper client."""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from urllib.parse import urlparse

from .. import config, datastore_mode, envnames, helper, hostlayout, lan, moved_store, pairing
from ..enterprise import policy
from ..enterprise.store.errors import UNCONFIRMED_CODE, UNCONFIRMED_TEXT, note_unconfirmed

log = logging.getLogger(__name__)

HOME_ONLY = "the setup page only answers the home network"
BAD_HOST = "Open the setup page by the server's own name or address"
TRUSTED_PROXY_TTL_S = 5.0
FAILED_PROBE_TTL_S = 1.0  # longest time a failed policy read is kept: recovery shows soon, an outage costs one read a second
_proxy_reads: dict[tuple, Future] = {}  # the policy reads that run now, by mode, sign-in state, override and generation
_proxy_reads_lock = threading.Lock()  # guards _proxy_reads only; never held during a read
_proxy_cache: dict = {"until": 0.0, "gen": -1, "glass": False, "nets": None, "last": None}

LOCAL_SUFFIXES = frozenset(("local", "lan", "home", "home.arpa", "internal", "intranet", "corp", "localhost"))
RESOLV_CONF = "/etc/resolv.conf"
_RESOLVED: dict[str, tuple[float, bool]] = {}
RESOLVE_TTL = 60.0


class Refused(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra

    def response_error(self) -> str:
        if self.status == 503 and self.extra.get("code") == datastore_mode.REFUSAL_CODE:
            from .auth_gate import _root_recovery_hint
            return self.message + _root_recovery_hint()
        return self.message


class HelperClient:
    """One request to the root helper over its socket: one JSON line out, one back."""

    def __init__(self, path: str | None = None, timeout: float = 120):
        self.path = path or envnames.env_for_old("FK_SETUP_SOCKET", hostlayout.SETUP_SOCKET_PATH)
        self.timeout = timeout

    def open_file(self, req: dict):
        fds: list[int] = []
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self.timeout)
                s.connect(self.path)
                s.sendall(json.dumps(req).encode("utf-8") + b"\n")
                s.shutdown(socket.SHUT_WR)
                data = b""  # the reply; a long operation sends spaces before it, so the file may come with a later part
                while True:
                    chunk, got, _flags, _addr = socket.recv_fds(s, 65536, 1)
                    fds += got
                    if not chunk:
                        break
                    data += chunk
                    if len(data) > 1024 * 1024:
                        raise ValueError("reply too long")
            reply = json.loads(data or b"null")
            if not isinstance(reply, dict):
                raise ValueError("not an object")
            fh = os.fdopen(fds[0], "rb") if fds else None
            fds = fds[1:]
            helper.store_reply_events(reply)
            return reply, fh
        except (OSError, ValueError, AttributeError) as e:
            log.error("setup: the root helper did not answer (%s)", type(e).__name__)
            return {"ok": False, "status": 503, "error": "the setup helper did not answer"}, None
        finally:
            for fd in fds:
                os.close(fd)

    def __call__(self, req: dict) -> dict:
        sent = False    # whether the whole request went out
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self.timeout)
                s.connect(self.path)
                s.sendall(json.dumps(req).encode("utf-8") + b"\n")
                sent = True
                s.shutdown(socket.SHUT_WR)
                data = b""
                while len(data) < 1024 * 1024:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    data += chunk
            reply = json.loads(data or b"null")
            if not isinstance(reply, dict):
                raise ValueError("not an object")
            helper.store_reply_events(reply)
            if reply.get("code") == UNCONFIRMED_CODE:
                note_unconfirmed()
            return reply
        except (OSError, ValueError, AttributeError) as e:
            log.error("setup: the root helper did not answer (%s)", type(e).__name__)
            from ..enterprise.auth.helper_client import writes
            if sent and writes(req):
                note_unconfirmed()
                return {"ok": False, "status": 503, "error": UNCONFIRMED_TEXT, "code": UNCONFIRMED_CODE}
            if sent or isinstance(e, (ConnectionResetError, BrokenPipeError)):    # it runs and dropped the call (its limit)
                return {"ok": False, "status": 503, "error": "the setup helper did not answer; try again"}
            if isinstance(e, PermissionError):
                return {
                    "ok": False,
                    "status": 503,
                    "error": "this process may not use the setup helper (only the kit server may)",
                }
            return {
                "ok": False,
                "status": 503,
                "error": f"the setup helper is not running; at the server: sudo systemctl enable --now {hostlayout.SETUP_SOCKET_UNIT}",
            }


def auth_settings() -> dict:
    """The settings for a reader of their values: a mode refusal comes first, and damaged settings are refused, never
    replaced by defaults. A sign-in gate uses `sign_in_gate`, so the database policy decides before the settings."""
    return datastore_mode.read_settings(config.load)


def sign_in_gate() -> tuple[bool, Exception | None]:
    """Whether a sign-in gate applies Enterprise rules, and the refusal for damaged settings (enterprise.sign_in_gate)."""
    from .. import enterprise
    return enterprise.sign_in_gate(config.load_bootstrap)     # `modules` only, a file key


def home_nets() -> tuple[list, Exception | None]:
    """The home network ranges, and the refusal when the settings that hold them are damaged or their database does not
    answer. The ranges are then the last known `web.lan`, else the usual ones, only to let a home caller reach the sign-in
    check or break-glass."""
    try:
        cfg, damaged = auth_settings(), None
    except (datastore_mode.DatastoreRefused, moved_store.Unreachable) as exc:
        cfg, damaged = config.load_last_known(), exc
    return lan.parse_lan((cfg.get("web") or {}).get("lan") or ()), damaged


def _break_glass_active_now(auth_on: bool | None = None) -> bool:
    # Only a root terminal is local for recovery. A proxy can send HTTP from loopback.
    if auth_on is None:
        auth_on = sign_in_gate()[0]
    if not auth_on:
        return False
    from ..enterprise.store import break_glass
    return bool(break_glass.is_active())


def proxy_nets(cidrs) -> tuple:
    """The networks of a policy's `trusted_proxies`; an entry that is not a network is left out."""
    nets = []
    for cidr in cidrs:
        try:
            nets.append(ipaddress.ip_network(str(cidr).strip(), strict=False))
        except ValueError:
            continue
    return tuple(nets)


def _read_network_state() -> tuple[tuple | None, tuple[BaseException | None, bool]]:
    if not sign_in_gate()[0]:
        return (), (None, False)
    from ..enterprise.store import break_glass, network_lkg
    from ..enterprise.store.errors import StoreUnavailable
    problem: tuple[BaseException | None, bool] = (None, False)
    try:
        raw = network_lkg.from_policy(policy.load_policy(apply_break_glass=False))["trusted_proxies"]
    except Exception as exc:  # noqa: BLE001
        problem = (exc, break_glass.is_active())
        raw = None
        if isinstance(exc, StoreUnavailable):
            try:
                raw = network_lkg.fallback()["trusted_proxies"]
            except Exception as lkg_exc:  # noqa: BLE001
                log.warning("the last known trusted proxies could not be read: %s", lkg_exc)
        else:
            log.warning("trusted proxies could not be read: %s", exc)
    if raw is None:
        return None, problem
    return proxy_nets(raw), problem


def _kept_state(scope: tuple, glass: bool, gen: int, *, until: bool = True) -> tuple | None:
    """The kept (ranges, problem) when it was read under the same conditions and, with `until`, is not too old."""
    if scope != _proxy_cache.get("scope") or glass != _proxy_cache.get("glass") or gen != _proxy_cache["gen"]:
        return None
    if until and time.monotonic() >= _proxy_cache["until"]:
        return None
    return _proxy_cache["nets"], _proxy_cache.get("probe") or (None, False)


def _read_and_keep(scope: tuple, glass: bool, gen: int) -> tuple:
    started = time.monotonic()
    nets, problem = _read_network_state()
    if nets is None and scope == _proxy_cache.get("scope"):
        nets = _proxy_cache["last"]
    # A failure counts from its end: a read that waits for its timeout would otherwise be repeated by every request.
    until = started + TRUSTED_PROXY_TTL_S if problem[0] is None else time.monotonic() + FAILED_PROBE_TTL_S
    _proxy_cache.update(last=nets, scope=scope, nets=nets, probe=problem, gen=gen, glass=glass,
                        until=until)
    return nets, problem


def _network_state(*, refresh: bool = True) -> tuple:
    """(trusted proxy ranges, problem of the policy read). Requests that come while a read runs take its result: they
    wait for the rest of that one read and never queue for a read of their own. A read that began under another mode,
    sign-in state or policy generation is not shared."""
    gen = policy.network_generation()
    auth_on = sign_in_gate()[0]
    asked = ((datastore_mode.read_mode().mode, auth_on), _break_glass_active_now(auth_on), gen)
    kept = _kept_state(*asked, until=refresh)
    if kept is not None or not refresh:
        return kept or (None, (None, False))
    with _proxy_reads_lock:
        running = _proxy_reads.get(asked)
        if running is None:
            kept = _kept_state(*asked)      # a read that ended since the look above
            if kept is not None:
                return kept
            mine = _proxy_reads[asked] = Future()
    if running is not None:
        return running.result()
    try:
        state = _read_and_keep(*asked)
    except BaseException as exc:
        mine.set_exception(exc)
        raise
    else:
        mine.set_result(state)
        return state
    finally:
        with _proxy_reads_lock:
            del _proxy_reads[asked]


def trusted_proxy_nets(*, refresh: bool = True) -> tuple | None:
    return _network_state(refresh=refresh)[0]


def policy_read_state() -> tuple[BaseException | None, bool]:
    return _network_state()[1]


def _load_admin_allowlist() -> list | None:
    from ..enterprise.store import break_glass, network_lkg
    from ..enterprise.store.errors import StoreUnavailable
    try:
        pol = policy.load_policy()
    except StoreUnavailable:
        if break_glass.is_active():
            known = network_lkg.fallback()["admin_allowlist"]
            if known is None:
                log.warning("setup: the Enterprise database is unavailable and there is no last known network policy; admin paths are refused")
                return None
            return list(known)
        raise
    return list((pol.get("network") or {}).get("admin_allowlist") or [])


def _cert_names() -> set[str]:
    from cryptography import x509
    try:
        cert = x509.load_pem_x509_certificate((config.paths().etc / "cert.pem").read_bytes())
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except (OSError, ValueError, x509.ExtensionNotFound):
        return set()
    return ({n.lower() for n in san.get_values_for_type(x509.DNSName)}
            | {str(i) for i in san.get_values_for_type(x509.IPAddress)})


def allowed_hosts() -> set[str]:
    full = socket.gethostname().lower()
    short = pairing.short_hostname().lower()
    return (_cert_names() | set(pairing.local_ips())
            | {full, short, f"{short}.local", "localhost", "127.0.0.1", "::1"})


def _home_domains(resolv: str | None = None) -> set[str]:
    out = set()
    fqdn = socket.getfqdn().lower().rstrip(".")
    if "." in fqdn:
        out.add(fqdn.split(".", 1)[1])
    try:
        lines = Path(resolv or RESOLV_CONF).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        f = line.split()
        if f and f[0] in ("domain", "search"):
            out.update(d.lower().rstrip(".") for d in f[1:] if "." in d or d.isalpha())
    return {d for d in out if d}


def local_name(name: str) -> bool:
    if not name or ":" in name or name.replace(".", "").isdigit():
        return False
    if "." not in name:
        return True
    return any(name.endswith("." + s) for s in LOCAL_SUFFIXES | _home_domains())


def resolves_here(name: str, now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    hit = _RESOLVED.get(name)
    if hit and now - hit[0] < RESOLVE_TTL:
        return hit[1]
    try:
        found = {ai[4][0].split("%", 1)[0] for ai in socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)}
    except (OSError, UnicodeError):
        found = set()
    ok = bool(found & (set(pairing.local_ips()) | {"127.0.0.1", "::1"}))
    if len(_RESOLVED) > 256:
        _RESOLVED.clear()
    _RESOLVED[name] = (now, ok)
    return ok


def extra_hosts() -> set[str]:
    try:
        names = (config.load().get("setup") or {}).get("hosts") or []
    except (OSError, ValueError, AttributeError):
        return set()
    return {n.lower() for n in names if isinstance(n, str)}


def file_setting(section: str, key: str) -> list:
    """A list of the settings from files alone, for a check that must answer before the database does or while it
    cannot: the settings files where they hold it, else the last known copy. ENTERPRISE_PG: the Hub does not use what
    the files hold, so the last known copy alone. A file that cannot be read is passed over."""
    reads = (config.load_files_raw, config.load_last_known)
    if datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG:
        reads = reads[1:]
    for read in reads:
        try:
            held = read().get(section)
        except (OSError, ValueError):
            continue
        if isinstance(held, dict) and key in held:
            return held[key] or []
    return []


def bad_host_text() -> str:
    return (
        f"{BAD_HOST}. A name of your own DNS that points at this server works too if it is a local one (one word, "
        ".local, .lan, .home.arpa, or your network's own domain); add any other name on the Settings tab, under "
        "General: Names for this page."
    )


def _host_of(host_header: str) -> str:
    try:
        return (urlparse("//" + host_header).hostname or "").lower()
    except ValueError:
        return ""


def host_ok(request, hosts=None, extra: set[str] | None = None) -> bool:
    """Whether the Host header names this server; `extra` stands for the owner's own names instead of the settings."""
    name = _host_of(request.headers.get("host", ""))
    if not name:
        return False
    if name in (hosts or allowed_hosts)() or name in (extra_hosts() if extra is None else extra):
        return True
    return local_name(name) and resolves_here(name)
