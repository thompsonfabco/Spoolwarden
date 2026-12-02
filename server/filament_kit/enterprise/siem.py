"""SIEM forwarding (RFC 5424 syslog over TLS/TCP, HTTPS webhook) and the hash-chained audit export.

Forwarding reads the persistent event store, not a queue in memory: a cursor (`siem-cursor.xml` beside the month
files) holds the id of the last event every target took, so an outage or a restart delays events but never loses them
(at least once: an event may arrive twice). A failed delivery is retried with a growing pause; events the store deleted
by age before they were sent, or a backlog too long to send, are reported with a `siem.gap` event; repeated failures
make the Hub's Checks row for SIEM forwarding need a look. Only the Hub's own process forwards: the command line writes
the store (the root setup helper hands its events back in its reply, the web unit through its outbox), and the Hub
sends what they wrote at its next look (every `_POLL_S` seconds).

Security events are hash-chained when the store writes them (events.py); `siem.anchor` events send the chain head to
the SIEM every `HEARTBEAT_S`, also when nothing changed (a heartbeat: a SIEM that hears none for longer knows the
forwarding stopped), so an export can be checked against what the SIEM already holds (`verify_chain`)."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from .. import audit_read, demo, event_kinds, event_sink, events, iso_time
from . import egress, policy, users

log = logging.getLogger("filament_kit.enterprise.siem")

_WORKER_LOCK = threading.Lock()
_WORKER: threading.Thread | None = None
_WAKE = threading.Event()
_STOP = threading.Event()
_PUMP_LOCK = threading.Lock()
CURSOR_NOTE = "siem-cursor.xml"
_POLL_S = 30.0                  # the Hub looks at the store this often for events other processes wrote
_BATCH = 200
_RETRY_BASE_S = 1.0             # the pause after a failed delivery doubles up to _RETRY_MAX_S
_RETRY_MAX_S = 300.0
_ALERT_AFTER = 5                # consecutive failed attempts before the Checks row needs a look
_BACKLOG_MAX = 10000            # more events behind than this: the oldest non-security ones are a gap, not sent
_QUARANTINE_AFTER = 5           # failed tries of one event, while the next one is taken, before it is set aside
HEARTBEAT_S = 3600.0            # a `siem.anchor` goes to the SIEM this often, even when nothing changed (F-079)
FLUSH_TIMEOUT_S = 5.0
_retry_at = 0.0
_last_anchor = 0.0
_since_hint: int | None = None   # the oldest event that woke the forwarder, for a cursor not yet kept
_mem_cursor: dict | None = None  # the cursor while its note cannot be written (F-078); None when the note is current
_cursor_error = ""               # why the note cannot be written (the Checks row fails while it is set)
_TIMEOUT_S = 5.0
_WEBHOOK_RETRIES = 2
_ORIG_URLOPEN = urllib.request.urlopen
_ORIG_CREATE_CONNECTION = socket.create_connection
_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
_LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")
_CGNAT_V4 = ipaddress.ip_network("100.64.0.0/10")


class _Route(threading.local):
    proxy: tuple[str, int] | None | bool = True     # True: the saved policy's egress proxy (egress.create_connection)


_ROUTE = _Route()           # a notice for a change already made (a restore) goes over the route set before it


def _via_proxy() -> bool:
    return egress.via_proxy() if _ROUTE.proxy is True else _ROUTE.proxy is not None


class SiemError(RuntimeError):
    """Raised when synchronous SIEM delivery or configuration fails."""


class CursorUnreadable(SiemError):
    """The cursor kept in the database could not be read: not the same as "no cursor", so nothing may act on it."""


def dropped_count() -> int:
    """The number of events the SIEM never got (each reported by a `siem.gap` event), kept in the cursor."""
    return _load_cursor(strict=False)["gaps"]


def _int(v, default: int | None = 0) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _active_targets(cfg: dict | None = None) -> tuple[str, ...]:
    if cfg is None:
        try:
            cfg = dict((policy.load_policy().get("siem") or {}))
        except Exception:  # noqa: BLE001
            cfg = {}
    targets = []
    if cfg.get("syslog_host"):
        targets.append("syslog")
    if cfg.get("webhook_url"):
        targets.append("webhook")
    return tuple(targets) if targets else ("syslog",)


def _empty_cursor() -> dict:
    return {
        "last": None,
        "failures": 0,
        "gaps": 0,
        "error": "",
        "anchored": 0,
        "anchored_at": None,
        "anchor_event": 0,
        "retry_at": None,
        "stuck": 0,
        "stuck_n": 0,
    }


def _load_cursor(*, strict: bool = True) -> dict:
    """The forwarding cursor. A database cursor that cannot be read raises CursorUnreadable: read as "no cursor" it
    would start forwarding over (or, switching on, skip what was written while it was off) without a `siem.gap`.
    `strict=False` (the status views only) shows an empty cursor instead."""
    global _cursor_error
    if _mem_cursor is not None:             # the cursor could not be saved: the position held in memory is newer
        return dict(_mem_cursor)
    if events._use_pg():
        from . import store as ent_store
        from .store.repos import siem as siem_repo

        targets = _active_targets()
        try:
            st = ent_store.get("helper" if _is_root() else "service")
            read_ctx = st.read.helper() if _is_root() else st.read.task("siem", consistency="fresh")
            rows = []
            with read_ctx as tx:
                for target in targets:
                    rec = siem_repo.get_target(tx, target)
                    if rec is not None:
                        rows.append(rec)
        except Exception as exc:  # noqa: BLE001
            log.warning("SIEM cursor could not be read from database: %s", exc)
            if not strict:
                return _empty_cursor()
            _cursor_error = f"cursor unreadable: {exc}"[:200]
            raise CursorUnreadable(str(exc)) from exc
        if not rows:
            return _empty_cursor()
        # Use the most conservative (lowest) last_id across active targets so no target skips events.
        primary = min(rows, key=lambda r: r.last_id)
        anchored_at = max((r.anchored_at for r in rows if r.anchored_at is not None), default=None)
        anchor_event = max((int(r.anchor_event_id or 0) for r in rows), default=0)
        retry_at = max((r.retry_at for r in rows if r.retry_at is not None), default=None)
        return {
            "last": int(primary.last_id),
            "failures": max(int(r.failures) for r in rows),
            "gaps": max(int(r.gaps) for r in rows),
            "error": primary.last_error,
            "anchored": anchor_event,
            "anchored_at": anchored_at,
            "anchor_event": anchor_event,
            "retry_at": retry_at,
            "stuck": int(primary.stuck_id or 0),
            "stuck_n": int(primary.stuck_n),
        }
    el = events.store().read_note(CURSOR_NOTE)
    a = el.attrib if el is not None else {}
    return {"last": _int(a.get("last"), None), "failures": _int(a.get("failures")), "gaps": _int(a.get("gaps")),
            "error": a.get("error", ""), "anchored": _int(a.get("anchored")), "anchored_at": None,
            "anchor_event": _int(a.get("anchor-event")), "retry_at": None,
            "stuck": _int(a.get("stuck")), "stuck_n": _int(a.get("stuck-n"))}


def _save_cursor(st: dict) -> None:
    global _mem_cursor, _cursor_error
    if events._use_pg():
        from . import store as ent_store
        from .store.repos import siem as siem_repo

        targets = _active_targets()
        err_text = _strip_crlf(st.get("error") or "")[:300]
        anc_at = st.get("anchored_at")
        if isinstance(anc_at, str):
            anc_at = iso_time.parse_utc(anc_at)
        ret_at = st.get("retry_at")
        if isinstance(ret_at, str):
            ret_at = iso_time.parse_utc(ret_at)
        anc_ev = _int(st.get("anchor_event"), None)
        if anc_ev == 0:
            anc_ev = None
        stuck_id = _int(st.get("stuck"), None)
        if stuck_id == 0:
            stuck_id = None
        try:
            db = ent_store.get("service")
            with db.write.task("siem") as tx:
                for target in targets:
                    siem_repo.update_target(
                        tx,
                        target,
                        last_id=int(st.get("last") or 0),
                        failures=int(st.get("failures") or 0),
                        gaps=int(st.get("gaps") or 0),
                        anchored_at=anc_at,
                        anchor_event_id=anc_ev,
                        retry_at=ret_at,
                        stuck_id=stuck_id,
                        stuck_n=int(st.get("stuck_n") or 0),
                        last_error=err_text,
                    )
            _mem_cursor, _cursor_error = None, ""
        except Exception as e:  # noqa: BLE001 - F-078: keep cursor in memory and flag Checks row until DB returns
            if not _cursor_error:
                log.error("SIEM cursor cannot be saved to database (%s): the position is kept in memory until it can", e)
            _mem_cursor, _cursor_error = dict(st), str(e)[:200]
        return
    attrs = {"version": "1", "last": str(st["last"] or 0), "failures": str(st["failures"]), "gaps": str(st["gaps"]),
             "anchored": str(st["anchored"]), "anchor-event": str(st["anchor_event"]),
             "stuck": str(st.get("stuck") or 0), "stuck-n": str(st.get("stuck_n") or 0)}
    if st.get("error"):
        attrs["error"] = _strip_crlf(st["error"])[:300]
    try:
        events.store().write_note(CURSOR_NOTE, ET.Element("siem-cursor", attrs))
        _mem_cursor, _cursor_error = None, ""
    except (OSError, events.EventError) as e:
        if not _cursor_error:
            log.error("SIEM cursor %s cannot be saved (%s): the position is kept in memory until it can", CURSOR_NOTE, e)
        _mem_cursor, _cursor_error = dict(st), str(e)[:200]


def _get_config_secret(name: str) -> str:
    """Read an encrypted Enterprise config secret (via `store.write.task('directory')` on PG, Plan Review 2 change 3)."""
    if events._use_pg():
        from . import secrets_store
        from . import store as ent_store
        from .store.repos import secrets as secrets_repo

        st = ent_store.get("helper" if _is_root() else "service")
        if _is_root():
            with st.read.helper() as tx:
                enc = secrets_repo.get_config_secret(tx, name)
        else:
            with st.write.task("directory") as tx:
                enc = secrets_repo.get_config_secret(tx, name)
        if not enc:
            return ""
        return secrets_store.decrypt_secret(name, enc)
    return users.get_secret(name) or ""


def _strip_crlf(value: str) -> str:
    return str(value).replace("\r", "").replace("\n", "")


def _cef_escape_header(value: str) -> str:
    return _strip_crlf(value).replace("\\", "\\\\").replace("|", "\\|")


def _cef_escape_ext(value: str) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("=", "\\=")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _client_address(event: dict) -> str:
    """The client's address an event names (`ip`), or "" when it names none or it is no IP address."""
    raw = str((event.get("data") or {}).get("ip") or "").strip()
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return ""


