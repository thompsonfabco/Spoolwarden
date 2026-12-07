"""SIEM network transport: SSRF-pinned RFC 5424 syslog over TLS/TCP and HTTPS webhook delivery."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .. import egress, policy
from .config import _TIMEOUT_S, _WEBHOOK_RETRIES, SiemError, _get_config_secret
from .formatters import _format_syslog

_ORIG_URLOPEN = urllib.request.urlopen
_ORIG_CREATE_CONNECTION = socket.create_connection
_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
_LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")
_CGNAT_V4 = ipaddress.ip_network("100.64.0.0/10")


class _Route(threading.local):
    proxy: tuple[str, int] | None | bool = True  # True: the saved policy's egress proxy (egress.create_connection)


_ROUTE = _Route()  # a notice for a change already made (a restore) goes over the route set before it


def _via_proxy() -> bool:
    return egress.via_proxy() if _ROUTE.proxy is True else _ROUTE.proxy is not None


def _ssl_context() -> ssl.SSLContext:
    ca_bundle = _get_config_secret("ca_bundle")
    if ca_bundle:
        return ssl.create_default_context(cadata=ca_bundle)
    return ssl.create_default_context()


def _is_disallowed_syslog_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if egress.embedded_refused(ip):  # ::a.b.c.d, NAT64, 6to4, Teredo carrying a private or loopback address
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
    if _via_proxy():  # the proxy resolves the name; every address spelling is still checked here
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
    sock = egress.create_connection((target_host, port), _TIMEOUT_S, proxy=_ROUTE.proxy)  # the egress proxy, when set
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
    if egress.embedded_refused(ip):  # ::a.b.c.d, NAT64, 6to4, Teredo carrying a private or loopback address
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
    if _via_proxy():  # the proxy resolves the name; every address spelling is still checked here
        try:
            return egress.name_for_proxy(
                host, lambda a: _is_disallowed_webhook_ip(a, allow_private_ip=allow_private_ip)
            )
        except ValueError as exc:
            raise SiemError(f"Disallowed SIEM webhook host: {exc}") from None
    if urllib.request.urlopen is _ORIG_URLOPEN:
        try:
            egress.check_host(
                host,
                lambda a: _is_disallowed_webhook_ip(a, allow_private_ip=allow_private_ip),
                strict_name=False,
            )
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
        sock = egress.create_connection(  # through network.egress_proxy when one is set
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
