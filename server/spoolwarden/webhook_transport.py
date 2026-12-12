"""Direct HTTPS delivery to one freshly approved DNS address with verified host identity."""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
from urllib.parse import urlsplit


class Refusal(ValueError):
    """A subscription refusal whose text is written for the person filling in the form."""


def destination(url):
    if not isinstance(url, str) or not 1 <= len(url) <= 1000 or not url.isascii() or any(ord(c) <= 32 for c in url):
        raise Refusal("Enter an HTTPS webhook destination.")
    target = urlsplit(url)
    if (target.scheme != "https" or not target.hostname or target.username is not None or target.password is not None
            or target.query or target.fragment or "\\" in url or "%" in target.netloc or target.port == 0):
        raise Refusal("Use HTTPS without credentials, query parameters or fragments.")
    return target


def _private(address):
    blocks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
    return any(address in ipaddress.ip_network(block) for block in blocks)


def private_exception(value):
    if value is None or value == "":
        return None
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        raise Refusal("Enter an exact private network address for this endpoint.") from None
    if not _private(addr):
        raise Refusal("Enter an exact private network address for this endpoint.")
    return str(addr)


def approve(host, port, exception=None):
    allowed_private = private_exception(exception)
    addresses = []
    for family, _, _, _, sockaddr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        addr = ipaddress.ip_address(sockaddr[0])
        if family not in (socket.AF_INET, socket.AF_INET6) or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_reserved:
            raise Refusal("Destination is restricted.")
        if addr.version == 6 and (addr.ipv4_mapped or addr.sixtofour or addr.teredo or addr in ipaddress.ip_network("64:ff9b::/96")
                                  or addr in ipaddress.ip_network("64:ff9b:1::/48")):
            raise Refusal("Destination is restricted.")
        if not addr.is_global and str(addr) != allowed_private:
            raise Refusal("Destination is restricted.")
        addresses.append((family, sockaddr))
    if not addresses:
        raise Refusal("Destination is unavailable.")
    return addresses[0]


def deliver(url, private_ip, body, headers):
    target = destination(url)
    host, port = target.hostname, target.port or 443
    family, address = approve(host, port, private_ip)
    conn = http.client.HTTPSConnection(host, port=port, timeout=4)
    try:
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            raw.settimeout(4)
            raw.connect(address)
            conn.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            conn.request("POST", target.path or "/", body=body, headers=headers)
            response = conn.getresponse()
            # The status is the receipt; never read or store remote response bodies.
            return 200 <= response.status < 300
    finally:
        conn.close()
