"""Neither server writes request lines to the journal: a query string or path can hold the PC sync's Bambu Studio user
id (PUT /api/sync/live?user_id=...) or a printer's serial."""
from __future__ import annotations

import asyncio
import logging
import re
import socket
import time
from pathlib import Path

import pytest
import uvicorn

from spoolwarden import __main__ as kit_main

PKG = Path(kit_main.__file__).parent


async def _app(scope, receive, send):
    pass


def _check(options: dict) -> None:
    assert options["access_log"] is False
    cfg = uvicorn.Config(_app, **{k: v for k, v in options.items() if not k.startswith("ssl_")})
    assert cfg.access_log is False
    cfg.configure_logging()
    # uvicorn's own way to silence it: the logger has no handler left and passes nothing up
    log = logging.getLogger("uvicorn.access")
    assert log.handlers == [] and log.propagate is False


def test_the_kit_server_has_no_access_log():
    _check(kit_main.serve_options({"port": 8710}, Path("/nowhere")))


def test_the_web_unit_has_no_access_log():
    pytest.importorskip("mcp")          # the web extra
    from spoolwarden.web import __main__ as web_main
    _check(web_main.uvicorn_options({"web": {"port": 8101}}))


def test_the_web_units_options_say_so_without_the_web_extra():
    src = (PKG / "web" / "__main__.py").read_text(encoding="utf-8")
    body = src[src.index("def uvicorn_options"):]
    assert re.search(r'"access_log": False', body[:body.index("\n\n")])


def test_no_other_uvicorn_server_starts_with_its_default_access_log():
    starters = [p.relative_to(PKG).as_posix() for p in PKG.rglob("*.py")
                if "uvicorn.run(" in p.read_text(encoding="utf-8") or "uvicorn.Config(" in p.read_text(encoding="utf-8")]
    assert sorted(starters) == ["__main__.py", "native_inventory_service.py", "port_handoff.py", "web/__main__.py"]


def test_port_handoff_uses_the_hub_logging_and_proxy_restrictions(monkeypatch):
    from fakes import serving
    from spoolwarden import port_handoff

    seen = []

    async def capture(server, *, sockets):
        seen.append(server.config)

    monkeypatch.setattr(uvicorn.Server, "serve", capture)
    monkeypatch.setattr(port_handoff.config, "load", lambda: {"port": 8443})
    parent, child = socket.socketpair()
    with parent, child, serving.bind() as listener:
        parent.sendall(port_handoff._INIT.pack(8443, b"a" * 32, time.monotonic() + 10))
        asyncio.run(port_handoff.serve_child(listener, child))

    config, = seen
    assert config.access_log is False
    assert config.proxy_headers is False
    assert config.log_config is None


def test_native_inventory_service_starts_on_loopback_without_access_logs(monkeypatch, tmp_path):
    import sys
    from spoolwarden import native_inventory_service

    seen = {}
    monkeypatch.setattr(sys, "argv", ["native_inventory_service", str(tmp_path / "inventory.db")])
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: seen.update(options))
    native_inventory_service.main()
    assert seen["host"] == "127.0.0.1" and seen["proxy_headers"] is False
    _check(seen)