def _format_payload(event: dict, fmt: str) -> str:
    if str(fmt or "json").lower() == "cef":
        kind = _cef_escape_header(str(event.get("kind") or "event"))
        ts = _cef_escape_ext(str(event.get("at") or event.get("ts") or ""))
        actor = event.get("actor") or {}
        subject = event.get("subject") or {}
        actor_name = _cef_escape_ext(str(actor.get("name") or actor.get("type") or ""))
        actor_type = _cef_escape_ext(str(actor.get("type") or ""))
        subj_id = _cef_escape_ext(str(subject.get("id") or ""))
        msg = _cef_escape_ext(json.dumps(event.get("data") or {}, separators=(",", ":"), default=str))
        src = _client_address(event)        # src is an address field: the client's, or left out
        return (f"CEF:0|ThompsonFab|Spoolwarden|1.0|{kind}|{kind}|5|rt={ts} suser={actor_name}"
                + (f" src={src}" if src else "")
                + f" cs1={subj_id} cs2={actor_type} cs2Label=actorType msg={msg}")
    return json.dumps(event, separators=(",", ":"), default=str)


def _format_syslog(event: dict, fmt: str) -> str:
    ts = _strip_crlf(str(event.get("at") or event.get("ts") or datetime.now(timezone.utc).isoformat())).replace(" ", "_")
    hostname = (_strip_crlf(socket.gethostname() or "localhost").split() or ["localhost"])[0]
    kind = _strip_crlf(str(event.get("kind") or "event")).replace(" ", "_")[:32] or "-"
    payload = _strip_crlf(_format_payload(event, fmt))
    return f"<134>1 {ts} {hostname} spoolwarden - {kind} - {payload}"


def _ssl_context() -> ssl.SSLContext:
    ca_bundle = _get_config_secret("ca_bundle")
    if ca_bundle:
        return ssl.create_default_context(cadata=ca_bundle)
    return ssl.create_default_context()


def _is_disallowed_syslog_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if egress.embedded_refused(ip):     # ::a.b.c.d, NAT64, 6to4, Teredo carrying a private or loopback address
        return True
    return (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or ip in _LINK_LOCAL_V4
        or ip in _LINK_LOCAL_V6
    )


def _validate_syslog_host(host: str, port: int) -> str | None:
    low = host.strip().lower()
    if not low or low == "localhost" or low.endswith(".localhost"):
        raise SiemError(f"Disallowed SIEM syslog host: {host!r}")
    try:
        ip = ipaddress.ip_address(low)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_disallowed_syslog_ip(ip):
            raise SiemError(f"Disallowed SIEM syslog IP address: {host!r}")
        return str(ip)
    if _via_proxy():            # the proxy resolves the name; every address spelling is still checked here
        try:
            return egress.name_for_proxy(low, _is_disallowed_syslog_ip)
        except ValueError as exc:
            raise SiemError(f"Disallowed SIEM syslog host: {exc}") from None
    try:
        egress.check_host(low, _is_disallowed_syslog_ip, strict_name=False)
    except ValueError as exc:
        raise SiemError(f"Disallowed SIEM syslog host: {exc}") from None
    try:
        infos = egress.getaddrinfo(low, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        if socket.create_connection is _ORIG_CREATE_CONNECTION:
            raise SiemError(f"SIEM syslog hostname resolution failed: {exc}") from exc
        return None
    pinned_ip: str | None = None
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if _is_disallowed_syslog_ip(resolved_ip):
            raise SiemError(f"SIEM syslog host resolves to a disallowed IP address: {host!r}")
        if pinned_ip is None:
            pinned_ip = str(resolved_ip)
    if pinned_ip is None and socket.create_connection is _ORIG_CREATE_CONNECTION:
        raise SiemError(f"SIEM syslog hostname resolution failed: no usable IP for {host!r}")
    return pinned_ip


def _send_syslog(event: dict, cfg: dict) -> None:
    host = str(cfg.get("syslog_host") or "").strip()
    if not host:
        return
    port = int(cfg.get("syslog_port") or 6514)
    pinned_ip = _validate_syslog_host(host, port)
    use_tls = bool(cfg.get("syslog_tls", True))
    fmt = str(cfg.get("format") or "json")
    msg = _format_syslog(event, fmt).encode("utf-8")
    # TLS: RFC 5425 octet counting ("<length> <message>"); plain TCP: RFC 6587 newline framing
    line = f"{len(msg)} ".encode("ascii") + msg if use_tls else msg + b"\n"

    target_host = pinned_ip if (pinned_ip and socket.create_connection is _ORIG_CREATE_CONNECTION) else host
    sock = egress.create_connection((target_host, port), _TIMEOUT_S, proxy=_ROUTE.proxy)   # the egress proxy, when set
    try:
        sock.settimeout(_TIMEOUT_S)
        if use_tls:
            ctx = _ssl_context()
            with ctx.wrap_socket(sock, server_hostname=host) as tls_sock:
                tls_sock.settimeout(_TIMEOUT_S)
                tls_sock.sendall(line)
        else:
            sock.sendall(line)
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _is_disallowed_webhook_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    allow_private_ip: bool = False,
) -> bool:
    if egress.embedded_refused(ip):     # ::a.b.c.d, NAT64, 6to4, Teredo carrying a private or loopback address
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or ip in _LINK_LOCAL_V4
        or ip in _LINK_LOCAL_V6
        or (
            not allow_private_ip
            and (ip.is_private or not ip.is_global or ip in _CGNAT_V4)
        )
    )


def _validate_webhook_url(url: str, *, allow_private_ip: bool = False) -> str | None:
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise SiemError(f"Disallowed or invalid SIEM webhook URL (https:// required): {url!r}")
    host = (parsed.hostname or "").strip().lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise SiemError(f"Disallowed SIEM webhook host: {url!r}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_disallowed_webhook_ip(ip, allow_private_ip=allow_private_ip):
            raise SiemError(f"Disallowed SIEM webhook IP address: {url!r}")
        return str(ip)
    if _via_proxy():            # the proxy resolves the name; every address spelling is still checked here
        try:
            return egress.name_for_proxy(
                host, lambda a: _is_disallowed_webhook_ip(a, allow_private_ip=allow_private_ip))
        except ValueError as exc:
            raise SiemError(f"Disallowed SIEM webhook host: {exc}") from None
    if urllib.request.urlopen is _ORIG_URLOPEN:
        try:
            egress.check_host(host, lambda a: _is_disallowed_webhook_ip(a, allow_private_ip=allow_private_ip),
                              strict_name=False)
        except ValueError as exc:
            raise SiemError(f"Disallowed SIEM webhook host: {exc}") from None
        try:
            infos = egress.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise SiemError(f"SIEM webhook hostname resolution failed: {exc}") from exc
        pinned_ip: str | None = None
        for info in infos:
            addr = info[4][0].split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(addr)
            except ValueError:
                continue
            if _is_disallowed_webhook_ip(resolved_ip, allow_private_ip=allow_private_ip):
                raise SiemError(f"SIEM webhook host resolves to a disallowed IP address: {url!r}")
            if pinned_ip is None:
                pinned_ip = str(resolved_ip)
        if pinned_ip is None:
            raise SiemError(f"SIEM webhook hostname resolution failed: no usable IP for {url!r}")
        return pinned_ip
    return None


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, *, pinned_ip: str, **kwargs):
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):
        sock = egress.create_connection(        # through network.egress_proxy when one is set
            (self._pinned_ip or self.host, self.port),
            self.timeout,
            self.source_address,
            proxy=_ROUTE.proxy,
        )
        if self._tunnel_host:
            server_hostname = self._tunnel_host
            self.sock = sock
            self._tunnel()
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, *, context: ssl.SSLContext, pinned_ip: str):
        super().__init__(context=context)
        self._pinned_ip = pinned_ip

    def https_open(self, req):
        return self.do_open(
            lambda h, **kw: _PinnedHTTPSConnection(h, pinned_ip=self._pinned_ip, **kw),
            req,
            context=self._context,
        )


