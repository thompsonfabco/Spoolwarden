"""Photo upload, label reading, spool write/open/edit, and intake history handlers."""
from __future__ import annotations

import logging

import anyio
from pydantic import ValidationError
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ... import config, intake, inventory, modules, storage_api, tagsources
from ...inventory_port import inventory_provider
from ...inventory_identity import ObservedSpool, observation
from ...spoolman import SpoolmanError
from ...station_client import StationClient
from .. import mcp_tools
from ..errors import Problem
from ..mcp_tools import SpoolItem
from ..slots import SlotError
from .state import KitCap, MAX_HINT, _num

log = logging.getLogger(__name__)


class _AddItem(SpoolItem):
    """An item of the add card: tare and density are optional there, and the add fills them in."""

    tare: float | None = None      # empty spool grams: the filament's or vendor's when left out
    density: float | None = None   # the material's usual density when left out


def _parse_add_items(raw_items: list) -> tuple[list[dict], list[dict]]:
    """Validate and normalize items for `add`; returns `(items, problems)`."""
    items: list[dict] = []
    problems: list[dict] = []
    for i, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            problems.append({"item": i, "field": None, "message": "each item must be an object"})
            continue
        it = {k: v for k, v in raw.items() if k in SpoolItem.model_fields and v not in ("", None)}
        if type(it.get("existing_filament_id")) is not int:        # a number or nothing: anything else is left out, not refused
            it.pop("existing_filament_id", None)
        try:
            ppk = float(it["price_per_kg"]) if it.get("price_per_kg") else None
        except (TypeError, ValueError):             # not a number: the model check below names the field
            ppk = None
        if ppk:
            if not str(it.get("price_line") or "").startswith(f"Price: ${ppk:g}/kg"):
                it["price_line"] = f"Price: ${ppk:g}/kg - entered in the web app"
        else:
            it.pop("price_line", None)
        try:
            cleaned = mcp_tools.item_dict(_AddItem.model_validate(it))
            if "duplicate_product" in raw:
                cleaned["duplicate_product"] = raw["duplicate_product"]
            items.append(cleaned)
        except ValidationError as e:
            for err in e.errors():
                loc = err.get("loc", ())
                where = ".".join(str(x) for x in loc)
                problems.append(
                    {
                        "item": i,
                        "field": str(loc[0]) if loc else None,
                        "message": f"{it.get('vendor')} {it.get('name')}: {where} {err.get('msg')}",
                    }
                )
    return items, problems


