"""Inventory-owned advisory views over one selected data generation."""
from __future__ import annotations

import anyio

from .. import audit_read, config, datastore_mode, demo, enterprise
from ..inventory import advice, observations, recalls, stock_views
from ..inventory_backends import configured_client
from ..inventory_identity import authority_id, observation
from ..inventory_port import inventory_provider
from .inventory_report_tab import public_row


def _reserved(cfg, authority):
    """The reservation totals of this inventory and what they are: "net" (read), "none" (this Hub keeps no
    reservations) or "unread" (the database did not answer). The totals are None unless "net"."""
    if demo.is_on() or not (datastore_mode.postgres_bound() or enterprise.is_enabled(cfg)):
        return None, "none"
    from ..enterprise.store.errors import StoreError
    from ..enterprise.store.repos import production_reservations
    try:
        return production_reservations.commitments(authority), "net"
    except (StoreError, datastore_mode.DatastoreRefused):
        return None, "unread"


def _by_spool(totals, stock):
    """Reserved grams by spool number. The registration mark must match too: the total of an earlier spool that had
    the same number is not this spool's."""
    if totals is None:
        return None
    grams = {(sid, mark): float(held) for sid, mark, held, _uncertain in totals}
    keys = {row["id"]: (str(row["id"]), observation(row).get("spool_registered")) for row in stock}
    return {sid: grams[key] for sid, key in keys.items() if key in grams}


def perform(action, body, cfg=None, decision=None, printer_source=None):
    from ..setup_page import Refused
    live_config = cfg is None
    cfg = config.load() if live_config else cfg
    initial = authority_id(cfg)
    if action not in ("list", "printers") and body.get("authority") != initial:
        raise Refused(409, "Inventory generation changed. Reload the advisory.")
    if action == "printers":
        from ..inventory import readiness_slots
        return {"printers": [{"id": pid, "name": p.name or pid} for pid, p in readiness_slots.choices(printer_source).items()]}
    provider = inventory_provider(configured_client(cfg))
    # Derive choices only from each visible product record and its public stock.
    products = {f["id"]: f for f in provider.list_filaments() if public_row(f)}
    if authority_id(cfg) != initial:
        raise Refused(409, "Inventory changed during the read.")
    _, policy = advice.policy(initial)
    if action == "review":
        try:
            policy = advice.revise(initial, products, body)
        except ValueError as exc:
            raise Refused(409 if "revision" in str(exc) else 400, str(exc)) from None
    if action in ("list", "review"):
        return {"authority": initial, "revision": policy["revision"],
                "products": [{"id": fid, "name": f.get("name"), "material": f.get("material"),
                              "vendor": (f.get("vendor") or {}).get("name")} for fid, f in sorted(products.items())],
                "groups": {k: sorted(int(x) for x in v["members"]) for k, v in policy["groups"].items()
                           if all(int(x) in products for x in v["members"])}}
    if action in ("ratings", "rate"):
        fil = products.get(body.get("filament_id")) if type(body.get("filament_id")) is int else None
        if fil is None:
            raise Refused(404, "Product unavailable.")
        try:
            return observations.ratings(initial, fil, body, add=action == "rate")
        except ValueError as exc:
            raise Refused(400, str(exc)) from None
    if action in ("samples", "tare", "weigh_empty"):
        stock = [s for s in provider.list_spools(archived=True) if public_row(s) and
                 (s.get("filament") or {}).get("id") in products]
        if authority_id(cfg) != initial:
            raise Refused(409, "Inventory changed during the read.")
        if action == "samples":
            return {"spools": [{"id": s["id"], "name": (s.get("filament") or {}).get("name")} for s in stock]}
        spool = next((s for s in stock if type(body.get("spool_id")) is int and s["id"] == body["spool_id"]), None)
        if spool is None:
            raise Refused(404, "Spool unavailable.")
        try:
            return observations.tare(initial, spool, body, add=action == "weigh_empty")
        except ValueError as exc:
            raise Refused(400, str(exc)) from None
    # Reservations are read before the stock; the generation check below covers both reads.
    totals, reserved = _reserved(cfg, initial) if action in ("rank", "coverage") else (None, "none")
    all_stock = provider.list_spools()
    stock = [s for s in all_stock if public_row(s) and (s.get("filament") or {}).get("id") in products]
    if authority_id(cfg) != initial:
        raise Refused(409, "Inventory changed during the read.")
    try:
        if action == "placement":
            from .. import placement, storage
            product = products.get(body.get("filament_id")) if type(body.get("filament_id")) is int else None
            if not product or not product.get("material") or len(stock) != len(all_stock):
                raise Refused(409, "Material or complete public occupancy unavailable.")
            return {"places": placement.suggestions(storage.peek(), stock, product["material"],
                                                    body.get("preferred") or "", sealed=body.get("sealed") is True)}
        if action in ("recalls", "notice"):
            if action == "notice":
                recalls.update(initial, products, body)
            return recalls.view(initial, stock, products)
        if action == "palette":
            return {"palette": stock_views.palette(stock, body)}
        if action == "history":
            if enterprise.auth_enabled() and not audit_read.caller_of(decision):
                raise Refused(403, "Scoped usage history unavailable.")
            try:
                uses, earliest = stock_views.recent_uses(stock, initial, decision=decision, demo=demo.is_on())
            except PermissionError as exc:
                raise Refused(403, str(exc)) from None
            if authority_id(config.load() if live_config else cfg) != initial:
                raise Refused(409, "Inventory changed during the history read.")
            return stock_views.stock_history(stock, uses, earliest, days=body.get("days", 180),
                                            excluded=body.get("exclude", []), scoped=decision is not None)
        if action == "coverage":
            from ..inventory import readiness_slots
            loaded, source = readiness_slots.read(printer_source, body.get("printer"), cfg, all_stock, stock)
            if authority_id(config.load() if live_config else cfg) != initial:
                raise Refused(409, "Inventory changed during the printer observation.")
            commitments = _by_spool(totals, stock)
            report = advice.coverage(stock, products, policy["groups"], body, commitments=commitments, loaded=loaded)
            if commitments is not None:
                for spool in (spool for tool in report["tools"] for spool in tool["allocation"]):
                    spool["committed_g"] = commitments.get(spool["id"], 0)
            return {**report, "slot_source": source, "reserved": reserved}
        return {**advice.recommend(stock, products, policy["groups"], body, commitments=_by_spool(totals, stock)),
                "reserved": reserved}
    except ValueError as exc:
        raise Refused(400, str(exc)) from None