def _build_https_opener(ctx: ssl.SSLContext, *, pinned_ip: str | None = None) -> urllib.request.OpenerDirector:
    """Build an HTTPS-only OpenerDirector without FileHandler, FTPHandler, or redirect handlers."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.UnknownHandler())
    # always the pinned handler: without a pinned address it connects by name, filtered in egress (E15)
    opener.add_handler(_PinnedHTTPSHandler(context=ctx, pinned_ip=pinned_ip))
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    return opener


def _send_webhook(event: dict, cfg: dict) -> None:
    url = str(cfg.get("webhook_url") or "").strip()
    if not url:
        return
    allow_private_ip = bool(cfg.get("allow_private_ip", False))
    pinned_ip = _validate_webhook_url(url, allow_private_ip=allow_private_ip)
    body = json.dumps(event, separators=(",", ":"), default=str).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    secret = _get_config_secret("siem_webhook_secret")
    if secret:
        sig = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers["X-Spoolwarden-Signature"] = f"sha256={sig}"

    ctx = _ssl_context()
    opener = _build_https_opener(ctx, pinned_ip=pinned_ip) if urllib.request.urlopen is _ORIG_URLOPEN else None
    last_exc: Exception | None = None
    for attempt in range(_WEBHOOK_RETRIES + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            resp_ctx = (
                opener.open(req, timeout=_TIMEOUT_S)
                if opener is not None
                else urllib.request.urlopen(req, timeout=_TIMEOUT_S, context=ctx)
            )
            with resp_ctx as resp:
                try:
                    resp.read(64 * 1024)
                except TypeError:
                    resp.read()
            return
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_exc = exc
            if attempt < _WEBHOOK_RETRIES:
                time.sleep(0.1 * (attempt + 1))
    if last_exc is not None:
        raise last_exc


def _deliver_event(event: dict, cfg: dict) -> None:
    """Send one event to every configured target; raises SiemError when one failed (the event stays behind the cursor
    and is sent again: a target that took it may get it twice)."""
    errors: list[str] = []
    if cfg.get("syslog_host"):
        try:
            _send_syslog(event, cfg)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"syslog: {exc}")
    if cfg.get("webhook_url"):
        try:
            _send_webhook(event, cfg)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"webhook: {exc}")
    if errors:
        raise SiemError("; ".join(errors))


def _forwarding_cfg() -> dict | None:
    """The SIEM settings when forwarding is on and a target is set, else None."""
    pol = policy.load_policy()
    if not (pol.get("toggles") or {}).get("siem_forwarding", False):
        return None
    cfg = dict(pol.get("siem") or {})
    return cfg if (cfg.get("syslog_host") or cfg.get("webhook_url")) else None


def _report_gap(st: dict, first: int, last: int, reason: str, *, count: int | None = None, dropped: bool = True,
                kind: str | None = None) -> None:
    """A `siem.gap` event: `count` events from `first` to `last` (the whole range when not given). `dropped`: the SIEM
    never gets them (counted in `dropped_count`); a lost cursor's range is sent again instead."""
    count = last - first + 1 if count is None else count
    if count <= 0:
        return
    if dropped:
        st["gaps"] += count
    log.warning("SIEM: %d events (%d to %d) %s (%s)", count, first, last,
                "were not forwarded" if dropped else "are sent again", reason)
    data = {"count": count, "first": first, "last": last, "reason": reason}
    if kind:
        data["kind"] = kind
    event_sink.emit_stored("siem.gap", {"type": "hub", "id": "siem"}, data, actor=event_sink.HUB)


def _probe_event() -> dict:
    """What the forwarder sends to learn whether the target works at all after it refused an event (never stored)."""
    return {"kind": "siem.probe", "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "actor": {"type": "hub"}, "subject": {"type": "hub", "id": "siem"},
            "data": {"note": "delivery check after a refused event"}}


def _refused(ev: dict, cfg: dict) -> str:
    """After `ev` failed once: "down" when the target does not take a probe either (an outage: retry later), "taken"
    when `ev` goes through on a try again, "poison" when the target takes the probe but refuses `ev`
    `_QUARANTINE_AFTER` times in all. Each event is judged on its own, so poison events in a row never block."""
    try:
        _deliver_event(_probe_event(), cfg)
    except Exception:  # noqa: BLE001
        return "down"
    for _ in range(_QUARANTINE_AFTER - 1):
        try:
            _deliver_event(ev, cfg)
            return "taken"
        except Exception:  # noqa: BLE001
            continue
    return "poison"


def _pump(upto: int | None = None) -> bool:
    """Send every stored event after the cursor, oldest first, moving the cursor as each is taken. Stops at the first
    failure (the pause before the next try grows). True when the cursor reached `upto` (else: the newest event).

    Never fails open (F-078, F-073): a cursor that is missing, unreadable or from another store starts again at the
    oldest event kept (sending twice is safe, skipping is not) and says so with a `siem.gap`; a backlog longer than
    `_BACKLOG_MAX` skips only non-security events (reported as a gap), never a security one; an event the target refuses
    `_QUARANTINE_AFTER` times while it takes a probe is set aside, named by id in a `siem.gap`, and the rest goes on
    (any number of them in a row). A cursor that cannot be saved is kept in memory (`_load_cursor`), so the lost
    position is reported once and nothing is sent again in a loop; the Checks row fails until it can be saved."""
    global _retry_at, _since_hint
    with _PUMP_LOCK:
        cfg = _forwarding_cfg()
        if cfg is None:
            return False
        store = events.store()
        try:
            st = _load_cursor()
        except CursorUnreadable:             # not "no cursor": send nothing and report no gap; try again later
            _retry_at = time.monotonic() + _POLL_S
            return False
        top = store.last_id()
        _since_hint = None
        if st["last"] is None or st["last"] > top:   # no cursor (removed, damaged) or another store's: the last safe
            first = max(store.oldest() or 1, 1)       # position is the start of what the store keeps, never the top
            st["last"] = first - 1
            _report_gap(st, first, top, "cursor_lost", dropped=False)
        oldest = store.oldest()
        if oldest and st["last"] < oldest - 1:
            first = st["last"] + 1
            st["last"] = oldest - 1
            _report_gap(st, first, oldest - 1, "pruned")
        skip_to = top - _BACKLOG_MAX if top - st["last"] > _BACKLOG_MAX else 0
        skipped: list[int] | None = None             # [first, last, count] of the non-security events skipped

        def report_skipped():
            nonlocal skipped
            if skipped:
                _report_gap(st, skipped[0], skipped[1], "backlog", count=skipped[2])
            skipped = None

        while True:
            batch = store.read(since=st["last"], limit=_BATCH, audit=audit_read.token("siem-forwarder"))["events"]
            if not batch:
                break
            for ev in batch:
                if ev["id"] <= skip_to and not event_kinds.is_security(ev.get("kind", "")):
                    skipped = [skipped[0] if skipped else ev["id"], ev["id"], (skipped[2] if skipped else 0) + 1]
                    st["last"] = ev["id"]
                    continue
                report_skipped()
                try:
                    _deliver_event(ev, cfg)
                except Exception as exc:  # noqa: BLE001
                    verdict = _refused(ev, cfg)
                    if verdict == "poison":         # the target works but refuses this one event: set it aside
                        log.error("SIEM: event %s was refused %d times while the target works; set aside",
                                  ev["id"], _QUARANTINE_AFTER)
                        _report_gap(st, ev["id"], ev["id"], "quarantined", kind=str(ev.get("kind") or ""))
                        st["last"], st["failures"], st["error"] = ev["id"], 0, ""
                        continue
                    if verdict == "down":
                        st["failures"] += 1
                        st["error"] = str(exc)
                        pause_s = min(_RETRY_MAX_S, _RETRY_BASE_S * (2 ** min(st["failures"] - 1, 16)))
                        _retry_at = time.monotonic() + pause_s
                        st["retry_at"] = datetime.now(timezone.utc) + timedelta(seconds=pause_s)
                        _save_cursor(st)
                        log.warning("SIEM delivery of event %s failed (attempt %d), kept for a retry: %s",
                                    ev.get("id"), st["failures"], exc)
                        return False
                st["last"] = ev["id"]
                if st["failures"]:
                    log.warning("SIEM delivery works again after %d failed attempts", st["failures"])
                st["failures"], st["error"], st["stuck"], st["stuck_n"], st["retry_at"] = 0, "", 0, 0, None
            if skipped is None:                     # a skip still running is saved with its gap report
                _save_cursor(st)
        report_skipped()
        _retry_at = 0.0
        st["retry_at"] = None
        _save_cursor(st)
        return st["last"] >= (upto if upto is not None else top)