class IntakeUploadMixin:
    """Photo upload, label-read, spool mutation, and intake-history handlers."""

    def _station(self) -> StationClient | None:
        url = (self.tools.cfg().get("station") or {}).get("url")
        if not url:
            return None
        if self.station[0] != url:
            self.station[:] = [url, StationClient(url)]
        return self.station[1]

    def _orders(self) -> list[dict] | None:
        """The kit's order history for the prompt; falls back to [] when unreachable."""
        try:
            return self.kit.get("/api/intake/orders").get("orders")
        except SlotError as e:
            log.warning("orders: the kit server did not give the order history: %s", e)
            return []

    def _ai(self) -> bool:
        return {"ai_intake", "local_intake"} & modules.enabled(self.tools.cfg()) != set()

    def _make_cap_charge(self):
        cap = KitCap(self.kit)

        def refund():
            try:
                cap.refund()
            except Exception as e:  # noqa: BLE001 - best effort
                log.warning("cap refund failed: %s", e)

        def charge():
            cap.take()
            return refund

        return charge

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
        hint_text = (hint if isinstance(hint, str) else "")[:MAX_HINT]

        def run() -> dict:
            cfg = self.tools.cfg()
            charge = self._make_cap_charge()
            ctx = intake.read_context(cfg, self.tools.sm, self._station(), orders_from=self._orders)
            try:
                return intake.read_labels(
                    self.tools.sm, images, hint_text, None, self.claude, **ctx, charge=charge, stash=bool(self.history)
                )
            except intake.ReadError as e:
                if e.refund is not None and e.code in ("unreachable", "api_error"):
                    e.refund()
                raise

        return await anyio.to_thread.run_sync(run)

    async def add(self, request: Request):
        from ... import save_identity
        from ...inventory import save_replay

        raw = await self._body(request)
        try:
            body = save_identity.unpack(raw)
        except ValueError as exc:
            raise Problem(str(exc), "save_id") from None
        items, problems = _parse_add_items(body.get("items") or [])
        if problems:
            raise inventory.ItemsInvalid(problems[0]["message"], problems)
        if not items:
            raise Problem("no items", "items")
        dry = bool(body.get("dry_run", True))
        keyed = {}
        if not dry and "save_id" in body:
            try:
                save_id = save_identity.save_id(body["save_id"])
            except ValueError as exc:
                raise Problem(str(exc), "save_id") from None
            scope = getattr(request.state, "save_scope", None)
            if not scope:
                return JSONResponse({"error": "save_conflict", "code": "save_conflict"}, status_code=409)
            keyed = {"save_id": save_id, "save_scope": scope}
        single_opened = sum(it["count"] for it in items) == 1 and items[0].get("sealed") is False
        link = body.get("link_tag") if single_opened and isinstance(body.get("link_tag"), str) else None
        if any("duplicate_product" in it for it in items):
            link = None
        read_id = body.get("read_id") if isinstance(body.get("read_id"), str) else None

        if all("duplicate_product" in it for it in items):
            read_id = None

        def run() -> dict:
            try:
                if keyed and not save_replay.supported(self.tools.sm):
                    raise save_replay.SaveUnavailable()
                out = self.tools.add_spools(items, dry, link, with_saved=True, **keyed)
                if dry:
                    out["save_replay_v1"] = save_replay.supported(self.tools.sm)
            except save_replay.SaveConflict as exc:
                return JSONResponse({"error": exc.code, "code": exc.code}, status_code=409)
            result = out.pop("_save_result", None)
            saved = out.pop("saved", [])
            tag = out.pop("tag", None)
            if not out.get("dry") and self.history:
                from ... import intake_history

                receipt = {"save_id": keyed["save_id"], "result": result} if keyed else {}
                try:
                    hid = intake_history.record_save(saved, source="web", device="phone web app", read_id=read_id,
                                                     tag=tag, **receipt)
                except intake_history.SaveHistoryUnavailable as exc:
                    return JSONResponse(exc.fields(), status_code=503)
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
            if self.tag_cache.get("key") != key:
                self.tag_cache = {"key": key, "text": self.tools.tag_state()["text"]}
            return {
                "nfc_id": t.get("nfc_id"),
                "read_at": t.get("read_at_unix"),
                "age_seconds": t.get("age_seconds"),
                "reader": t.get("reader"),
                "text": self.tag_cache["text"],
                "scale": tagsources.scale_weight(state),
            }

        return await anyio.to_thread.run_sync(run)

    async def find(self, request: Request):
        q = request.query_params
        offset, limit = inventory.page_args(q)
        return await anyio.to_thread.run_sync(
            self.tools.find_spools,
            q.get("q", ""),
            q.get("sealed") == "1",
            None,
            offset,
            limit if limit is not None else mcp_tools.MAX_FILAMENTS,
        )

    async def filaments(self, request: Request):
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
        kw = dict(
            spool=b["spool"],
            location=loc if isinstance(loc, str) and loc.strip() else None,
            gross=_num(b, "gross"),
            humidity=_num(b, "humidity"),
            dry_run=bool(b.get("dry_run", True)),
            nfc_id=nfc or None,
            read_at=_num(b, "read_at"),
            check_tap=any(k in b and b[k] is None for k in ("nfc_id", "read_at")),
        )
        return await anyio.to_thread.run_sync(lambda: self.tools.open_spool(**kw))

    @staticmethod
    def _no_spool(request: Request) -> JSONResponse:
        return JSONResponse({"error": f"spool {request.path_params['id']} was not found"}, 404)

    async def spool_get(self, request: Request):
        try:
            def read():
                client = self.tools.sm
                reader = getattr(client, "__dict__", {}).get("paired_inventory_authority")
                origin = reader() if reader is not None else None
                row = inventory_provider(client).get_spool(request.path_params["id"])
                if origin and origin == reader():
                    return ObservedSpool(row, origin)
                return row
            spool = await anyio.to_thread.run_sync(read)
        except SpoolmanError as e:
            if e.status == 404:
                return self._no_spool(request)
            raise
        return {"spool": spool, "view": inventory.spool_view(spool), **observation(spool)}

    async def spool_edit(self, request: Request):
        """Preview (dry_run, the default) or save a new weight, a move, or mark empty."""
        b = await self._body(request)
        loc = b.get("location")
        if loc is not None and (not isinstance(loc, str) or not loc.strip()):
            raise Problem("location must be text", "location")
        for key in ("empty", "dry_run"):
            if b.get(key) is not None and not isinstance(b[key], bool):
                raise Problem(f"{key} must be true or false", key)
        home = b.get("home")
        if home is not None and (not isinstance(home, str) or not home.strip()):
            raise Problem("home must be text", "home")

        def run() -> dict:
            st = self.tools.storage_list()
            return inventory.edit_spool(
                self.tools.sm,
                request.path_params["id"],
                gross=_num(b, "gross"),
                remaining=_num(b, "remaining"),
                location=loc,
                empty=bool(b.get("empty")),
                dry=b.get("dry_run") is not False,
                locations=inventory.known_locations(self.tools.sm, st.choosable()),
                rules=st,
                home=home,
            )

        try:
            return await anyio.to_thread.run_sync(run)
        except inventory.NotCheckedOut as e:
            return JSONResponse({"error": str(e), "code": "not_checked_out"}, 409)
        except SpoolmanError as e:
            if e.status == 404:
                return self._no_spool(request)
            raise

    async def spools_list(self, request: Request):
        q = request.query_params
        offset, limit = inventory.page_args(q)
        try:
            rows = await anyio.to_thread.run_sync(
                inventory.listing, self.tools.sm, q.get("q", ""), q.get("sealed") == "1", q.get("filter", "")
            )
        except inventory.FilterError as e:
            raise Problem(str(e), "filter") from None
        rows, paging = inventory.page(rows, offset, limit)
        return {"spools": rows, **paging, "filters": inventory.filter_names()}

    async def spool_return(self, request: Request):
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
        def run() -> dict:
            return storage_api.view(self.tools.storage_list(), storage_api.taken_or_unknown(self.tools.sm))

        return await anyio.to_thread.run_sync(run)

    @staticmethod
    def _hist(fn):
        from ... import intake_history

        async def route(request: Request):
            try:
                return await fn(request)
            except intake_history.HistoryError as e:
                return JSONResponse({"error": str(e), "code": e.code}, e.status)

        return route

    async def history_list(self, request: Request):
        from ... import intake_history

        return await anyio.to_thread.run_sync(intake_history.list_records, self._ai())

    async def history_get(self, request: Request):
        from ... import intake_history

        return await anyio.to_thread.run_sync(intake_history.get, request.path_params["hid"])

    async def history_photo(self, request: Request):
        from ... import intake_history

        thumb = request.query_params.get("size") == "thumb" or request.query_params.get("thumb") == "1"
        fn = intake_history.photo_thumb if thumb else intake_history.photo
        data = await anyio.to_thread.run_sync(fn, request.path_params["hid"], request.path_params["n"])
        return Response(data, media_type="image/jpeg", headers=intake_history.photo_headers(data, thumb=thumb))

    async def history_revise(self, request: Request):
        from ... import intake_history

        body = await self._body(request)

        def run() -> dict:
            if not self._ai():
                raise intake_history.HistoryError(
                    409, "ai_off", "Label reading is off on this Hub: edit the values by hand"
                )
            charge = self._make_cap_charge()
            try:
                return intake_history.revise(
                    self.tools.sm,
                    request.path_params["hid"],
                    body.get("note"),
                    body.get("item"),
                    client=self.claude,
                    charge=charge,
                )
            except intake.ReadError as e:
                if e.refund is not None and e.code in ("unreachable", "api_error"):
                    e.refund()
                raise

        return await anyio.to_thread.run_sync(run)

    async def history_apply(self, request: Request):
        from ... import intake_history

        b = await self._body(request)
        if b.get("proposal") is not None and not isinstance(b.get("proposal"), str):
            raise intake_history.HistoryError(400, "bad_request", "proposal must be the id a revision gave")
        return await anyio.to_thread.run_sync(
            lambda: intake_history.apply(
                self.tools.sm,
                request.path_params["hid"],
                proposal=b.get("proposal"),
                item=b.get("item"),
                values=b.get("values") if b.get("proposal") is None else None,
                spool_ids=b.get("spool_ids"),
                device="phone web app",
            )
        )

    async def history_undo(self, request: Request):
        from ... import intake_history

        b = await self._body(request)
        return await anyio.to_thread.run_sync(
            intake_history.undo, self.tools.sm, request.path_params["hid"], b.get("revision")
        )

    @staticmethod
    async def _corr_call(fn, *a):
        from ... import reader_corrections

        def run():
            return fn(config.load(), *a)

        try:
            return await anyio.to_thread.run_sync(run)
        except reader_corrections.CorrectionsError as e:
            return JSONResponse({"error": str(e), "code": e.code, **e.extra}, e.status)

    async def corrections_list(self, request: Request):
        from ... import reader_corrections

        return await self._corr_call(reader_corrections.waiting)

    async def corrections_remove(self, request: Request):
        from ... import reader_corrections

        return await self._corr_call(reader_corrections.remove, request.path_params["cid"])
