"""RTA-X0165 (the rest after the SAML half): the certificate upload and the CA bundle take the declared PEM size
(256 KiB per PEM) end to end. The page takes their bodies (its default cap is 16 KiB), and the root helper takes the
request line for these ops only; every other op keeps the 16 KiB request cap."""
from __future__ import annotations

import json
import os
import socket

import pytest

from spoolwarden.helper import protocol
from spoolwarden.setup_console import enterprise
from spoolwarden.setup_page.app import MAX_BODY

PEM = 256 * 1024                                  # the declared size of one PEM field (context._MAX_PEM_BYTES)
BIG = "-----BEGIN CERTIFICATE-----\n" + ("A" * 64 + "\n") * 3000 + "-----END CERTIFICATE-----\n"   # ~195 KiB


class _Page:
    def __init__(self):
        self.limits = {}   # handler name -> body_limit passed to guard

    def guard(self, fn, write=False, raw=False, body_limit=None):
        self.limits[fn.__name__] = body_limit
        return fn


def _limit(path):
    page = _Page()
    handler = next(h for p, h, m in enterprise.routes(page) if (p, m) == (path, "POST"))
    return page.limits[handler.__name__]


def test_x0165_the_page_takes_three_pems_for_an_upload_and_one_for_a_ca_bundle():
    assert _limit("/enterprise/certs/upload") >= 3 * PEM > MAX_BODY
    assert _limit("/enterprise/certs/ca") >= PEM > MAX_BODY


def _line(op, **fields):
    return json.dumps({"op": op, "code": "12345678", **fields}).encode() + b"\n"


def test_x0165_the_helper_takes_a_large_certificate_upload():
    raw = _line("cert_upload", cert=BIG, key=BIG, chain=BIG).rstrip(b"\n")
    assert len(raw) > protocol.MAX_REQUEST and not protocol.oversized(raw)
    assert not protocol.oversized(_line("cert_ca_bundle", bundle=BIG).rstrip(b"\n"))


def test_x0165_every_other_op_keeps_the_small_cap():
    assert protocol.oversized(_line("check", note=BIG).rstrip(b"\n"))
    assert protocol.oversized(b"x" * (protocol.MAX_REQUEST + 10))          # not JSON: refused as before
    assert protocol.oversized(_line("cert_ca_bundle", bundle=BIG * 3).rstrip(b"\n"))   # above its own cap


def test_x0165_the_pem_fields_take_the_declared_size():
    from spoolwarden.helper.dispatch import _SCHEMAS
    got = protocol.normalise({"op": "cert_upload", "cert": BIG, "key": BIG, "chain": BIG}, _SCHEMAS)
    assert got["cert"] == BIG
    assert protocol.normalise({"op": "cert_ca_bundle", "bundle": BIG}, _SCHEMAS)["bundle"] == BIG
    with pytest.raises(protocol.Refused):
        protocol.normalise({"op": "cert_upload", "cert": "A" * (PEM + 1)}, _SCHEMAS)


@pytest.mark.skipif(os.name != "posix", reason="the helper reads its socket by file descriptor (systemd socket unit)")
def test_x0165_the_socket_read_takes_the_whole_large_line():
    import threading
    a, b = socket.socketpair()
    raw = _line("cert_upload", cert=BIG, key=BIG)
    b.settimeout(10)                                  # a reader that stops early must not hang the sender

    def send():
        try:
            b.sendall(raw)
        except OSError:
            pass
    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    try:
        got = protocol._read_request(a.fileno())
    finally:
        a.close()
        sender.join(15)
        b.close()
    assert got == raw.rstrip(b"\n")