def _maybe_anchor() -> None:
    """Send the hash chain's head to the SIEM (a `siem.anchor` event) once per `HEARTBEAT_S`, whether it moved or
    not: the anchor is also the heartbeat, so a quiet Hub and one whose forwarding stopped look different (F-079)."""
    global _last_anchor
    now = time.monotonic()
    if _last_anchor and now - _last_anchor < HEARTBEAT_S:
        return
    if _forwarding_cfg() is None:
        return
    _last_anchor = now
    head = events.store().chain_head()
    ev = event_sink.emit_stored("siem.anchor", {"type": "hub", "id": "siem"},
                                {"head_id": head["id"], "head_hash": head["hash"]}, actor=event_sink.HUB)
    with _PUMP_LOCK:
        try:
            st = _load_cursor()
        except CursorUnreadable:             # the anchor event is sent; its place in the cursor waits for a read
            return
        st["anchored"] = head["id"]
        st["anchored_at"] = datetime.now(timezone.utc)
        st["anchor_event"] = (ev or {}).get("id", 0)
        _save_cursor(st)


def _worker_loop() -> None:
    while not _STOP.is_set():
        delay = _retry_at - time.monotonic()
        if delay > 0:                               # after a failure: wait out the pause, then try again
            _STOP.wait(min(delay, _POLL_S))
            continue
        _WAKE.clear()
        try:
            _pump()
            _maybe_anchor()
        except Exception:  # noqa: BLE001
            log.exception("Unexpected SIEM worker error")
        _WAKE.wait(_POLL_S)


def _ensure_worker() -> None:
    global _WORKER
    if _WORKER is not None and _WORKER.is_alive():
        return
    with _WORKER_LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _STOP.clear()
            _WORKER = threading.Thread(
                target=_worker_loop,
                name="spoolwarden-siem",
                daemon=True,
            )
            _WORKER.start()


def _is_root() -> bool:
    return getattr(os, "geteuid", lambda: -1)() == 0


def start() -> None:
    """Start the Hub's forwarder (the enterprise scheduler starts it with the Hub); it sends nothing while forwarding
    is off."""
    if not demo.is_on() and not _is_root():
        _ensure_worker()
        _WAKE.set()


def stop(timeout: float = 5.0) -> None:
    global _WORKER
    with _WORKER_LOCK:
        _STOP.set()
        _WAKE.set()
        worker, _WORKER = _WORKER, None
    if worker is not None and worker.is_alive():
        worker.join(timeout=timeout)


def enqueue(event_dict: dict | None = None) -> None:
    """A new event is in the store: wake the forwarder; never raises. The event itself is read back from the store,
    so nothing is lost when the target is down or the Hub restarts. A root process (the command line, the setup
    helper) only writes the store: the Hub sends what it wrote."""
    global _since_hint
    try:
        if demo.is_on() or _is_root():
            return
        if _forwarding_cfg() is None:
            return
        eid = _int((event_dict or {}).get("id"), None)
        if eid:
            _since_hint = eid if _since_hint is None else min(_since_hint, eid)
        _ensure_worker()
        _WAKE.set()
    except Exception:  # noqa: BLE001 - SIEM forwarding must never break event emission
        pass


def mark_start() -> None:
    """Forwarding is being switched on: when it never ran, it starts with the events written from now on (not the
    whole history). A cursor already kept stays: events written while forwarding was off are sent too."""
    try:
        with _PUMP_LOCK:
            st = _load_cursor()
            if st["last"] is None:
                st["last"] = events.store().last_id()
                _save_cursor(st)
    except Exception:  # noqa: BLE001
        log.warning("SIEM cursor could not be set", exc_info=True)


def flush(upto: int | None = None, timeout: float = FLUSH_TIMEOUT_S) -> bool:
    """Send what the store holds up to event `upto` now, in this thread, to the targets set now (called before a
    change that turns forwarding off or moves it to another target, so the current target hears of it). True when it
    was delivered; never raises."""
    deadline = time.monotonic() + max(float(timeout), 0.0)
    try:
        while True:
            if _pump(upto):
                return True
            if _forwarding_cfg() is None or time.monotonic() >= deadline:
                return False
            time.sleep(min(0.5, max(deadline - time.monotonic(), 0.0)))
    except Exception:  # noqa: BLE001
        log.warning("SIEM flush failed", exc_info=True)
        return False


POLICY_SECTIONS = ("toggles", "sessions", "password", "ldap", "saml", "oidc", "siem", "acme", "network", "devices",
                   "step_up", "sso", "service_accounts")


class SectionError(ValueError):
    """A section of a policy change is not an object (`section` names it: "policy" for the whole)."""

    def __init__(self, section: str):
        super().__init__(f"{section} must be an object")
        self.section = section


def policy_updates(req: dict) -> dict[str, dict]:
    """The sections a policy-change request sets (the helper's `enterprise_policy_set` and the page that sends it use
    this one merge): `policy.<section>` first, the request's own `<section>` over it."""
    updates: dict[str, dict] = {}
    pol_arg = req.get("policy")
    if pol_arg is not None:
        if not isinstance(pol_arg, dict):
            raise SectionError("policy")
        for key in POLICY_SECTIONS:
            if key in pol_arg and pol_arg[key] is not None:
                if not isinstance(pol_arg[key], dict):
                    raise SectionError(key)
                updates[key] = dict(pol_arg[key])
    for key in POLICY_SECTIONS:
        if key in req and req[key] is not None:
            if not isinstance(req[key], dict):
                raise SectionError(key)
            updates[key] = {**updates.get(key, {}), **req[key]}
    return updates


def merged_policy(cur: dict, updates: dict[str, dict]) -> dict:
    """`cur` with `updates` laid over it, section by section (not yet normalized)."""
    new_pol = {key: dict(cur.get(key, {})) for key in POLICY_SECTIONS}
    for key, val in updates.items():
        new_pol[key].update(val)
    return new_pol


def effective_policy(cur: dict, req: dict) -> dict:
    """The policy a change request leads to, normalized as `save_policy` stores it (so "off", "0" and False are one)."""
    return policy._normalize_policy(merged_policy(cur, policy_updates(req)))


def audit_state(cfg: dict | None = None) -> dict:
    """What decides whether events reach the SIEM: the module, the two switches and the target (for `notice_*`). With
    the module off the store is not opened (nothing in the base install reaches it): the policy is then `{}`, which
    forwards nothing."""
    from .. import config, modules
    try:
        module_on = "enterprise" in modules.enabled(cfg if cfg is not None else config.load())
    except Exception:  # noqa: BLE001
        module_on = False
    if not module_on:
        return {"module": False, "policy": {}}
    pol = policy.load_policy()
    return {"module": module_on, "policy": pol}


def _forwards(state: dict) -> bool:
    pol = state["policy"]
    t = pol.get("siem") or {}
    return bool(state["module"] and (pol.get("toggles") or {}).get("siem_forwarding") and
                (t.get("syslog_host") or t.get("webhook_url")))


def notice(setting: str, state: str, changes: str | None, *, subject_id: str = "enterprise",
           to: dict | None = None, via: tuple[str, int] | None | bool = True,
           timeout: float = FLUSH_TIMEOUT_S) -> dict | None:
    """Record a security event for a change that stops or moves forwarding, and send it now, before the change: to
    the target set now (`flush`), or to `to` (a SIEM configuration saved before, for a change already made, as a
    restore) over the egress route `via` (the proxy of that configuration; True: the saved policy's). Returns the
    event; never raises. A process that cannot reach the network (the root setup helper) only records it."""
    try:
        ev = event_sink.emit_stored("enterprise.policy_changed", {"type": "hub", "id": subject_id},
                                    {"setting": setting, "state": state, "changes": changes or None})
        if ev is None:
            return None
        if to is not None:
            _ROUTE.proxy = via
            try:
                _deliver_event(ev, to)
            except Exception as exc:  # noqa: BLE001
                log.warning("the SIEM did not take the notice of event %s: %s", ev.get("id"), exc)
            finally:
                _ROUTE.proxy = True
        elif not flush(ev["id"], timeout=timeout):
            log.warning("the SIEM did not take the notice of this change (event %s); it is kept in the event store",
                        ev.get("id"))
        return ev
    except Exception:  # noqa: BLE001
        log.warning("SIEM notice failed", exc_info=True)
        return None


