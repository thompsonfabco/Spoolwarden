"""Route table definitions and page, asset, twin, library, and preset handlers."""
from __future__ import annotations

import functools
import html
import re
import time
from urllib.parse import quote, urlencode

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from ... import __version__, config, datastore_mode, datastore_status, event_sink, shared_files
from .. import pages
from ..slots import SlotError, _datastore_error
from .state import (
    ACCEPT_BODY_CAP,
    EXPORT_MAX,
    HEADERS,
    RAW_LABEL_CAP,
    RAW_STRINGS_CAP,
    STATIC,
    SessionEnded,
    _ids,
    _text,
)


class IntakeRoutesMixin:
    """Route table construction and page/asset/twin/preset handlers for `IntakeApp`."""

    def _asset_routes(self) -> list[Route]:
        table = (
            ("/intake", self.page, ["GET"]),
            ("/intake/app.js", self.asset, ["GET"]),
            ("/intake/app.css", self.asset, ["GET"]),
            ("/intake/printers.js", self.asset, ["GET"]),
            ("/intake/labels.js", self.asset, ["GET"]),
            ("/intake/labels", self.labels_page, ["GET"]),
            ("/intake/labels/page.css", self.labels_paper, ["GET"]),
            ("/intake/sw.js", self.service_worker, ["GET"]),
            ("/intake/signin.js", self.asset, ["GET"]),
            ("/intake/shared/{name}", self.shared_asset, ["GET"]),
            ("/intake/icon.png", self.icon_route, ["GET"]),
            ("/intake/icon-512.png", self.icon_512_route, ["GET"]),
            ("/intake/manifest-light.webmanifest", self.manifest_light, ["GET"]),
            ("/intake/manifest.webmanifest", self.manifest_light, ["GET"]),
            ("/intake/manifest-dark.webmanifest", self.manifest_dark, ["GET"]),
        )
        return [Route(p, fn, methods=m) for p, fn, m in table]

    def _api_routes(self) -> list[Route]:
        table = (
            ("/intake/api/read", self.read, ["POST"]),
            ("/intake/api/add", self.add, ["POST"]),
            ("/intake/api/tag", self.tag, ["GET"]),
            ("/intake/api/find", self.find, ["GET"]),
            ("/intake/api/filaments", self.filaments, ["GET"]),
            ("/intake/api/vendors", self.vendors, ["GET"]),
            ("/intake/api/open", self.open, ["POST"]),
            ("/intake/api/spools", self.spools_list, ["GET"]),
            ("/intake/api/spools/{id:int}", self.spool_get, ["GET"]),
            ("/intake/api/spools/{id:int}", self.spool_edit, ["POST"]),
            ("/intake/api/spools/{id:int}/return", self.spool_return, ["POST"]),
            ("/intake/api/storage", self.storage_get, ["GET"]),
            ("/intake/api/events", self.events_twin, ["GET"]),
            ("/intake/api/alerts", self.alerts_twin, ["GET"]),
            ("/intake/api/alerts", self.alerts_patch, ["PATCH"]),
            ("/intake/api/spools/low", self.spools_low_twin, ["GET"]),
            ("/intake/api/storage-use", self.storage_use_twin, ["GET"]),
            ("/intake/api/share-corrections", self.share_corrections_twin, ["GET"]),
            ("/intake/api/activity", self.activity_twin, ["GET"]),
            ("/intake/api/events/{event}/undo", self.undo_twin, ["POST"]),
            ("/intake/api/health", self.health_twin, ["GET"]),
            ("/intake/api/datastore-status", self.datastore_status_twin, ["GET"]),
            ("/intake/api/analytics", self.analytics_twin, ["GET"]),
            ("/intake/api/export/{name}", self.export_twin, ["GET"]),
            ("/intake/api/presets", self.presets, ["GET"]),
            ("/intake/api/parents", self.parents, ["GET"]),
            ("/intake/api/line_add", self.line_add, ["POST"]),
            ("/intake/api/line_new", self.line_new, ["POST"]),
            ("/intake/api/generate", self.generate, ["POST"]),
            ("/intake/api/updates", self.updates, ["GET"]),
            ("/intake/api/updates_accept", self.updates_accept, ["POST"]),
            ("/intake/api/restore_deleted", self.restore_deleted, ["POST"]),
            ("/intake/api/hub", self.hub_get, ["GET"]),
            ("/intake/api/security", self.security_get, ["GET"]),
            ("/intake/api/voice", self.voice_get, ["GET"]),
            ("/intake/api/voice", self.voice_patch, ["PATCH"]),
            ("/intake/api/voice/test", self.voice_test, ["POST"]),
            ("/intake/api/languages", self.languages_twin, ["GET"]),
            ("/intake/api/strings/{name}", self.strings_twin, ["GET"]),
            ("/intake/api/spools/{id:int}/label.svg", self.label_twin, ["GET"]),
            ("/intake/api/demo/leave", self.demo_leave, ["POST"]),
            ("/intake/api/inventory/state", self.inventory_state, ["GET"]),
            ("/intake/api/inventory/report", self.inventory_report, ["GET"]),
            ("/intake/api/inventory/fields/{entity}", self.inventory_fields, ["GET"]),
            ("/intake/api/inventory/currency", self.inventory_currency, ["GET"]),
            ("/intake/api/inventory/api-clients", self.inventory_api_clients, ["GET"]),
            ("/intake/api/vendors/{id:int}", self.vendor_edit, ["PATCH"]),
            ("/intake/api/library/local", self.library_list, ["GET"]),
            ("/intake/api/library/local", self.library_add, ["POST"]),
            ("/intake/api/library/local/{id}/remove", self.library_remove, ["POST"]),
        )
        # the status checks the address itself and signs in only for a full answer: none may be readable (D741)
        return [Route(p, fn if p == "/intake/api/datastore-status" else self.api(fn), methods=m) for p, fn, m in table]

    def _routes(self) -> list[Route]:
        routes = self._asset_routes() + self._api_routes()
        if self.printers:
            routes += self.printers.routes()
        if self.history:
            routes += self._history_routes()
        return routes

    def _history_routes(self) -> list[Route]:
        table = (
            ("/intake/api/history", self.history_list, ["GET"]),
            ("/intake/api/history/{hid}", self.history_get, ["GET"]),
            ("/intake/api/history/{hid}/photos/{n:int}", self.history_photo, ["GET"]),
            ("/intake/api/history/{hid}/revise", self.history_revise, ["POST"]),
            ("/intake/api/history/{hid}/apply", self.history_apply, ["POST"]),
            ("/intake/api/history/{hid}/undo", self.history_undo, ["POST"]),
            ("/intake/api/label-reader/corrections", self.corrections_list, ["GET"]),
            ("/intake/api/label-reader/corrections/{cid}/remove", self.corrections_remove, ["POST"]),
        )
        return [Route(p, self.api(self._hist(fn)), methods=m) for p, fn, m in table]

    async def page(self, request: Request):
        user, denied = await self._check_page_access(request)
        if denied is not None:
            return denied
        lang = await anyio.to_thread.run_sync(self._language_for, request)
        if user is not None:
            with event_sink.acting({"type": "user", "id": user["id"], "name": user["username"]}):
                return self._html(
                    await anyio.to_thread.run_sync(self._shell, request),
                    app=True,
                    lang=lang,
                    strings_src=self._strings_src(lang),
                )
        return self._html(
            await anyio.to_thread.run_sync(self._shell, request),
            app=True,
            lang=lang,
            strings_src=self._strings_src(lang),
        )

    async def labels_page(self, request: Request):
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
            except Exception:  # noqa: BLE001
                address = ""
            return address, self._demo_on()

        address, is_demo = await anyio.to_thread.run_sync(shown)
        body = pages.labels_body(self.base, ids, size, self._strings_src(lang), self.shared, address=address, demo=is_demo)
        return self._html(body, lang=lang)

    async def labels_paper(self, request: Request):
        size = request.query_params.get("size", "62x29")
        if size not in self.LABEL_SIZES:
            return self._refuse("bad_request", "labels_bad_size")
        return Response(
            pages.labels_page_css(size),
            media_type="text/css",
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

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
        name = request.path_params["name"]
        code = name[:-3] if name.endswith(".js") else ""
        if not self.LANG_CODE.fullmatch(code):
            return self._refuse("not_found", "language_not_found", 404)
        return await self._raw_pass(
            f"/api/strings/{code}.js",
            "text/javascript; charset=utf-8",
            RAW_STRINGS_CAP,
            {"Cache-Control": "private, max-age=60"},
        )

    async def label_twin(self, request: Request):
        size = request.query_params.get("size", "62x29")
        if size not in self.LABEL_SIZES:
            return self._refuse("bad_request", "labels_bad_size")
        spool = request.path_params["id"]
        return await self._raw_pass(
            f"/api/spools/{spool}/label.svg?size={size}",
            "image/svg+xml",
            RAW_LABEL_CAP,
            {
                "Cache-Control": "private, no-store",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
            },
        )

    async def demo_leave(self, request: Request):
        await self._body(request)
        self._kit_cache.pop("hub", None)
        try:
            return await anyio.to_thread.run_sync(self.kit.post, "/api/demo/leave", {})
        except SlotError as e:
            return self._kit_refusal(e)
        finally:
            self._kit_cache.pop("hub", None)

    async def _kit_send(self, send, path: str, body: dict | None = None):
        """One write to the Hub; its refusal as the Hub gave it; a 204 (a delete) as a 204."""
        try:
            res = await anyio.to_thread.run_sync(*(send, path) if body is None else (send, path, body))
        except SlotError as e:
            return self._kit_refusal(e)
        return Response(status_code=204) if res is None else res

    async def inventory_state(self, request: Request):
        return await self._hub_get("/api/inventory/state")

    async def inventory_report(self, request: Request):
        return await self._hub_get("/api/inventory/report")

    async def inventory_fields(self, request: Request):
        entity = quote(request.path_params["entity"], safe="")
        return await self._hub_get(f"/api/inventory/fields/{entity}")

    async def inventory_currency(self, request: Request):
        return await self._hub_get("/api/inventory/currency")

    async def inventory_api_clients(self, request: Request):
        return await self._hub_get("/api/inventory/api-clients")

    async def vendor_edit(self, request: Request):
        ident, b = request.path_params["id"], await self._body(request)
        return await self._kit_send(self.kit.patch, f"/api/vendors/{ident}", b)

    async def asset(self, request: Request):
        name = request.url.path.rsplit("/", 1)[-1]
        return Response(
            self.static[name],
            media_type="text/javascript" if name.endswith(".js") else "text/css",
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    async def service_worker(self, request: Request):
        body = (STATIC / "sw.js").read_bytes().replace(b"__VERSION__", __version__.encode())
        return Response(
            body,
            media_type="text/javascript",
            headers={
                "Cache-Control": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "Service-Worker-Allowed": self.base,
            },
        )

    async def shared_asset(self, request: Request):
        return shared_files.response(self.shared, request.path_params["name"])

    async def icon_route(self, request: Request):
        return Response(self.icon, media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    async def icon_512_route(self, request: Request):
        return Response(self.icon_512, media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    def _look(self) -> str:
        return config.look(self.tools.cfg())

    def _manifest(self, appearance: str) -> JSONResponse:

        state = datastore_mode.read_mode()
        if not state.ok:
            return self._datastore_refusal_json(state.refusal())
        try:
            look = self._look()
        except datastore_mode.DatastoreRefused as exc:
            return self._datastore_refusal_json(exc)
        except (OSError, ValueError, AttributeError):
            return self._datastore_refusal_json(datastore_mode.settings_refusal(state.mode))
        surface, bg = self.colours[look][appearance]
        return JSONResponse(
            {
                "name": self.app_name,
                "short_name": self.app_name,
                "start_url": self.base,
                "scope": self.base,
                "display": "standalone",
                "background_color": bg,
                "theme_color": surface,
                "icons": [
                    {"src": self.base + "/icon.png", "sizes": "180x180", "type": "image/png"},
                    {"src": self.base + "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                ],
            },
            media_type="application/manifest+json",
        )

    async def manifest_light(self, request: Request):
        return self._manifest("light")

    async def manifest_dark(self, request: Request):
        return self._manifest("dark")

    @staticmethod
    def _kit_refusal(e) -> JSONResponse:
        st = e.http
        if isinstance(e, SlotError) and e.is_datastore_refusal:
            body = e.body if isinstance(e.body, dict) else {}
            refused = _datastore_error({**body, "code": datastore_mode.REFUSAL_CODE})
            if refused is not None:
                return JSONResponse({**refused.body, "message": str(refused)}, 503,
                                    headers={"Cache-Control": "no-store"})
        answered = isinstance(st, int) and 400 <= st < 600 and st != 401
        extra = {"field": e.field} if getattr(e, "field", None) else {}
        used = (getattr(e, "body", None) or {}).get("used_by")
        if isinstance(used, int) and not isinstance(used, bool):
            extra["used_by"] = used                                  # a delete refused as still in use says by how many
        return JSONResponse(
            {"error": e.code or ("refused" if answered else "unreachable"), "message": str(e), **extra},
            st if answered else 502,
        )

    async def _hub_get(self, path: str):
        try:
            return await anyio.to_thread.run_sync(self.kit.get, path)
        except SlotError as e:
            return self._kit_refusal(e)

    async def _hub_get_as_user(self, request: Request, path: str):
        tok = None
        if getattr(request.state, "user", None) is not None:
            from ...enterprise.sessions import session_token

            tok = session_token(request.cookies) or None
        if tok is None:
            return await self._hub_get(path)
        try:
            return await anyio.to_thread.run_sync(lambda: self.kit.get(path, bearer=tok))
        except SlotError as e:
            if e.http == 401:
                return JSONResponse({"error": e.code or "session_expired", "message": str(e)}, 401)
            return self._kit_refusal(e)

    async def events_twin(self, request: Request):
        q = {k: request.query_params[k] for k in self.EVENT_PARAMS if k in request.query_params}
        try:
            wait = min(max(float(request.query_params["wait"]), 0.0), self.EVENT_WAIT_MAX)
            q["wait"] = f"{wait:g}"
        except (KeyError, ValueError):
            pass
        res = await self._hub_get_as_user(request, "/api/events" + ("?" + urlencode(q) if q else ""))
        return await self._filter_audit_events(request, res)

    async def alerts_twin(self, request: Request):
        return await self._hub_get_changeable("/api/alerts")

    async def alerts_patch(self, request: Request):
        return await self._voice_send(request, self.kit.patch, "/api/alerts")

    async def spools_low_twin(self, request: Request):
        return await self._hub_get("/api/spools/low")

    async def storage_use_twin(self, request: Request):
        return await self._hub_get("/api/storage-use")

    async def share_corrections_twin(self, request: Request):
        return await self._hub_get("/api/intake/share-corrections")

    @staticmethod
    def _bad(text: str) -> JSONResponse:
        return JSONResponse({"error": text}, 400)

    async def activity_twin(self, request: Request):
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
        event = request.path_params["event"]
        if not self.EVENT_ID.fullmatch(event):
            return self._bad("that is not an event id")
        try:
            return await anyio.to_thread.run_sync(self.kit.post, f"/api/events/{quote(event, safe='')}/undo", {})
        except SlotError as e:
            return self._kit_refusal(e)

    async def datastore_status_twin(self, request: Request):
        """The Hub's status. An answer for the caller's rights and the Hub's refusal of this unit go through this page's
        own sign-in; the public one, and "the Hub did not answer", reach any home caller, because no sign-in may be
        readable then (D741). The sign-in gets what the Hub left of datastore_status.ASK_SECONDS."""
        if not self._lan(request):
            return JSONResponse({"error": "home network only"}, 403)
        asked = time.monotonic()

        def public():
            return JSONResponse(datastore_status.unanswered(), headers={"Cache-Control": "no-store"})

        async def signed_in(reply):
            async def told(_request):
                return reply

            left = datastore_status.ASK_SECONDS - (time.monotonic() - asked)
            return await datastore_status.limited(request, self.api(told)(request), public, seconds=left)

        try:
            said = await anyio.to_thread.run_sync(
                functools.partial(self.kit.get, "/api/datastore-status", timeout=datastore_status.ASK_SECONDS))
        except SlotError as e:
            if e.code != "unreachable":
                return await signed_in(self._kit_refusal(e))
            said = await anyio.to_thread.run_sync(datastore_status.unanswered)
        if not said.get("available"):
            return JSONResponse(said, headers={"Cache-Control": "no-store"})

        reply = await signed_in(said)
        return public() if reply.status_code == 503 else reply      # no sign-in can be read here now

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
        return Response(
            data,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{self.EXPORT_SETS[key]}"', "Cache-Control": "no-store"},
        )

    async def hub_get(self, request: Request):
        return await self._hub_get("/api/hub")

    async def security_get(self, request: Request):
        if self.origin is not None:
            from ...station.page import catalogue_text

            return JSONResponse(
                {"error": "home_only", "message": catalogue_text("settings_security_at_home", "See this at home.")},
                403,
            )
        return await self._hub_get_as_user(request, "/api/security")

    def _public_state(self) -> str:
        from ... import config, security_limits

        return security_limits.public_state(config.load())

    async def _hub_get_changeable(self, path: str):
        """At the public address the answer also says what may be changed there (`security_limits.public_state`)."""
        res = await self._hub_get(path)
        if self.origin is not None and isinstance(res, dict):
            res = {**res, "public_changes": await anyio.to_thread.run_sync(self._public_state)}
        return res

    def _may_change_voice(self, request: Request) -> bool:
        """Whether the Hub and this page would take a voice change from this visitor (Enterprise roles)."""
        user = getattr(request.state, "user", None)
        if user is not None:
            return not self._rbac_denied(user, "PATCH", "/intake/api/voice", functools.partial(self._session_tx, request))
        if self.origin is None:
            return True
        pub = self._public_policy()      # nobody is signed in: with roles on the Hub refuses the web unit itself
        return pub is None or "rbac" not in pub.toggles_on

    async def voice_get(self, request: Request):
        res = await self._hub_get_changeable(self.VOICE_API)
        if isinstance(res, dict) and not await anyio.to_thread.run_sync(self._may_change_voice, request):
            res = {**res, "may_change": False}
        return res

    async def _voice_send(self, request: Request, send, path: str):
        state = "on" if self.origin is None else await anyio.to_thread.run_sync(self._public_state)
        if state != "on":
            from ...station.page import catalogue_text

            message = catalogue_text(
                "public_changes_printers_only",
                "On for printers only. Alerts and voice cannot be changed here until you allow them on the Hub page, "
                "under Security.") if state == "printers" else catalogue_text(
                "public_changes_off",
                "Changes from the public address are off. You can allow them on the Hub page, under Security.")
            return JSONResponse({"error": "home_only", "message": message}, 403)
        b = await self._body(request)
        person = None
        if self.origin is not None and path.startswith(self.VOICE_API):   # voice is judged by the signed-in person
            try:
                person = await anyio.to_thread.run_sync(self._person, request)
            except SessionEnded:    # it ended after the page's own check
                return self._session_expired_json()

        def forward():
            if person is None:
                return send(path, b)
            token, client = person      # this unit's own token vouches for the browser's address
            return send(path, b, bearer=token,
                        headers={"X-Forwarded-For": client, "X-Spoolwarden-Web-Unit": self.kit._token()})

        try:
            return await anyio.to_thread.run_sync(forward)
        except SlotError as e:
            if person is not None and e.http == 401:
                return JSONResponse({"error": e.code or "session_expired", "message": str(e)}, 401)
            return self._kit_refusal(e)

    async def voice_patch(self, request: Request):
        return await self._voice_send(request, self.kit.patch, self.VOICE_API)

    async def voice_test(self, request: Request):
        return await self._voice_send(request, self.kit.post, f"{self.VOICE_API}/test")

    async def library_list(self, request: Request):
        return await self._hub_get("/api/library/local")

    async def library_add(self, request: Request):
        b = await self._body(request)
        try:
            return await anyio.to_thread.run_sync(self.kit.post, "/api/library/local/form", b)
        except SlotError as e:
            return self._kit_refusal(e)

    async def library_remove(self, request: Request):
        await self._body(request)
        try:
            return await anyio.to_thread.run_sync(
                self.kit.delete, "/api/library/local/" + quote(request.path_params["id"], safe="")
            )
        except SlotError as e:
            return self._kit_refusal(e)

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
        args = (
            _text(b, "name"),
            _text(b, "vendor"),
            _ids(b),
            _text(b, "orca_parent", required=False),
            _text(b, "bs_template"),
        )
        return await anyio.to_thread.run_sync(self.tools.add_line, *args)

    async def generate(self, request: Request):
        return await anyio.to_thread.run_sync(self.tools.generate)

    async def updates(self, request: Request):
        return await anyio.to_thread.run_sync(self.tools.preset_updates)

    async def updates_accept(self, request: Request):
        b = await self._body(request, ACCEPT_BODY_CAP)
        return await anyio.to_thread.run_sync(self.tools.accept_preset_updates, b.get("stamp"), b.get("names"))

    async def restore_deleted(self, request: Request):
        await self._body(request)
        return await anyio.to_thread.run_sync(self.tools.restore_deleted_presets)
