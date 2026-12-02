"""The setup page: `/setup` on the kit server's own HTTPS port (8710), where the owner enters keys and codes without
the command line, after the server is installed. Works without the web and remote
modules: it is part of the server.

Access (a page on the home network that can change secrets, so each change needs more than reaching it):
  - home network only (config `web.lan`, the private ranges by default; loopback always), every request;
  - the Host must be one of the server's own names or addresses (its certificate's names, its current IPs), and
    every POST must carry that same `Origin`: another site in the owner's browser cannot post here, and a DNS
    rebinding name is refused;
  - viewing needs nothing more; every change of a secret, a pairing, a printer or a module needs the setup code
    (setup_code.py). The server never checks a code: it hands it, with the client's address, to the root helper
    (op `check`, or the write itself), the only reader of the root-only hash, which keeps the lockout (5 wrong per
    10 minutes per address, a global ceiling with a doubling backoff). A computer trusted after the code was typed once
    sends a cookie instead (trusted.py), which the helper checks in the code's place, and which can be turned off;
  - the page's CSP allows only its own script and style (no external assets); the script never uses innerHTML.

Secret fields are write-only: the state says "set" / "not set", never a value; values never appear in logs, URLs or
replies. Every change writes one audit line to the journal (`setup: anthropic key replaced from 192.0.2.20`).

Where the writes go: the server runs as filament-kit, so what lives in its state directory (printers, pairings,
reader tokens) it writes itself with the CLI's own functions (registry, pairing, reader_tokens); what lives in
root's /etc/filament-kit (the Anthropic key, the web passphrase, the library token, config.json for modules and
addresses) and the background `modules apply` go to the root helper (setup_helper.py) over its socket, with the
setup code, which the helper checks again.

Routes (JSON under /setup/api; every POST body is a JSON object, `code` = the setup code):
    GET  /setup  /setup/setup.js  /setup/setup_tabs.js  /setup/setup_overview.js  /setup/setup_features.js  /setup/setup_updates.js
         /setup/setup_settings.js  /setup/setup_devices.js  /setup/setup_printers.js  /setup/setup_trust.js  /setup/setup.css
         /setup/setup_<section>.css (CSS_SECTIONS: one stylesheet per section)
         /setup/setup_flash.js  /setup/esptool.bundle.js (the Flash a device tab; setup_console/flash_tab.py)
    GET  state                          everything the page shows
    GET  modules/preview?name=N         what switching N would do (the checklist's notes and needed settings)
    GET  apply?from=N                   the job `apply`'s old name: as GET job
    (the console's own routes, by tab: setup_console/)
    POST key {code, key}  key/remove {code}  key/check {}      the Anthropic key (check: like `status`)
    POST printers {code, address, access_code[, name, serial, model]}  printers/{serial}/code {code, access_code}
    POST printers/{serial}/test {}  printers/{serial}/forget {code}
        Printers are listed (and tested, forgotten) when their family's module is on: Bambu with `printers`, Klipper
        with `klipper` (either alone is enough). This route and the Access Code are Bambu's (a Klipper printer: 400,
        and setup_console/printers_tab.py adds one); Test is a TLS handshake for Bambu, Moonraker's /printer/info for
        Klipper (its API key never shown). An address is an IP or a name, kept as typed (hostaddr).
    POST passphrase {code, passphrase}
    POST local_intake_token {code, token}  local_intake_token/remove {code}   (the local label reader's bearer token)
    POST readers {code[, name]} (the token, shown once)  readers/{id}/revoke {code}
    POST pair {code, kind: phone|pc|station}  devices/{id}/revoke {code}
    POST modules {code, name, on[, settings]}  settings {code, key, value}  apply {code}
"""
from __future__ import annotations

import contextvars
from datetime import datetime, timezone
import html
import ipaddress
import json
import logging
import os
import re
import socket
import time
from pathlib import Path
from urllib.parse import urlparse

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import __version__, config, demo, getting_started, hostaddr, hubport, lan, languages, modules, pairing, qr, reader_tokens, setup_code, setup_helper, shared_files, trusted
from .bridge import registry
from .enterprise import policy, rbac, sessions, users
from .station_client import station_reach
from .bridge.klipper.moonraker import Moonraker, MoonrakerError, NotFound, Offline, Unauthorized

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "setup_static"
# one stylesheet per section, linked after setup.css (the shell) in this order, which is the cascade order: a section adds
# its own file here and never appends to another's
CSS_SECTIONS = tuple(f"setup_{n}.css" for n in ("updates", "features", "printers", "overview", "printers_add", "settings", "flash", "intake", "alerts", "analytics", "spools", "printer_live", "start", "corrections", "enterprise"))
SHELL_SCRIPTS = (
    "setup.js", "setup_history.js", "setup_alertbar.js", "setup_overview_alerts.js", "setup_alerts.js",
    "setup_tabs.js", "setup_start.js", "setup_overview.js", "setup_features.js", "setup_updates.js",
    "setup_settings.js", "setup_devices.js", "setup_printer_live.js", "setup_printers.js", "setup_trust.js",
    "setup_presets.js", "setup_backup.js", "setup_storage.js", "setup_logs.js", "setup_intake.js",
    "setup_spools.js", "setup_analytics.js", "setup_flash.js", "setup_voice.js", "setup_corrections.js",
    "setup_enterprise.js",
)
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
                               "connect-src 'self'; media-src 'self' blob:; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff"}
HOME_ONLY = "the setup page only answers the home network"
BAD_HOST = "Open the setup page by the server's own name or address"
NEED_CODE = "this change needs the setup code (shown when the kit was installed; at the server: sudo spoolwarden setup-code)"
MAX_BODY = 16 * 1024
CHECK_GAP = 3.0                 # seconds between two key checks / printer tests (they reach the network)
KINDS = {"phone": "", "pc": "pc", "station": "station", "home-assistant": "home-assistant"}
ENTRY = re.compile(r"[A-Za-z0-9_-]{1,64}")
PRINTER_PORT = 8883
_CLIENT: contextvars.ContextVar[str] = contextvars.ContextVar("setup_client", default="?")
_ENTERPRISE_SESSION: contextvars.ContextVar[str] = contextvars.ContextVar("setup_enterprise_session", default="")
_SETUP_CODE_GRANT: contextvars.ContextVar[str] = contextvars.ContextVar("setup_code_grant_ref", default="")
_UNLOCK_CODE: contextvars.ContextVar[str] = contextvars.ContextVar("_UNLOCK_CODE", default="")


def current_setup_code_grant() -> str:
    """Return the per-request 60 s setup-code grant_ref bound to the current request, or empty string."""
    return _SETUP_CODE_GRANT.get()


def _db_unavailable_banner() -> str:
    from .station.page import catalogue_text
    return catalogue_text(
        "ent_db_unavailable_banner",
        "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
    )


DB_UNAVAILABLE_HEADERS = {"Cache-Control": "no-store", "Retry-After": "30"}


def db_unavailable_reply(request: Request, *, page: bool = False) -> Response:
    """The answer of a sign-in surface while the Enterprise database is unreachable or a restore is pending: 503
    `ent_db_unavailable` with the banner text. A browser route (`page`) that a browser opens gets a plain page with
    the banner, never a redirect to the login page or a consent page; any other caller gets the JSON form."""
    if page and "text/html" in (request.headers.get("accept") or "").lower():
        return HTMLResponse(
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Sign in</title></head>"
            f"<body><main><p>{html.escape(_db_unavailable_banner())}</p></main></body></html>",
            503,
            headers={**HEADERS, **DB_UNAVAILABLE_HEADERS},
        )
    return JSONResponse(
        {"error": "ent_db_unavailable", "code": "ent_db_unavailable", "message": _db_unavailable_banner()},
        503,
        headers=DB_UNAVAILABLE_HEADERS,
    )


def _grant_denied_text() -> str:
    from .station.page import catalogue_text
    return catalogue_text(
        "ent_setup_code_grant_denied",
        "This change is not allowed with the setup code. Sign in with an account that may make it.",
    )


def _is_store_unavailable(exc: BaseException) -> bool:
    try:
        from .enterprise.store.errors import RoleCheckError, SchemaIncompatibleError, StoreUnavailable
        return isinstance(exc, (StoreUnavailable, RoleCheckError, SchemaIncompatibleError))
    except ImportError:
        return False


def _store_error_json(exc: BaseException) -> JSONResponse | None:
    """Map PostgreSQL store and helper refusal errors to HTTP responses (never 401 on DB down)."""
    try:
        from .enterprise.store.errors import PermissionDenied, RoleCheckError, SchemaIncompatibleError, StoreUnavailable
    except ImportError:
        StoreUnavailable = SchemaIncompatibleError = RoleCheckError = PermissionDenied = ()  # type: ignore[assignment]
    try:
        from .enterprise.auth.helper_client import HelperRefused
    except ImportError:
        HelperRefused = ()  # type: ignore[assignment]
    if (StoreUnavailable and isinstance(exc, StoreUnavailable)) or (RoleCheckError and isinstance(exc, RoleCheckError)):
        return JSONResponse(
            {"error": "ent_db_unavailable", "code": "ent_db_unavailable", "message": _db_unavailable_banner()},
            503,
            headers=DB_UNAVAILABLE_HEADERS,
        )
    if SchemaIncompatibleError and isinstance(exc, SchemaIncompatibleError):
        return JSONResponse(
            {"error": "schema_incompatible", "code": "schema_incompatible", "message": str(exc) or "schema_incompatible"},
            503,
            headers={"Cache-Control": "no-store"},
        )
    if PermissionDenied and isinstance(exc, PermissionDenied):
        return JSONResponse(
            {"error": "session_expired", "code": "session_expired", "message": "your session has expired; sign in again"},
            401,
            headers={"Cache-Control": "no-store"},
        )
    if HelperRefused and isinstance(exc, HelperRefused):
        if exc.status == 503:
            code = exc.code or "ent_db_unavailable"
            msg = _db_unavailable_banner() if code == "ent_db_unavailable" else (exc.error or "service unavailable")
            return JSONResponse({"error": code, "code": code, "message": msg}, 503, headers={"Cache-Control": "no-store"})
        extra = dict(exc.extra)
        headers = {"Cache-Control": "no-store"}
        if exc.status == 429 and extra.get("wait_s"):
            headers["Retry-After"] = str(max(1, int(extra["wait_s"])))
        return JSONResponse(
            {"error": exc.code or exc.error or "forbidden", "code": exc.code or "forbidden", "message": exc.error or "", **extra},
            exc.status,
            headers=headers,
        )
    return None


def _public_policy():
    """Read PublicPolicyRow via ctx.public_policy() before sign-in."""
    from .enterprise import store
    from .enterprise.store import break_glass
    from .enterprise.store.errors import StoreUnavailable
    try:
        return store.get("service").read.public_policy()
    except StoreUnavailable:
        if break_glass.is_active():
            return None
        raise