def notice_module_change(old_cfg: dict | None, new_cfg: dict) -> dict | None:
    """Before a configuration that switches the Enterprise module off is saved while forwarding is on: the notice
    goes to the SIEM first (after the change nothing forwards). config.save calls it, so every path is covered."""
    from .. import modules
    try:
        if "enterprise" in modules.enabled(new_cfg):
            return None
        before = audit_state(old_cfg)
        if not _forwards(before):
            return None
    except Exception:  # noqa: BLE001
        return None
    return notice("enterprise_module", "disabling", "modules.enterprise: true -> false",
                  timeout=3.0 if _is_root() else FLUSH_TIMEOUT_S)    # the root helper has no network: do not wait long


def notice_restore(before: dict) -> dict | None:
    """After a restore put another state in place (before its services start): when it stops forwarding, turns the
    module off or moves delivery (any field of DELIVERY_POLICY_FIELDS: the target, the egress proxy, ...), a security
    event records that the restore changed it and goes to the target that was set before the restore, over the route
    set before it (`before` is `audit_state()` taken before)."""
    try:
        after = audit_state()
        if not _forwards(before):
            return None
        stopped = not _forwards(after)
        moved = delivery_changes(before["policy"], after["policy"])
        if not stopped and not moved:
            return None
        if before["module"] and not after["module"]:
            changes = "modules.enterprise: true -> false"      # the policy is not read with the module off
        else:
            sections = {n.split(".", 1)[0] for n in (*DELIVERY_POLICY_FIELDS, *AUDIT_SWITCH_FIELDS)}
            changes = policy_changes({k: before["policy"].get(k) for k in sorted(sections)},
                                     {k: after["policy"].get(k) for k in sorted(sections)})
        return notice("restore", "disabling" if stopped else "retargeting", changes,
                      to=dict(before["policy"].get("siem") or {}), via=egress.proxy_from_policy(before["policy"]))
    except Exception:  # noqa: BLE001
        log.warning("SIEM restore notice failed", exc_info=True)
        return None


def status() -> dict:
    """What the status views show: events waiting, events never delivered, consecutive failures, the last error, and
    warnings about the settings (syslog without TLS)."""
    pol = policy.load_policy()
    on = bool((pol.get("toggles") or {}).get("siem_forwarding", False))
    cfg = pol.get("siem") or {}
    st = _load_cursor(strict=False)
    top = events.store().last_id()
    waiting = max(top - st["last"], 0) if (on and st["last"] is not None) else 0
    warnings = []
    if on and cfg.get("syslog_host") and not cfg.get("syslog_tls", True):
        warnings.append("syslog_without_tls")
    return {"forwarding": on, "waiting": waiting, "not_delivered": st["gaps"], "failures": st["failures"],
            "failing": on and st["failures"] >= _ALERT_AFTER, "last_error": st["error"] if on else "",
            "cursor_error": _cursor_error if on else "",
            "warnings": warnings}


# policy fields whose values never go into an event (exact names); a changed one is named, its values not
SECRET_FIELDS = frozenset({"ldap.bind_pw", "ldap.bind_password", "oidc.client_secret", "siem.webhook_secret",
                           "scim.token"})
# certificate fields: their change shows as certificate fingerprints
CERT_FIELDS = frozenset({"saml.idp_cert_pem", "saml.idp_certs_pem"})
URL_FIELDS = frozenset({"siem.webhook_url"})            # shown without user info, query and fragment


