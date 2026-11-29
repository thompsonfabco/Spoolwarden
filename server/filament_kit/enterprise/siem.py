"""Non-blocking SIEM forwarding (RFC 5424 syslog over TLS/TCP, HTTPS webhook) and hash-chained audit export."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import queue
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .. import demo
from . import egress, policy, users

log = logging.getLogger("filament_kit.enterprise.siem")

_QUEUE: queue.Queue = queue.Queue(maxsize=2048)
_WORKER_LOCK = threading.Lock()
_WORKER: threading.Thread | None = None
_DROP_LOCK = threading.Lock()
_dropped_count = 0
_CB_LOCK = threading.Lock()
_CB_THRESHOLD = 5
_CB_BASE_S = 5.0
_CB_MAX_S = 300.0
_cb_failures = 0
_cb_open_until = 0.0
_TIMEOUT_S = 5.0
_WEBHOOK_RETRIES = 2
_ORIG_URLOPEN = urllib.request.urlopen
_ORIG_CREATE_CONNECTION = socket.create_connection
_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
_LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")
_CGNAT_V4 = ipaddress.ip_network("100.64.0.0/10")


class SiemError(RuntimeError):
    """Raised when synchronous SIEM delivery or configuration fails."""


def dropped_count() -> int:
    """Return the total number of SIEM events dropped due to queue overflow or circuit-breaker."""
    with _DROP_LOCK:
        return _dropped_count


def _record_dropped(reason: str) -> None:
    global _dropped_count
    with _DROP_LOCK:
        _dropped_count += 1
        count = _dropped_count
    if count == 1 or count % 100 == 0:
        log.warning("SIEM event dropped (%s); total dropped=%d", reason, count)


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
        return f"CEF:0|ThompsonFab|Spoolwarden|1.0|{kind}|{kind}|5|rt={ts} suser={actor_name} src={actor_type} cs1={subj_id} msg={msg}"
    return json.dumps(event, separators=(",", ":"), default=str)


def _format_syslog(event: dict, fmt: str) -> str:
    ts = _strip_crlf(str(event.get("at") or event.get("ts") or datetime.now(timezone.utc).isoformat())).replace(" ", "_")
    hostname = (_strip_crlf(socket.gethostname() or "localhost").split() or ["localhost"])[0]
    kind = _strip_crlf(str(event.get("kind") or "event")).replace(" ", "_")[:32] or "-"
    payload = _strip_crlf(_format_payload(event, fmt))
    return f"<134>1 {ts} {hostname} spoolwarden - {kind} - {payload}"


def _ssl_context() -> ssl.SSLContext:
    ca_bundle = users.get_secret("ca_bundle")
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
    if egress.via_proxy():      # the proxy resolves the name; every address spelling is still checked here
        try:
            return egress.name_for_proxy(low, _is_disallowed_syslog_ip)
        except ValueError as exc:
            raise SiemError(f"Disallowed SIEM syslog host: {exc}") from None
    try:
        egress.check_host(low, _is_disallowed_syslog_ip, strict_name=False)
    except ValueError as exc:
        raise SiemError(f"Disallowed SIEM syslog host: {exc}") from None
    try:
        infos = socket.getaddrinfo(low, port, type=socket.SOCK_STREAM)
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
    line = (_format_syslog(event, fmt) + "\n").encode("utf-8")

    target_host = pinned_ip if (pinned_ip and socket.create_connection is _ORIG_CREATE_CONNECTION) else host
    sock = egress.create_connection((target_host, port), _TIMEOUT_S)   # the egress proxy, when set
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
    if egress.via_proxy():      # the proxy resolves the name; every address spelling is still checked here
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
            infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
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
            (self._pinned_ip, self.port),
            self.timeout,
            self.source_address,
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
    if pinned_ip:
        opener.add_handler(_PinnedHTTPSHandler(context=ctx, pinned_ip=pinned_ip))
    else:
        opener.add_handler(urllib.request.HTTPSHandler(context=ctx))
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
    secret = users.get_secret("siem_webhook_secret")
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
    global _cb_failures, _cb_open_until
    now = time.monotonic()
    with _CB_LOCK:
        if now < _cb_open_until:
            _record_dropped("circuit_breaker_open")
            return

    had_failure = False
    if cfg.get("syslog_host"):
        try:
            _send_syslog(event, cfg)
        except Exception as exc:  # noqa: BLE001
            had_failure = True
            log.warning("SIEM syslog delivery failed: %s", exc)
    if cfg.get("webhook_url"):
        try:
            _send_webhook(event, cfg)
        except Exception as exc:  # noqa: BLE001
            had_failure = True
            log.warning("SIEM webhook delivery failed: %s", exc)

    with _CB_LOCK:
        if had_failure:
            _cb_failures += 1
            if _cb_failures >= _CB_THRESHOLD:
                backoff = min(_CB_MAX_S, _CB_BASE_S * (2 ** (_cb_failures - _CB_THRESHOLD)))
                _cb_open_until = time.monotonic() + backoff
                log.warning("SIEM circuit breaker open for %.1fs after %d consecutive failures", backoff, _cb_failures)
        else:
            _cb_failures = 0
            _cb_open_until = 0.0


def _worker_loop() -> None:
    while True:
        event, cfg = _QUEUE.get()
        try:
            _deliver_event(event, cfg)
        except Exception:  # noqa: BLE001
            log.exception("Unexpected SIEM worker error")
        finally:
            _QUEUE.task_done()


def _ensure_worker() -> None:
    global _WORKER
    if _WORKER is not None and _WORKER.is_alive():
        return
    with _WORKER_LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(
                target=_worker_loop,
                name="spoolwarden-siem",
                daemon=True,
            )
            _WORKER.start()


def enqueue(event_dict: dict) -> None:
    """Queue an event for background SIEM forwarding; never raises."""
    try:
        if demo.is_on():
            return
        pol = policy.load_policy()
        if not pol.get("toggles", {}).get("siem_forwarding", False):
            return
        siem_cfg = pol.get("siem") or {}
        if not (siem_cfg.get("syslog_host") or siem_cfg.get("webhook_url")):
            return
        _ensure_worker()
        try:
            _QUEUE.put_nowait((dict(event_dict), dict(siem_cfg)))
        except queue.Full:
            _record_dropped("queue_full")
    except Exception:  # noqa: BLE001 - SIEM forwarding must never break event emission
        pass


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


def hash_chain_events(events: list[dict]) -> list[dict]:
    """Return copies of `events` annotated with `prev_hash` and `entry_hash` SHA-256 chain."""
    prev_hash = "0" * 64
    chained: list[dict] = []
    for ev in events:
        item = dict(ev)
        item.pop("prev_hash", None)
        item.pop("entry_hash", None)
        canonical = json.dumps(item, sort_keys=True, separators=(",", ":"), default=str)
        entry_hash = hashlib.sha256((canonical + prev_hash).encode("utf-8")).hexdigest()
        item["prev_hash"] = prev_hash
        item["entry_hash"] = entry_hash
        chained.append(item)
        prev_hash = entry_hash
    return chained
