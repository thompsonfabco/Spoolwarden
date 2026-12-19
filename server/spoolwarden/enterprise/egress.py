"""Enterprise egress: the outbound proxy (policy network.egress_proxy) and the endpoints the kit service may reach.

The kit's unit denies outbound traffic except to the home network ranges (install/systemd/filament-kit.service). With
LDAP, OIDC, ACME or SIEM on, `modules apply` adds the addresses of exactly the configured endpoints
(apply._enterprise_egress_dropin, from `endpoints()`), or, with an egress proxy set, the proxy's address only. The
OIDC, ACME and SIEM clients connect through `create_connection`, which opens an HTTP CONNECT tunnel through that proxy.
With a proxy the clients do not resolve names themselves (`via_proxy`): they CONNECT to the host name and the proxy
resolves it and applies its own destination rules; a literal IP address is still checked by the client first. LDAP
(ldap3 opens its own sockets) is the one client that cannot use the proxy: its server's address stays allowed directly.
"""
from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import urllib.parse
import urllib.request

PROXY_RESPONSE_LIMIT = 8192     # bytes of the proxy's CONNECT answer read before giving up
DEFAULT_TIMEOUT_S = 10.0
# a DNS name as the endpoints and the unit file may carry it: letters, digits, hyphens, dots; nothing else
_HOSTNAME = re.compile(r"(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.?\Z", re.I)


def valid_host(host: str) -> bool:
    """A literal IP address or a well-formed DNS name (no control characters, spaces or other bytes)."""
    if "%" in (host or ""):         # an IPv6 zone id may carry any text
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return bool(_HOSTNAME.match(host or ""))


class EgressError(OSError):
    """The egress proxy refused or could not open the tunnel (an OSError, so callers treat it as a failed connection)."""


# Cloud metadata and host-agent addresses outside the link-local range (169.254.169.254 is link-local already):
# AWS over IPv6, Alibaba Cloud, Azure's host agent, Oracle Cloud's second address.
METADATA_NETS = tuple(ipaddress.ip_network(n) for n in (
    "fd00:ec2::254/128", "100.100.100.200/32", "168.63.129.16/32", "192.0.0.192/32"))


def refused_address(ip) -> str | None:
    """The one address-class filter of every enterprise egress address (P10): the egress proxy (parse_proxy and the
    proxy's addresses at connect time), the addresses the drop-in allows (apply.enterprise_egress_text) and a literal
    address a client connects to (create_connection). The class it is refused as, or None: unspecified (every
    address), loopback, link-local (169.254.169.254 among them), multicast, broadcast or reserved IPv4, a metadata
    address (METADATA_NETS), and an IPv6 address that carries one of these as its IPv4 address. Private ranges stay
    allowed: a directory or SIEM on the company network is the normal case."""
    for cand in (ip, embedded_ipv4(ip)):
        if cand is None:
            continue
        if cand.is_unspecified:
            return "unspecified"
        if cand.is_loopback:
            return "loopback"
        if cand.is_link_local:
            return "link-local"
        if cand.is_multicast:
            return "multicast"
        if isinstance(cand, ipaddress.IPv4Address) and cand.is_reserved:
            return "reserved"
        if any(cand in net for net in METADATA_NETS if net.version == cand.version):
            return "metadata"
    return None


def host_refused(host: str) -> str | None:
    """What a configured host is when the filter refuses it as written ("this machine", "a link-local address", ...),
    or None for a name (its answers are filtered at connect time) or an allowed address."""
    low = (host or "").strip().lower().rstrip(".")
    if low == "localhost" or low.endswith(".localhost"):
        return "this machine"
    try:
        ip = literal_address(low)
    except ValueError:
        return "not a host name or address"
    why = refused_address(ip) if ip is not None else None
    return f"a {why} address" if why else None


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
    low = host.lower().rstrip(".")
    if low == "localhost" or low.endswith(".localhost"):
        raise ValueError(f"egress proxy {text!r}: {host!r} is this machine (loopback), which is not allowed")
    try:
        ip = literal_address(host)          # every spelling the resolver takes: 127.1, 0x7f000001, 2130706433
    except ValueError:
        raise ValueError(f"egress proxy {text!r}: {host!r} is not a host name or address") from None
    if ip is not None and ip.is_unspecified:
        raise ValueError(f"egress proxy {text!r}: {host} is every address, not a proxy")
    why = refused_address(ip) if ip is not None else None
    if why:
        raise ValueError(f"egress proxy {text!r}: {host} is a {why} address, which is not allowed")
    if not valid_host(host):
        raise ValueError(f"egress proxy {text!r}: {host!r} is not a host name or address")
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