def _cert_fingerprints(v) -> str:
    """`sha256:<first 16 hex>` of each PEM certificate in `v` (a text or a list of texts), or "none"."""
    import base64
    import re
    texts = v if isinstance(v, list) else [v]
    out = []
    for t in texts:
        for body in re.findall(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", str(t or ""), re.S):
            try:
                der = base64.b64decode("".join(body.split()), validate=False)
            except ValueError:
                der = body.encode("utf-8")
            out.append("sha256:" + hashlib.sha256(der).hexdigest()[:16])
    return ",".join(out) or "none"


def _safe_url(v) -> str:
    """scheme://host:port of an address, nothing else (collectors carry tokens in the path and query); never raises."""
    if not v:
        return '""'
    try:
        u = urllib.parse.urlsplit(str(v))
        host = u.hostname or ""
        try:
            port = f":{u.port}" if u.port else ""
        except ValueError:
            port = ":(invalid port)"
        return f"{u.scheme}://{host}{port}" if u.scheme else "(not an address)"
    except ValueError:
        return "(not an address)"


# What decides where and how events are delivered (`section.field`): a change to any of these while forwarding is on
# is announced to the current target before it takes effect (F-065: the egress proxy carries every SIEM connection).
# Every policy field is classified here (test_enterprise_c2_d_audit walks policy.DEFAULTS and fails on one that is
# not): a delivery field, an audit switch (announced when it is turned off), or no part of delivery. A whole section
# of NON_DELIVERY_SECTIONS never touches delivery; in the other sections each field is named.
DELIVERY_POLICY_FIELDS = ("siem.syslog_host", "siem.syslog_port", "siem.syslog_tls", "siem.webhook_url", "siem.format",
                          "siem.allow_private_ip", "siem.retention_days", "network.egress_proxy")
AUDIT_SWITCH_FIELDS = ("toggles.siem_forwarding", "toggles.activity_audit")
NON_DELIVERY_SECTIONS = ("sessions", "password", "ldap", "saml", "oidc", "acme", "devices", "step_up", "sso",
                         "service_accounts")
NON_DELIVERY_POLICY_FIELDS = (
    "toggles.multiuser_login", "toggles.setup_code_fallback", "toggles.rbac", "toggles.local_accounts",
    "toggles.ldap_sso", "toggles.saml_sso", "toggles.cert_management", "toggles.allow_legacy_device_tokens",
    "toggles.mfa_enabled", "toggles.mfa_require_admins", "toggles.mfa_require_all_local", "toggles.oidc_sso",
    "toggles.scim_enabled", "toggles.acme_enabled", "toggles.mtls_enabled", "toggles.admins_local_only",
    "network.trusted_proxies", "network.admin_allowlist")
DELIVERY_SECRETS = ("siem_webhook_secret", "ca_bundle")


def delivery_changes(before: dict, after: dict) -> list[str]:
    """The DELIVERY_POLICY_FIELDS whose value differs between two policies (normalized as stored)."""
    out = []
    for name in DELIVERY_POLICY_FIELDS:
        section, field = name.split(".", 1)
        if (before.get(section) or {}).get(field) != (after.get(section) or {}).get(field):
            out.append(name)
    return out


def notice_delivery_change(before: dict, after: dict) -> dict | None:
    """Before a policy change that moves delivery (delivery_changes) is saved while forwarding is on: the change is
    recorded and sent now, over the route and to the target set now. Every writer of those fields calls it (the setup
    page's policy change, `enterprise egress`). Returns the event, None when nothing is announced; never raises."""
    try:
        if not delivery_changes(before, after) or not _forwards({"module": True, "policy": before}):
            return None
        if not audit_state()["module"]:
            return None
    except Exception:  # noqa: BLE001
        return None
    return notice("siem_target", "retargeting", policy_changes(before, after), subject_id="siem")


def check_target(siem_cfg: dict) -> None:
    """Refuse (ValueError) a SIEM target that can never be sent to, before it is saved: a webhook address that is not
    https://host[:port], a port out of range, a host with spaces."""
    url = str((siem_cfg or {}).get("webhook_url") or "").strip()
    if url:
        try:
            u = urllib.parse.urlsplit(url)
            port = u.port
        except ValueError:
            raise ValueError(f"the SIEM webhook address is not valid: {_safe_url(url)}") from None
        if u.scheme.lower() != "https" or not u.hostname:
            raise ValueError(f"the SIEM webhook address must be https://host[:port]/...: {_safe_url(url)}")
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("the SIEM webhook port must be 1 to 65535")
    host = str((siem_cfg or {}).get("syslog_host") or "").strip()
    if host and (any(c.isspace() for c in host) or "/" in host):
        raise ValueError("the SIEM syslog host must be a host name or an address")
    try:
        sport = int((siem_cfg or {}).get("syslog_port") or 6514)
    except (TypeError, ValueError):
        raise ValueError("the SIEM syslog port must be a number") from None
    if not 1 <= sport <= 65535:
        raise ValueError("the SIEM syslog port must be 1 to 65535")


def notice_secret_change(name: str) -> dict | None:
    """Before a stored secret of DELIVERY_SECRETS changes while forwarding is on (the webhook signing secret, the CA
    bundle the TLS check trusts): the current target hears of it first, the value never."""
    if name not in DELIVERY_SECRETS:
        return None
    try:
        if not _forwards(audit_state()):
            return None
    except Exception:  # noqa: BLE001
        return None
    return notice(name, "changing", f"secret {name}: changed (value not shown)", subject_id="siem")


def policy_changes(before: dict | None, after: dict | None, *, limit: int = 1500) -> str:
    """The changed policy fields as `section.field: old -> new` lines joined by "; " (what `enterprise.policy_changed`
    carries in `changes`). A field of SECRET_FIELDS is named without its values; certificates show as fingerprints;
    the webhook address without user info or query."""
    before, after = before or {}, after or {}
    parts: list[str] = []
    for section in sorted(set(before) | set(after)):
        b, a = before.get(section), after.get(section)
        if not isinstance(b, dict) and not isinstance(a, dict):
            if b != a:
                parts.append(f"{section}: {_short(b)} -> {_short(a)}")
            continue
        b, a = b if isinstance(b, dict) else {}, a if isinstance(a, dict) else {}
        for field in sorted(set(b) | set(a)):
            try:
                same = b.get(field) == a.get(field)
            except Exception:  # noqa: BLE001
                same = False
            if same:
                continue
            name = f"{section}.{field}"
            try:
                parts.append(_one_change(name, b.get(field), a.get(field)))
            except Exception:  # noqa: BLE001 - the event is never lost to how a value is shown
                parts.append(f"{name}: (changed)")
    text = "; ".join(parts)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _one_change(name: str, old, new) -> str:
    if name in SECRET_FIELDS:
        return f"{name}: (redacted) -> (redacted)"
    if name in CERT_FIELDS:
        return f"{name}: {_cert_fingerprints(old)} -> {_cert_fingerprints(new)}"
    if name in URL_FIELDS:
        return f"{name}: {_safe_url(old)} -> {_safe_url(new)}"
    return f"{name}: {_short(old)} -> {_short(new)}"


def _short(v) -> str:
    text = json.dumps(v, separators=(",", ":"), default=str, sort_keys=True) if not isinstance(v, str) else v
    text = _strip_crlf(text)
    return text if len(text) <= 120 else text[:117] + "..."


def test_siem(cfg: dict | None = None) -> dict:
    """Synchronously send a test event to configured SIEM targets; raises `SiemError` on failure."""
    if cfg is not None and isinstance(cfg, dict) and isinstance(cfg.get("siem"), dict):
        siem_cfg = cfg["siem"]
    elif cfg is not None:
        siem_cfg = cfg
    else:
        siem_cfg = policy.load_policy().get("siem", {})

    host = str(siem_cfg.get("syslog_host") or "").strip()
    webhook = str(siem_cfg.get("webhook_url") or "").strip()
    if not host and not webhook:
        raise SiemError("No SIEM target configured (syslog_host or webhook_url required)")
    if webhook:
        _validate_webhook_url(webhook, allow_private_ip=bool(siem_cfg.get("allow_private_ip", False)))

    test_event = {
        "kind": "siem.test",
        "ts": datetime.now(timezone.utc).isoformat(),
        "actor": {"type": "system", "name": "spoolwarden"},
        "subject": {"type": "siem", "id": "test"},
        "data": {"message": "Spoolwarden SIEM connectivity test"},
    }
    targets: list[str] = []
    if host:
        try:
            _send_syslog(test_event, siem_cfg)
        except Exception as exc:
            raise SiemError(f"Syslog delivery failed: {exc}") from exc
        targets.append("syslog")
    if webhook:
        try:
            _send_webhook(test_event, siem_cfg)
        except Exception as exc:
            raise SiemError(f"Webhook delivery failed: {exc}") from exc
        targets.append("webhook")
    return {"ok": True, "targets": targets}


def _csv_safe(value) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else text


EXPORT_COLUMNS = ("id", "at", "kind", "actor_name", "subject_name", "details")
OUTSIDE_CHAIN = "outside-chain"     # prev_hash of an exported event written before chaining covered its kind (E10)
CHAIN_COLUMNS = ("prev_hash", "entry_hash", "payload")


def export_cells(ev: dict) -> dict:
    """The shown columns of one exported event, every one built from fields the hash covers (so `verify_chain` can
    build them again from `payload` and compare), as CSV-safe text."""
    from .. import alerts_api
    actor, subject = ev.get("actor") or {}, ev.get("subject") or {}
    title, text = alerts_api.words(ev)
    return {"id": _csv_safe(ev.get("id", "")), "at": _csv_safe(ev.get("at", "")), "kind": _csv_safe(ev.get("kind", "")),
            "actor_name": _csv_safe(actor.get("name") or actor.get("id") or actor.get("type") or ""),
            "subject_name": _csv_safe(subject.get("name") or subject.get("id") or ""),
            "details": _csv_safe(text or title)}


def _f_v2(text: str | None) -> str:
    """Byte-length-prefixed field encoding matching PostgreSQL `audit._f`."""
    s = "" if text is None else str(text)
    return f"{len(s.encode('utf-8'))}:{s}"


def _at_v2(at_val) -> str:
    if isinstance(at_val, datetime):
        dt = at_val.astimezone(timezone.utc) if at_val.tzinfo else at_val.replace(tzinfo=timezone.utc)
    else:
        dt = iso_time.parse_utc(str(at_val or ""))
        if dt is None:
            raise ValueError(f"invalid event timestamp: {at_val!r}")
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def payload_v2(ev: dict) -> bytes:
    """Byte-exact Python mirror of PostgreSQL `audit.payload_v2`."""
    sub = ev.get("subject") or {}
    act = ev.get("actor") or {}
    cond = ev.get("condition")
    cond_key = cond.get("key") if isinstance(cond, dict) else None
    cond_state = cond.get("state") if isinstance(cond, dict) else None
    undo_of = ev.get("undo_of")
    undo_txt = None if undo_of is None else str(int(undo_of))
    data = ev.get("data") or {}
    items = sorted(((str(k), "" if v is None else str(v)) for k, v in data.items()), key=lambda kv: kv[0])
    parts = [
        "sw-event-v2|",
        _f_v2(str(int(ev["id"]))),
        _f_v2(_at_v2(ev["at"])),
        _f_v2(str(ev["kind"])),
        _f_v2(str(ev["severity"])),
        _f_v2(str(sub.get("type") or "")),
        _f_v2(str(sub.get("id") or "")),
        _f_v2(str(sub.get("name") or "")),
        _f_v2(str(act.get("type") or "")),
        _f_v2(str(act.get("id") or "")),
        _f_v2(str(act.get("name") or "")),
        _f_v2(cond_key),
        _f_v2(cond_state),
        _f_v2(undo_txt),
        _f_v2(str(len(items))),
    ]
    for k, v in items:
        parts.append(_f_v2(k))
        parts.append(_f_v2(v))
    return "".join(parts).encode("utf-8")


def chain_hash_v2(prev_hash: str | bytes, payload: bytes) -> str:
    """Compute PostgreSQL `sha256(prev_hash_bytes || payload_v2)` as 64 lowercase hex characters."""
    prev_bytes = bytes.fromhex(prev_hash) if isinstance(prev_hash, str) else bytes(prev_hash)
    if len(prev_bytes) != 32:
        raise ValueError("prev_hash must be 32 bytes (64 hex chars)")
    return hashlib.sha256(prev_bytes + payload).hexdigest()


def _parse_payload_v2_body(raw: bytes | str) -> dict | None:
    """Decode `sw-event-v2|...` bytes back into an event body dict, or None if malformed."""
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    if not text.startswith("sw-event-v2|"):
        return None
    buf = text[len("sw-event-v2|"):].encode("utf-8")
    pos = 0

    def take() -> str | None:
        nonlocal pos
        colon = buf.find(b":", pos)
        if colon < 0:
            return None
        try:
            n = int(buf[pos:colon].decode("ascii"))
        except ValueError:
            return None
        start = colon + 1
        end = start + n
        if n < 0 or end > len(buf):
            return None
        pos = end
        return buf[start:end].decode("utf-8")

    fields = [take() for _ in range(14)]
    if any(f is None for f in fields):
        return None
    (eid_s, at_s, kind, sev, stype, sid, sname, atype, aid, aname, ckey, cstate, undo_s, count_s) = fields
    try:
        eid = int(eid_s)
        count = int(count_s)
    except ValueError:
        return None
    data: dict[str, str] = {}
    for _ in range(count):
        k, v = take(), take()
        if k is None or v is None:
            return None
        data[k] = v
    if pos != len(buf):
        return None
    # Normalize whole-second microsecond timestamps for export_cells parity
    at_norm = at_s[:-8] + "Z" if at_s.endswith(".000000Z") else at_s
    body: dict = {
        "id": eid,
        "at": at_norm,
        "kind": kind,
        "severity": sev,
        "subject": {"type": stype, "id": sid, "name": sname},
        "actor": {"type": atype, "id": aid, "name": aname},
        "data": data,
        "condition": {"key": ckey, "state": cstate} if ckey else None,
    }
    if undo_s:
        try:
            body["undo_of"] = int(undo_s)
        except ValueError:
            return None
    return body


def _verify_one_row(r: dict) -> tuple[bool, dict | None]:
    """Verify one chained row (v1 JSON or v2 PG/export); returns `(ok, parsed_event_body)`."""
    entry_hash = r.get("entry_hash")
    prev_hash = r.get("prev_hash", "")
    if not entry_hash or not isinstance(prev_hash, str):
        return False, None
    try:
        ver_raw = r.get("chain_version")
        chain_ver = int(ver_raw) if ver_raw not in (None, "") else None
    except (TypeError, ValueError):
        return False, None

    if "payload" in r:
        pay = r["payload"]
        if isinstance(pay, (bytes, bytearray)) or (isinstance(pay, str) and pay.startswith("sw-event-v2|")):
            pay_bytes = bytes(pay) if isinstance(pay, (bytes, bytearray)) else pay.encode("utf-8")
            try:
                if chain_hash_v2(prev_hash, pay_bytes) != entry_hash:
                    return False, None
            except ValueError:
                return False, None
            body = _parse_payload_v2_body(pay_bytes)
            if body is None or body.get("id") != int(r["id"]):
                return False, None
        else:
            if not isinstance(pay, str):
                return False, None
            try:
                body = json.loads(pay)
            except (TypeError, ValueError):
                return False, None
            if not isinstance(body, dict) or body.get("id") != int(r["id"]):
                return False, None
            if chain_ver == 2:
                try:
                    if chain_hash_v2(prev_hash, payload_v2(body)) != entry_hash:
                        return False, None
                except ValueError:
                    return False, None
            else:
                if events.chain_hash(prev_hash, pay) != entry_hash:
                    return False, None
        shown = {k: v for k, v in r.items() if k not in (*CHAIN_COLUMNS, "chain_version")}
        if set(shown) - set(EXPORT_COLUMNS):
            return False, None                      # a column the hash does not cover
        expected = export_cells(body)
        if any(str(v) != (str(int(r["id"])) if k == "id" else expected[k]) for k, v in shown.items()):
            return False, None
        return True, body

    # Direct event dict form (read from PostgreSQL or file store without separate export payload column)
    if not {"id", "at", "kind", "severity", "subject", "actor", "data"} <= set(r):
        return False, None
    if chain_ver == 2:
        try:
            if chain_hash_v2(prev_hash, payload_v2(r)) != entry_hash:
                return False, None
        except ValueError:
            return False, None
    else:
        if events.chain_hash(prev_hash, events.chain_payload(r)) != entry_hash:
            return False, None
    return True, r


_SIEM_SLACK = timedelta(days=1)     # clock and heartbeat slack when comparing SIEM times with retention


def anchor_time(a: dict) -> datetime | None:
    """The SIEM's time for an anchor: `received_at` when the anchor has one (the SIEM's own receipt time; then only
    that), else `at` (the time of the forwarded `siem.anchor` event as the SIEM holds it), as UTC; None when it does
    not parse."""
    key = "received_at" if a.get("received_at") else "at"
    return iso_time.parse_utc(str(a[key])) if a.get(key) else None


def usable_anchor_times(anchors: list[dict], now: datetime | None = None) -> list[datetime | None]:
    """`anchor_time` of each anchor (same order), or None where it cannot be used: later than the verification time
    plus the slack (a database writer can plant a chained `siem.anchor` row with any `at`, and the forwarder sends it
    as stored), or out of order (earlier than a usable time of an anchor with a lower `head_id`)."""
    limit = (now or datetime.now(timezone.utc)) + _SIEM_SLACK
    times: list[datetime | None] = [None] * len(anchors)
    latest: datetime | None = None
    for i in sorted(range(len(anchors)), key=lambda j: _int(anchors[j].get("head_id"), -1)):
        t = anchor_time(anchors[i])
        if t is None or t > limit or (latest is not None and t < latest):
            continue
        times[i] = latest = t
    return times


def _partition_end(part: str) -> datetime:
    m = _AUDIT_PART_RE.match(part)
    year, month = int(m.group(1)), int(m.group(2))
    return datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=timezone.utc)


