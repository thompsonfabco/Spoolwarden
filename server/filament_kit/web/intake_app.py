"""Phone web intake app (PWA) of the `web` process: add spools by hand or (with ai_intake) from label photos, open a
tapped spool, preset lines.

A port of filament-ops vm/intake.py and intake_static/ (same routes under `<public path>/intake`, same three-tab
page), on the kit's own functions: label reads go through `intake.read_labels` with the reader context
(`intake.read_context`) and the shared daily cap (`ReadCap`, the kit server's own file), writes through the
same `Tools` as the MCP tools, so the rules (dry run first, sealed defaults, tag checks) are the same.

Served twice (the user's decision, 2026-11-09: the phone page is part of the main software): by the kit server
itself at https://<server>:8710/intake on the home network, whatever modules are on, and by the web unit at
<public_url>/intake when the web module is on. Home network only (in the web unit `auth.lan_only` wraps the whole
app; in the kit server every route checks the address and the setup page's Host rule); there is no sign-in (the
owner's choice: the home network is the gate, as in filament-ops). Every POST must carry the app's own Origin.
The page's CSP allows only its own script and style; the script never puts server data into innerHTML.
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import math
import re
import struct
import time
import zlib
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

import anyio
from pydantic import ValidationError
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .. import (__version__, config, demo, event_sink, hubport, intake, inventory, lan, modules, pairing, shared_files,
                storage, storage_api, tagsources)
from .. import audit_read
from ..intake import CapReached, ReadError
from ..spoolman import SpoolmanError
from ..station_client import StationClient
from . import mcp_tools, pages, printers_app
from .errors import Problem, TapChanged
from .mcp_tools import SpoolItem, Tools
from .slots import SlotError

log = logging.getLogger(__name__)

MAX_HINT = 2000
EXPORT_MAX = 20 * 1024 * 1024        # a CSV passed on to a phone: larger is refused, not cut
STATIC = Path(__file__).parent / "static"

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
                               "connect-src 'self'; manifest-src 'self'; frame-ancestors 'none'; form-action 'self'; "
                               "base-uri 'none'",
    "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin", "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff"}


def icon_png(size: int = 180) -> bytes:
    """Home-screen icon: a filament spool (rings) drawn without image libraries."""
    rows, c = [], (size - 1) / 2
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            d = ((x - c) ** 2 + (y - c) ** 2) ** 0.5 / c
            if d > 0.86 or d < 0.2:
                px = (24, 28, 36)
            elif d > 0.78 or d < 0.3:
                px = (210, 214, 222)  # flanges and hub
            else:
                px = (46, 140, 214) if int(d * 40) % 2 else (58, 156, 230)  # windings
            row += bytes(px)
        rows.append(bytes(row))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


def _num(b: dict, key: str) -> float | None:
    """An optional number field (the phone sends the input's text): blank is None; NaN/infinity are refused."""
    v = b.get(key)
    if v in (None, ""):
        return None
    try:
        if isinstance(v, bool):
            raise ValueError
        n = float(v)
    except (TypeError, ValueError):
        raise Problem(f"{key} must be a number", key) from None
    if not math.isfinite(n):
        raise Problem(f"{key} must be a number", key)
    return n


def _ids(b: dict) -> list[int]:
    ids = b.get("ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise Problem("ids must be a list of Spoolman filament ids")
    return ids


def _text(b: dict, key: str, *, required: bool = True) -> str:
    v = b.get(key)
    if v is None and not required:
        return ""
    if not isinstance(v, str) or (required and not v.strip()):
        raise Problem(f"{key} must be text", key)
    return v.strip()


class KitCap:
    """The kit server's daily label-read cap, taken and refunded through its API: the web unit may not write the
    kit's reads.json (no kit file is writable by its user). A 429 from the kit is the cap reached. One read per KitCap: `take` keeps the
    kit's single-use ticket, and `refund` gives back that read only (the kit refuses any other refund)."""

    def __init__(self, kit):
        self.kit, self.ticket = kit, None

    def take(self) -> None:
        from .slots import SlotError
        try:
            self.ticket = self.kit.post("/api/intake/cap/take", {}).get("ticket")
        except SlotError as e:
            if e.code == "daily_cap" or e.http == 429:
                raise CapReached(str(e)) from None
            raise

    def refund(self) -> None:
        ticket, self.ticket = self.ticket, None
        if ticket:
            self.kit.post("/api/intake/cap/refund", {"ticket": ticket})


def _app_name(shared: dict) -> str:
    """The product name from the string catalogue (shared_static/strings.js, generated from strings/en.json)."""
    m = re.search(r'^\s*"app_name":\s*("(?:[^"\\]|\\.)*")', shared.get("strings.js", b"").decode("utf-8"), re.M)
    return json.loads(m.group(1)) if m else "Hub"   # only when shared_static is missing


def _colours(shared: dict) -> dict:
    """Every theme's (surface, bg) in light and dark, {look: {"light": (surface, bg), "dark": (surface, bg)}}, read from
    the generated tokens.css: Console's light colours are on plain `:root` and its dark ones on `:root[data-theme="dark"]`;
    another theme's on `:root[data-look="x"]` and `:root[data-look="x"][data-theme="dark"]`. A dark block holds only what
    changes, so a colour it lacks is the light one."""
    css = shared.get("tokens.css", b"").decode("utf-8")

    def block(head: str) -> dict:
        m = re.search("^" + re.escape(head) + r" \{(.*?)^\}", css, re.M | re.S)
        return dict(re.findall(r"^\s*--(bg|surface):\s*(#[0-9a-fA-F]{3,8});", m.group(1), re.M)) if m else {}
    out = {}
    for look in config.LOOKS:
        sel = ":root" if look == "console" else f':root[data-look="{look}"]'
        light, dark = block(sel), block(sel + '[data-theme="dark"]' if look != "console" else ':root[data-theme="dark"]')
        out[look] = {"light": (light.get("surface", "#181c24"), light.get("bg", "#181c24")),
                     "dark": (dark.get("surface", light.get("surface", "#181c24")),
                              dark.get("bg", light.get("bg", "#181c24")))}
    return out


class IntakeApp:
    def __init__(self, tools: Tools, *, public_url: str | None, lan_cidrs, claude=None, kit_api=None, host_ok=None,
                 push: bool = True, host_refusal=None, store_process: str | None = None):
        """`public_url`: the web unit's address (its Origin is the only one a POST may carry); None in the kit server,
        where the page is opened by the server's own names and a POST carries that same page's Origin. `host_ok`
        (the kit server): the setup page's Host rule, checked with the address on every route. `push`: the Printers
        tab's alerts (only one process sends them: the web unit)."""
        self.tools, self.claude = tools, claude
        # the intake history lives in the kit server's state: only the page the kit server serves itself (no public
        # URL: home network, this process) records and shows it; the web module's page is another process and user
        self.history = public_url is None
        self._store_process = store_process or ("web" if public_url else "service")
        self.nets = lan.parse_lan(lan_cidrs)
        u = urlparse(public_url) if public_url else None
        self.origin = f"{u.scheme}://{u.netloc}" if u else None
        self.base = (u.path.rstrip("/") if u else "") + "/intake"  # as the browser sees it (nginx strips it)
        self.host_ok = host_ok
        self.host_refusal = host_refusal    # the kit server: the setup page's refusal text (its names, the Settings fix)
        self.static = {n: (STATIC / n).read_bytes() for n in ("app.js", "app.css", "printers.js", "signin.js", "labels.js")}
        self.shared = shared_files.load()   # served at <base>/shared/<file>; the sprite goes inline in the page
        self.icon = icon_png()
        self.icon_512 = icon_png(512)
        self.app_name = _app_name(self.shared)
        self.colours = _colours(self.shared)    # {look: {"light": (surface, bg), "dark": (surface, bg)}} of every theme
        self.tag_cache: dict = {}
        self._kit_cache: dict = {}          # name -> (when, answer): what the page reads of the Hub on every load
        self.station: list = [None, None]  # [url, StationClient]
        cfg = tools.cfg()
        self._kit = kit_api         # the kit server's API (slots.KitApi), made when first needed
        self.printers = None        # the Printers tab: only with the printers module on
        if "printers" in modules.enabled(cfg):
            self.printers = printers_app.PrintersApp(
                self, kit_api, push_on=push and (cfg.get("web") or {}).get("push") is True)

    @property
    def kit(self):
        if self._kit is None:
            from .slots import KitApi
            self._kit = KitApi()
        return self._kit

    def routes(self) -> list[Route]:
        rs = self._routes()
        if self.host_ok is None:
            return rs
        return [Route(r.path, self._guarded(r.endpoint), methods=sorted(r.methods - {"HEAD"})) for r in rs]

    def _guarded(self, fn):
        """The kit server: every route (the page, its assets and its API) answers the home network only, by the
        server's own names (setup_page.host_ok), as the web unit's outer wrapper does there."""
        async def route(request: Request):
            if self._public_asset(request.scope["path"]):
                return await fn(request)
            page = request.method == "GET" and request.scope["path"].rstrip("/") == "/intake"
            if not self._lan(request):
                if page:
                    return self._refusal(request)
                return JSONResponse({"error": "home network only"}, 403)
            if not self.host_ok(request):
                text = self.host_refusal() if self.host_refusal else "open this page by the server's own name or address"
                if page:
                    return self._refusal(request, reason=text)
                return JSONResponse({"error": text}, 403)
            return await fn(request)
        return route

    @staticmethod
    def _public_asset(path: str) -> bool:
        """The files the refusal page links (pages.PUBLIC_*): no data in them, so any address may have them."""
        return path in {f"/intake/shared/{n}" for n in pages.PUBLIC_SHARED} | {f"/intake/{n}" for n in pages.PUBLIC_OWN}

    def _refusal(self, request: Request, reason: str | None = None) -> HTMLResponse:
        """The refusal page, status 403: outside the home network, or `reason` for a refused address."""
        client = request.client.host if request.client else ""
        return HTMLResponse(pages.refusal(self.shared, self.base, client, reason=reason), 403, headers=HEADERS)

    def _origin_ok(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        if self.origin:
            return origin == self.origin
        return bool(origin) and origin == f"https://{request.headers.get('host', '')}"

    def _routes(self) -> list[Route]:
        return [Route(p, fn, methods=m) for p, fn, m in (
            ("/intake", self.page, ["GET"]), ("/intake/app.js", self.asset, ["GET"]),
            ("/intake/app.css", self.asset, ["GET"]), ("/intake/printers.js", self.asset, ["GET"]),
            ("/intake/labels.js", self.asset, ["GET"]),
            ("/intake/labels", self.labels_page, ["GET"]),            # the print page
            ("/intake/labels/page.css", self.labels_paper, ["GET"]),  # its paper, per size
            ("/intake/sw.js", self.service_worker, ["GET"]),   # scope is the app; static script, no session cookie needed
            ("/intake/signin.js", self.asset, ["GET"]),   # the sign-in page's Show button (auth.py, web unit)
            ("/intake/shared/{name}", self.shared_asset, ["GET"]),
            ("/intake/icon.png", self.icon_route, ["GET"]),
            ("/intake/icon-512.png", self.icon_512_route, ["GET"]),
            ("/intake/manifest-light.webmanifest", self.manifest_light, ["GET"]),
            # the old address: phones that added the web app to their home screen before 0.6 still ask for it
            ("/intake/manifest.webmanifest", self.manifest_light, ["GET"]),
            ("/intake/manifest-dark.webmanifest", self.manifest_dark, ["GET"]),
            ("/intake/api/read", self.api(self.read), ["POST"]), ("/intake/api/add", self.api(self.add), ["POST"]),
            ("/intake/api/tag", self.api(self.tag), ["GET"]), ("/intake/api/find", self.api(self.find), ["GET"]),
            ("/intake/api/filaments", self.api(self.filaments), ["GET"]),
            ("/intake/api/vendors", self.api(self.vendors), ["GET"]),
            ("/intake/api/open", self.api(self.open), ["POST"]),
            ("/intake/api/spools", self.api(self.spools_list), ["GET"]),
            ("/intake/api/spools/{id:int}", self.api(self.spool_get), ["GET"]),
            ("/intake/api/spools/{id:int}", self.api(self.spool_edit), ["POST"]),
            ("/intake/api/spools/{id:int}/return", self.api(self.spool_return), ["POST"]),
            ("/intake/api/storage", self.api(self.storage_get), ["GET"]),
            # the twins of the Hub's events and alerts routes: answered by the Hub, through this app's channel
            ("/intake/api/events", self.api(self.events_twin), ["GET"]),
            ("/intake/api/alerts", self.api(self.alerts_twin), ["GET"]),
            ("/intake/api/alerts", self.api(self.alerts_patch), ["PATCH"]),
            ("/intake/api/spools/low", self.api(self.spools_low_twin), ["GET"]),
            ("/intake/api/storage-use", self.api(self.storage_use_twin), ["GET"]),
            ("/intake/api/share-corrections", self.api(self.share_corrections_twin), ["GET"]),
            # history and data: the activity list, Undo, the health history, analytics and the three downloads of a phone
            ("/intake/api/activity", self.api(self.activity_twin), ["GET"]),
            ("/intake/api/events/{event}/undo", self.api(self.undo_twin), ["POST"]),
            ("/intake/api/health", self.api(self.health_twin), ["GET"]),
            ("/intake/api/analytics", self.api(self.analytics_twin), ["GET"]),
            ("/intake/api/export/{name}", self.api(self.export_twin), ["GET"]),
            ("/intake/api/presets", self.api(self.presets), ["GET"]),
            ("/intake/api/parents", self.api(self.parents), ["GET"]),
            ("/intake/api/line_add", self.api(self.line_add), ["POST"]),
            ("/intake/api/line_new", self.api(self.line_new), ["POST"]),
            ("/intake/api/generate", self.api(self.generate), ["POST"]),
            ("/intake/api/updates", self.api(self.updates), ["GET"]),
            ("/intake/api/updates_accept", self.api(self.updates_accept), ["POST"]),
            ("/intake/api/restore_deleted", self.api(self.restore_deleted), ["POST"]),
            # the Hub at a glance and the owner's own catalog entries: each passes the kit route on unchanged
            ("/intake/api/hub", self.api(self.hub_get), ["GET"]),
            ("/intake/api/voice", self.api(self.voice_get), ["GET"]),
            ("/intake/api/voice", self.api(self.voice_patch), ["PATCH"]),
            ("/intake/api/voice/test", self.api(self.voice_test), ["POST"]),
            # languages, labels and the demo: each passes the kit route on unchanged
            ("/intake/api/languages", self.api(self.languages_twin), ["GET"]),
            ("/intake/api/strings/{name}", self.api(self.strings_twin), ["GET"]),
            ("/intake/api/spools/{id:int}/label.svg", self.api(self.label_twin), ["GET"]),
            ("/intake/api/demo/leave", self.api(self.demo_leave), ["POST"]),
            ("/intake/api/library/local", self.api(self.library_list), ["GET"]),
            ("/intake/api/library/local", self.api(self.library_add), ["POST"]),
            ("/intake/api/library/local/{id}/remove", self.api(self.library_remove), ["POST"]))] + (
                self.printers.routes() if self.printers else []) + (self._history_routes() if self.history else [])

    # ---------- the intake history (intake_history.py; the kit's own page only, see __init__) ----------
    def _history_routes(self) -> list[Route]:
        return [Route(p, self.api(self._hist(fn)), methods=m) for p, fn, m in (
            ("/intake/api/history", self.history_list, ["GET"]),
            ("/intake/api/history/{hid}", self.history_get, ["GET"]),
            ("/intake/api/history/{hid}/photos/{n:int}", self.history_photo, ["GET"]),
            ("/intake/api/history/{hid}/revise", self.history_revise, ["POST"]),
            ("/intake/api/history/{hid}/apply", self.history_apply, ["POST"]),
            ("/intake/api/history/{hid}/undo", self.history_undo, ["POST"]),
            ("/intake/api/label-reader/corrections", self.corrections_list, ["GET"]),
            ("/intake/api/label-reader/corrections/{cid}/remove", self.corrections_remove, ["POST"]))]

    @staticmethod
    def _hist(fn):
        from .. import intake_history

        async def route(request: Request):
            try:
                return await fn(request)
            except intake_history.HistoryError as e:
                return JSONResponse({"error": str(e), "code": e.code}, e.status)
        return route

    def _ai(self) -> bool:
        return {"ai_intake", "local_intake"} & modules.enabled(self.tools.cfg()) != set()

    async def history_list(self, request: Request):
        from .. import intake_history
        return await anyio.to_thread.run_sync(intake_history.list_records, self._ai())

    async def history_get(self, request: Request):
        from .. import intake_history
        return await anyio.to_thread.run_sync(intake_history.get, request.path_params["hid"])

    async def history_photo(self, request: Request):
        from .. import intake_history
        thumb = request.query_params.get("size") == "thumb" or request.query_params.get("thumb") == "1"
        fn = intake_history.photo_thumb if thumb else intake_history.photo
        data = await anyio.to_thread.run_sync(fn, request.path_params["hid"], request.path_params["n"])
        return Response(data, media_type="image/jpeg", headers=intake_history.photo_headers(data, thumb=thumb))

    async def history_revise(self, request: Request):
        from .. import intake, intake_history
        body = await self._body(request)

        def run() -> dict:
            if not self._ai():
                raise intake_history.HistoryError(409, "ai_off", "Label reading is off on this Hub: "
                                                                 "edit the values by hand")
            cap = KitCap(self.kit)              # a revision by Claude is a read: the kit's daily cap

            def charge():
                cap.take()
                return refund

            def refund():
                try:
                    cap.refund()
                except Exception as e:  # noqa: BLE001 - best effort
                    log.warning("cap refund failed: %s", e)
            try:
                return intake_history.revise(self.tools.sm, request.path_params["hid"], body.get("note"),
                                             body.get("item"), client=self.claude, charge=charge)
            except intake.ReadError as e:
                if e.refund is not None and e.code in ("unreachable", "api_error"):
                    e.refund()
                raise
        return await anyio.to_thread.run_sync(run)

    async def history_apply(self, request: Request):
        from .. import intake_history
        b = await self._body(request)
        if b.get("proposal") is not None and not isinstance(b.get("proposal"), str):
            raise intake_history.HistoryError(400, "bad_request", "proposal must be the id a revision gave")
        return await anyio.to_thread.run_sync(lambda: intake_history.apply(
            self.tools.sm, request.path_params["hid"], proposal=b.get("proposal"), item=b.get("item"),
            values=b.get("values") if b.get("proposal") is None else None, spool_ids=b.get("spool_ids"),
            device="phone web app"))

    async def history_undo(self, request: Request):
        from .. import intake_history
        b = await self._body(request)
        return await anyio.to_thread.run_sync(intake_history.undo, self.tools.sm, request.path_params["hid"],
                                              b.get("revision"))

    # the corrections waiting to be shared: the list and Remove; Send now is on the Hub page
    @staticmethod
    async def _corr_call(fn, *a):
        from .. import reader_corrections

        def run():
            return fn(config.load(), *a)
        try:
            return await anyio.to_thread.run_sync(run)
        except reader_corrections.CorrectionsError as e:
            return JSONResponse({"error": str(e), "code": e.code, **e.extra}, e.status)

    async def corrections_list(self, request: Request):
        from .. import reader_corrections
        return await self._corr_call(reader_corrections.waiting)

    async def corrections_remove(self, request: Request):
        from .. import reader_corrections
        return await self._corr_call(reader_corrections.remove, request.path_params["cid"])

    # ---------- home network ----------
    def _lan(self, request: Request) -> bool:
        return lan.is_lan(request.client.host if request.client else "", self.nets)

    def _html(self, body: str, status: int = 200, app: bool = False, lang: str = "en",
              strings_src: str | None = None) -> HTMLResponse:
        b = html.escape(self.base, quote=True)
        name = html.escape(self.app_name, quote=True)
        look = self._look()
        light, dark = self.colours[look]["light"][0], self.colours[look]["dark"][0]
        return HTMLResponse(
            f"<!doctype html><html lang={html.escape(lang, quote=True)} data-look={look}><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1,viewport-fit=cover'>"
            "<meta name=color-scheme content='light dark'>"
            f"<meta name=theme-color content='{light}' media='(prefers-color-scheme: light)'>"
            f"<meta name=theme-color content='{dark}' media='(prefers-color-scheme: dark)'>"
            f"<meta name=apple-mobile-web-app-capable content=yes><meta name=apple-mobile-web-app-title content='{name}'>"
            "<meta name=apple-mobile-web-app-status-bar-style content=default>"
            f"<title>{name}</title>"
            # the design, platform mapping: manifest and icon, then the appearance script before any stylesheet, then tokens, components, own
            f"<link rel=manifest href='{b}/manifest-light.webmanifest'><link rel=apple-touch-icon href='{b}/icon.png'>"
            f"<script src='{b}/shared/theme-init.js'></script>"
            f"<link rel=stylesheet href='{b}/shared/tokens.css'><link rel=stylesheet href='{b}/shared/components.css'>"
            f"<link rel=stylesheet href='{b}/app.css'>"
            # the catalogue and the shared script load before the page's own scripts (the shell turns the title into
            # "<Page title> · <Hub name>")
            + body + ((pages.strings_scripts(self.base, strings_src)       # English first, then the language in use
                       + f"<script src='{b}/shared/components.js'></script>"
                       + ("" if not self.printers else f"<script src='{b}/shared/hls.min.js'></script><script src='{b}/printers.js'></script>")
                       + f"<script src='{b}/app.js'></script>") if app else ""),
            status_code=status, headers=self.headers())

    def headers(self) -> dict:
        """The page headers. With the Printers tab the CSP also allows `media-src 'self' blob:;` (the HLS camera in a
        <video> via MediaSource); without it the CSP is exactly the intake app's."""
        h = dict(HEADERS)
        if self.printers:
            h["Content-Security-Policy"] = h["Content-Security-Policy"].replace(
                "connect-src 'self';", "connect-src 'self'; media-src 'self' blob:;")
        return h

    def _hub_page(self, request: Request) -> str:
        """The Hub page's address as this page was opened (https://<hub>:8710/setup; the page route has already checked
        the name against the Hub's rule); empty on the public address."""
        host = request.headers.get("host", "")
        if self.origin or not host:
            return ""
        return f"https://{host}/setup"

    def _shell(self, request: Request) -> str:
        cfg = self.tools.cfg()
        st = self.tools.storage_list()
        data = {"base": self.base, "locations": json.dumps([x.name for x in st.locations]),
                "sealed": st.sealed_location().name, "auto": mcp_tools._placement_text(st),
                "picks": json.dumps([x.name for x in st.locations if x.fill == storage.MATERIALS]),
                # label photos with either reader: Claude (ai_intake) or the local reader (local_intake)
                "ai": "1" if {"ai_intake", "local_intake"} & modules.enabled(cfg) else "0",
                "printers": "1" if self.printers else "0",
                "push": "1" if self.printers and self.printers.push_on else "0",
                "history": "1" if self.history else "0",
                "hub": cfg.get("server_name") or "", "hub-page": self._hub_page(request),
                "presets": "1" if "presets" in modules.enabled(cfg) else "0",
                "spool-edit": "1"}   # the spool read and edit routes below
        if self._demo_on():
            data["demo"] = "1"       # the banner of the design, components on every screen
        if not data["hub-page"]:
            del data["hub-page"]
        attrs = " ".join(f"data-{k}='{html.escape(v, quote=True)}'" for k, v in data.items())
        return f"<body {attrs}>{shared_files.sprite_inline(self.shared)}<div id=app></div></body>"

    # ---------- the page's language and the demo ----------
    LANG_CODE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?")
    LABEL_SIZES = ("62x29", "50x30", "a4-63x34", "a4-70x37", "letter-66x25")
    LABEL_IDS = re.compile(r"[1-9]\d{0,8}(?:,[1-9]\d{0,8}){0,99}")          # whole numbers of 1 or more, as the refusal says
    # 's sentences the string catalogue does not hold yet (the keys file names them for ); the catalogue's own text wins (D13)
    STUB_TEXTS = {"labels_bad_size": "The size must be 62x29, 50x30, a4-63x34, a4-70x37 or letter-66x25.",
                  "labels_bad_ids": "Give the spool numbers as ids=<n,n,...>, whole numbers of 1 or more.",
                  "web_answer_too_large": "The Hub's answer is too large to pass on.",
                  "language_not_found": "There is no such language."}

    def _say(self, key: str, **values: str) -> str:
        """A text of the catalogue the pages load (pages.text), or its stub until the catalogue has the key."""
        cat = pages.catalogue(self.shared)
        return pages.text(cat if key in cat else {**cat, key: self.STUB_TEXTS[key]}, key, **values)

    def _refuse(self, code: str, key: str, status: int = 400) -> JSONResponse:
        """A refusal in the twins' shape, {error: code, message: sentence}."""
        return JSONResponse({"error": code, "message": self._say(key)}, status)

    def home_address(self) -> str:
        """The Hub's home address, `https://<name>.local[:port]`: what the Hub puts in a label's code (labels.home_address of
        the host's own name and the Hub's port, no port for 443). This unit runs on the Hub's machine and reads the same
        settings, so the print page names the address the codes really hold."""
        port = self.tools.cfg().get("port", hubport.FALLBACK_PORT)
        return f"https://{pairing.short_hostname()}.local{hubport.url_port(port)}"

    def _cached_kit(self, name: str, path: str, ttl: float):
        """The Hub's answer to `path`, kept `ttl` seconds; the last answer (or None) while the Hub does not answer."""
        now = time.monotonic()
        hit = self._kit_cache.get(name)
        if hit and now - hit[0] < ttl:
            return hit[1]
        try:
            data = self.kit.get(path)
        except Exception:  # noqa: BLE001 - the page still opens: English, no banner
            data = hit[1] if hit else None
        self._kit_cache[name] = (now, data)
        return data

    def _language_for(self, request: Request) -> str:
        """The language this phone's page is in: the choice kept on the phone (the cookie `spoolwarden_lang`, which the page sets
        beside its `localStorage` key), else the phone's own language when the Hub has that pack, else the Hub's. English is
        always inside the product, so a phone that asks for English costs the Hub no question."""
        want = request.cookies.get("spoolwarden_lang", "")
        accepted = [c for c in (p.split(";")[0].strip().lower() for p in request.headers.get("accept-language", "").split(","))
                    if c and c != "*"]
        if want == "en" or (want in ("", "auto") and accepted[:1] and accepted[0].split("-")[0] == "en"):
            return "en"
        data = self._cached_kit("languages", "/api/languages", 60)
        rows = data.get("languages") if isinstance(data, dict) else None
        have = {l["code"].lower(): l["code"] for l in rows or []
                if isinstance(l, dict) and l.get("installed") and isinstance(l.get("code"), str)
                and self.LANG_CODE.fullmatch(l["code"].lower())}
        if want.lower() in have:
            return have[want.lower()]
        for code in accepted:
            if code in have:
                return have[code]
            if code.split("-")[0] == "en":
                return "en"
            if code.split("-")[0] in have:
                return have[code.split("-")[0]]
        hub = (data.get("hub") if isinstance(data, dict) else None) or ""
        return have.get(hub.lower(), "en")

    def _strings_src(self, lang: str) -> str | None:
        return None if lang == "en" else f"{self.base}/api/strings/{lang}.js"

    def _demo_on(self) -> bool:
        data = self._cached_kit("hub", "/api/hub", 10)      # the Hub's own object carries `demo`; the web token may read it
        return isinstance(data, dict) and data.get("demo") is True

    @staticmethod
    def _is_store_unavailable(exc: BaseException) -> bool:
        try:
            from ..enterprise.store.errors import RoleCheckError, SchemaIncompatibleError, StoreUnavailable
            return isinstance(exc, (StoreUnavailable, RoleCheckError, SchemaIncompatibleError))
        except Exception:  # noqa: BLE001
            return False

    def _db_unavailable_page(self) -> HTMLResponse:
        return HTMLResponse(pages.db_unavailable(self.shared, self.base), 503, headers=HEADERS)

    @staticmethod
    def _db_unavailable_json() -> JSONResponse:
        from ..station.page import catalogue_text

        msg = catalogue_text(
            "ent_db_unavailable_banner",
            "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
        )
        return JSONResponse(
            {"error": "ent_db_unavailable", "code": "ent_db_unavailable", "message": msg},
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )

    @staticmethod
    def _rel_path(request: Request) -> str | None:
        root_path = (request.scope.get("root_path") or "").rstrip("/")
        raw_path = request.scope["path"]
        if root_path and not (raw_path == root_path or raw_path.startswith(root_path + "/")):
            return None
        return raw_path[len(root_path):] if root_path else raw_path

    def _public_policy(self):
        """Read `ctx.public_policy()` via this unit's read handle (`sw_web_r` or `sw_service_r`).
        Returns None when the Enterprise module is off, or in the kit service when break-glass is active (the web
        unit never reads that switch: revision 5 §10.2); propagates `StoreUnavailable` / `RestorePendingError` so
        callers answer HTTP 503 `ent_db_unavailable` (§10.1)."""
        cfg = self.tools.cfg()
        if "enterprise" not in modules.enabled(cfg):
            return None
        from ..enterprise.store import break_glass
        if self._store_process != "web" and break_glass.is_active():
            return None
        from ..enterprise import store
        return store.get(self._store_process).read.public_policy()

    def _enterprise_login_required(self) -> bool:
        pub = self._public_policy()
        return pub is not None and "multiuser_login" in pub.toggles_on

    @staticmethod
    def _builtin_permissions(role_id: str) -> dict[str, int] | None:
        from ..enterprise import rbac
        role = rbac.BUILTIN_ROLES.get(role_id)
        if role is None:
            return None
        sec_levels = role.get("sections", {})
        fn_overrides = role.get("functions", {})
        return {
            fn: int(fn_overrides.get(fn, sec_levels.get(sec, rbac.NA)))
            for sec, fns in rbac.SECTIONS.items()
            for fn in fns
        }

    def _session_user(self, request: Request) -> dict | None:
        from ..enterprise.sessions import SESSION_COOKIE
        tok = request.cookies.get(SESSION_COOKIE)
        if not tok:
            return None
        from ..enterprise import store
        from ..enterprise.store.errors import RoleCheckError, SchemaIncompatibleError, StoreUnavailable
        token_hash = hashlib.sha256(tok.encode("utf-8")).digest()
        try:
            with store.get(self._store_process).read.user(token_hash) as (_tx, row):
                if row is None:
                    return None
                restrictions = tuple(row.restrictions)
                perms = self._builtin_permissions(row.role_id) or {}
                principal = None
                try:
                    from ..enterprise.auth.types import Principal
                    principal = Principal.from_session(row, perms)
                except Exception:  # noqa: BLE001
                    principal = None
                return {
                    "id": row.user_id,
                    "session_id": row.session_id,
                    "username": row.username,
                    "source": row.source,
                    "role": row.role_id,
                    "role_admin_class": bool(row.role_admin_class),
                    "kind": row.kind,
                    "client_type": row.client_type,
                    "auth_method": row.auth_method,
                    "amr": list(row.amr),
                    "aal": int(row.aal),
                    "phishing_resistant": bool(row.phishing_resistant),
                    "restrictions": list(restrictions),
                    "must_change_password": "change_password" in restrictions,
                    "mfa_enroll_required": "enrol_factor" in restrictions,
                    "mfa_enrolled": bool(row.has_second_factor),
                    "mfa_satisfied": int(row.aal) >= 2,
                    "sealed": bool(row.sealed),
                    "policy_version": int(row.policy_version),
                    "active": True,
                    "principal": principal,
                }
        except (StoreUnavailable, RoleCheckError, SchemaIncompatibleError):
            raise
        except Exception:  # noqa: BLE001 - invalid/expired session cookie -> None
            return None

    @staticmethod
    def _emit_auth_denied(path: str, method: str, actor: dict) -> None:
        try:
            event_sink.emit("auth.denied", {"type": "hub", "id": path}, {"method": method, "path": path}, actor=actor)
        except Exception:
            pass

    @staticmethod
    def _rbac_denied(user: dict, method: str, path: str, *,
                     toggles_on: frozenset[str] | set[str] | None = None) -> bool:
        from ..enterprise import rbac
        if toggles_on is not None:
            if not ("multiuser_login" in toggles_on or "rbac" in toggles_on):
                return False
        else:
            from ..enterprise import policy
            toggles = policy.get_toggles()
            if not (toggles.get("multiuser_login") or toggles.get("rbac")):
                return False
        perm = rbac.route_permission(method, path)
        if perm is None:
            return True
        fn_key, need = perm
        role_id = str(user.get("role") or "")
        builtin_perms = IntakeApp._builtin_permissions(role_id)
        if builtin_perms is not None:
            return builtin_perms.get(fn_key, rbac.NA) < need
        return not rbac.allows(role_id, fn_key, need)

    @staticmethod
    def _step_up_denied(user: dict, method: str, path: str) -> dict | None:
        """`signin.step_up_requirement` for the session's principal on this route (None: no step-up needed). A session
        whose principal could not be built counts as aal 1 signed in long ago, so any floor or freshness refuses it."""
        from ..enterprise import policy, rbac
        from ..enterprise.auth import signin
        perm = rbac.route_permission(method, path)
        if perm is None:
            return None
        fn_key, need = perm
        if need < rbac.RW:
            return None         # the floors and freshness are rules on changes (step_up_requirement: level RW)
        principal = user.get("principal")
        if principal is None:
            from datetime import datetime, timezone
            from types import SimpleNamespace
            principal = SimpleNamespace(
                type="user", source=str(user.get("source") or "local"),
                assurance=SimpleNamespace(aal=int(user.get("aal") or 1),
                                          auth_time=datetime.fromtimestamp(0, tz=timezone.utc)),
            )
        return signin.step_up_requirement(fn_key, need, principal, policy.load_policy())

    @staticmethod
    def _login_redirect(request: Request) -> RedirectResponse:
        target = request.url.path + (("?" + request.url.query) if request.url.query else "")
        return RedirectResponse(f"/auth/login?next={quote(target or '/intake', safe='/')}", status_code=302)

    async def _check_page_access(self, request: Request) -> tuple[dict | None, Response | None]:
        if not self._lan(request):
            return None, self._refusal(request)
        user = None
        try:
            pub = await anyio.to_thread.run_sync(self._public_policy)
        except Exception as exc:  # noqa: BLE001
            if self._is_store_unavailable(exc):
                return None, self._db_unavailable_page()
            raise
        if pub is not None and "multiuser_login" in pub.toggles_on:
            try:
                user = await anyio.to_thread.run_sync(self._session_user, request)
            except Exception as exc:  # noqa: BLE001
                if self._is_store_unavailable(exc):
                    return None, self._db_unavailable_page()
                raise
            if user is None:
                if self.origin is not None:
                    client = request.client.host if request.client else ""
                    return None, HTMLResponse(
                        pages.refusal(
                            self.shared,
                            self.base,
                            client,
                            reason="sign in required — open the Hub Setup Console to sign in",
                        ),
                        401,
                        headers=HEADERS,
                    )
                return None, self._login_redirect(request)
            if user.get("role_admin_class"):
                try:
                    ip_denied = await anyio.to_thread.run_sync(self._admin_allowlist_denied, request)
                except Exception as exc:  # noqa: BLE001
                    if self._is_store_unavailable(exc):
                        return None, self._db_unavailable_page()
                    raise
                if ip_denied:
                    return None, self._refusal(request, reason="admin IP not allowed")
            rel_path = self._rel_path(request) or request.scope["path"]
            user_restrictions = tuple(user.get("restrictions") or ())
            if user_restrictions:
                from ..enterprise.auth import restrictions as auth_restrictions
                if not auth_restrictions.allowed_during_restriction(
                    "web_intake", request.method, rel_path, user_restrictions
                ):
                    code = auth_restrictions.denial_code(user_restrictions)
                    if code == "must_change_password":
                        return None, self._refusal(request, reason="password change required")
                    if code == "mfa_enroll_required":
                        return None, self._refusal(request, reason="MFA enrollment required")
                    return None, self._refusal(request, reason=code)
            request.state.user = user
            if user.get("principal") is not None:
                request.state.principal = user["principal"]
        return user, None

    async def page(self, request: Request):
        user, denied = await self._check_page_access(request)
        if denied is not None:
            return denied
        lang = await anyio.to_thread.run_sync(self._language_for, request)
        if user is not None:
            with event_sink.acting({"type": "user", "id": user["id"], "name": user["username"]}):
                return self._html(await anyio.to_thread.run_sync(self._shell, request), app=True, lang=lang,
                                  strings_src=self._strings_src(lang))
        return self._html(await anyio.to_thread.run_sync(self._shell, request), app=True, lang=lang,
                          strings_src=self._strings_src(lang))

    async def labels_page(self, request: Request):
        """The print page: the size choice, the labels the Hub draws, the line about the printed address and Print."""
        _user, denied = await self._check_page_access(request)
        if denied is not None:
            return denied
        ids, size = request.query_params.get("ids", ""), request.query_params.get("size", "62x29")
        if not self.LABEL_IDS.fullmatch(ids) or size not in self.LABEL_SIZES:
            text = self._say("labels_bad_ids" if not self.LABEL_IDS.fullmatch(ids) else "labels_bad_size")
            return HTMLResponse(html.escape(text), 400, headers=HEADERS)
        lang = await anyio.to_thread.run_sync(self._language_for, request)

        def shown() -> tuple[str, bool]:
            try:
                address = self.home_address()
            except Exception:  # noqa: BLE001 - no address the Hub gives: the page names the one it was opened at
                address = ""
            return address, self._demo_on()
        address, demo = await anyio.to_thread.run_sync(shown)
        body = pages.labels_body(self.base, ids, size, self._strings_src(lang), self.shared, address=address, demo=demo)
        return self._html(body, lang=lang)

    async def labels_paper(self, request: Request):
        """The print page's paper for the chosen size: `@page { size: A4; margin: 0 }` and the like."""
        size = request.query_params.get("size", "62x29")
        if size not in self.LABEL_SIZES:
            return self._refuse("bad_request", "labels_bad_size")
        return Response(pages.labels_page_css(size), media_type="text/css",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})

    async def languages_twin(self, request: Request):
        return await self._hub_get("/api/languages")

    async def _raw_pass(self, path: str, media: str, cap: int, headers: dict):
        def fetch() -> bytes:
            _, _, resp = self.kit.raw(path)
            try:
                return resp.read(cap + 1)
            finally:
                resp.close()
        try:
            data = await anyio.to_thread.run_sync(fetch)
        except SlotError as e:
            return self._kit_refusal(e)
        if len(data) > cap:
            return self._refuse("too_large", "web_answer_too_large", 413)
        return Response(data, media_type=media, headers={"X-Content-Type-Options": "nosniff", **headers})

    async def strings_twin(self, request: Request):
        """The texts of an installed language as the pages load them (GET api/strings/<code>.js)."""
        name = request.path_params["name"]
        code = name[:-3] if name.endswith(".js") else ""
        if not self.LANG_CODE.fullmatch(code):
            return self._refuse("not_found", "language_not_found", 404)
        return await self._raw_pass(f"/api/strings/{code}.js", "text/javascript; charset=utf-8", 2 << 20,
                                    {"Cache-Control": "private, max-age=60"})

    async def label_twin(self, request: Request):
        """A spool's label, drawn by the Hub (an image: it runs nothing, and the policy below keeps it so when opened alone)."""
        size = request.query_params.get("size", "62x29")
        if size not in self.LABEL_SIZES:
            return self._refuse("bad_request", "labels_bad_size")
        spool = request.path_params["id"]
        return await self._raw_pass(f"/api/spools/{spool}/label.svg?size={size}", "image/svg+xml", 1 << 20,
                                    {"Cache-Control": "private, no-store",
                                     "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})

    async def demo_leave(self, request: Request):
        """Leave the demo: the Hub's answer, {demo: false}; 409 not_in_demo when it was already off."""
        await self._body(request)
        self._kit_cache.pop("hub", None)
        try:
            return await anyio.to_thread.run_sync(self.kit.post, "/api/demo/leave", {})
        except SlotError as e:
            return self._kit_refusal(e)
        finally:
            # dropped again once the Hub answered: a page load that read the Hub while it was leaving must not keep the banner
            # for the reload that follows
            self._kit_cache.pop("hub", None)

    async def asset(self, request: Request):
        name = request.url.path.rsplit("/", 1)[-1]
        return Response(self.static[name], media_type="text/javascript" if name.endswith(".js") else "text/css",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})

    async def service_worker(self, request: Request):
        """sw.js with the Hub version in its cache name (print alerts and the Printers tab are not needed to serve it).
        Service-Worker-Allowed lets the page register it for the app's own path, so the page at <base> (no slash) is
        in its scope as well as <base>/..."""
        body = (STATIC / "sw.js").read_bytes().replace(b"__VERSION__", __version__.encode())
        return Response(body, media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
                                 "Service-Worker-Allowed": self.base})

    async def shared_asset(self, request: Request):
        return shared_files.response(self.shared, request.path_params["name"])

    async def icon_route(self, request: Request):
        return Response(self.icon, media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    async def icon_512_route(self, request: Request):
        return Response(self.icon_512, media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    def _look(self) -> str:
        """The Hub's default theme now (a change shows on the next page, with no restart)."""
        return config.look(self.tools.cfg())

    def _manifest(self, appearance: str) -> JSONResponse:
        surface, bg = self.colours[self._look()][appearance]
        return JSONResponse({"name": self.app_name, "short_name": self.app_name, "start_url": self.base,
                             "scope": self.base, "display": "standalone", "background_color": bg,
                             "theme_color": surface,
                             "icons": [{"src": self.base + "/icon.png", "sizes": "180x180", "type": "image/png"},
                                       {"src": self.base + "/icon-512.png", "sizes": "512x512", "type": "image/png"}]},
                            media_type="application/manifest+json")

    async def manifest_light(self, request: Request):
        return self._manifest("light")

    async def manifest_dark(self, request: Request):
        return self._manifest("dark")

    def _admin_allowlist_denied(self, request: Request) -> bool:
        cfg = self.tools.cfg()
        if "enterprise" not in modules.enabled(cfg):
            return False
        from .. import enterprise
        from ..setup_page import SetupPage
        pol = enterprise.policy.load_policy()
        allowlist = (pol.get("network") or {}).get("admin_allowlist") or []
        if not allowlist:
            return False
        return not SetupPage._admin_ip_allowed(request, allowlist)

    def api(self, fn):
        async def route(request: Request):
            if not self._lan(request):
                return JSONResponse({"error": "home network only"}, 403)
            if request.method in ("POST", "PATCH") and not self._origin_ok(request):
                return JSONResponse({"error": "bad origin"}, 403)
            user = None
            try:
                pub = await anyio.to_thread.run_sync(self._public_policy)
            except Exception as exc:  # noqa: BLE001
                if self._is_store_unavailable(exc):
                    return self._db_unavailable_json()
                raise
            if pub is not None and "multiuser_login" in pub.toggles_on:
                try:
                    user = await anyio.to_thread.run_sync(self._session_user, request)
                except Exception as exc:  # noqa: BLE001
                    if self._is_store_unavailable(exc):
                        return self._db_unavailable_json()
                    raise
                if user is None:
                    return JSONResponse({"error": "session_expired", "code": "session_expired",
                                         "message": "sign in required"}, 401)
                if user.get("role_admin_class"):
                    try:
                        ip_denied = await anyio.to_thread.run_sync(self._admin_allowlist_denied, request)
                    except Exception as exc:  # noqa: BLE001
                        if self._is_store_unavailable(exc):
                            return self._db_unavailable_json()
                        raise
                    if ip_denied:
                        return JSONResponse({"error": "admin_ip_denied"}, 403)
                # the path the router matched (the scope's), never the URL's text; one outside the root path is refused
                rel_path = self._rel_path(request)
                if rel_path is None:
                    return JSONResponse({"error": "forbidden", "message": "insufficient permission"}, 403)
                user_restrictions = tuple(user.get("restrictions") or ())
                if user_restrictions:
                    from ..enterprise.auth import restrictions as auth_restrictions
                    if not auth_restrictions.allowed_during_restriction(
                        "web_intake", request.method, rel_path, user_restrictions
                    ):
                        code = auth_restrictions.denial_code(user_restrictions)
                        if code == "must_change_password":
                            return JSONResponse({"error": "password_change_required"}, 403)
                        if code == "mfa_enroll_required":
                            return JSONResponse({"error": "mfa_enroll_required", "mfa_enroll_required": True}, 403)
                        return JSONResponse({"error": code}, 403)
                if rel_path.startswith("/intake/api/"):
                    try:
                        denied = await anyio.to_thread.run_sync(
                            lambda: self._rbac_denied(user, request.method, rel_path, toggles_on=pub.toggles_on)
                        )
                    except Exception as exc:  # noqa: BLE001
                        if self._is_store_unavailable(exc):
                            return self._db_unavailable_json()
                        raise
                    if denied:
                        actor = {"type": "user", "id": user["id"], "name": user["username"]}
                        await anyio.to_thread.run_sync(self._emit_auth_denied, rel_path, request.method, actor)
                        return JSONResponse({"error": "forbidden", "message": "insufficient permission"}, 403)
                    # the policy's step-up (admin_min_aal on admin-class functions, freshness) holds here as on the Kit API
                    # and the Hub page: the handlers act through this app's own device token, which has none
                    try:
                        step_up = await anyio.to_thread.run_sync(
                            lambda: self._step_up_denied(user, request.method, rel_path)
                        )
                    except Exception as exc:  # noqa: BLE001
                        if self._is_store_unavailable(exc):
                            return self._db_unavailable_json()
                        raise
                    if step_up is not None:
                        from ..enterprise.auth import signin
                        return JSONResponse(signin.step_up_body(step_up), 403, headers={"Cache-Control": "no-store"})
                request.state.user = user
                if user.get("principal") is not None:
                    request.state.principal = user["principal"]
            try:
                if user is not None:
                    with event_sink.acting({"type": "user", "id": user["id"], "name": user["username"]}):
                        res = await fn(request)
                else:
                    res = await fn(request)
                if isinstance(res, Response):      # a stream or a binary (the Printers tab's camera and events)
                    return res
                return JSONResponse(res, headers={"Cache-Control": "no-store"})
            except CapReached as e:
                return JSONResponse({"error": str(e)}, 429)
            except ReadError as e:
                return JSONResponse({"error": e.message, "read_id": e.read_id}, 502)
            except Exception as e:  # noqa: BLE001 - a refusal is shown on the phone; a crash is logged only
                if self._is_store_unavailable(e):
                    return self._db_unavailable_json()
                from .. import http_body
                if isinstance(e, http_body.BodyTooLarge):
                    return JSONResponse({"error": "too_large", "message": http_body.too_large_text()}, 413)
                if isinstance(e, http_body.BadBody):
                    return JSONResponse({"error": str(e)}, 400)
                text = mcp_tools.error_text(e)
                if text is None:
                    log.exception("intake %s", request.url.path)
                    return JSONResponse({"error": "Something went wrong on the Hub. The details are in its log."}, 500)
                status = 409 if type(e).__name__ in ("TagConflict", "TapChanged") or isinstance(e, demo.DemoError) else 400
                field = getattr(e, "field", None)           # the body key a refusal is about, when it is about one
                problems = getattr(e, "problems", None)     # a refused add: every problem, with its item and field
                return JSONResponse({"error": text, **({"field": field} if isinstance(field, str) else {}),
                                     **({"code": e.code} if isinstance(e, (TapChanged, demo.DemoError)) else {}),
                                     **({"problems": problems} if isinstance(problems, list) else {})}, status)
        return route

    async def _body(self, request: Request) -> dict:
        from .. import http_body
        return await http_body.read_json_object(request, http_body.DEFAULT_JSON_CAP)

    def _station(self) -> StationClient | None:
        url = (self.tools.cfg().get("station") or {}).get("url")
        if not url:
            return None
        if self.station[0] != url:
            self.station[:] = [url, StationClient(url)]
        return self.station[1]

    def _orders(self) -> list[dict] | None:
        """The kit's order history for the prompt; a kit that cannot give it (down, or this unit unpaired) gives
        [] (the prompt says the history is unavailable) and the read goes on."""
        from .slots import SlotError
        try:
            return self.kit.get("/api/intake/orders").get("orders")
        except SlotError as e:
            log.warning("orders: the kit server did not give the order history: %s", e)
            return []

    # ---------- label photos -> items (Claude) ----------
    async def read(self, request: Request):
        if not {"ai_intake", "local_intake"} & modules.enabled(self.tools.cfg()):
            raise Problem("Label reading is off on this Hub")
        async with request.form(max_files=intake.MAX_PHOTOS, max_fields=10) as form:
            photos = []
            for i, f in enumerate(form.getlist("photos")):
                if isinstance(f, UploadFile):
                    photos.append((f.filename or f"photo{i}", await f.read(intake.MAX_PHOTO_BYTES + 1)))
            hint = form.get("hint") or ""
        images = intake.check_photos(photos)
        hint = (hint if isinstance(hint, str) else "")[:MAX_HINT]

        def run() -> dict:
            cfg = self.tools.cfg()
            cap = KitCap(self.kit)                  # the kit's cap, through its API: only for a cloud read

            def charge():
                cap.take()
                return refund

            def refund():
                try:
                    cap.refund()
                except Exception as e:  # noqa: BLE001 - best effort
                    log.warning("cap refund failed: %s", e)
            ctx = intake.read_context(cfg, self.tools.sm, self._station(), orders_from=self._orders)
            try:
                return intake.read_labels(self.tools.sm, images, hint, None, self.claude, **ctx,
                                          charge=charge, stash=bool(self.history))
            except intake.ReadError as e:
                # Claude was the last reader and never answered: the read goes back, as the station's path does
                if e.refund is not None and e.code in ("unreachable", "api_error"):
                    e.refund()
                raise
        return await anyio.to_thread.run_sync(run)

    # ---------- writes ----------
    async def add(self, request: Request):
        body = await self._body(request)
        items = []
        problems = []                                   # every refusal, with its item index and the item's own key
        for i, raw in enumerate(body.get("items") or []):
            if not isinstance(raw, dict):
                problems.append({"item": i, "field": None, "message": "each item must be an object"})
                continue
            it = {k: v for k, v in raw.items() if k in SpoolItem.model_fields and v not in ("", None)}
            if it.get("price_per_kg"):  # keep the read's order-based line unless the user changed the price
                ppk = float(it["price_per_kg"])
                if not str(it.get("price_line") or "").startswith(f"Price: ${ppk:g}/kg"):
                    it["price_line"] = f"Price: ${ppk:g}/kg - entered in the web app"
            else:
                it.pop("price_line", None)
            try:
                items.append(mcp_tools.item_dict(SpoolItem.model_validate(it)))
            except ValidationError as e:
                for err in e.errors():
                    loc = err.get("loc", ())
                    where = ".".join(str(x) for x in loc)
                    problems.append({"item": i, "field": str(loc[0]) if loc else None,
                                     "message": f"{it.get('vendor')} {it.get('name')}: {where} {err.get('msg')}"})
        if problems:
            raise inventory.ItemsInvalid(problems[0]["message"], problems)
        if not items:
            raise Problem("no items", "items")
        dry = bool(body.get("dry_run", True))
        single_opened = sum(it["count"] for it in items) == 1 and items[0].get("sealed") is False
        link = body.get("link_tag") if single_opened and isinstance(body.get("link_tag"), str) else None
        read_id = body.get("read_id") if isinstance(body.get("read_id"), str) else None

        def run() -> dict:
            out = self.tools.add_spools(items, dry, link, with_saved=True)
            saved = out.pop("saved", [])
            tag = out.pop("tag", None)
            if not out.get("dry") and self.history:     # the kit's own page: the kit's state is this process's
                from .. import intake_history
                hid = intake_history.record_save(saved, source="web", device="phone web app", read_id=read_id, tag=tag)
                if hid:
                    out["history_id"] = hid
            return out
        return await anyio.to_thread.run_sync(run)

    async def tag(self, request: Request):
        def run() -> dict:
            st = self._station()
            state = None
            if st is not None:
                try:
                    state = st.state()
                except Exception:  # noqa: BLE001 - a dead station only hides the scale
                    state = None
            t = tagsources.latest(self.tools.cfg()) or {}
            key = (t.get("nfc_id"), t.get("read_at_unix"))
            if self.tag_cache.get("key") != key:  # the Spoolman lookup only when a new tap arrives
                self.tag_cache = {"key": key, "text": self.tools.tag_state()["text"]}
            return {"nfc_id": t.get("nfc_id"), "read_at": t.get("read_at_unix"), "age_seconds": t.get("age_seconds"),
                    "reader": t.get("reader"), "text": self.tag_cache["text"],
                    "scale": tagsources.scale_weight(state)}
        return await anyio.to_thread.run_sync(run)

    async def find(self, request: Request):
        q = request.query_params
        offset, limit = inventory.page_args(q)
        return await anyio.to_thread.run_sync(self.tools.find_spools, q.get("q", ""), q.get("sealed") == "1", None,
                                              offset, limit if limit is not None else mcp_tools.MAX_FILAMENTS)

    async def filaments(self, request: Request):  # the manual add's existing-filament picker
        offset, limit = inventory.page_args(request.query_params)
        rows = await anyio.to_thread.run_sync(inventory.filaments, self.tools.sm, request.query_params.get("q", ""))
        rows, paging = inventory.page(rows, offset, limit)
        return {"filaments": rows, **paging}

    async def vendors(self, request: Request):
        return {"vendors": await anyio.to_thread.run_sync(inventory.vendors, self.tools.sm)}

    async def open(self, request: Request):
        b = await self._body(request)
        if not isinstance(b.get("spool"), int) or isinstance(b.get("spool"), bool):
            raise Problem("spool must be a spool id", "spool")
        loc = b.get("location")
        nfc = b.get("nfc_id")
        if nfc is not None and not isinstance(nfc, str):
            raise Problem("nfc_id must be text", "nfc_id")
        kw = dict(spool=b["spool"], location=loc if isinstance(loc, str) and loc.strip() else None,
                  gross=_num(b, "gross"), humidity=_num(b, "humidity"), dry_run=bool(b.get("dry_run", True)),
                  nfc_id=nfc or None, read_at=_num(b, "read_at"),      # the tap the page looked at; both optional
                  check_tap=any(k in b and b[k] is None for k in ("nfc_id", "read_at")))   # a key sent as null: the page saw no tag
        return await anyio.to_thread.run_sync(lambda: self.tools.open_spool(**kw))

    @staticmethod
    def _no_spool(request: Request) -> JSONResponse:
        return JSONResponse({"error": f"spool {request.path_params['id']} was not found"}, 404)

    async def spool_get(self, request: Request):
        try:
            spool = await anyio.to_thread.run_sync(self.tools.sm.get, f"spool/{request.path_params['id']}")
        except SpoolmanError as e:
            if e.status == 404:
                return self._no_spool(request)
            raise
        return {"spool": spool, "view": inventory.spool_view(spool)}

    async def spool_edit(self, request: Request):
        """Preview (dry_run, the default) or save a new weight, a move, or mark empty: the app's PATCH api/spools/{id}
        with the same body and reply, through the same checks, and a location must be one the Hub lists."""
        b = await self._body(request)
        loc = b.get("location")
        if loc is not None and (not isinstance(loc, str) or not loc.strip()):
            raise Problem("location must be text", "location")
        for key in ("empty", "dry_run"):
            if b.get(key) is not None and not isinstance(b[key], bool):
                raise Problem(f"{key} must be true or false", key)
        home = b.get("home")        # the home of a checked-out spool: a listed storage location
        if home is not None and (not isinstance(home, str) or not home.strip()):
            raise Problem("home must be text", "home")

        def run() -> dict:
            st = self.tools.storage_list()
            return inventory.edit_spool(
                self.tools.sm, request.path_params["id"], gross=_num(b, "gross"), remaining=_num(b, "remaining"),
                location=loc, empty=bool(b.get("empty")), dry=b.get("dry_run") is not False,
                locations=inventory.known_locations(self.tools.sm, st.choosable()), rules=st, home=home)
        try:
            return await anyio.to_thread.run_sync(run)
        except inventory.NotCheckedOut as e:
            return JSONResponse({"error": str(e), "code": "not_checked_out"}, 409)
        except SpoolmanError as e:
            if e.status == 404:
                return self._no_spool(request)
            raise

    async def spools_list(self, request: Request):
        """The twin of GET api/spools: `q`, `sealed`, `filter` (sealed, opened, loaded, low, checked_out), `offset` and `limit`; the
        rows carry their `view`, and `filters` names the filters this Hub applies (an answer without it is an older Hub)."""
        q = request.query_params
        offset, limit = inventory.page_args(q)
        try:
            rows = await anyio.to_thread.run_sync(inventory.listing, self.tools.sm, q.get("q", ""),
                                                  q.get("sealed") == "1", q.get("filter", ""))
        except inventory.FilterError as e:
            raise Problem(str(e), "filter") from None
        rows, paging = inventory.page(rows, offset, limit)
        return {"spools": rows, **paging, "filters": inventory.filter_names()}

    async def spool_return(self, request: Request):
        """The twin of POST api/spools/{id}/return: the Hub's answer, a refusal as the kit gives it ({error: code, message}; 409
        not_checked_out). The Hub tells a Klipper printer too, so this goes through the Hub, not Spoolman; the spool answered
        carries its `view`, as the app's sheet reads it."""
        spool = request.path_params["id"]
        try:
            out = await anyio.to_thread.run_sync(self.kit.post, f"/api/spools/{spool}/return", {})
        except SlotError as e:
            return self._kit_refusal(e)
        if isinstance(out, dict) and isinstance(out.get("spool"), dict) and isinstance(out.get("view"), dict):
            out = {**out, "spool": {**out["spool"], "view": out["view"]}}
        if isinstance(out, dict) and out.get("printer_notified") is False:
            out = {**out, "note": self._say("spools_return_printer_not_told")}
        return out

    async def storage_get(self, request: Request):
        """The twin of the app's GET api/storage: the same data (storage_api.view), under this app's base."""
        def run() -> dict:
            return storage_api.view(self.tools.storage_list(), storage_api.taken_or_unknown(self.tools.sm))
        return await anyio.to_thread.run_sync(run)

    EVENT_PARAMS = ("since", "since_at", "kinds", "limit", "newest", "alert", "client")
    EVENT_WAIT_MAX = 20.0       # the channel to the Hub gives up after 30 s: a longer wait cannot be passed on

    @staticmethod
    def _kit_refusal(e) -> JSONResponse:
        """The Hub's refusal, or its silence, as the kit answers one: {error: code, message: sentence}."""
        st = e.http
        answered = isinstance(st, int) and 400 <= st < 600 and st != 401
        extra = {"field": e.field} if getattr(e, "field", None) else {}
        return JSONResponse({"error": e.code or ("refused" if answered else "unreachable"), "message": str(e), **extra},
                            st if answered else 502)

    async def _hub_get(self, path: str):
        """GET `path` from the Hub with this app's pairing; the Hub's refusal or its silence as the JSON error it is."""
        try:
            return await anyio.to_thread.run_sync(self.kit.get, path)
        except SlotError as e:
            return self._kit_refusal(e)

    async def _hub_get_as_user(self, request: Request, path: str):
        """`_hub_get` for a feed: a signed-in user's own session goes to the Hub in place of this app's pairing, so the
        Hub's read opens in that user's context (v_auditor.event at auditor level, else v_self.event); nobody signed
        in, the pairing as before. The Hub refusing the session answers 401 with its code."""
        tok = None
        if getattr(request.state, "user", None) is not None:
            from ..enterprise.sessions import SESSION_COOKIE
            tok = request.cookies.get(SESSION_COOKIE) or None
        if tok is None:
            return await self._hub_get(path)
        try:
            return await anyio.to_thread.run_sync(lambda: self.kit.get(path, bearer=tok))
        except SlotError as e:
            if e.http == 401:
                return JSONResponse({"error": e.code or "session_expired", "message": str(e)}, 401)
            return self._kit_refusal(e)

    async def _filter_audit_events(self, request: Request, res):
        """With the Enterprise module on, strip the security events unless the signed-in user's role holds
        enterprise.audit read (audit_read.may_read), whatever the toggles: without multi-user login nobody is signed
        in here, so nobody on the phone reads them (F-076)."""
        if not isinstance(res, dict):
            return res

        def _can_read_audit() -> bool:
            if "enterprise" not in modules.enabled(self.tools.cfg()):
                return True
            return audit_read.may_read(getattr(request.state, "user", None))

        if not await anyio.to_thread.run_sync(_can_read_audit):
            audit_read.strip(res)
        return res

    async def events_twin(self, request: Request):
        """The twin of GET api/events: the Hub's answer, for the parameters the Hub's route has."""
        q = {k: request.query_params[k] for k in self.EVENT_PARAMS if k in request.query_params}
        try:
            wait = min(max(float(request.query_params["wait"]), 0.0), self.EVENT_WAIT_MAX)
            q["wait"] = f"{wait:g}"
        except (KeyError, ValueError):
            pass
        res = await self._hub_get_as_user(request, "/api/events" + ("?" + urlencode(q) if q else ""))
        return await self._filter_audit_events(request, res)

    async def alerts_twin(self, request: Request):
        return await self._hub_get("/api/alerts")

    async def alerts_patch(self, request: Request):
        return await self._voice_send(request, self.kit.patch, "/api/alerts")

    async def spools_low_twin(self, request: Request):
        return await self._hub_get("/api/spools/low")

    async def storage_use_twin(self, request: Request):
        return await self._hub_get("/api/storage-use")

    async def share_corrections_twin(self, request: Request):
        return await self._hub_get("/api/intake/share-corrections")

    # ----- history and data: each passes one Hub route on, with the parameters that route has and no others -----
    ACTIVITY_PARAMS = ("subject", "actor", "kinds", "since", "limit", "newest")
    EVENT_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
    EXPORT_SETS = {"usage": "usage.csv", "recent": "recent.csv", "spoolman-spools": "spoolman-spools.csv"}   # the sets a phone may download

    @staticmethod
    def _bad(text: str) -> JSONResponse:
        return JSONResponse({"error": text}, 400)

    async def activity_twin(self, request: Request):
        """The twin of `GET api/events?activity=1`: what was done, with who did it and whether it can be put back."""
        q = {k: request.query_params[k] for k in self.ACTIVITY_PARAMS if k in request.query_params}
        if "newest" in q:
            if not q["newest"].isdigit() or int(q["newest"]) < 1:
                return self._refuse("bad_request", "activity_newest_number")
            if "since" in q:
                return self._refuse("bad_request", "activity_since_or_newest")
            q["newest"] = str(min(int(q["newest"]), 200))
        else:
            if "limit" in q and not q["limit"].isdigit():
                return self._refuse("bad_request", "activity_limit_number")
            q["limit"] = str(min(int(q.get("limit") or 50), 200))
        res = await self._hub_get_as_user(request, "/api/events?" + urlencode({"activity": "1", **q}))
        return await self._filter_audit_events(request, res)

    async def undo_twin(self, request: Request):
        """Put one action back; the Hub's refusal ("changed_since", "too_old", "already_undone", "not_undoable") keeps its code."""
        event = request.path_params["event"]
        if not self.EVENT_ID.fullmatch(event):
            return self._bad("that is not an event id")
        try:
            return await anyio.to_thread.run_sync(self.kit.post, f"/api/events/{quote(event, safe='')}/undo", {})
        except SlotError as e:
            return self._kit_refusal(e)

    async def health_twin(self, request: Request):
        days = request.query_params.get("days", "7")
        if days not in ("7", "30"):
            return self._bad("days is 7 or 30")
        return await self._hub_get(f"/api/health?days={days}")

    async def analytics_twin(self, request: Request):
        q = {}
        months = request.query_params.get("months")
        if months is not None:
            if not months.isdigit() or not 1 <= int(months) <= 13:
                return self._bad("months is 1 to 13")
            q["months"] = months
        printer = request.query_params.get("printer")
        if printer:
            if not self.EVENT_ID.fullmatch(printer):
                return self._bad("that is not a printer id")
            q["printer"] = printer
        return await self._hub_get("/api/analytics" + ("?" + urlencode(q) if q else ""))

    async def export_twin(self, request: Request):
        """A CSV file of the Hub's, passed on as a download (usage, recent, Spoolman's spools); no other set leaves through a phone."""
        name = request.path_params["name"]
        key = name[:-4] if name.endswith(".csv") else ""
        if key not in self.EXPORT_SETS:
            return JSONResponse({"error": "not_found", "message": "no such file"}, 404)
        q = {}
        if key == "usage":
            days, printer = request.query_params.get("days"), request.query_params.get("printer")
            if days is not None:
                if not re.fullmatch(r"\d{1,3}", days):
                    return self._bad("days must be a number")
                q["days"] = days
            if printer:
                if not self.EVENT_ID.fullmatch(printer):
                    return self._bad("that is not a printer id")
                q["printer"] = printer

        def fetch() -> bytes:
            _, _, resp = self.kit.raw(f"/api/export/{name}" + ("?" + urlencode(q) if q else ""))
            try:
                return resp.read(EXPORT_MAX + 1)
            finally:
                resp.close()
        try:
            data = await anyio.to_thread.run_sync(fetch)
        except SlotError as e:
            return self._kit_refusal(e)
        if len(data) > EXPORT_MAX:
            return JSONResponse({"error": "too_large", "message": "that file is too large to pass on"}, 413)
        return Response(data, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{self.EXPORT_SETS[key]}"', "Cache-Control": "no-store"})

    async def hub_get(self, request: Request):
        return await self._hub_get("/api/hub")

    # the Weigh Station's voice: each passes the kit route on. The kit lets this unit's token change it, and that token
    # is the same on the public address, so the change and the test are refused there, here
    VOICE_API = "/api/voice"

    async def voice_get(self, request: Request):
        return await self._hub_get(self.VOICE_API)

    async def _voice_send(self, request: Request, send, path: str):
        if self.origin is not None:
            from ..station.page import catalogue_text
            return JSONResponse({"error": "home_only", "message": catalogue_text("voice_change_at_home", "Change this at home.")}, 403)
        b = await self._body(request)
        try:
            return await anyio.to_thread.run_sync(send, path, b)
        except SlotError as e:
            return self._kit_refusal(e)

    async def voice_patch(self, request: Request):
        return await self._voice_send(request, self.kit.patch, self.VOICE_API)

    async def voice_test(self, request: Request):
        return await self._voice_send(request, self.kit.post, f"{self.VOICE_API}/test")

    async def library_list(self, request: Request):
        return await self._hub_get("/api/library/local")

    async def library_add(self, request: Request):
        b = await self._body(request)
        return await anyio.to_thread.run_sync(self.kit.post, "/api/library/local/form", b)

    async def library_remove(self, request: Request):
        await self._body(request)
        return await anyio.to_thread.run_sync(self.kit.delete, "/api/library/local/" + quote(request.path_params["id"], safe=""))

    async def presets(self, request: Request):
        return await anyio.to_thread.run_sync(self.tools.preset_status)

    async def parents(self, request: Request):
        return await anyio.to_thread.run_sync(self.tools.find_parents, request.query_params.get("q", ""))

    async def line_add(self, request: Request):
        b = await self._body(request)
        line, ids = _text(b, "line"), _ids(b)
        return await anyio.to_thread.run_sync(self.tools.add_filaments_to_line, line, ids)

    async def line_new(self, request: Request):
        b = await self._body(request)
        args = (_text(b, "name"), _text(b, "vendor"), _ids(b), _text(b, "orca_parent", required=False),
                _text(b, "bs_template"))
        return await anyio.to_thread.run_sync(self.tools.add_line, *args)

    async def generate(self, request: Request):
        return await anyio.to_thread.run_sync(self.tools.generate)

    async def updates(self, request: Request):
        return await anyio.to_thread.run_sync(self.tools.preset_updates)

    async def updates_accept(self, request: Request):
        b = await self._body(request)
        return await anyio.to_thread.run_sync(self.tools.accept_preset_updates, b.get("stamp"), b.get("names"))

    async def restore_deleted(self, request: Request):
        await self._body(request)
        return await anyio.to_thread.run_sync(self.tools.restore_deleted_presets)