def _refuse_literal(host: str) -> None:
    """A literal address (any spelling) the filter refuses never gets a connection, direct or through the proxy."""
    try:
        ip = literal_address(host)
    except ValueError:
        raise EgressError(f"not a host name or address: {host[:60]!r}") from None
    why = refused_address(ip) if ip is not None else None
    if why:
        raise EgressError(f"{host[:60]!r} is a {why} address: enterprise egress may not reach it")


def proxy_address(host: str) -> str:
    """The address to reach the egress proxy `host` at: a literal as it is (parse_proxy checked it), a name resolved
    here and its first address the filter lets through (a DNS answer of 169.254.169.254 or 127.0.0.1 is refused)."""
    _refuse_literal(host)
    if literal_address(host) is not None:
        return host
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise EgressError(f"the egress proxy {host!r} could not be resolved: {exc}") from exc
    refused = []
    for info in infos:
        addr = str(info[4][0]).split("%")[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        why = refused_address(ip)
        if why is None:
            return str(ip)
        refused.append(f"{ip} ({why})")
    raise EgressError(f"the egress proxy {host!r} has no address enterprise egress may reach"
                      + (f": {', '.join(refused)[:200]}" if refused else ""))


def getaddrinfo(host, port, *args, **kwargs) -> list:
    """socket.getaddrinfo with every answer the filter refuses dropped: the one name lookup of the Enterprise
    clients (P10, E15). Only refused answers: socket.gaierror (the clients' own "could not be resolved" path)."""
    infos = socket.getaddrinfo(host, port, *args, **kwargs)
    kept, refused = [], []
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        except (ValueError, IndexError, TypeError):
            continue
        why = refused_address(ip)
        (refused if why else kept).append(info if not why else f"{ip} ({why})")
    if infos and not kept:
        raise socket.gaierror(f"{host!r} resolves only to addresses enterprise egress may not reach: "
                              f"{', '.join(refused)[:200]}")
    return kept


def _connect_direct(address, timeout, source_address) -> socket.socket:
    """Direct mode: a literal is checked (_refuse_literal), a name resolved here and only the answers the filter lets
    through are tried in order (never socket.create_connection's own unfiltered lookup)."""
    host, port = str(address[0]), int(address[1])
    if literal_address(host) is not None:
        return socket.create_connection((host, port), timeout, source_address)
    try:
        infos = getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise EgressError(f"{host[:60]!r} could not be resolved: {exc}") from exc
    last: OSError | None = None
    for info in infos:
        try:
            return socket.create_connection((info[4][0], port), timeout, source_address)
        except OSError as exc:
            last = exc
    raise last or EgressError(f"{host[:60]!r} has no address")


def ldap_server(ldap3, *args, **kwargs):
    """ldap3's Server, made here (E15: the LDAP client opens its sockets only through the egress wrapper): its own
    resolved addresses pass the filter at connect time, so a DNS answer of 127.0.0.1, fe80::1, 169.254.169.254 or
    fd00:ec2::254 is dropped and never connected to (an empty list fails the connection). A stand-in without ldap3's
    `address_info` (a test's fake module) is used as it is."""
    return _ldap_server_class(ldap3)(*args, **kwargs)


def ldap_connection(ldap3, server, **kwargs):
    """ldap3's Connection to a server made by ldap_server."""
    return ldap3.Connection(server, **kwargs)


_LDAP_FILTERED: dict = {}


def _ldap_server_class(ldap3):
    base = ldap3.Server
    prop = getattr(base, "address_info", None)
    if not isinstance(base, type) or not isinstance(prop, property):
        return base
    if base not in _LDAP_FILTERED:
        def allowed(info) -> bool:
            try:
                ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
            except (ValueError, IndexError, TypeError):
                return False
            return refused_address(ip) is None

        def address_info(self):
            infos = prop.fget(self)
            kept = [a for a in infos if allowed(a)]
            if len(kept) != len(infos):
                infos[:] = kept           # ldap3 keeps its own list: filter it in place
            return infos

        _LDAP_FILTERED[base] = type("FilteredServer", (base,), {"address_info": property(address_info)})
    return _LDAP_FILTERED[base]


def create_connection(address: tuple[str, int], timeout: float | None = DEFAULT_TIMEOUT_S,
                      source_address=None, *, proxy: tuple[str, int] | None | bool = True) -> socket.socket:
    """socket.create_connection for the enterprise clients: direct when no egress proxy is set, else a CONNECT tunnel
    through it. `proxy` True reads the saved policy; a tuple or None is given by a caller (tests). Direct, a name is
    resolved and filtered here (_connect_direct)."""
    via = current_proxy() if proxy is True else proxy
    _refuse_literal(str(address[0]))
    if not via:
        return _connect_direct(address, timeout, source_address)
    host = str(address[0])
    if not valid_host(host):        # it goes into the CONNECT line: never a CR, LF or space
        raise EgressError(f"not a host name or address: {host[:60]!r}")
    if proxy is True or literal_address(str(via[0])) is None:  # saved proxy or hostname proxy: resolve & filter (F-082)
        via = (proxy_address(str(via[0])), int(via[1]))
    sock = socket.create_connection(via, timeout, source_address)
    try:
        return tunnel(sock, host, int(address[1]))
    except BaseException:
        sock.close()
        raise


def check_http01(host: str, pinned: str, token: str, expected: bytes) -> bool:
    """Fetch one HTTP-01 token over the approved route, keeping the original Host header."""
    conn = http.client.HTTPConnection(host, 80, timeout=5)
    conn.auto_open = False  # Never let http.client open a replacement socket directly.
    try:
        conn.sock = create_connection((pinned, 80), timeout=conn.timeout)
        conn.request("GET", f"/.well-known/acme-challenge/{token}", headers={"Connection": "close"})
        with conn.getresponse() as response:
            if response.status != 200:
                return False
            body = response.read(len(expected) + 1)
            return body == expected and response.length in (None, 0)
    except http.client.HTTPException:
        return False
    finally:
        conn.close()


class HTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection whose socket is opened exclusively through `egress.create_connection` (F-082)."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        pinned_ip: str | None = None,
        proxy: tuple[str, int] | None | bool = True,
        **kwargs,
    ):
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip
        self._egress_proxy = proxy

    def connect(self) -> None:
        target_host = self._pinned_ip or self.host
        sock = create_connection(
            (target_host, self.port),
            self.timeout,
            self.source_address,
            proxy=self._egress_proxy,
        )
        if self._tunnel_host:
            server_hostname = self._tunnel_host
            self.sock = sock
            self._tunnel()
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)