_AUDIT_PART_RE = re.compile(r"^audit\.event_y(\d{4})m(\d{2})$")
AUDIT_KEEP_FLOOR_DAYS = 365         # the Enterprise retention floor (health.effective_audit_keep_days)


def _prune_holds(rid: int, body: dict, rows: list[dict]) -> bool:
    """A verified chained `audit.pruned` event is a prune the retention rule allows: a monthly `audit.event` partition
    that had ended at least `keep_days` (>= the Enterprise floor) before the event's own time, the time not in the
    future; or the record of an imported file trail (`events-files`), written before any database-chained event the
    rows hold."""
    data = body.get("data") or {}
    part = str(data.get("partition") or "")
    if part == "events-files":
        return not any(int(r["id"]) < rid and not _is_file_row(r) for r in rows)
    m = _AUDIT_PART_RE.match(part)
    keep = _int(data.get("keep_days"), 0) or 0
    at = iso_time.parse_utc(str(body.get("at") or ""))
    if m is None or keep < AUDIT_KEEP_FLOOR_DAYS or at is None:
        return False
    year, month = int(m.group(1)), int(m.group(2))
    if not 1 <= month <= 12:
        return False
    try:                                            # a partition or keep_days no calendar holds is no prune
        month_end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=timezone.utc)
        return month_end + timedelta(days=keep) <= at <= datetime.now(timezone.utc) + timedelta(days=1)
    except (ValueError, OverflowError):
        return False


def _is_file_row(r: dict) -> bool:
    """A row the file store chained (chain_version 1): the only rows an honest `audit.chain_merge` branch holds."""
    ver = r.get("chain_version")
    return ver in (None, "") or _int(ver, 0) == 1


def _is_db_row(r: dict) -> bool:
    """A row hashed as the database chains it (chain_version 2, or a v2 export payload): only those can be an
    `audit.chain_merge`, `audit.pruned` or `audit.restored` the verifier acts on. A chain_version 1 row is the file
    store's, which the service writes, carried into the trail by the import."""
    pay = r.get("payload")
    if isinstance(pay, (bytes, bytearray)) or (isinstance(pay, str) and pay.startswith("sw-event-v2|")):
        return True
    return _int(r.get("chain_version"), 0) == 2


def _restore_erased(head: int, anchors: list[dict], bodies: dict[int, dict],
                    rows_by_id: dict[int, dict]) -> tuple[int, int, int] | None:
    """The verified chained `audit.restored` that erased anchored id `head`, as `(event id, erased_from, erased_to)`,
    or None. The restore's event follows the dump's head (`dump_chain_hash`), its erased range holds `head`, and the
    live head it names agrees with the SIEM: the newest anchor below the event is not past that head, and an anchor
    at the head's id has its hash."""
    for rid in sorted(bodies):
        body = bodies[rid]
        if rid <= head or body.get("kind") != "audit.restored" or not _is_db_row(rows_by_id[rid]):
            continue
        data = body.get("data") or {}
        lo, hi = _int(data.get("erased_from_id"), 0) or 0, _int(data.get("erased_to_id"), 0) or 0
        live_id, live_hash = _int(data.get("live_chain_id"), 0) or 0, str(data.get("live_chain_hash") or "")
        if not (0 < lo <= head <= live_id <= hi) or rows_by_id[rid].get("prev_hash") != data.get("dump_chain_hash"):
            continue
        below = [a for a in anchors if _int(a.get("head_id"), -1) < rid]
        newest = max(below, key=lambda a: _int(a.get("head_id"), -1))
        n_id = _int(newest.get("head_id"), -1)
        if n_id > live_id or (n_id == live_id and newest.get("head_hash") != live_hash):
            continue
        return rid, lo, hi
    return None


