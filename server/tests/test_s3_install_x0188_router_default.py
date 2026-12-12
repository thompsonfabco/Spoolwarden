"""RTA-X0188: the router's catch-all server takes no TLS handshake for a name it does not serve, and never offers the
old protocols (nginx takes the protocols of the default server of the address)."""
from __future__ import annotations

from pathlib import Path

ROUTER = Path(__file__).resolve().parents[2] / "install" / "remote" / "mcp-router.conf"    # the router's nginx file


def test_x0188_the_catch_all_server_refuses_the_handshake():
    text = ROUTER.read_text(encoding="utf-8")
    start = text.index("server {")
    block = text[start:text.index("}", start)]
    assert "default_server" in block
    assert "ssl_reject_handshake on;" in block
    assert "ssl_protocols TLSv1.2 TLSv1.3;" in block