def _load_admin_allowlist() -> list | None:
    """The admin allow-list ([] = every address), or None when it is not known: the store is down under break-glass
    and there is no last known network policy (network-lkg.xml). None refuses every admin path."""
    from .enterprise.store import break_glass, network_lkg
    from .enterprise.store.errors import StoreUnavailable
    try:
        pol = policy.load_policy()
    except StoreUnavailable:
        if break_glass.is_active():
            # break-glass keeps the last known allow-list (network-lkg.xml), never "every address"
            known = network_lkg.fallback()["admin_allowlist"]
            if known is None:
                log.warning("setup: the Enterprise database is unavailable and there is no last known network "
                            "policy; admin paths are refused")
                return None
            return list(known)
        raise
    return list((pol.get("network") or {}).get("admin_allowlist") or [])


# The trusted proxies every request's address walk uses, and whether the policy could be read (the home-network
# gate's question, `probe`), read at most once per TRUSTED_PROXY_TTL_S (a guarded route, the page and the assets
# refresh them in a worker thread before they look): never a database read per request on the event loop.
TRUSTED_PROXY_TTL_S = 5.0
_proxy_cache: dict = {"until": 0.0, "gen": -1, "glass": False, "nets": None, "last": None}


def _break_glass_active_now() -> bool:
    if "enterprise" not in modules.enabled(config.load()):
        return False
    from .enterprise.store import break_glass
    return bool(break_glass.is_active())


def _read_network_state() -> tuple[tuple | None, tuple[BaseException | None, bool]]:
    """One policy read: (the trusted proxies, parsed, or None when they are not known; (what the read raised, or None,
    and whether break-glass is on)). The Enterprise module off: no proxies, without any database read (a leftover
    database.xml is never opened). On: the policy's proxies, or the last known network policy's while the store is
    unavailable (store/network_lkg.fallback); a read that fails otherwise leaves them unknown, never "no proxies"."""
    if "enterprise" not in modules.enabled(config.load()):
        return (), (None, False)
    from .enterprise.store import break_glass, network_lkg
    from .enterprise.store.errors import StoreUnavailable
    problem: tuple[BaseException | None, bool] = (None, False)
    try:
        raw = network_lkg.from_policy(policy.load_policy(apply_break_glass=False))["trusted_proxies"]
    except Exception as exc:  # noqa: BLE001 - kept for the home-network gate to decide on
        problem = (exc, break_glass.is_active())
        raw = None
        if isinstance(exc, StoreUnavailable):
            try:
                raw = network_lkg.fallback()["trusted_proxies"]
            except Exception as lkg_exc:  # noqa: BLE001 - unknown, never "no proxies"
                log.warning("the last known trusted proxies could not be read: %s", lkg_exc)
        else:
            log.warning("trusted proxies could not be read: %s", exc)
    if raw is None:         # not known: the store is down and there is no last known network policy, or unreadable
        return None, problem
    nets = []
    for cidr in raw:
        try:
            nets.append(ipaddress.ip_network(str(cidr).strip(), strict=False))
        except ValueError:
            continue
    return tuple(nets), problem


def trusted_proxy_nets(*, refresh: bool = True) -> tuple | None:
    """The cached trusted proxies (None: not known). `refresh`: read them again when the cache is older than
    TRUSTED_PROXY_TTL_S; a failed read keeps the last good list."""
    now = time.monotonic()
    gen = policy.network_generation()
    glass = _break_glass_active_now()
    if (now < _proxy_cache["until"] and gen == _proxy_cache["gen"] and glass == _proxy_cache.get("glass")) or not refresh:
        return _proxy_cache["nets"]
    nets, problem = _read_network_state()
    if nets is None:
        nets = _proxy_cache["last"]
    else:
        _proxy_cache["last"] = nets
    _proxy_cache["nets"] = nets
    _proxy_cache["probe"] = problem
    _proxy_cache["gen"] = gen
    _proxy_cache["glass"] = glass
    _proxy_cache["until"] = now + TRUSTED_PROXY_TTL_S
    return nets


def policy_read_state() -> tuple[BaseException | None, bool]:
    """The cached (policy read error or None, break-glass on), refreshed with the trusted proxies when older than
    TRUSTED_PROXY_TTL_S (trusted_proxy_nets)."""
    trusted_proxy_nets()
    return _proxy_cache.get("probe") or (None, False)


def _toggles_from_public(pub) -> dict[str, bool]:
    toggles = {k: (k in pub.toggles_on) for k in policy.TOGGLE_KEYS}
    for k in pub.toggles_on:
        toggles[k] = True
    toggles["admins_local_only"] = bool(pub.admins_local_only)
    try:
        from .enterprise.store import break_glass
        toggles = break_glass.overlay_toggles(toggles)
    except ImportError:
        pass
    return toggles


def _fallback_effective_from_public(pub, toggles: dict[str, bool]) -> bool:
    """Pre-sign-in setup-code fallback gate driven by ctx.public_policy().active_admin_exists."""
    if not bool(toggles.get("setup_code_fallback", True)):
        return False
    if not bool(pub.active_admin_exists):
        return True
    glass = policy.setup_code_fallback_break_glass()
    return policy.SETUP_CODE_FALLBACK_AFTER_ADMIN if glass is None else bool(glass)


def _principal_from_session_dict(sess: dict, perms: dict[str, int]):
    """Build an auth Principal from a validated SessionDict."""
    from .enterprise.auth.types import Assurance, Principal
    raw_at = sess.get("auth_time")
    if isinstance(raw_at, datetime):
        auth_dt = raw_at if raw_at.tzinfo is not None else raw_at.replace(tzinfo=timezone.utc)
    else:
        auth_dt = datetime.fromtimestamp(float(raw_at or time.time()), tz=timezone.utc)
    raw_aal = int(sess.get("aal") or 1)
    aal = 3 if raw_aal >= 3 else (2 if raw_aal == 2 else 1)
    return Principal(
        type="user",
        id=str(sess.get("user_id") or sess.get("id") or ""),
        username=str(sess.get("username") or ""),
        role_id=str(sess.get("role") or ""),
        admin_class=bool(sess.get("role_admin_class")),
        assurance=Assurance(
            amr=tuple(sess.get("amr") or ()),
            aal=aal,
            phishing_resistant=bool(sess.get("phishing_resistant")),
            auth_time=auth_dt,
        ),
        session_id=str(sess.get("id") or ""),
        source=str(sess.get("source") or "local"),
        auth_method=str(sess.get("auth_method") or "local"),
        restrictions=tuple(sess.get("restrictions") or ()),
        sealed=bool(sess.get("sealed")),
        permissions=dict(perms or {}),
    )


def _setup_code_principal(admin_level: bool):
    from .enterprise.auth.types import Principal
    perms = rbac.effective_permissions("administrator") if admin_level else {}
    return Principal.from_setup_code(bool(admin_level), perms)


# what the root helper's 403 step_up_required carries for the page's step-up prompt (the provider to ask for, the window)
_STEP_UP_KEYS = ("options", "max_age_s", "required_aal", "pending_ref")


class GrantRefused(Exception):
    """The database refused the request's setup-code grant (`ctx.begin_setup_code` false: unknown or expired)."""


def run_under_setup_code_grant(grant_ref: str, fn, *, write: bool = True, client: str | None = None):
    """`fn(tx)` in one transaction of the service's own roles, opened by `ctx.begin_setup_code(sha256(grant_ref),
    client)` (store.write/read.setup_code): `client` is the client key the grant was issued to, this request's
    (`_CLIENT`) when not given. GrantRefused, before `fn` runs, when there is no grant or the database refuses it."""
    import hashlib
    from .enterprise import store
    from .enterprise.store.errors import PermissionDenied
    if not isinstance(grant_ref, str) or not grant_ref:
        raise GrantRefused("no setup code grant for this request")
    grant_hash = hashlib.sha256(grant_ref.encode("utf-8")).digest()
    who = client if client is not None else _CLIENT.get()
    st = store.get("service")
    entered = False
    try:
        if write:
            if st.write is None:
                raise GrantRefused("this process has no write handle")
            with st.write.setup_code(grant_hash, who) as tx:
                entered = True
                return fn(tx)
        with st.read.setup_code(grant_hash, who) as (tx, ok):
            if not ok:
                raise GrantRefused("setup code grant rejected by ctx.begin_setup_code")
            entered = True
            return fn(tx)
    except PermissionDenied as exc:
        if entered:
            raise
        raise GrantRefused(str(exc)) from exc


class Refused(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


class HelperClient:
    """One request to the root helper over its socket: one JSON line out, one back. The security events the reply
    carries (the helper may not write the event store) are stored here, for every caller (F-072)."""

    def __init__(self, path: str | None = None, timeout: float = 120):
        self.path = path or os.environ.get("FK_SETUP_SOCKET", "/run/filament-kit-setup/setup.sock")
        self.timeout = timeout

    def open_file(self, req: dict):
        """A request whose answer carries an open file beside the reply (op backup_open): (reply, file or None). A file
        that came with a broken reply is closed, never left open (audit v0.5.0, finding 2)."""
        fds: list[int] = []
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self.timeout)
                s.connect(self.path)
                s.sendall(json.dumps(req).encode("utf-8") + b"\n")
                s.shutdown(socket.SHUT_WR)
                data, fds, _flags, _addr = socket.recv_fds(s, 65536, 1)
                while chunk := s.recv(65536):
                    data += chunk
                    if len(data) > 1024 * 1024:
                        raise ValueError("reply too long")
            reply = json.loads(data or b"null")
            if not isinstance(reply, dict):
                raise ValueError("not an object")
            fh = os.fdopen(fds[0], "rb") if fds else None
            fds = fds[1:]
            setup_helper.store_reply_events(reply)
            return reply, fh
        except (OSError, ValueError, AttributeError) as e:
            log.error("setup: the root helper did not answer (%s)", type(e).__name__)
            return {"ok": False, "status": 503, "error": "the setup helper did not answer"}, None
        finally:
            for fd in fds:
                os.close(fd)

    def __call__(self, req: dict) -> dict:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self.timeout)
                s.connect(self.path)
                s.sendall(json.dumps(req).encode("utf-8") + b"\n")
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
            setup_helper.store_reply_events(reply)
            return reply
        except (OSError, ValueError, AttributeError) as e:
            log.error("setup: the root helper did not answer (%s)", type(e).__name__)
            if isinstance(e, PermissionError):     # only root and the kit server's user may use it
                return {"ok": False, "status": 503, "error": "this process may not use the setup helper (only the "
                                                              "kit server may)"}
            return {"ok": False, "status": 503, "error": "the setup helper is not running; at the server: "
                                                          "sudo systemctl enable --now filament-kit-setup.socket"}


def _present(name: str) -> bool:
    try:
        return (config.paths().etc / name).stat().st_size > 0
    except OSError:
        return False


def _fmt_time(t) -> str | None:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if isinstance(t, (int, float)) and t else None


def _cert_names() -> set[str]:
    """The DNS names and IP addresses in the server's certificate (what a browser accepts without a warning)."""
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


