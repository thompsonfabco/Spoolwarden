"""Global Hub search over authorized live inventory and storage projections."""
from __future__ import annotations

from urllib.parse import quote

import anyio

from .. import config, labels, storage
from ..inventory_backends import configured_client
from ..inventory_identity import authority_id
from ..inventory_port import inventory_provider
from .inventory_report_tab import public_row


def search(query, allowed, cfg=None, *, limit=20, printer_families=()):
    from ..setup_page import Refused
    if not isinstance(query, str) or len(query) > 100 or not query.isprintable() or len(query.strip()) < 2:
        raise Refused(400, "Enter 2 to 100 characters.")
    terms = query.casefold().split()
    cfg = config.load() if cfg is None else cfg
    epoch = authority_id(cfg)
    items = []
    def add(kind, name, link, terms_text):
        if len(items) < limit and all(term in terms_text.casefold() for term in terms):
            items.append({"kind": kind, "label": name, "href": link})
    if "spools" in allowed:
        provider = inventory_provider(configured_client(cfg))
        for row in provider.list_spools():
            if len(items) >= limit:
                break
            fil = row.get("filament") or {}
            if (not public_row(row) or not public_row(fil) or not public_row(fil.get("vendor") or {})
                    or getattr(row, "authority", epoch) != epoch):
                continue
            label = " · ".join(str(p) for p in ("#" + str(row["id"]), fil.get("name"), fil.get("material"), row.get("location")) if p)
            ref = labels.reference(epoch, "s", row["id"], row.get("registered"))
            add("spool", label, "#spools/q/" + ref, label)
    if "storage" in allowed:
        for loc in storage.peek().locations:
            if loc.id and loc.name:
                add("storage", loc.name, "#spools/q/" + labels.reference(epoch, "l", loc.id), loc.name)
    if "printers" in allowed:
        from ..bridge import registry
        for printer in registry.load().values():
            if printer.family in printer_families and printer.name:
                label = " · ".join(part for part in (printer.name, printer.model) if part)
                add("printer", label, "#printers/" + quote(printer.serial, safe=""), label)
    if authority_id(cfg) != epoch:
        raise Refused(409, "Inventory changed. Repeat the search.")
    return {"results": items}


def routes(page):
    async def find(request, body):
        from ..setup_page import Refused
        if not await page._is_unlocked(request, propagate_explicit_refusal=True):
            raise Refused(403, "Unlock the Hub to search.")
        user = getattr(request.state, "enterprise_user", None)
        if getattr(request.state, "enterprise_on", False) and user is None and not getattr(request.state, "setup_code_admin_level", False):
            raise Refused(403, "Sign in to search scoped inventory.")
        allowed = set()
        for kind, destination in (("spools", "/setup/api/spools"), ("storage", "/setup/api/settings/storage"),
                                  ("printers", "/setup/api/printers")):
            if user is None or await anyio.to_thread.run_sync(page._rbac_allowed, user, "GET", destination):
                allowed.add(kind)
        return await anyio.to_thread.run_sync(lambda: search(request.query_params.get("q", ""), allowed, printer_families=page.families))
    return [("/workbench/search", page.guard(find), "GET")]
