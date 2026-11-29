"""Enterprise egress: the outbound proxy (policy network.egress_proxy) and the endpoints the kit service may reach.

The kit's unit denies outbound traffic except to the home network ranges (install/systemd/filament-kit.service). With
LDAP, OIDC, ACME or SIEM on, `modules apply` adds the addresses of exactly the configured endpoints
(apply._enterprise_egress_dropin, from `endpoints()`), or, with an egress proxy set, the proxy's address only. The
OIDC, ACME and SIEM clients connect through `create_connection`, which opens an HTTP CONNECT tunnel through that proxy
to the address the client has already checked and pinned. LDAP (ldap3 opens its own sockets) is the one client that
cannot use the proxy: its server's address stays allowed directly.
"""
from __future__ import annotations

import ipaddress
import socket
import urllib.parse

PROXY_RESPONSE_LIMIT = 8192     # bytes of the proxy's CONNECT answer read before giving up
DEFAULT_TIMEOUT_S = 10.0


class EgressError(OSError):
    """The egress proxy refused or could not open the tunnel (an OSError, so callers treat it as a failed connection)."""


def parse_proxy(value: object) -> tuple[str, int] | None:
    """`host:port` (or `[v6]:port`) -> (host, port); "" or None -> None. Raises ValueError for anything else."""
    text = str(value or "").strip()
    if not text:
        return None
    if "://" in text or "/" in text or "@" in text or any(c.isspace() for c in text):
        raise ValueError(f"egress proxy must be host:port, not {text!r}")
    host, sep, port_text = text.rpartition(":")
    if not sep or not host or not port_text.isdigit():
        raise ValueError(f"egress proxy must be host:port, not {text!r}")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ValueError(f"egress proxy {text!r}: {host!r} is not an IPv6 address") from None
    elif ":" in host:
        raise ValueError(f"egress proxy {text!r}: write an IPv6 address as [address]:port")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError(f"egress proxy {text!r}: the port must be 1 to 65535")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and ip.is_unspecified:
        raise ValueError(f"egress proxy {text!r}: {host} is every address, not a proxy")
    return host, port


def proxy_from_policy(pol: dict) -> tuple[str, int] | None:
    return parse_proxy((pol.get("network") or {}).get("egress_proxy"))


def current_proxy() -> tuple[str, int] | None:
    """The proxy of the saved policy, read at each connection (a change applies to the next one)."""
    from . import policy
    try:
        return proxy_from_policy(policy.load_policy())
    except (policy.PolicyError, ValueError) as exc:
        # fail closed: an unreadable policy must not turn into a direct connection the firewall then drops silently
        raise EgressError(f"the enterprise policy could not be read for the egress proxy: {exc}") from exc


def _authority(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def tunnel(sock: socket.socket, host: str, port: int) -> socket.socket:
    """Ask the proxy on `sock` for a CONNECT tunnel to host:port; the socket then carries the tunnel."""
    target = _authority(host, port)
    sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii"))
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(1024)
        if not chunk:
            raise EgressError("the egress proxy closed the connection before answering CONNECT")
        data += chunk
        if len(data) > PROXY_RESPONSE_LIMIT:
            raise EgressError("the egress proxy's answer to CONNECT is too long")
    head, _, rest = data.partition(b"\r\n\r\n")
    if rest:
        raise EgressError("the egress proxy sent data before the tunnel opened")
    status = head.split(b"\r\n", 1)[0].split()
    if len(status) < 2 or not status[0].startswith(b"HTTP/1.") or status[1] != b"200":
        line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")[:100]
        raise EgressError(f"the egress proxy refused CONNECT {target}: {line}")
    return sock


def create_connection(address: tuple[str, int], timeout: float | None = DEFAULT_TIMEOUT_S,
                      source_address=None, *, proxy: tuple[str, int] | None | bool = True) -> socket.socket:
    """socket.create_connection for the enterprise clients: direct when no egress proxy is set, else a CONNECT tunnel
    through it. `proxy` True reads the saved policy; a tuple or None is given by a caller (tests)."""
    via = current_proxy() if proxy is True else proxy
    if not via:
        return socket.create_connection(address, timeout, source_address)
    sock = socket.create_connection(via, timeout, source_address)
    try:
        return tunnel(sock, str(address[0]), int(address[1]))
    except BaseException:
        sock.close()
        raise


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(str(url or "").strip()).hostname or "").strip().lower()
    except ValueError:
        return ""


def endpoints(pol: dict, *, discover=None) -> list[tuple[str, str]]:
    """(what, host) for every endpoint the kit service reaches for the toggles that are on: the LDAP server, the OIDC
    issuer and the endpoints its discovery document names, the ACME directory, the SIEM syslog host and webhook.
    `discover(issuer_url) -> dict` fetches the OIDC discovery document (None: only the issuer)."""
    toggles = pol.get("toggles") or {}
    out: list[tuple[str, str]] = []

    def add(what: str, host: str) -> None:
        host = (host or "").strip().lower()
        if host and (what, host) not in out:
            out.append((what, host))

    if toggles.get("ldap_sso"):
        add("ldap.url", _host_of((pol.get("ldap") or {}).get("url", "")))
    if toggles.get("oidc_sso"):
        issuer = str((pol.get("oidc") or {}).get("issuer_url") or "").strip()
        add("oidc.issuer_url", _host_of(issuer))
        if issuer and discover is not None:
            try:
                doc = discover(issuer) or {}
            except Exception:  # noqa: BLE001 - the issuer stays allowed; apply says the rest could not be read
                doc = {}
            for key in ("authorization_endpoint", "token_endpoint", "jwks_uri", "userinfo_endpoint",
                        "end_session_endpoint"):
                if isinstance(doc.get(key), str):
                    add(f"oidc {key}", _host_of(doc[key]))
    if toggles.get("acme_enabled"):
        add("acme.directory_url", _host_of((pol.get("acme") or {}).get("directory_url", "")))
    if toggles.get("siem_forwarding"):
        si = pol.get("siem") or {}
        add("siem.syslog_host", str(si.get("syslog_host") or ""))
        add("siem.webhook_url", _host_of(si.get("webhook_url", "")))
    return out