def routes(page, run):
    def endpoint(action):
        async def handler(request, body):
            decision = None
            if action == "history" and enterprise.auth_enabled():
                from ..setup_page import Refused
                user = getattr(request.state, "enterprise_user", None)
                if user is not None and not await anyio.to_thread.run_sync(page._rbac_allowed, user, "GET", "/setup/api/activity"):
                    raise Refused(403, "Insufficient activity permission.")
                unlocked = user is None and await page._is_unlocked(request, propagate_explicit_refusal=True)
                decision = audit_read.decide(user, unlocked=unlocked, module_on=True, caller=audit_read.hub_caller(request))
            source = None
            if action == "printers" or (action == "coverage" and body.get("printer")):
                from ..setup_page import Refused
                user = getattr(request.state, "enterprise_user", None)
                if user and not await anyio.to_thread.run_sync(page._rbac_allowed, user, "GET", "/setup/api/printers/states"):
                    raise Refused(403, "Printer status permission is required.")
                if not await page._is_unlocked(request, propagate_explicit_refusal=True):
                    raise Refused(403, "Unlock printer status to view loaded stock.", field="code")
                source = page.printers
            result = await anyio.to_thread.run_sync(run, perform, action, body, None, decision, source)
            if action in ("rate", "weigh_empty"):
                page.audit(request, "manual material observation recorded")
            if action == "notice":
                page.audit(request, "local inventory recall notice updated")
            if action == "review":
                page.audit(request, "inventory equivalence group reviewed")
            return result
        return handler
    return [("/spools/advice/printers", page.guard(endpoint("printers")), "GET"),
            ("/spools/advice", page.guard(endpoint("list")), "GET"),
            ("/spools/advice/recalls", page.guard(endpoint("recalls")), "POST"),
            ("/spools/advice/notice", page.guard(endpoint("notice"), write=True), "POST"),
            ("/spools/advice/palette", page.guard(endpoint("palette")), "POST"),
            ("/spools/advice/history", page.guard(endpoint("history")), "POST"),
            ("/spools/advice/placement", page.guard(endpoint("placement")), "POST"),
            ("/spools/advice/samples", page.guard(endpoint("samples")), "POST"),
            ("/spools/advice/tare", page.guard(endpoint("tare")), "POST"),
            ("/spools/advice/weigh-empty", page.guard(endpoint("weigh_empty"), write=True), "POST"),
            ("/spools/advice/ratings", page.guard(endpoint("ratings")), "POST"),
            ("/spools/advice/rate", page.guard(endpoint("rate"), write=True), "POST"),
            ("/spools/advice/coverage", page.guard(endpoint("coverage")), "POST"),
            ("/spools/advice/rank", page.guard(endpoint("rank")), "POST"),
            ("/spools/advice/groups", page.guard(endpoint("review"), write=True), "POST")]
