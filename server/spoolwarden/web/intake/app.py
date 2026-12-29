"""Core `IntakeApp` class assembling state, upload, and route mixins."""
from __future__ import annotations

import html
import json
import logging
from urllib.parse import urlparse

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from ... import config, datastore_mode, demo, event_sink, hubport, lan, modules, moved_store, pairing, shared_files, storage
from ...intake import CapReached, ReadError
from ...inventory import save_request
from ...inventory.save_replay import SaveError
from .. import mcp_tools, pages, printers_app
from ..errors import HubRefusal, TapChanged
from ..mcp_tools import Tools
from ..slots import SlotError
from .routes import IntakeRoutesMixin
from .state import (
    HEADERS,
    JSON_BODY_CAP,
    STATIC,
    IntakeStateMixin,
    _app_name,
    _colours,
    icon_png,
)
from .upload import IntakeUploadMixin

log = logging.getLogger(__name__)


class IntakeApp(IntakeStateMixin, IntakeUploadMixin, IntakeRoutesMixin):
    """Phone web intake app (PWA) served by the kit server and the `web` unit."""

    def __init__(
        self,
        tools: Tools,
        *,
        public_url: str | None,
        lan_cidrs,
        claude=None,
        kit_api=None,
        host_ok=None,
        push: bool = True,
        host_refusal=None,
        store_process: str | None = None,
    ):
        self.tools, self.claude = tools, claude
        self.history = public_url is None
        self._store_process = store_process or ("web" if public_url else "service")
        self.nets = lan.parse_lan(lan_cidrs)
        u = urlparse(public_url) if public_url else None
        self.origin = f"{u.scheme}://{u.netloc}" if u else None
        self.base = (u.path.rstrip("/") if u else "") + "/intake"
        self.host_ok = host_ok
        self.host_refusal = host_refusal
        self.static = {
            **{p.name: p.read_bytes() for p in sorted(STATIC.glob("*.js")) if p.name != "sw.js"},
            "app.css": (STATIC / "app.css").read_bytes(),
        }
        self.shared = shared_files.load()
        self.icon = icon_png()
        self.icon_512 = icon_png(512)
        self.app_name = _app_name(self.shared)
        self.colours = _colours(self.shared)
        self.tag_cache: dict = {}
        self._kit_cache: dict = {}
        self.station: list = [None, None]
        try:
            cfg = tools.cfg()
        except (moved_store.Unreachable, datastore_mode.DatastoreRefused):
            cfg = config.load_bootstrap()     # `modules` from the files; the service restarts once the settings read
        self._kit = kit_api
        self.printers = None
        if "printers" in modules.enabled(cfg):
            self.printers = printers_app.PrintersApp(
                self, kit_api, push_on=push and (cfg.get("web") or {}).get("push") is True
            )

    @property
    def kit(self):
        if self._kit is None:
            from ..slots import KitApi

            self._kit = KitApi()
        return self._kit

    def _asset_routes(self) -> list[Route]:
        base = super()._asset_routes()
        known = {r.path for r in base}
        extra = [
            Route(f"/intake/{name}", self.asset, methods=["GET"])
            for name in sorted(self.static)
            if f"/intake/{name}" not in known
        ]
        return base + extra

    def routes(self) -> list[Route]:
        rs = self._routes()
        if self.host_ok is None:
            return rs
        return [Route(r.path, self._guarded(r.endpoint), methods=sorted(r.methods - {"HEAD"})) for r in rs]

    def _guarded(self, fn):
        async def route(request: Request):
            if self._public_asset(request.scope["path"]):
                return await fn(request)
            is_page = request.method == "GET" and request.scope["path"].rstrip("/") == "/intake"
            if not self._lan(request):
                return self._refusal(request) if is_page else JSONResponse({"error": "home network only"}, 403)
            if not self.host_ok(request):
                text = self.host_refusal() if self.host_refusal else "open this page by the server's own name or address"
                return self._refusal(request, reason=text) if is_page else JSONResponse({"error": text}, 403)
            return await fn(request)

        return route

    @staticmethod
    def _public_asset(path: str) -> bool:
        return path in {f"/intake/shared/{n}" for n in pages.PUBLIC_SHARED} | {f"/intake/{n}" for n in pages.PUBLIC_OWN}

    def _refusal(self, request: Request, reason: str | None = None) -> HTMLResponse:
        client = request.client.host if request.client else ""
        return HTMLResponse(pages.refusal(self.shared, self.base, client, reason=reason), 403, headers=HEADERS)

    def _html(
        self,
        body: str,
        status: int = 200,
        app: bool = False,
        lang: str = "en",
        strings_src: str | None = None,
    ) -> HTMLResponse:
        b = html.escape(self.base, quote=True)
        name = html.escape(self.app_name, quote=True)
        look = self._look()
        light, dark = self.colours[look]["light"][0], self.colours[look]["dark"][0]
        printers_js = (
            f"<script src='{b}/shared/hls.min.js'></script><script type='module' src='{b}/printers.js'></script>"
            if self.printers
            else ""
        )
        scripts = (
            pages.strings_scripts(self.base, strings_src)
            + f"<script type='module' src='{b}/shared/components.js'></script>"
            + printers_js
            + f"<script type='module' src='{b}/app.js'></script>"
        ) if app else ""
        return HTMLResponse(
            f"<!doctype html><html lang={html.escape(lang, quote=True)} data-look={look}><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1,viewport-fit=cover'>"
            "<meta name=color-scheme content='light dark'>"
            f"<meta name=theme-color content='{light}' media='(prefers-color-scheme: light)'>"
            f"<meta name=theme-color content='{dark}' media='(prefers-color-scheme: dark)'>"
            f"<meta name=apple-mobile-web-app-capable content=yes><meta name=apple-mobile-web-app-title content='{name}'>"
            "<meta name=apple-mobile-web-app-status-bar-style content=default>"
            f"<title>{name}</title>"
            f"<link rel=manifest href='{b}/manifest-light.webmanifest'><link rel=apple-touch-icon href='{b}/icon.png'>"
            f"<script src='{b}/shared/theme-init.js'></script>"
            f"<link rel=stylesheet href='{b}/shared/tokens.css'><link rel=stylesheet href='{b}/shared/components.css'>"
            f"<link rel=stylesheet href='{b}/app.css'>"
            + body
            + scripts,
            status_code=status,
            headers=self.headers(),
        )

    def headers(self) -> dict:
        h = dict(HEADERS)
        if self.printers:
            h["Content-Security-Policy"] = h["Content-Security-Policy"].replace(
                "connect-src 'self';", "connect-src 'self'; media-src 'self' blob:;"
            )
        return h

    def _hub_page(self, request: Request) -> str:
        host = request.headers.get("host", "")
        return "" if self.origin or not host else f"https://{host}/setup"

    def _shell(self, request: Request) -> str:
        cfg = self.tools.cfg()
        st = self.tools.storage_list()
        data = {
            "base": self.base,
            "locations": json.dumps([x.name for x in st.locations]),
            "sealed": st.sealed_location().name,
            "auto": mcp_tools._placement_text(st),
            "picks": json.dumps([x.name for x in st.locations if x.fill == storage.MATERIALS]),
            "ai": "1" if {"ai_intake", "local_intake"} & modules.enabled(cfg) else "0",
            "printers": "1" if self.printers else "0",
            "push": "1" if self.printers and self.printers.push_on else "0",
            "history": "1" if self.history else "0",
            "hub": cfg.get("server_name") or "",
            "hub-page": self._hub_page(request),
            "presets": "1" if "presets" in modules.enabled(cfg) else "0",
            "spool-edit": "1",
        }
        if self._demo_on():
            data["demo"] = "1"
        if not data["hub-page"]:
            del data["hub-page"]
        attrs = " ".join(f"data-{k}='{html.escape(v, quote=True)}'" for k, v in data.items())
        return f"<body {attrs}>{shared_files.sprite_inline(self.shared)}<div id=app></div></body>"

    def _say(self, key: str, **values: str) -> str:
        cat = pages.catalogue(self.shared)
        return pages.text(cat if key in cat else {**cat, key: self.STUB_TEXTS[key]}, key, **values)

    def _refuse(self, code: str, key: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"error": code, "message": self._say(key)}, status)

    def home_address(self) -> str:
        port = self.tools.cfg().get("port", hubport.FALLBACK_PORT)
        return f"https://{pairing.short_hostname()}.local{hubport.url_port(port)}"

    async def _body(self, request: Request, cap: int = JSON_BODY_CAP) -> dict:
        from ... import http_body

        return await http_body.read_json_object(request, cap)

    def _handle_api_exception(self, request: Request, exc: Exception) -> JSONResponse:
        from ... import datastore_mode
        if isinstance(exc, SlotError) and exc.is_datastore_refusal:
            return self._kit_refusal(exc)
        refused = datastore_mode.refusal_from(exc)    # a database mode refusal: 503 with its reason (NV13)
        if refused is not None:
            from ...setup_page.refusal_log import log_datastore_refusal
            log_datastore_refusal("intake: ", refused)
            return self._datastore_refusal_json(refused, exc)
        if isinstance(exc, HubRefusal):
            fields = {**exc.fields, "error": exc.fields["message"], "code": exc.fields["error"]}    # as this unit's own refusals
            return JSONResponse(fields, exc.status, headers={"Cache-Control": "no-store"})
        if isinstance(exc, SaveError):
            status, fields = save_request.refusal(exc)
            return JSONResponse({**fields, "error": fields["message"], "code": fields["error"]}, status)
        if isinstance(exc, CapReached):
            return JSONResponse({"error": str(exc)}, 429)
        if isinstance(exc, ReadError):
            return JSONResponse({"error": exc.message, "read_id": exc.read_id}, 502)
        if self._is_store_unavailable(exc):
            return self._db_unavailable_json(exc)
        from ...api.middleware import maintenance_text

        busy = maintenance_text(exc)
        if busy is not None:
            return JSONResponse({"error": busy, "code": "inventory_maintenance"}, 503)
        from ... import http_body

        if isinstance(exc, http_body.BodyTooLarge):
            return JSONResponse({"error": "too_large", "message": http_body.too_large_text()}, 413)
        if isinstance(exc, http_body.BadBody):
            return JSONResponse({"error": str(exc)}, 400)
        text = mcp_tools.error_text(exc)
        if text is None:
            log.exception("intake %s", request.url.path)
            return JSONResponse({"error": "Something went wrong on the Hub. The details are in its log."}, 500)
        status = 409 if type(exc).__name__ in ("TagConflict", "TagReserved", "TapChanged") or isinstance(exc, demo.DemoError) else 400
        field = getattr(exc, "field", None)
        problems = getattr(exc, "problems", None)
        payload = {"error": text}
        if isinstance(field, str):
            payload["field"] = field
        if isinstance(exc, (TapChanged, demo.DemoError)):
            payload["code"] = exc.code
        if isinstance(problems, list):
            payload["problems"] = problems
        return JSONResponse(payload, status)

    def api(self, fn):
        @datastore_mode.one_settings_reading
        async def route(request: Request):
            if not self._lan(request):
                return JSONResponse({"error": "home network only"}, 403)
            if request.method in ("POST", "PATCH", "PUT", "DELETE") and not self._origin_ok(request):
                return JSONResponse({"error": "bad origin"}, 403)
            user = None
            try:
                pub = await anyio.to_thread.run_sync(self._public_policy)
            except Exception as exc:  # noqa: BLE001
                if self._is_store_unavailable(exc):
                    return self._db_unavailable_json(exc)   # a mode refusal too: 503 with its reason (NV13)
                raise
            if pub is not None and "multiuser_login" in pub.toggles_on:
                user, denied = await self._authorize_api_user(request)
                if denied is not None:
                    return denied
            elif pub is not None:
                denied = await self._unsigned_refusal(
                    request, lambda: JSONResponse({"error": "admin_ip_denied"}, 403), self._db_unavailable_json)
                if denied is not None:
                    return denied
            try:
                await anyio.to_thread.run_sync(self._need_settings)
                if user is not None:
                    request.state.save_scope = f"user:{user['id']}"
                    with event_sink.acting({"type": "user", "id": user["id"], "name": user["username"]}):
                        res = await fn(request)
                else:
                    res = await fn(request)
                return res if isinstance(res, Response) else JSONResponse(res, headers={"Cache-Control": "no-store"})
            except Exception as exc:  # noqa: BLE001
                return self._handle_api_exception(request, exc)

        return route
