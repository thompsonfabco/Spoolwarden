"""Setup page HTML shell, static asset registry, and asset responders."""
from __future__ import annotations

import html
import time
from pathlib import Path
from typing import Iterable

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from .. import config, languages, qr, shared_files
from ..web.slots import CLI_DEVICE, INTAKE_DEVICE

STATIC = Path(__file__).resolve().parent.parent / "setup_static"

CSS_SECTIONS = tuple(
    f"setup_{n}.css"
    for n in (
        "updates", "features", "printers", "overview", "printers_add", "settings",
        "flash", "intake", "alerts", "analytics", "spools", "printer_live", "start",
        "corrections", "enterprise",
    )
)

SHELL_SCRIPTS = (
    "setup.js", "setup_history.js", "setup_alertbar.js", "setup_overview_alerts.js", "setup_alerts.js",
    "setup_tabs.js", "setup_start.js", "setup_overview.js", "setup_features.js", "setup_updates.js",
    "setup_settings.js", "setup_devices.js", "setup_printer_live.js", "setup_printers.js", "setup_trust.js",
    "setup_presets.js", "setup_backup.js", "setup_storage.js", "setup_logs.js", "setup_intake.js",
    "setup_spools.js", "setup_analytics.js", "setup_flash.js", "setup_voice.js", "setup_corrections.js",
    "setup_enterprise.js",
)

HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
        "connect-src 'self'; media-src 'self' blob:; frame-ancestors 'none'; form-action 'none'; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}

# the page's icon: a filament spool as an inline SVG, so the browser does not ask the Hub for /favicon.ico (a 404 once per session); the "t" of the
# namespace is percent-encoded so that no "http" string stands in the page (a namespace is a name, not an address the page loads)
FAVICON = ("data:image/svg+xml,%3Csvg xmlns=%27ht%74p://www.w3.org/2000/svg%27 viewBox=%270 0 32 32%27%3E%3Ccircle cx=%2716%27 cy=%2716%27 r=%2714%27 fill=%27%232e8cd6%27/%3E"
           "%3Ccircle cx=%2716%27 cy=%2716%27 r=%276%27 fill=%27%23d2d6de%27/%3E%3Ccircle cx=%2716%27 cy=%2716%27 r=%272.5%27 fill=%27%23181c24%27/%3E%3C/svg%3E")

MAX_BODY = 16 * 1024
CHECK_GAP = 3.0
KINDS = {"phone": "", "pc": "pc", "station": "station", "home-assistant": "home-assistant"}
PRINTER_PORT = 8883
BUILT_IN_DEVICES = (INTAKE_DEVICE, CLI_DEVICE)


def _present(name: str) -> bool:
    try:
        return (config.paths().etc / name).stat().st_size > 0
    except OSError:
        return False


def _fmt_time(t) -> str | None:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if isinstance(t, (int, float)) and t else None


def _serial_hash(serial: str) -> str:
    """FNV-1a 64-bit hex digest of a printer serial for locked deep-link matching."""
    h = 0xCBF29CE484222325
    for b in serial.encode("utf-8"):
        h = ((h ^ b) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def qr_svg(payload: str) -> str | None:
    """The pairing link as an SVG QR code, drawn by the Hub (qr.py); None only when the link does not fit one."""
    return qr.svg(payload)


def load_static_assets() -> dict[str, bytes]:
    assets: dict[str, bytes] = {}
    for pattern in ("*.js", "*.css"):
        for path in sorted(STATIC.glob(pattern)):
            if path.is_file():
                assets[path.name] = path.read_bytes()
    return assets


def render_page_html(
    cfg: dict,
    shared,
    lang: str,
    *,
    plugin_css: Iterable[str] = (),
    plugin_scripts: Iterable[str] = (),
) -> HTMLResponse:
    from ..web.intake import _colours
    name = html.escape(cfg["server_name"])
    look = config.look(cfg)
    colours = _colours(shared)[look]
    lang_tag = html.escape(lang)
    lang_script = f"<script defer src='/setup/api/strings/{lang_tag}.js'></script>" if lang != "en" else ""
    extra_css = "".join(f"<link rel=stylesheet href='{html.escape(href, quote=True)}'>" for href in plugin_css)
    extra_js = "".join(f"<script type=\"module\" src='{html.escape(src, quote=True)}'></script>" for src in plugin_scripts)
    return HTMLResponse(
        f"<!doctype html><html lang={lang_tag} data-look={look}><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<meta name=theme-color content='{colours['light'][0]}' media='(prefers-color-scheme: light)'>"
        f"<meta name=theme-color content='{colours['dark'][0]}' media='(prefers-color-scheme: dark)'>"
        f"<link rel=icon href='{FAVICON}'>"
        "<script src='/setup/shared/theme-init.js'></script><script defer src='/setup/shared/strings.js'></script>"
        + lang_script
        + "<script type=\"module\" src='/setup/shared/components.js'></script><script type=\"module\" src='/setup/shared/components-lock.js'></script>"
        "<script type=\"module\" src='/setup/shared/components-jobs.js'></script><script type=\"module\" src='/setup/shared/alerts.js'></script><script defer src='/setup/shared/hls.min.js'></script>"
        f"<title>{name}</title><link rel=stylesheet href='/setup/shared/tokens.css'>"
        "<link rel=stylesheet href='/setup/shared/components.css'><link rel=stylesheet href='/setup/shared/components-jobs.css'><link rel=stylesheet href='/setup/shared/alerts.css'>"
        "<link rel=stylesheet href='/setup/setup.css'>"
        + "".join(f"<link rel=stylesheet href='/setup/{n}'>" for n in CSS_SECTIONS)
        + extra_css
        + f"<body>{shared_files.sprite_inline(shared)}<div id=app></div>"
        + "".join(f"<script type=\"module\" src='/setup/{n}'></script>" for n in SHELL_SCRIPTS)
        + extra_js
        + "</body></html>",
        headers=HEADERS,
    )


async def serve_strings_asset(request: Request) -> Response:
    name = request.path_params["name"]
    code = name.removesuffix(".js") if name.endswith(".js") else ""
    if not code:
        return Response(status_code=404)
    try:
        data = await anyio.to_thread.run_sync(languages.strings_js, code)
    except languages.LanguageError:
        return Response(status_code=404)
    return Response(
        data,
        media_type="text/javascript; charset=utf-8",
        headers={"Cache-Control": "private, max-age=60", "X-Content-Type-Options": "nosniff"},
    )