class HTTPSHandler(urllib.request.HTTPSHandler):
    """Hardened urllib HTTPSHandler routing every connection through `egress.HTTPSConnection` (F-082)."""

    def __init__(
        self,
        *,
        context: ssl.SSLContext | None = None,
        pinned_ip: str | None = None,
        proxy: tuple[str, int] | None | bool = True,
        debuglevel: int = 0,
    ):
        super().__init__(debuglevel=debuglevel, context=context)
        self._pinned_ip = pinned_ip
        self._egress_proxy = proxy

    def https_open(self, req):
        return self.do_open(
            lambda h, **kw: HTTPSConnection(
                h,
                pinned_ip=self._pinned_ip,
                proxy=self._egress_proxy,
                **kw,
            ),
            req,
            context=self._context,
        )


def build_https_opener(
    context: ssl.SSLContext | None = None,
    *,
    pinned_ip: str | None = None,
    proxy: tuple[str, int] | None | bool = True,
) -> urllib.request.OpenerDirector:
    """Build an HTTPS-only OpenerDirector (no FileHandler, FTPHandler, HTTPHandler, or redirects) using `HTTPSHandler`."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.UnknownHandler())
    opener.add_handler(HTTPSHandler(context=context, pinned_ip=pinned_ip, proxy=proxy))
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    return opener


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(str(url or "").strip()).hostname or "").strip().lower()
    except ValueError:
        return ""


def via_proxy() -> bool:
    """True while an egress proxy is set: the clients then leave name resolution to the proxy. An unreadable policy
    answers False here; the connection itself then fails closed in create_connection."""
    try:
        return current_proxy() is not None
    except EgressError:
        return False


_ADDRESS_LABEL = re.compile(r"0x[0-9a-f]*|[0-9]+", re.I)


def literal_address(host: str):
    """`host` as the C resolver would take it if it is an address in any spelling: dotted, short dotted (127.1, 10.1),
    one number (2130706433), hex (0x7f000001) or octal (0177.0.0.1) parts, IPv6 with brackets or a mapped IPv4.
    Returns the address, None for a name; raises ValueError for an all-numeric host inet_aton refuses (999.1)."""
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        labels = h.split(".")
        if not all(_ADDRESS_LABEL.fullmatch(lb) for lb in labels):
            return None
        try:
            ip = ipaddress.IPv4Address(socket.inet_aton(h))
        except OSError:
            raise ValueError(f"{host!r} looks like an address but is not one") from None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def embedded_ipv4(ip) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 address carries: IPv4-mapped (::ffff:a.b.c.d), IPv4-compatible (::a.b.c.d), NAT64
    (64:ff9b::/96), 6to4 (2002::/16) or Teredo (2001::/32, its client and server). None for any other address."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.teredo is not None:
        server, client = ip.teredo
        return client if (client.is_private or client.is_loopback or client.is_link_local) else server
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip in _NAT64 or (int(ip) >> 32 == 0 and int(ip) > 1):      # ::a.b.c.d, not :: or ::1
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def embedded_refused(ip) -> bool:
    """An IPv6 address whose embedded IPv4 address is private, loopback, link-local or unspecified: every client's
    disallowed-address rule refuses it, with and without a proxy."""
    v4 = embedded_ipv4(ip)
    return v4 is not None and (v4.is_private or v4.is_loopback or v4.is_link_local or v4.is_unspecified)


def check_host(host: str, disallowed, *, strict_name: bool = True) -> str:
    """The one host check of the enterprise clients, before a name lookup (direct) or before the host is handed to
    the egress proxy: every trailing dot dropped and an empty label refused; localhost and *.localhost refused; any
    address spelling (literal_address) refused when `disallowed(ip)` says so and sent on in its plain form; with
    `strict_name` (proxy mode) anything else must be a well-formed name. Raises ValueError with the reason."""
    h = (host or "").strip().lower().rstrip(".")
    if not h or "" in h.split("."):
        raise ValueError(f"{host!r} is not a host name or address")
    if h == "localhost" or h.endswith(".localhost"):
        raise ValueError(f"{host!r} is this machine")
    ip = literal_address(h)
    if ip is not None:
        if disallowed(ip):
            raise ValueError(f"{host!r} is the address {ip}, which is not allowed")
        return str(ip)
    if strict_name and not valid_host(h):
        raise ValueError(f"{host!r} is not a host name or address")
    return h


def name_for_proxy(host: str, disallowed) -> str:
    """check_host in proxy mode: returns what goes into CONNECT."""
    return check_host(host, disallowed, strict_name=True)


def endpoints(pol: dict, *, discover=None, notes: list[str] | None = None,
              failed: list[str] | None = None) -> list[tuple[str, str]]:
    """(what, host) for every endpoint the kit service reaches for the toggles that are on: the LDAP server, the OIDC
    issuer and the endpoints its discovery document names, the ACME directory, the SIEM syslog host and webhook.
    `discover(issuer_url) -> dict` fetches the OIDC discovery document (None: only the issuer). A host that is not a
    well-formed name or address (a discovery document is remote text) is left out, with a line in `notes`, as is a
    discovery that failed."""
    toggles = pol.get("toggles") or {}
    out: list[tuple[str, str]] = []
    said = notes if notes is not None else []

    def add(what: str, host: str) -> None:
        host = (host or "").strip().lower()
        if not host:
            return
        if not valid_host(host):
            said.append(f"{what}: {host[:60]!r} is not a host name or address; it was left out")
            return
        if (what, host) not in out:
            out.append((what, host))

    if toggles.get("ldap_sso"):
        add("ldap.url", _host_of((pol.get("ldap") or {}).get("url", "")))
    if toggles.get("oidc_sso"):
        issuer = str((pol.get("oidc") or {}).get("issuer_url") or "").strip()
        add("oidc.issuer_url", _host_of(issuer))
        if issuer and discover is not None:
            try:
                doc = discover(issuer) or {}
            except Exception as exc:  # noqa: BLE001 - the issuer stays allowed; the note says why the rest is not
                doc = {}
                if failed is not None:      # F-096: a failed discovery keeps the endpoints found before
                    failed.append(f"oidc discovery {_host_of(issuer)}")
                said.append(f"OIDC discovery at {_host_of(issuer)} failed ({str(exc)[:160]}): only the issuer is "
                            "allowed, so a token, JWKS or user-info endpoint on another host cannot be reached; fix "
                            "it, then: sudo spoolwarden enterprise egress")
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
