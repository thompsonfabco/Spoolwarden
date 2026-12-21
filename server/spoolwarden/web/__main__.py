"""Run the web unit: `python -I -m spoolwarden.web` (filament-kit-web.service).

Plain HTTP on 127.0.0.1:<web.port>, one worker: the remote module's nginx router owns TLS and the public port and
forwards here. The client address comes from X-Forwarded-For (which nginx overwrites), trusted from 127.0.0.1 only,
so the LAN-only checks see the real caller.
"""
from __future__ import annotations

import logging
import sys

import uvicorn

from .. import config, logging_cfg, modules, moved_store, station_client
from . import slots
from .app import NotConfigured, build_app

log = logging.getLogger("spoolwarden.web")

TRUSTED_PROXY = "127.0.0.1"


def uvicorn_options(cfg: dict) -> dict:
    return {"host": "127.0.0.1", "port": int(cfg["web"]["port"]), "proxy_headers": True,
            "forwarded_allow_ips": TRUSTED_PROXY, "server_header": False,
            "log_level": logging_cfg.normalize(cfg.get("log_level")), "workers": 1,
            "access_log": False}    # no request lines in the journal: see the kit server's serve_options


def kit_api_at_start(cfg: dict):
    """With the printers module on, the printer tools use the kit server's API: pair with it now (or reuse the
    saved token), so an earlier unpair is healed by this start and a failure shows in the log."""
    kit = slots.KitApi()
    station_client.use_hub(kit)    # the station pairing and pins, when the Hub keeps them
    if "printers" not in modules.enabled(cfg):
        return None
    try:
        kit.ensure_paired()
    except Exception as e:  # noqa: BLE001 - the rest of the unit works without printer slots
        log.error("cannot pair with the kit server for the printer slot tools: %s: %s", type(e).__name__, e)
    return kit


def main() -> int:
    moved_store.name_process("web")     # moved stores are read under the web unit's own role
    cfg = config.load_for_start(config.paths().web)
    logging_cfg.configure(cfg)
    try:
        kit = kit_api_at_start(cfg)
        app = build_app(cfg, kit_api=kit)
    except NotConfigured as e:
        print(f"spoolwarden web: {e}", file=sys.stderr)
        return 1 if config.START_SHORT.is_set() else 2     # 2 is never restarted; short settings are tried again
    if not config.START_SHORT.is_set():
        uvicorn.run(app, **uvicorn_options(cfg))
        return 0
    server = uvicorn.Server(uvicorn.Config(app, **uvicorn_options(cfg)))
    again = config.when_settings_return(lambda: setattr(server, "should_exit", True))
    server.run()
    return 1 if again.is_set() else 0      # 1: systemd starts it again, with all of its settings


if __name__ == "__main__":
    sys.exit(main())