# A name the owner's own DNS gives this server is accepted (the user's rule: DNS names everywhere), but only a local
# one: a single label, a private suffix, the server's own DNS domain, or a domain its DNS settings search (the home
# network's domain the router hands out). A public name that resolves here is how DNS rebinding reaches a LAN page
# from an attacker's site, so such a name has to be added on the Settings tab instead.
LOCAL_SUFFIXES = frozenset(("local", "lan", "home", "home.arpa", "internal", "intranet", "corp", "localhost"))
RESOLV_CONF = "/etc/resolv.conf"
_RESOLVED: dict[str, tuple[float, bool]] = {}      # name -> (when, resolves here), kept RESOLVE_TTL seconds
RESOLVE_TTL = 60.0


def _home_domains(resolv: str | None = None) -> set[str]:
    """The server's own DNS domain and the domains its resolver searches (`domain` and `search` in resolv.conf)."""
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
    """A name of the home network, not of the internet: one label, the server's own domain, or a private suffix."""
    if not name or ":" in name or name.replace(".", "").isdigit():
        return False
    if "." not in name:
        return True
    return any(name.endswith("." + s) for s in LOCAL_SUFFIXES | _home_domains())


def resolves_here(name: str, now: float | None = None) -> bool:
    """The name's forward lookup gives one of this server's own addresses (cached RESOLVE_TTL seconds)."""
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
    """The names the owner added on the Settings tab (setup.hosts in config.json)."""
    try:
        names = (config.load().get("setup") or {}).get("hosts") or []
    except (OSError, ValueError):
        return set()
    return {n.lower() for n in names if isinstance(n, str)}


def bad_host_text() -> str:
    """The refusal, for whoever reached the port by another name: how to get in, never the server's own names or
    addresses (a stranger probing the port learns nothing from it; emulator finding F2, 2026-11-10)."""
    return (f"{BAD_HOST}. A name of your own DNS that points at this server works too if it is a local one (one word, "
            ".local, .lan, .home.arpa, or your network's own domain); add any other name on the Settings tab, under "
            "General: Names for this page.")


from .web.slots import CLI_DEVICE, INTAKE_DEVICE  # noqa: E402
BUILT_IN_DEVICES = (INTAKE_DEVICE, CLI_DEVICE)     # the server's own pairings: shown as built in, never revoked here


def host_ok(request, hosts=None) -> bool:
    """The Host rule of the kit server's own pages (the setup page, the phone web app at /intake): one of the server's
    names or addresses (`hosts`, default allowed_hosts), a name added on the Settings tab, or a local name of the
    owner's DNS that resolves here."""
    name = _host_of(request.headers.get("host", ""))
    if not name:
        return False
    if name in (hosts or allowed_hosts)() or name in extra_hosts():
        return True
    return local_name(name) and resolves_here(name)


def _host_of(host_header: str) -> str:
    """'kit.local:8710' -> 'kit.local'; '[fe80::1]:8710' -> 'fe80::1'."""
    try:
        return (urlparse("//" + host_header).hostname or "").lower()
    except ValueError:
        return ""