def verify_chain(rows: list[dict], anchors: list[dict] | None = None, *, whole: bool = False,
                 notes: list[str] | None = None) -> bool:
    """Check exported or stored chained events across chain_version 1 (file store), chain_version 2 (PostgreSQL
    `audit.payload_v2`), cross-version transitions, and `audit.chain_merge` branch merges.

    Every row's `entry_hash` must match its `prev_hash` and payload, every row must link to the preceding chained row
    (or open a branch closed by a verified `audit.chain_merge` committing both heads), every anchor (`head_id`,
    `head_hash`) in range must match its row, and any exported shown columns must match `export_cells(body)` with no
    uncovered columns. False on any mismatch.

    A merge's branch holds only file-store rows (chain_version 1: the events written while the database was away),
    and its base is a hash the rows hold (at the id the merge names), the hash the first row follows, or, for the
    whole trail, an id a verified prune says was removed. Nothing the database alone can write (the chain head,
    `audit.prune_log`) is trusted. A verified prune is a chained `audit.pruned` event the retention rule allows
    (`_prune_holds`): a monthly partition that ended `keep_days` (at least the Enterprise floor) before the event,
    or an imported file trail's start written before any database-chained event.

    `whole=True` (`enterprise audit verify`: the rows are the whole kept trail) also ties the start of the chain: the
    first row follows the zero genesis hash or the `anchor_hash` of a verified prune. With anchors the SIEM is the
    authority on time (`usable_anchor_times`: capped at now plus the slack, rising with the id): a prune counts only when an anchor the rows still hold covers its event, and
    that anchor's SIEM time is past the partition's retention; every anchored id the rows no longer hold was removed
    by such a retention prune (never an imported file trail's record) at a SIEM time when that anchor was already
    older than keep_days. Without anchors nothing proves the start (the caller says so). Without `whole` (a partial
    export) the start is not checked and earlier anchors are skipped.

    Merges, prunes and restores count only as rows the database chained (`_is_db_row`): the file store's rows come
    from a store the service writes. An anchored id the rows no longer hold, above the oldest row, counts as removed
    only inside the erased range of a verified chained `audit.restored` after it (`_restore_erased`). `notes`, when
    given, receives one line for each such anchored id and one for a start that only an imported file trail's record
    accounts for (the file store cannot prove what it held before)."""
    left_out = [r for r in rows if r.get("prev_hash") == OUTSIDE_CHAIN and not r.get("entry_hash")]
    if any(str(r.get("kind")) not in event_kinds.LATE_SECURITY_KINDS for r in left_out):
        return False                                # an always-chained kind with its hash taken off
    outside_ids = {int(r["id"]) for r in left_out}
    if any(_int(a.get("head_id"), -1) in outside_ids for a in anchors or []):
        return False
    rows = sorted((r for r in rows if not (r.get("prev_hash") == OUTSIDE_CHAIN and not r.get("entry_hash"))),
                  key=lambda r: int(r["id"]))
    if not rows:
        return not anchors

    verified_bodies: dict[int, dict] = {}
    merges: list[tuple[int, dict, dict]] = []       # (merge_id, row, body)
    for r in rows:
        ok, body = _verify_one_row(r)
        if not ok or body is None:
            return False
        rid = int(r["id"])
        verified_bodies[rid] = body
        if body.get("kind") == "audit.chain_merge" and _is_db_row(r):
            merges.append((rid, r, body))

    first = int(rows[0]["id"])
    first_prev = rows[0].get("prev_hash", "")
    rows_by_id = {int(r["id"]): r for r in rows}
    anchor_list = list(anchors or [])
    a_times = usable_anchor_times(anchor_list)
    # the anchors the rows still hold with the anchored hash, by id: (head_id, the SIEM's usable time for it or None)
    held = sorted((_int(a.get("head_id"), -1), a_times[i]) for i, a in enumerate(anchor_list)
                  if _int(a.get("head_id"), -1) in rows_by_id
                  and rows_by_id[_int(a.get("head_id"), -1)].get("entry_hash") == a.get("head_hash"))
    siem_checked = whole and bool(anchor_list)
    # what a verified chained prune the retention rule allows says it removed: the hash the kept chain follows and the
    # highest id removed. Checked against the SIEM (anchors given): the prune counts only once the SIEM was told of it,
    # at the time the SIEM gives the first anchor at or after it (prunes: (event id, below_id, keep_days, that time,
    # imported file trail))
    pruned_below = 0
    start_hashes = {events.ZERO_HASH}
    prunes: list[tuple[int, int, int, datetime | None, bool]] = []
    for rid, body in verified_bodies.items():
        if body.get("kind") != "audit.pruned" or not _is_db_row(rows_by_id[rid]):
            continue
        p_data = body.get("data") or {}
        below = _int(p_data.get("below_id"), 0) or 0
        if not (0 < below < first and _prune_holds(rid, body, rows)):
            continue
        files = str(p_data.get("partition") or "") == "events-files"
        keep = max(_int(p_data.get("keep_days"), 0) or 0, AUDIT_KEEP_FLOOR_DAYS)
        told = next((t for h, t in held if h >= rid and t is not None), None)
        if siem_checked:
            if told is None:
                continue                            # the SIEM holds no time for a head that covers this prune
            if not files and _partition_end(str(p_data.get("partition"))) + timedelta(days=keep) > told + _SIEM_SLACK:
                continue                            # by the SIEM's clock the partition was not yet past retention
        prunes.append((rid, below, keep, told, files))
        pruned_below = max(pruned_below, below)
        if p_data.get("anchor_hash"):
            start_hashes.add(str(p_data["anchor_hash"]))
    if whole and first_prev not in start_hashes:
        return False                                # the oldest kept row follows nothing the trail accounts for
    if whole and notes is not None and first_prev != events.ZERO_HASH and not any(
            not files and str((verified_bodies[p_id].get("data") or {}).get("anchor_hash") or "") == first_prev
            for p_id, _below, _keep, _told, files in prunes):
        notes.append(f"the trail starts at the imported file-store history (event {first}); the file store, which "
                     "the service writes, cannot prove what it held before")

    by_id: dict[int, dict] = {}
    seen_hashes: dict[str, int] = {events.ZERO_HASH: 0}
    prev = None
    pending_merge: tuple[int, dict, dict] | None = None
    consumed_merges: set[int] = set()

    for r in rows:
        rid = int(r["id"])
        r_prev = r.get("prev_hash", "")
        if prev is not None:
            if r_prev != prev["entry_hash"]:
                # Only valid if opening a file branch closed by a subsequent verified audit.chain_merge event.
                if pending_merge is not None:
                    return False
                matched = None
                for m_id, m_row, m_body in merges:
                    if m_id <= rid or m_id in consumed_merges:
                        continue
                    m_data = m_body.get("data") or {}
                    if (
                        m_data.get("db_head_hash") == prev["entry_hash"]
                        and m_data.get("file_base_hash") == r_prev
                    ):
                        base_id = _int(m_data.get("file_base_id"), 0) or 0
                        if r_prev in seen_hashes:
                            based = base_id <= 0 or seen_hashes[r_prev] in (0, base_id)
                        else:
                            # a base the rows no longer hold: the hash every kept row follows, or (whole trail) an
                            # id a verified prune removed; never a hash the database alone could name
                            based = r_prev == first_prev or (whole and 0 < base_id <= pruned_below)
                        if based:
                            matched = (m_id, m_row, m_body)
                            break
                if matched is None:
                    return False
                pending_merge = matched
                consumed_merges.add(matched[0])
        if pending_merge is not None and rid == pending_merge[0]:
            m_data = pending_merge[2].get("data") or {}
            if prev is None or r_prev != prev["entry_hash"] or m_data.get("file_head_hash") != prev["entry_hash"]:
                return False
            pending_merge = None
        elif pending_merge is not None and not _is_file_row(r):
            return False                            # a branch of database rows: a merge cannot account for it
        by_id[rid] = r
        seen_hashes[r["entry_hash"]] = rid
        prev = r

    if pending_merge is not None:
        return False

    last = int(rows[-1]["id"])
    for a in anchor_list:
        head = _int(a.get("head_id"), -1)
        if head < first:
            continue                                # judged below: removed only by a prune the SIEM's times allow
        if head > last:
            return False                            # the chain ends before an event the SIEM was told of
        row = by_id.get(head)
        if row is None:
            restored = _restore_erased(head, anchor_list, verified_bodies, rows_by_id)
            if restored is None:
                return False
            if notes is not None:
                notes.append(f"anchored event {head} was erased by the restore recorded at event {restored[0]} "
                             f"(events {restored[1]} to {restored[2]})")
            continue
        if row["entry_hash"] != a.get("head_hash"):
            return False
    if whole:
        # an anchored id the rows no longer hold was removed by a retention prune (never an imported file trail's
        # record) that the SIEM was told of, at a SIEM time when that anchor was already older than keep_days: a prune
        # anchored only by a later heartbeat cannot remove events the SIEM anchored within retention
        for i, a in enumerate(anchor_list):
            head = _int(a.get("head_id"), -1)
            if head >= first:
                continue
            a_at = a_times[i]
            if a_at is None or not any(
                not files and below >= head and told is not None and a_at + timedelta(days=keep) <= told + _SIEM_SLACK
                for _p_id, below, keep, told, files in prunes
            ):
                return False
    return True