def _serial_hash(serial: str) -> str:
    """FNV-1a 64-bit hex digest of a printer serial for locked deep-link matching."""
    h = 0xCBF29CE484222325
    for b in serial.encode("utf-8"):
        h = ((h ^ b) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


class SetupPage:
    def __init__(self, printers=None, *, families=None, helper=None, client_factory=None, hosts=None, mapper=None,
                 spoolman=None, camera_hub=None):
        # the connection manager: the Bambu Manager or family.Printers (None: no printer module is on); `families`
        # = the printer families whose module is on ("bambu" = the printers module, "klipper" = the klipper module)
        self.printers = printers
        self.mapper = mapper                        # Bambu slot mapping: the server's own (None: the printers module is off)
        self.spoolman, self.camera_hub = spoolman, camera_hub
        self.history = {"exports": [], "event_undo": False, "activity": False, "report": False}
        self.families = frozenset(families if families is not None else ({"bambu"} if printers is not None else ()))
        if printers is None:
            self.families = frozenset()
        self.helper = helper or HelperClient()
        self.client_factory = client_factory
        self.hosts = hosts or allowed_hosts         # a function: the names the page answers to
        self.last_check = 0.0
        self.shared = shared_files.load()           # tokens, strings, icon sprite, components: served at /setup/shared/<file>
        self.static = {n: (STATIC / n).read_bytes()
                       for n in (*SHELL_SCRIPTS,
                                 # esptool-js 0.7.0 as published (THIRD-PARTY.md): only the Flash a device tab
                                 # loads it, when the owner writes a board from the browser
                                 "esptool.bundle.js",
                                 "setup.css", *CSS_SECTIONS)}

    # ---------- routes ----------
    def routes(self) -> list[Route]:
        from . import setup_console
        g = self.guard
        w = lambda fn: self.guard(fn, write=True)  # noqa: E731
        hw = lambda fn: self.guard(fn, write="helper")  # noqa: E731
        table = [
            ("/state", g(self.state), "GET"), ("/state", w(self.state), "POST"), ("/modules/preview", g(self.preview), "GET"),
            ("/apply", g(self.apply_get), "GET"),
            ("/key", hw(self.key_set), "POST"), ("/key/remove", hw(self.key_remove), "POST"),
            ("/key/check", g(self.key_check), "POST"), ("/code/check", g(self.code_check), "POST"),
            ("/printers", w(self.printer_add), "POST"), ("/printers/{serial}/code", w(self.printer_code), "POST"),
            ("/printers/{serial}/test", g(self.printer_test), "POST"),
            ("/printers/{serial}/forget", w(self.printer_forget), "POST"),
            ("/passphrase", hw(self.passphrase), "POST"),
            ("/local_intake_token", hw(self.local_intake_token), "POST"),
            ("/local_intake_token/remove", hw(self.local_intake_token_remove), "POST"),
            ("/readers", w(self.reader_add), "POST"), ("/readers/{id}/revoke", w(self.reader_revoke), "POST"),
            ("/pair", w(self.pair), "POST"), ("/devices/{id}/revoke", w(self.device_revoke), "POST"),
            ("/modules", hw(self.module), "POST"), ("/settings", hw(self.setting), "POST"),
            ("/apply", hw(self.apply_start), "POST")] + setup_console.routes(self)
        try:
            from .setup_console import enterprise as enterprise_tab
        except ImportError:
            enterprise_tab = None
        auth_routes = (
            enterprise_tab.auth_routes(self)
            if enterprise_tab is not None and hasattr(enterprise_tab, "auth_routes")
            else []
        )
        from .setup_console.history_tab import EXPORT_SETS
        exports = {p.removeprefix("/export/").removesuffix(".csv") for p, _, method in table
                   if method == "GET" and p.startswith("/export/") and p.endswith(".csv")}
        if "{set}" in exports:
            exports.remove("{set}")
            exports.update(EXPORT_SETS)
        self.history = {
            "exports": sorted(exports),
            "event_undo": any(p.startswith("/events/{") and p.endswith("/undo") and m == "POST" for p, _, m in table),
            "activity": any(p == "/activity" and m == "GET" for p, _, m in table),
            "report": {"/report", "/report/download"} <= {p for p, _, m in table if m == "POST"},
        }
        return ([Route("/", self.page, methods=["GET"]),          # the Hub's base address answers with the same page
                 Route("/setup", self.page, methods=["GET"]),
                 *[Route(f"/setup/{n}", self.asset, methods=["GET"]) for n in SHELL_SCRIPTS],
                 Route("/setup/esptool.bundle.js", self.asset, methods=["GET"]),
                 Route("/setup/setup.css", self.asset, methods=["GET"]),
                 *[Route(f"/setup/{n}", self.asset, methods=["GET"]) for n in CSS_SECTIONS],
                 Route("/setup/shared/{name}", self.shared_asset, methods=["GET"]),
                 Route("/setup/api/strings/{name}", self.strings_asset, methods=["GET"])]
                + [Route("/setup/api" + p, fn, methods=[m]) for p, fn, m in table]
                + auth_routes)

    # ---------- access ----------
    @staticmethod
    def _ip(request: Request) -> str:
        return request.client.host if request.client else ""

    @classmethod
    def _effective_client_ip(cls, request: Request, *, peer_trusted: bool = False) -> str:
        """`peer_trusted`: the caller vouched for the connection's peer as one more proxy hop (api.py: the web unit's
        own token on the loopback), so the walk below runs for it even when it is not in network.trusted_proxies."""
        ip = cls._ip(request)
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        if getattr(addr, "ipv4_mapped", None):
            addr = addr.ipv4_mapped
        # every X-Forwarded-For line in order: a proxy that adds its own line puts it last, after the client's
        has_list = hasattr(getattr(request, "headers", None), "getlist")
        xff = ",".join(request.headers.getlist("x-forwarded-for")) if has_list else ""
        known = trusted_proxy_nets()
        if known is None and not peer_trusted and xff:
            # the proxy list is not known: a forwarded request's client cannot be told from its proxy, so it has no
            # address (every allow-list refuses ""), rather than the proxy's address standing in for every client
            return ""
        trusted_nets = list(known or ())
        if peer_trusted or (trusted_nets and any(addr in net for net in trusted_nets)):
            for part in reversed(xff.split(",")):
                cand_str = part.strip()
                if not cand_str:
                    return ""
                try:
                    cand = ipaddress.ip_address(cand_str)
                except ValueError:
                    return ""
                if getattr(cand, "ipv4_mapped", None):
                    cand = cand.ipv4_mapped
                if not any(cand in net for net in trusted_nets):
                    return str(cand)
            return ""
        headers = getattr(request, "headers", None) or {}
        if addr.is_loopback and "x-forwarded-for" in headers and "x-spoolwarden-web-unit" not in headers:
            # nothing proxies the Hub's port: a same-host proxy left out of trusted_proxies (F-110), a status row
            from .enterprise import forwarded
            forwarded.note(str(addr))
        return str(addr)

    @classmethod
    def _client_key(cls, request: Request) -> str:
        """Whom the helper's lockout counts a wrong code against: the address, except that every local process
        (loopback) is one client, so a local caller cannot spread its tries over made-up addresses."""
        ip = cls._effective_client_ip(request)
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        if getattr(addr, "ipv4_mapped", None):
            addr = addr.ipv4_mapped
        return "loopback" if addr.is_loopback else ip

    @classmethod
    def _admin_ip_allowed(cls, request: Request, allowlist: list | None) -> bool:
        """Whether the client may reach an admin path: an empty list allows every address; None (not known) none."""
        if allowlist is None:
            return False
        if not allowlist:
            return True
        ip = cls._effective_client_ip(request)
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if getattr(addr, "ipv4_mapped", None):
            addr = addr.ipv4_mapped
        for cidr in allowlist:
            try:
                if addr in ipaddress.ip_network(str(cidr).strip(), strict=False):
                    return True
            except ValueError:
                continue
        return False

    def _lan(self, request: Request) -> bool:
        cfg = config.load()
        nets = lan.parse_lan((cfg.get("web") or {}).get("lan") or ())
        # behind a trusted proxy (an Enterprise setting) the peer is the proxy: decide on the client it forwarded for
        if "enterprise" not in modules.enabled(cfg):
            return lan.is_lan(self._ip(request), nets)
        # the policy read is cached with the trusted proxies and refreshed in a worker thread before this runs
        # (policy_read_state): no database read here, on the event loop
        problem, glass = policy_read_state()
        if problem is not None:     # an unreadable policy cannot say who the proxies are: not home
            if _is_store_unavailable(problem):
                from .enterprise.store.errors import StoreUnavailable
                if isinstance(problem, StoreUnavailable) and glass:
                    return lan.is_lan(self._effective_client_ip(request), nets)
                raise problem
            log.warning("setup: the Enterprise policy cannot be read; refusing as not on the home network")
            return False
        return lan.is_lan(self._effective_client_ip(request), nets)

    def _host_ok(self, request: Request) -> bool:
        return host_ok(request, self.hosts)

    def _origin_ok(self, request: Request) -> bool:
        origin, host = request.headers.get("origin"), request.headers.get("host", "")
        return bool(origin) and origin == f"https://{host}"

    def audit(self, request: Request, what: str) -> None:
        log.info("setup: %s from %s", what, self._effective_client_ip(request))

    async def _body(self, request: Request) -> dict:
        """The JSON body, refused past MAX_BODY bytes via the shared bounded body reader."""
        from . import http_body
        cl = request.headers.get("content-length")
        if cl is not None:
            try:
                int(cl)
            except ValueError:
                raise Refused(400, "bad Content-Length") from None
        try:
            return await http_body.read_json_object(request, MAX_BODY, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None

    @staticmethod
    def _capture_grant(request: Request, reply: dict) -> None:
        """Keep the helper's 60 s per-request grant_ref strictly in request memory for this request only."""
        if not isinstance(reply, dict):
            return
        request.state.setup_code_db_unavailable = bool(reply.get("db_unavailable"))
        grant_ref = reply.get("grant_ref")
        if isinstance(grant_ref, str) and grant_ref:
            request.state.setup_code_grant_ref = grant_ref
            request.state.setup_code_admin_level = bool(reply.get("admin_level", True))
            _SETUP_CODE_GRANT.set(grant_ref)

    @staticmethod
    def _clear_grant(request: Request, grant_tok: contextvars.Token[str]) -> None:
        request.state.setup_code_grant_ref = None
        request.state.setup_code_admin_level = False
        request.state.setup_code_grant_checked = None
        request.state.setup_code_db_unavailable = False
        _SETUP_CODE_GRANT.reset(grant_tok)

    async def code_grant(self, request: Request) -> str | None:
        """Check, before any change is made, the grant this request's code-authorised Enterprise work runs under.
        None: a signed-in Enterprise user, or Enterprise off (the path it always had). Otherwise this request's own grant
        (current_setup_code_grant), administrator-level as the helper issued it and accepted by the database (which
        checks its expiry); anything else, or a request the guard did not see: 401 and an `auth.denied` event."""
        state = getattr(request, "state", None)
        if state is None or not hasattr(state, "enterprise_on"):
            return await self._refuse_grant(request, "the request did not pass the guard")
        if not state.enterprise_on or getattr(state, "enterprise_user", None) is not None:
            return None
        grant = current_setup_code_grant()
        if grant and grant == getattr(state, "setup_code_grant_checked", None):
            return grant
        if not grant or grant != getattr(state, "setup_code_grant_ref", None):
            if getattr(state, "setup_code_db_unavailable", False):
                raise Refused(503, _db_unavailable_banner(), code="ent_db_unavailable")
            return await self._refuse_grant(request, "no grant for this request")
        if not getattr(state, "setup_code_admin_level", False):
            return await self._refuse_grant(request, "the grant is not administrator-level")
        try:
            await anyio.to_thread.run_sync(lambda: run_under_setup_code_grant(grant, lambda tx: None, write=False))
        except GrantRefused:
            return await self._refuse_grant(request, "grant refused by the database")
        state.setup_code_grant_checked = grant
        return grant

    async def code_tx(self, request: Request, fn, *, write: bool = True):
        """`fn(tx)` for an Enterprise database change (or read) the setup code authorises: `fn(None)` on the path it
        always had (code_grant None), else one transaction opened with this request's grant, so the database checks the
        proof itself. A refusal by the database, at the open or inside `fn`: 401 / 403 and an `auth.denied` event."""
        from .enterprise.store.errors import PermissionDenied
        grant = await self.code_grant(request)
        if grant is None:
            return await anyio.to_thread.run_sync(fn, None)
        try:
            return await anyio.to_thread.run_sync(lambda: run_under_setup_code_grant(grant, fn, write=write))
        except GrantRefused:
            return await self._refuse_grant(request, "grant refused by the database")
        except PermissionDenied:
            return await self._refuse_grant(request, "the database refused the change under the grant", status=403)

    async def _refuse_grant(self, request: Request, reason: str, *, status: int = 401):
        ip = self._effective_client_ip(request) if getattr(request, "client", None) is not None else ""
        log.warning("setup: setup code grant refused (%s) from %s", reason, ip)
        scope = getattr(request, "scope", None) or {}
        await anyio.to_thread.run_sync(self._emit_grant_refused, scope.get("path", ""),
                                       getattr(request, "method", ""), ip)
        if status == 403:               # the code was good; the database refused the change under it
            raise Refused(403, _grant_denied_text(), field="code")
        raise Refused(status, NEED_CODE, field="code")

    @staticmethod
    def _emit_grant_refused(path: str, method: str, ip: str) -> None:
        try:
            from . import event_sink
            event_sink.emit("auth.denied", {"type": "hub", "id": path},
                            {"method": method, "path": path, "required": "setup_code_grant", "ip": ip},
                            actor={"type": "page"})
        except Exception:
            pass

    async def _code_ok(self, request: Request, body: dict) -> dict:
        """The root helper checks the code (op `check`); a missing one is refused here and counts nowhere."""
        code = body.get("code")
        if not isinstance(code, str) or not code.strip():
            raise Refused(403, NEED_CODE, field="code")
        r = await self._helper({"op": "check", "code": code, "client": self._client_key(request)})
        self._capture_grant(request, r)
        return r

    async def _is_unlocked(
        self,
        request: Request,
        *,
        propagate_explicit_refusal: bool = False,
        allow_explicit_in_enterprise: bool = True,
    ) -> bool:
        """True when no setup code is set, a trusted-computer cookie verifies, or X-Setup-Code verifies."""
        cfg = await anyio.to_thread.run_sync(config.load)
        ent_on = "enterprise" in modules.enabled(cfg)
        pub = await anyio.to_thread.run_sync(_public_policy) if ent_on else None
        toggles = _toggles_from_public(pub) if pub is not None else {}
        multiuser = ent_on and bool(toggles.get("multiuser_login"))
        if multiuser:
            if not allow_explicit_in_enterprise:
                return getattr(request.state, "enterprise_user", None) is not None
            if getattr(request.state, "enterprise_user", None) is not None:
                return True
            if pub is None or not await anyio.to_thread.run_sync(_fallback_effective_from_public, pub, toggles):
                return False
            explicit = request.headers.get("x-setup-code", "")
            if not isinstance(explicit, str) or not explicit.strip():
                return False
            try:
                r = await self._helper({"op": "check", "code": explicit.strip(), "client": self._client_key(request)})
            except Refused as e:
                if e.status == 503 or e.extra.get("code") == "ent_db_unavailable":
                    raise
                if propagate_explicit_refusal and e.status in (403, 429) and e.extra.get("field") == "code":
                    raise
                return False
            _UNLOCK_CODE.set(explicit.strip())
            self._capture_grant(request, r)
            return True
        if not setup_code.is_set():
            return True
        if ent_on and not allow_explicit_in_enterprise:
            explicit_hdr = ""
            has_explicit = False
        else:
            explicit_hdr = request.headers.get("x-setup-code", "")
            has_explicit = isinstance(explicit_hdr, str) and bool(explicit_hdr.strip())
        check_body: dict = {"code": explicit_hdr}
        token = self._trusted_token(request, check_body)
        code = check_body.get("code")
        if not isinstance(code, str) or not code.strip():
            return False
        try:
            r = await self._helper({"op": "check", "code": code.strip(), "client": self._client_key(request)})
        except Refused as e:
            if e.status == 503 or e.extra.get("code") == "ent_db_unavailable":
                raise
            if (
                propagate_explicit_refusal
                and has_explicit
                and not token
                and e.status in (403, 429)
                and e.extra.get("field") == "code"
            ):
                raise
            if e.extra.get("trust_gone"):
                request.state.clear_trust = True
            return False
        _UNLOCK_CODE.set(code.strip())
        self._capture_grant(request, r)
        if token:
            request.state.set_trust = token
        return True

    @staticmethod
    def _trusted_token(request: Request, body: dict) -> str | None:
        """No code typed, and a trusted computer's cookie: the token, put in the code's place for the helper to check.
        A typed code always wins, so the path without a cookie is the same as ever."""
        code = body.get("code")
        token = request.cookies.get(trusted.COOKIE)
        if (isinstance(code, str) and code.strip()) or not token or not trusted.TOKEN.fullmatch(token):
            return None
        body["code"] = trusted.PREFIX + token
        return token

    @staticmethod
    def _set_trust(resp: Response, token: str) -> None:
        resp.set_cookie(trusted.COOKIE, token, max_age=trusted.LIFETIME, path="/setup", secure=True, httponly=True,
                        samesite="strict")

    @staticmethod
    def _clear_trust(resp: Response) -> None:
        resp.delete_cookie(trusted.COOKIE, path="/setup", secure=True, httponly=True, samesite="strict")

    @staticmethod
    def _verify_session(sid: str) -> dict | None:
        if not sid:
            return None
        sess = sessions.validate_session(sid)
        if sess is None:
            return None
        restrictions = list(sess.get("restrictions") or ())
        role_id = str(sess.get("role") or "")
        perms = rbac.effective_permissions(role_id) if role_id else {}
        return {
            "id": sess["user_id"],
            "user_id": sess["user_id"],
            "session_id": sess["id"],
            "username": sess["username"],
            "display_name": sess.get("display_name") or sess["username"],
            "source": sess.get("source") or "local",
            "role": role_id,
            "role_admin_class": bool(sess.get("role_admin_class")),
            "kind": sess.get("kind"),
            "auth_method": sess.get("auth_method") or "local",
            "amr": list(sess.get("amr") or ()),
            "aal": int(sess.get("aal") or 1),
            "phishing_resistant": bool(sess.get("phishing_resistant")),
            "auth_time": sess.get("auth_time"),
            "restrictions": restrictions,
            "sealed": bool(sess.get("sealed")),
            "active": True,
            "mfa_enabled": bool(sess.get("mfa_enrolled")),
            "mfa_enrolled": bool(sess.get("mfa_enrolled")),
            "mfa_satisfied": bool(sess.get("mfa_satisfied")),
            "must_change_password": ("change_password" in restrictions) or bool(sess.get("must_change_password")),
            "mfa_enroll_required": ("enrol_factor" in restrictions) or bool(sess.get("mfa_enroll_required")),
            "permissions": perms,
            "_session": sess,
        }

    @staticmethod
    def _step_up_check(method: str, path: str, principal) -> dict | None:
        # a user's session, or a service account's key (short of a floor: `step_up_unavailable`)
        if principal is None or getattr(principal, "type", None) not in ("user", "service", "service_account"):
            return None
        perm = rbac.route_permission(method, path)
        if perm is None:
            return None
        fn_key, need = perm
        from .enterprise.auth import signin
        pol = policy.load_policy()
        return signin.step_up_requirement(fn_key, need, principal, pol)

    @staticmethod
    def _rbac_allowed(user: dict | None, method: str, path: str) -> bool:
        if user is None:
            return False
        perm = rbac.route_permission(method, path)
        if perm is None:
            return False
        fn_key, need = perm
        role = user.get("role")
        if not role:
            return False
        return bool(rbac.allows(role, fn_key, need))

    @staticmethod
    def _emit_auth_denied(path: str, method: str, actor: dict) -> None:
        try:
            from . import event_sink
            event_sink.emit("auth.denied", {"type": "hub", "id": path}, {"method": method, "path": path}, actor=actor)
        except Exception:
            pass

    def guard(self, fn, write: bool | str = False, raw: bool = False):
        """`write`: True = a change the server makes itself (the helper's `check` first); "helper" = a change the
        helper makes, which checks the code in the same request. Either way a trusted computer's cookie may stand in for
        the code, and its time is renewed when it did."""
        async def route(request: Request):
            await anyio.to_thread.run_sync(trusted_proxy_nets)     # any reread off the event loop
            client_tok = _CLIENT.set(self._client_key(request))
            session_tok = _ENTERPRISE_SESSION.set("")
            grant_tok = _SETUP_CODE_GRANT.set("")
            unlock_tok = _UNLOCK_CODE.set("")
            request.state.setup_code_grant_ref = None
            request.state.setup_code_admin_level = False
            request.state.setup_code_grant_checked = None
            request.state.enterprise_on = False
            request.state.enterprise_user = None
            request.state.principal = None
            try:
                if not self._lan(request):
                    return JSONResponse({"error": HOME_ONLY}, 403)
                if not self._host_ok(request):
                    return JSONResponse({"error": bad_host_text()}, 403)
                cfg = await anyio.to_thread.run_sync(config.load)
                ent_on = "enterprise" in modules.enabled(cfg)
                request.state.enterprise_on = ent_on
                path = request.scope["path"]
                is_admin_allowlist_path = (
                    path.startswith((
                        "/setup/api/enterprise/",
                        "/setup/api/logs",
                        "/setup/api/report",
                        "/setup/api/export/enterprise_activity.csv",
                        "/setup/api/import",
                        "/setup/api/events",
                        "/setup/api/devices",
                        "/setup/api/device/",
                        "/setup/api/remote/firewall",
                    ))
                    or path == "/setup/api/printers"
                    or path.startswith("/setup/api/printers/")
                    or path == "/setup/api/readers"
                    or path.startswith("/setup/api/readers/")
                    or (
                        request.method not in ("GET", "HEAD", "OPTIONS")
                        and path.startswith((
                            "/setup/api/settings",
                            "/setup/api/modules",
                            "/setup/api/backups",
                            "/setup/api/updates",
                            "/setup/api/trust",
                            "/setup/api/pair",
                            "/setup/api/restore",
                            "/setup/api/job",
                            "/setup/api/apply",
                            "/setup/api/mode",
                            "/setup/api/passphrase",
                            "/setup/api/key",
                            "/setup/api/local_intake_token",
                        ))
                    )
                )
                if ent_on and is_admin_allowlist_path:
                    allowlist = await anyio.to_thread.run_sync(_load_admin_allowlist)
                    if not self._admin_ip_allowed(request, allowlist):
                        return JSONResponse({"error": "admin_ip_denied"}, 403)
                pub = await anyio.to_thread.run_sync(_public_policy) if ent_on else None
                toggles = _toggles_from_public(pub) if pub is not None else {}
                multiuser = ent_on and bool(toggles.get("multiuser_login"))
                rbac_on = ent_on and bool(toggles.get("rbac"))
                code_fallback = (
                    await anyio.to_thread.run_sync(_fallback_effective_from_public, pub, toggles)
                    if multiuser and pub is not None
                    else bool(toggles.get("setup_code_fallback", True))
                )

                user = None
                principal = None
                if multiuser:
                    sid = request.cookies.get(sessions.SESSION_COOKIE)
                    if sid:
                        user = await anyio.to_thread.run_sync(self._verify_session, sid)
                    request.state.enterprise_user = user
                    if user is not None:
                        principal = _principal_from_session_dict(user.get("_session") or user, user.get("permissions") or {})
                        request.state.principal = principal
                        if principal.admin_class or await anyio.to_thread.run_sync(rbac.is_admin_role, user.get("role", "")):
                            allowlist = await anyio.to_thread.run_sync(_load_admin_allowlist)
                            if not self._admin_ip_allowed(request, allowlist):
                                return JSONResponse({"error": "admin_ip_denied"}, 403)

                is_auth_route = path.startswith("/setup/api/auth/")
                is_state_get = request.method == "GET" and path == "/setup/api/state"
                is_state_read = path == "/setup/api/state" and request.method in ("GET", "POST")
                # F-016: with multi-user login off, the Enterprise reads need the code (or an unlocked page)
                is_enterprise_get = (request.method in ("GET", "HEAD")
                                     and path.startswith("/setup/api/enterprise/"))
                # F-048: with no user signed in, the admin allow-list covers every write, every read that needs the
                # code, and any request that brings a code or a trusted computer's cookie, not only a list of paths
                if ent_on and user is None and not is_auth_route and (
                    request.method not in ("GET", "HEAD", "OPTIONS")
                    or (multiuser and not is_state_get)
                    or is_enterprise_get
                    or request.headers.get("x-setup-code", "").strip()
                    or request.cookies.get(trusted.COOKIE)
                ):
                    allowlist = await anyio.to_thread.run_sync(_load_admin_allowlist)
                    if not self._admin_ip_allowed(request, allowlist):
                        return JSONResponse({"error": "admin_ip_denied"}, 403)

                body = {}
                token = None
                if request.method == "POST":
                    if not self._origin_ok(request):
                        return JSONResponse({"error": "bad origin"}, 403)
                    # raw: the body is a file the route reads itself; the code comes in a header
                    body = {"code": request.headers.get("x-setup-code", "")} if raw else await self._body(request)

                if multiuser and user is not None:
                    _ENTERPRISE_SESSION.set(request.cookies.get(sessions.SESSION_COOKIE, "") or "")
                    restrictions = principal.restrictions if principal is not None else tuple(user.get("restrictions") or ())
                    if restrictions and not is_state_read:
                        from .enterprise.auth import restrictions as ent_restrictions
                        if not ent_restrictions.allowed_during_restriction("hub", request.method, path, restrictions):
                            code = ent_restrictions.denial_code(restrictions)
                            if code == "must_change_password":
                                return JSONResponse({"error": "password_change_required", "password_change_required": True}, 403)
                            if code == "mfa_enroll_required":
                                return JSONResponse({"error": "mfa_enroll_required", "mfa_enroll_required": True}, 403)
                            return JSONResponse({"error": code, code: True}, 403)
                    if not is_auth_route and not is_state_read:
                        if rbac_on:
                            if not (request.method == "POST" and path == "/setup/api/job"):
                                if not await anyio.to_thread.run_sync(self._rbac_allowed, user, request.method, path):
                                    actor = {"type": "user", "id": user.get("username") or "", "name": user.get("display_name") or user.get("username") or ""}
                                    await anyio.to_thread.run_sync(self._emit_auth_denied, path, request.method, actor)
                                    return JSONResponse({"error": "insufficient permission"}, 403)
                                step_up = await anyio.to_thread.run_sync(self._step_up_check, request.method, path, principal)
                                if step_up is not None:
                                    from .enterprise.auth import signin
                                    return JSONResponse(signin.step_up_body(step_up), 403,
                                                        headers={"Cache-Control": "no-store"})
                        elif path.startswith("/setup/api/"):
                            if (user.get("role") or "").strip().lower() != "administrator":
                                actor = {"type": "user", "id": user.get("username") or "", "name": user.get("display_name") or user.get("username") or ""}
                                await anyio.to_thread.run_sync(self._emit_auth_denied, path, request.method, actor)
                                return JSONResponse({"error": "administrator role required"}, 403)
                            if not (request.method == "POST" and path == "/setup/api/job"):
                                step_up = await anyio.to_thread.run_sync(self._step_up_check, request.method, path, principal)
                                if step_up is not None:
                                    from .enterprise.auth import signin
                                    return JSONResponse(signin.step_up_body(step_up), 403,
                                                        headers={"Cache-Control": "no-store"})
                    if (
                        (user.get("role") or "").strip().lower() == "administrator"
                        and user.get("auth_method") == "local"
                        and (user.get("kind") or (user.get("_session") or {}).get("kind")) == "browser"
                        and not user.get("sealed")
                        and not user.get("mfa_enrolled")
                        and (is_enterprise_get or (not write and request.method in ("GET", "HEAD") and path == "/setup/api/report/download"))
                    ):
                        explicit = (request.headers.get("x-setup-code") or "").strip()
                        if explicit:
                            _UNLOCK_CODE.set(explicit)
                elif multiuser and not is_auth_route and not is_state_get:
                    if not code_fallback:
                        return JSONResponse({"error": "login_required", "login_required": True}, 401)
                    if request.method == "POST" and write:
                        if write == "helper":
                            if not isinstance(body.get("code"), str) or not body["code"].strip():
                                raise Refused(403, NEED_CODE, field="code")
                        else:
                            await self._code_ok(request, body)
                    else:
                        explicit_code = request.headers.get("x-setup-code", "").strip()
                        if not explicit_code:
                            return JSONResponse({"error": "login_required", "login_required": True}, 401)
                        r = await self._helper({"op": "check", "code": explicit_code, "client": self._client_key(request)})
                        _UNLOCK_CODE.set(explicit_code)
                        self._capture_grant(request, r)
                    if getattr(request.state, "setup_code_grant_ref", None):
                        request.state.principal = await anyio.to_thread.run_sync(
                            _setup_code_principal, bool(getattr(request.state, "setup_code_admin_level", True))
                        )
                else:
                    if ent_on and is_enterprise_get and not await self._is_unlocked(request, propagate_explicit_refusal=True):
                        resp = JSONResponse({"error": NEED_CODE, "field": "code"}, 401)
                        if getattr(request.state, "clear_trust", False):
                            self._clear_trust(resp)
                        return resp
                    if request.method == "POST" and write:
                        token = self._trusted_token(request, body)
                        if write == "helper":
                            if not isinstance(body.get("code"), str) or not body["code"].strip():
                                raise Refused(403, NEED_CODE, field="code")
                        else:
                            await self._code_ok(request, body)
                    if ent_on and getattr(request.state, "setup_code_grant_ref", None) and request.state.principal is None:
                        request.state.principal = await anyio.to_thread.run_sync(
                            _setup_code_principal, bool(getattr(request.state, "setup_code_admin_level", True))
                        )

                if user is not None:
                    from . import event_sink
                    actor = {"type": "user", "id": user.get("username") or "", "name": user.get("display_name") or user.get("username") or ""}
                    with event_sink.acting(actor):
                        res = await fn(request, body)
                else:
                    res = await fn(request, body)
                if isinstance(res, Response):           # a download
                    res.headers["Cache-Control"] = "no-store"
                    resp = res
                else:
                    resp = JSONResponse(res, headers={"Cache-Control": "no-store"})
                if getattr(request.state, "clear_trust", False):
                    self._clear_trust(resp)
                elif getattr(request.state, "set_trust", None) or token:
                    self._set_trust(resp, getattr(request.state, "set_trust", None) or token)
                return resp
            except Refused as e:
                if e.status == 503 and e.extra.get("code") == "ent_db_unavailable":
                    return JSONResponse(
                        {"error": "ent_db_unavailable", "code": "ent_db_unavailable", "message": _db_unavailable_banner()},
                        503,
                        headers={"Cache-Control": "no-store"},
                    )
                resp = JSONResponse({"error": e.message, **e.extra}, e.status)
                if e.extra.get("trust_gone"):
                    self._clear_trust(resp)
                return resp
            except demo.DemoError as e:
                return JSONResponse({"error": e.message, "code": e.code}, 409)
            except Exception as exc:  # noqa: BLE001 - a crash is logged (no values in it), the page gets a plain line
                mapped = _store_error_json(exc)
                if mapped is not None:
                    return mapped
                log.exception("setup %s", request.url.path)
                return JSONResponse({"error": "internal error (see the server log)"}, 500)
            finally:
                _UNLOCK_CODE.reset(unlock_tok)
                self._clear_grant(request, grant_tok)
                _ENTERPRISE_SESSION.reset(session_tok)
                _CLIENT.reset(client_tok)
        return route

    async def _helper_file(self, req: dict):
        """(reply, file) from a helper op that hands back an open file; Refused as _helper."""
        req.setdefault("client", _CLIENT.get())
        es = _ENTERPRISE_SESSION.get()
        if es:
            req.setdefault("enterprise_session", es)
        if _UNLOCK_CODE.get() and not (isinstance(req.get("code"), str) and req["code"].strip()):
            req["code"] = _UNLOCK_CODE.get()
        r, fh = await anyio.to_thread.run_sync(self.helper.open_file, req)
        await anyio.to_thread.run_sync(setup_helper.store_reply_events, r)
        if not r.get("ok") or fh is None:
            if fh is not None:
                fh.close()
            extra = {k: r[k] for k in ("needs", "trust_gone", "tries_left", "retry_at", "field", "code") + _STEP_UP_KEYS
                     if k in r}
            raise Refused(int(r.get("status") or 500), str(r.get("error") or "the setup helper refused"), **extra)
        return r, fh

    async def _helper(self, req: dict) -> dict:
        req.setdefault("client", _CLIENT.get())       # the address the helper's lockout counts against
        es = _ENTERPRISE_SESSION.get()
        if es:
            req.setdefault("enterprise_session", es)
        if _UNLOCK_CODE.get() and not (isinstance(req.get("code"), str) and req["code"].strip()):
            req["code"] = _UNLOCK_CODE.get()
        r = await anyio.to_thread.run_sync(self.helper, req)
        await anyio.to_thread.run_sync(setup_helper.store_reply_events, r)     # the helper cannot store its events
        if not r.get("ok"):
            extra = {k: r[k] for k in ("needs", "trust_gone", "tries_left", "retry_at", "field", "errors", "code")
                     + _STEP_UP_KEYS if k in r}
            raise Refused(int(r.get("status") or 500), str(r.get("error") or "the setup helper refused"), **extra)
        return r

    # ---------- the page ----------
    async def page(self, request: Request):
        try:
            await anyio.to_thread.run_sync(trusted_proxy_nets)     # any reread off the event loop
            lan_ok = self._lan(request)
        except Exception as exc:  # noqa: BLE001
            if _is_store_unavailable(exc):
                return HTMLResponse(f"<!doctype html><p>{html.escape(_db_unavailable_banner())}</p>", 503, headers=HEADERS)
            raise
        if not lan_ok:
            return HTMLResponse(f"<!doctype html><p>{HOME_ONLY}.</p>", 403, headers=HEADERS)
        if not self._host_ok(request):
            return HTMLResponse(f"<!doctype html><p>{html.escape(bad_host_text())}</p>",
                                403, headers=HEADERS)
        cfg = config.load()
        name = html.escape(cfg["server_name"])
        from .web.intake_app import _colours
        look = config.look(cfg)
        colours = _colours(self.shared)[look]
        lang = await anyio.to_thread.run_sync(languages.language_for, request)
        lang_tag = html.escape(lang)
        lang_script = f"<script defer src='/setup/api/strings/{lang_tag}.js'></script>" if lang != "en" else ""
        return HTMLResponse(
            f"<!doctype html><html lang={lang_tag} data-look={look}><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<meta name=theme-color content='{colours['light'][0]}' media='(prefers-color-scheme: light)'>"
            f"<meta name=theme-color content='{colours['dark'][0]}' media='(prefers-color-scheme: dark)'>"
            "<script src='/setup/shared/theme-init.js'></script><script defer src='/setup/shared/strings.js'></script>"
            + lang_script +
            "<script defer src='/setup/shared/components.js'></script><script defer src='/setup/shared/components-lock.js'></script>"
            "<script defer src='/setup/shared/components-jobs.js'></script><script defer src='/setup/shared/alerts.js'></script><script defer src='/setup/shared/hls.min.js'></script>"
            # the shell turns the title into "<Page title> · <Hub name>"; the Hub name is all it needs from here
            f"<title>{name}</title><link rel=stylesheet href='/setup/shared/tokens.css'>"
            "<link rel=stylesheet href='/setup/shared/components.css'><link rel=stylesheet href='/setup/shared/components-jobs.css'><link rel=stylesheet href='/setup/shared/alerts.css'>"
            "<link rel=stylesheet href='/setup/setup.css'>"
            + "".join(f"<link rel=stylesheet href='/setup/{n}'>" for n in CSS_SECTIONS) +
            f"<body>{shared_files.sprite_inline(self.shared)}<div id=app></div>"
            + "".join(f"<script src='/setup/{n}'></script>" for n in SHELL_SCRIPTS) + "</body></html>",
            headers=HEADERS)

    async def asset(self, request: Request):
        try:
            await anyio.to_thread.run_sync(trusted_proxy_nets)         # any reread off the event loop
            lan_ok = self._lan(request)
        except Exception as exc:  # noqa: BLE001
            if _is_store_unavailable(exc):
                return Response(status_code=503)
            raise
        if not lan_ok:
            return Response(status_code=403)
        name = request.url.path.rsplit("/", 1)[-1]
        return Response(self.static[name], media_type="text/javascript" if name.endswith(".js") else "text/css",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})

    async def shared_asset(self, request: Request):
        try:
            await anyio.to_thread.run_sync(trusted_proxy_nets)         # any reread off the event loop
            lan_ok = self._lan(request)
        except Exception as exc:  # noqa: BLE001
            if _is_store_unavailable(exc):
                return Response(status_code=503)
            raise
        if not lan_ok:
            return Response(status_code=403)
        return shared_files.response(self.shared, request.path_params["name"])

    async def strings_asset(self, request: Request):
        try:
            await anyio.to_thread.run_sync(trusted_proxy_nets)         # any reread off the event loop
            lan_ok = self._lan(request)
        except Exception as exc:  # noqa: BLE001
            if _is_store_unavailable(exc):
                return Response(status_code=503)
            raise
        if not lan_ok or not self._host_ok(request):
            return Response(status_code=403)
        name = request.path_params["name"]
        code = name.removesuffix(".js") if name.endswith(".js") else ""
        if not code:
            return Response(status_code=404)
        try:
            data = await anyio.to_thread.run_sync(languages.strings_js, code)
        except languages.LanguageError:
            return Response(status_code=404)
        return Response(
            data,
            media_type="text/javascript; charset=utf-8",
            headers={"Cache-Control": "private, max-age=60", "X-Content-Type-Options": "nosniff"},
        )

    # ---------- reads ----------
    def _printer_rows(self, *, unlocked: bool = True) -> list[dict]:
        out = []
        for p in registry.load().values():
            if p.family not in self.families:
                continue                            # its module is off: nothing on this page can act on it
            state = "not_configured"
            if p.configured and self.printers is not None:
                state = self.printers.state(p.serial)
            row = {"serial": p.serial, "name": registry.display_name(p), "model": p.model, "ip": p.ip,
                   "configured": p.configured, "state": state, "pinned": bool(p.cert_fp), "family": p.family}
            if p.family == "bambu":
                # a slot mapping this server runs: the page follows it again after a reload (a test's mapper is a bare object)
                running = getattr(self.mapper, "running", None)
                row["mapping"] = bool(p.configured and running is not None and running(p.serial))
                # the last mapping said a printer report would help (printer_report.WANTED): the button stands out
                from .bridge import mapping as _mapping, printer_report as _report
                row["report_why"] = _report.why((_mapping._load_status(p.serial) or {}).get("report_wanted"))
            if p.family == "klipper":
                row.update(host=p.host, port=p.port, api_key=bool(p.api_key), lane_data=p.lane_data)   # never the key itself
            row["serial_hash"] = _serial_hash(p.serial)
            if unlocked:
                row["redacted"] = False
            else:
                row["serial"] = f"locked-{len(out) + 1}"
                row["ip"] = ""
                if p.family == "klipper":
                    row["host"] = ""
                    row["port"] = None
                row["redacted"] = True
            out.append(row)
        return out

    def _last_backup(self) -> str | None:
        try:
            r = self.helper({"op": "backup_last"})
        except Exception:  # noqa: BLE001 - a line on the page; the helper may be down
            return None
        last = r.get("last") if r.get("ok") else None
        return last if isinstance(last, str) else None

    def _state_body(self, *, unlocked: bool = True, user: dict | None = None) -> dict:
        from . import cli
        cfg = config.load()
        on = modules.enabled(cfg)
        ent_on = "enterprise" in on
        pub = _public_policy() if ent_on else None
        toggles = _toggles_from_public(pub) if pub is not None else {}
        multiuser = ent_on and bool(toggles.get("multiuser_login"))
        rbac_on = ent_on and bool(toggles.get("rbac"))
        pub_user = ({k: v for k, v in user.items() if k != "_session"} if isinstance(user, dict) else None)
        restrictions = tuple(pub_user.get("restrictions") or ()) if pub_user is not None else ()
        enterprise_restricted = multiuser and (
            pub_user is None
            or bool(restrictions)
            or bool(pub_user.get("must_change_password"))
            or bool(pub_user.get("mfa_enroll_required"))
            or (not rbac_on and (pub_user.get("role") or "").strip().lower() != "administrator")
        )
        if enterprise_restricted:
            unlocked = False
        permissions = None
        if rbac_on and pub_user is not None:
            role_id = pub_user.get("role") or ""
            permissions = rbac.effective_permissions(role_id) if role_id else pub_user.get("permissions")
        printers_unlocked = unlocked
        if enterprise_restricted:
            readers, readers_error = [], None
            devices = []
            public_url = ""
            station_url = ""
            backup_last = None
            printers_unlocked = False
        else:
            rbac_filter = multiuser and rbac_on and pub_user is not None
            role_id = (pub_user.get("role") or "") if rbac_filter else ""
            if not rbac_filter or rbac.allows(role_id, "devices.readers", rbac.RO):
                try:
                    readers, readers_error = reader_tokens.TokenStore().list(), None
                except reader_tokens.TokenFileError as e:
                    readers, readers_error = [], str(e)
            else:
                readers, readers_error = [], None
            devices = self._device_rows(cfg) if (not rbac_filter or rbac.allows(role_id, "devices.paired", rbac.RO)) else []
            if not rbac_filter or rbac.allows(role_id, "system.settings", rbac.RO):
                public_url = (cfg.get("web") or {}).get("public_url") or ""
                station_url = (cfg.get("station") or {}).get("url")
            else:
                public_url = ""
                station_url = ""
            backup_last = self._last_backup() if (not rbac_filter or rbac.allows(role_id, "system.backups", rbac.RO)) else None
            if rbac_filter and not rbac.allows(role_id, "printers.manage", rbac.RO):
                printers_unlocked = False
        from .setup_console import jobs
        return {
            "server_name": cfg["server_name"], "address": setup_code.page_url(cfg), "code_set": setup_code.is_set(),
            "enterprise": {
                "enabled": ent_on,
                "login_required": multiuser and pub_user is None,
                "rbac": rbac_on,
                "saml_sso": bool(toggles.get("saml_sso")),
                "oidc_sso": bool(toggles.get("oidc_sso")),
                "ldap_sso": bool(toggles.get("ldap_sso")),
                "admins_local_only": bool(pub.admins_local_only) if pub is not None else False,
                "user": pub_user,
                "permissions": permissions,
            },
            "enterprise_user": pub_user,
            "appearance": {"theme": config.look(cfg)},      # the theme for new devices; Console when unknown
            "version": __version__, "mode": modules.mode_of(on),
            "modes": [{"name": n, "modules": sorted(m), "here": "server" in m} for n, m in modules.MODES.items()],
            "modules": [{"name": n, "title": m.title, "description": m.description, "needs": modules.needs_of(n),
                         "optional_ai": m.optional_ai, "on": n in on} for n, m in modules.MODULES.items()],
            "anthropic": {"set": False if enterprise_restricted else _present(cli.KEY_FILE), "ai_intake": "ai_intake" in on},
            "passphrase": {"set": False if enterprise_restricted else _present(cli.WEB_PASSPHRASE), "web": "web" in on},
            "reader_install_pending": getting_started.reader_install_pending(cfg),
            "history": self.history,
            "local_intake_token": {"set": _present("local_intake_token"), "on": "local_intake" in on},
            "printers": {"on": bool(self.families), "bambu": "bambu" in self.families,
                         "klipper": "klipper" in self.families, "list": self._printer_rows(unlocked=printers_unlocked)},
            "printers_redacted": not printers_unlocked,
            "readers": {"list": readers, "error": readers_error},
            "devices": devices,
            # the public address as stored, for the Settings field (the Hub's report and logs still hide it: redact.py)
            "web": {"public_set": bool((cfg.get("web") or {}).get("public_url")),
                    "public_url": public_url},
            "station": {"url": station_url},
            "apply": jobs.view(0, with_text=False),
            # the time of the newest backup, no code (N12): nothing else about backups leaves the root-only folder
            "backup": {"last": backup_last},
            # the Label Reader's Cloud reads in the last 24 h and the limit (the same count as the Overview's check)
            "cloud_reads": {"used": 0, "limit": 0} if enterprise_restricted else {"used": cli._reads_today(), "limit": cfg["reads_per_day"]},
        }

    def _device_rows(self, cfg: dict) -> list[dict]:
        """The paired devices: `type` ("station" for a Weigh Station, also an old pairing), `reachable` (does the station
        answer at its address; None when that is not known), so an idle station does not look dead."""
        devs = pairing.devices()
        reach = station_reach(devs, (cfg.get("station") or {}).get("url"))
        return [{"id": d["id"], "name": d["name"], "type": d.get("type"), "paired": _fmt_time(d["paired"]),
                 "last_seen": _fmt_time(d["last_seen"]), "reachable": reach.get(d["id"]),
                 "built_in": d["name"] in BUILT_IN_DEVICES} for d in devs]

    def _state(self, *, unlocked: bool = True, user: dict | None = None) -> dict:
        from .setup_console import summaries
        out = self._state_body(unlocked=unlocked, user=user)
        out["summaries"] = summaries.build(out, getattr(self, "overview_cache", None) and self.overview_cache.value)
        return out

    async def state(self, request: Request, body: dict):
        unlocked = True if request.method == "POST" else await self._is_unlocked(
            request, allow_explicit_in_enterprise=False, propagate_explicit_refusal=True
        )
        user = getattr(request.state, "enterprise_user", None)
        return await anyio.to_thread.run_sync(lambda: self._state(unlocked=unlocked, user=user))

    async def preview(self, request: Request, body: dict):
        """What switching a module, or a mode preset, would do, in the checklist's words; changes nothing."""
        if "mode" in request.query_params:
            from .setup_console import modes
            return await anyio.to_thread.run_sync(modes.preview, request.query_params["mode"])
        name = request.query_params.get("name", "")
        if name not in modules.MODULES:
            raise Refused(400, "no such module")
        cfg = await anyio.to_thread.run_sync(config.load)
        on = modules.enabled(cfg)
        if name == "server" and "server" in on:
            return {"name": name, "on": False, "notes": [], "after": sorted(on), "needs": [],
                    "refused": "this page is the server module's: switch it off at the server: "
                               "sudo spoolwarden features off server", "code": "server_module"}
        chosen, notes = modules.toggle(on, name)
        conflict = hubport.remote_conflict(cfg) if name == "remote" and name in chosen else None
        if conflict:
            return {"name": name, "on": False, "notes": [], "after": sorted(on), "needs": [],
                    "refused": conflict, "code": "remote_443"}
        needs = [{"key": k, "prompt": modules._SETTING_PROMPTS[k].rstrip(": ")}
                 for k in modules.missing_settings(chosen, cfg) if k != "station.allow"]
        return {"name": name, "on": name in chosen, "notes": notes,
                "after": [n for n in modules.MODULES if n in chosen], "needs": needs, "refused": None}

    async def apply_get(self, request: Request, body: dict):
        from .setup_console import jobs
        return await jobs.read(self, request, body)

    async def code_check(self, request: Request, body: dict):
        """Is this the setup code? Changes nothing and unlocks nothing: the page asks it of its unlock dialog and
        then sends the code with each change as ever. A wrong code counts toward the lockout as on any gated call
        (the helper's `check`), a right one does not; only a typed code is checked, never a trusted computer's cookie.
        Wrong: 403 with `tries_left`; too many: 429 with `retry_at`; both with `field` "code"."""
        code = body.get("code")
        if not isinstance(code, str) or not code.strip():
            raise Refused(403, NEED_CODE, field="code")
        if code.startswith(trusted.PREFIX):
            raise Refused(400, "type the setup code", field="code")
        try:
            await self._helper({"op": "check", "code": code, "client": self._client_key(request)})
        except Refused as e:
            e.extra.setdefault("field", "code")
            raise
        return {"ok": True}

    # ---------- the Anthropic key (root helper) ----------
    async def key_set(self, request: Request, body: dict):
        had = _present("anthropic_key")
        await self._helper({"op": "key_set", "code": body.get("code", ""), "key": body.get("key")})
        self.audit(request, "anthropic key replaced" if had else "anthropic key set")
        return {"ok": True, "set": True}

    async def key_remove(self, request: Request, body: dict):
        r = await self._helper({"op": "key_remove", "code": body.get("code", "")})
        if r.get("removed"):
            self.audit(request, "anthropic key removed")
        return {"ok": True, "set": False}

    def _gap(self) -> None:
        now = time.monotonic()
        if now - self.last_check < CHECK_GAP:
            raise Refused(429, f"wait {CHECK_GAP:.0f} s between checks")
        self.last_check = now

    async def key_check(self, request: Request, body: dict):
        from . import cli
        if demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
        self._gap()
        ok, text = await anyio.to_thread.run_sync(cli.check_key, self.client_factory)
        return {"ok": ok, "text": text}

    # ---------- printers (the server's own registry, as the CLI's printers menu) ----------
    def _manager(self, family: str = "bambu"):
        if self.printers is None or family not in self.families:
            raise Refused(409, f"the {'printers' if family == 'bambu' else family} module is off on this server")
        return self.printers

    def _entry(self, serial: str) -> registry.Printer:
        """The registry entry (404 when there is none); 409 when its family's module is off."""
        p = registry.load().get(serial)
        if p is None:
            raise Refused(404, "no such printer")
        self._manager(p.family)
        return p

    @staticmethod
    def _serial(request: Request) -> str:
        s = request.path_params["serial"]
        if not registry.SERIAL.fullmatch(s):
            raise Refused(404, "no such printer")
        return s

    @staticmethod
    def _access_code(body: dict) -> str:
        return check_access_code(body)

    @staticmethod
    def _opt_text(body: dict, key: str, limit: int = 64) -> str:
        return opt_text(body, key, limit)

    async def printer_add(self, request: Request, body: dict):
        """Add a printer by its address, kept as typed: its serial from its TLS certificate (CN), else the typed one
        (upper-cased). The guided drawer requires the TLS read to succeed."""
        manager = self._manager()

        def run() -> dict:
            r = bambu_add_by_address(body, allow_replace=True)
            manager.sync()
            return r
        r = await anyio.to_thread.run_sync(run)
        self.audit(request, f"printer {r['serial']} {'replaced' if r['replaced'] else 'added'}")
        return {"ok": True, "serial": r["serial"], **({"note": r["note"]} if r["note"] else {})}

    async def printer_code(self, request: Request, body: dict):
        serial, access = self._serial(request), self._access_code(body)

        def run() -> None:
            p = registry.load().get(serial)
            if p is not None and p.family == "klipper":
                raise Refused(400, "a Klipper printer has no Access Code (a Moonraker API key instead, when it wants one)")
            manager = self._manager()
            if p is None:
                raise Refused(404, "no such printer")
            registry.set_code(serial, access, replace=True)
            manager.sync()
        await anyio.to_thread.run_sync(run)
        self.audit(request, f"printer {serial} access code replaced")
        return {"ok": True}

    async def printer_test(self, request: Request, body: dict):
        """Bambu: a TLS handshake with the printer (nothing is sent, nothing is pinned); Klipper: Moonraker's
        /printer/info. And the connection's state."""
        from .bridge import tlspin
        serial = self._serial(request)
        if demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
        await anyio.to_thread.run_sync(self._entry, serial)   # 404 / 409 before the gap is spent
        self._gap()

        def run() -> dict:
            p = self._entry(serial)
            manager = self.printers
            state = manager.state(serial) if p.configured else "not_configured"
            if p.family == "klipper":
                return self._moonraker_test(p, state)
            try:
                fp = tlspin.leaf_fp(p.ip, PRINTER_PORT)
            except OSError as e:
                return {"reachable": False, "state": state,
                        "text": f"no answer from {p.ip}:{PRINTER_PORT} ({type(e).__name__}): check that it is on"}
            cert = ("matches the pinned one" if fp == p.cert_fp else
                    "not pinned yet (pinned at the first connection)" if not p.cert_fp else
                    "differs from the pinned one: if the printer was not reset, check its IP before re-adding")
            return {"reachable": True, "state": state, "text": f"{p.ip} answers; its certificate {cert}"}
        return await anyio.to_thread.run_sync(run)

    @staticmethod
    def _moonraker_test(p: registry.Printer, state: str) -> dict:
        where = f"{p.host}:{p.port}"
        try:
            info = Moonraker(p.host, p.port, p.api_key, timeout=5.0).info()
        except Unauthorized:
            return {"reachable": True, "state": state,
                    "text": f"Moonraker at {where} answers but wants an API key: set it on this printer's row"}
        except Offline:
            return {"reachable": False, "state": state,
                    "text": f"no answer from Moonraker at {where}: check that the printer is on and the address"}
        except MoonrakerError as e:   # a fixed line: the answer's own text is not shown to a page viewer
            why = " (HTTP 404)" if isinstance(e, NotFound) else ""
            return {"reachable": False, "state": state, "text": f"{where} answers, but not as Moonraker{why}"}
        klippy = info.get("state") if isinstance(info, dict) else None
        klippy = klippy if isinstance(klippy, str) and klippy.isprintable() else "unknown"
        return {"reachable": True, "state": state, "text": f"Moonraker at {where} answers; Klipper is {klippy[:32]}"}

    async def printer_forget(self, request: Request, body: dict):
        serial = self._serial(request)

        def run() -> bool:
            self._entry(serial)
            gone = registry.remove(serial)
            if gone:
                from .bridge import auto_slot
                auto_slot.default_store().drop_printer(serial)
            self.printers.sync()
            return gone
        if not await anyio.to_thread.run_sync(run):
            raise Refused(404, "no such printer")
        self.audit(request, f"printer {serial} forgotten")
        return {"ok": True}

    # ---------- the web passphrase, the library token (root helper) ----------
    async def passphrase(self, request: Request, body: dict):
        had = _present("web_passphrase")
        await self._helper({"op": "passphrase_set", "code": body.get("code", ""), "passphrase": body.get("passphrase")})
        self.audit(request, "web passphrase replaced" if had else "web passphrase set")
        return {"ok": True, "set": True}

    async def local_intake_token(self, request: Request, body: dict):
        had = _present("local_intake_token")
        await self._helper({"op": "local_intake_token_set", "code": body.get("code", ""), "token": body.get("token")})
        self.audit(request, "local reader token replaced" if had else "local reader token set")
        return {"ok": True, "set": True}

    async def local_intake_token_remove(self, request: Request, body: dict):
        r = await self._helper({"op": "local_intake_token_remove", "code": body.get("code", "")})
        if r.get("removed"):
            self.audit(request, "local reader token removed")
        return {"ok": True, "set": False}

    # ---------- readers, pairings (the server's own state, as `reader` and `pair` / `unpair`) ----------
    async def reader_add(self, request: Request, body: dict):
        name = self._opt_text(body, "name")

        def run():
            try:
                return reader_tokens.TokenStore().issue(name or None)
            except reader_tokens.TokenFileError as e:
                raise Refused(409, f"{e}; nothing was changed") from None
        tid, token = await anyio.to_thread.run_sync(run)
        self.audit(request, f"reader token {tid} made")
        return {"ok": True, "id": tid, "name": reader_tokens._clean_name(name), "token": token,
                "note": "Shown only this once: put it in the reader's src/secrets.h as READER_TOKEN, then build "
                        "and flash (reader/README.md)."}

    async def reader_revoke(self, request: Request, body: dict):
        tid = request.path_params["id"]
        if not reader_tokens.TOKEN_ID.fullmatch(tid):
            raise Refused(404, "no such reader token")

        def run() -> bool:
            try:
                return reader_tokens.TokenStore().revoke(tid)
            except reader_tokens.TokenFileError as e:
                raise Refused(409, f"{e}; nothing was changed") from None
        if not await anyio.to_thread.run_sync(run):
            raise Refused(404, "no such reader token")
        self.audit(request, f"reader token {tid} revoked")
        return {"ok": True}

    async def pair(self, request: Request, body: dict):
        kind = body.get("kind", "phone")
        if kind not in KINDS:
            raise Refused(400, "kind must be phone, pc, station or home-assistant")
        control = bool(body.get("control")) and kind == "home-assistant"
        role = pairing.HA_CONTROL_ROLE if control else pairing.VIEWER_ROLE if kind == "home-assistant" else None

        def run() -> dict:
            try:
                pr = pairing.issue(
                    device_hint=KINDS[kind],
                    role=role,
                    scope="station" if kind == "station" else None,
                )
            except pairing.PairingError as e:
                raise Refused(503, str(e)) from None
            fp = pairing.fingerprint((config.paths().etc / "cert.pem").read_bytes())
            return {"code": pr.code, "link": pr.qr, "qr_svg": qr_svg(pr.qr) if kind == "phone" else None,
                    "fingerprint": " ".join(fp[i:i + 4] for i in range(0, len(fp), 4)),
                    "expires_in": max(0, int(pr.expires - time.time()))}
        r = await anyio.to_thread.run_sync(run)
        self.audit(request, f"pairing started ({kind})")
        return {"ok": True, "kind": kind, **r}

    async def device_revoke(self, request: Request, body: dict):
        did = request.path_params["id"]
        if any(d["id"] == did and d["name"] in BUILT_IN_DEVICES for d in await anyio.to_thread.run_sync(pairing.devices)):
            raise Refused(409, "this is one of the server's own pairings (its phone web app, or its command line) reaching "
                               "its API; it pairs again when next needed, so there is nothing to unpair")
        if not ENTRY.fullmatch(did) or not await anyio.to_thread.run_sync(pairing.revoke, did):
            raise Refused(404, "no such paired device")
        self.audit(request, f"paired device {did} revoked")
        return {"ok": True}

    # ---------- modules, addresses, the apply (root helper) ----------
    async def module(self, request: Request, body: dict):
        name, on = body.get("name"), body.get("on")
        if on is False and name in modules.MODULES:      # the helper cannot reach the SIEM: the Hub tells it first
            def notice():
                from .enterprise import siem
                cfg = config.load()
                if name in modules.enabled(cfg):
                    after = {**cfg, "modules": {n: True for n in modules.toggle(modules.enabled(cfg), name)[0]}}
                    siem.notice_module_change(cfg, after)
            await anyio.to_thread.run_sync(notice)
        r = await self._helper({"op": "module", "code": body.get("code", ""), "name": name, "on": on,
                                "settings": body.get("settings")})
        if r.get("changed"):
            self.audit(request, f"module {name} switched {'on' if on else 'off'}")
        return {"ok": True, "changed": bool(r.get("changed")), "notes": r.get("notes") or []}

    async def setting(self, request: Request, body: dict):
        key = body.get("key")
        await self._helper({"op": "setting", "code": body.get("code", ""), "key": key, "value": body.get("value")})
        self.audit(request, {"web.public_url": "web public address", "station.url": "station address"}
                   .get(key, "setting") + " changed")
        return {"ok": True}

    async def apply_start(self, request: Request, body: dict):
        await self._helper({"op": "apply", "code": body.get("code", "")})
        self.audit(request, "modules apply started")
        return {"ok": True}


class AlreadySetUpError(Exception):
    """Raised when `bambu_add_by_address(..., allow_replace=False)` hits an already configured printer."""


def check_access_code(body: dict) -> str:
    code = body.get("access_code")
    code = code.strip() if isinstance(code, str) else ""
    if not registry.ACCESS_CODE.fullmatch(code):
        raise Refused(400, registry.BAD_ACCESS_CODE, field="access_code")
    return code


def opt_text(body: dict, key: str, limit: int = 64) -> str:
    v = body.get(key)
    if v is None:
        return ""
    if not isinstance(v, str) or len(v) > limit or not v.isprintable():
        raise Refused(400, f"{key} must be text", field=key)
    return v.strip()


def bambu_add_by_address(body: dict, *, allow_replace: bool = True) -> dict:
    """Validate and save a Bambu Lab printer by its typed address (`address`/`ip`), reading its serial from its TLS
    certificate when possible. Raises `Refused` with the page's texts or `AlreadySetUpError` when `allow_replace` is
    False and the printer is already configured."""
    ip = hostaddr.clean(body.get("address", body.get("ip")))
    problem = hostaddr.form_error(ip)
    if problem:
        raise Refused(400, f"{problem} (on the printer: Settings > Network)", field="address")
    access = check_access_code(body)
    name, model = opt_text(body, "name"), opt_text(body, "model", 32)
    typed = opt_text(body, "serial").upper()
    _, problem, note = hostaddr.inspect(ip)
    if problem:
        raise Refused(400, problem, field="address")
    try:
        seen, why = setup_serial(ip), ""
    except OSError as e:
        seen, why = None, f"the printer at {ip} did not answer ({type(e).__name__})"
        if body.get("require_certificate") is True:
            raise Refused(400, why, field="address") from None
    if seen and typed and seen != typed:
        raise Refused(400, f"the printer at {ip} names itself {seen}, not {typed}: check the address", field="address")
    serial = seen or typed
    if not serial:
        raise Refused(400, (why or f"the printer at {ip} did not name its serial") +
                      "; type the serial number (on the printer: Settings > Device)", field="serial")
    problem = registry.check_fields(serial, access)
    if problem:
        raise Refused(400, problem, field="serial")
    old = registry.load().get(serial)
    if not allow_replace and old is not None and old.configured:
        raise AlreadySetUpError(serial)
    registry.add_bambu(serial, name or (old.name if old else ""), model or (old.model if old else ""), ip, access)
    return {"serial": serial, "replaced": old is not None and old.configured, "note": note}


def setup_serial(ip: str, timeout: float = 5) -> str | None:   # `ip`: an address or a name
    """The serial a printer names in its TLS leaf (`CN=<serial>`, a handshake only: nothing is sent, nothing is
    pinned), for adding it by IP; None when the leaf has no usable CN. Raises OSError when nothing answers."""
    from .bridge import tlspin
    cn = tlspin._cn(tlspin._leaf_der(ip, PRINTER_PORT, timeout))
    return cn if cn and registry.SERIAL.fullmatch(cn) else None


def qr_svg(payload: str) -> str | None:
    """The pairing link as an SVG QR code, drawn by the Hub (qr.py); None only when the link does not fit one."""
    return qr.svg(payload)


def routes(printers=None, **kw) -> list[Route]:
    return SetupPage(printers, **kw).routes()
