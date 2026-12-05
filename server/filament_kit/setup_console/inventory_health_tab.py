"""Hub inventory health routes, subject to the ordinary spool view and write guards."""
from __future__ import annotations

import anyio

from .. import config, inventory, inventory_health
from ..inventory_backends import configured_client
from ..inventory_identity import authority_id


def routes(page, run):
    from ..setup_page import Refused

    def read(body=None):
        cfg = config.load()
        client = configured_client(cfg)
        authority = authority_id(cfg)
        fp = None
        if body is not None:
            if body.get("authority") != authority:
                raise Refused(409, "Inventory authority changed. Refresh the dashboard.")
            fp = body.get("fingerprint")
            if not isinstance(fp, str) or len(fp) != 64:
                raise Refused(400, "A finding fingerprint is required.", field="fingerprint")
        try:
            return inventory_health.dashboard(client, authority, inventory.view_context(), acknowledge=fp)
        except inventory_health.FindingChanged as e:
            raise Refused(409, str(e)) from None

    async def listing(request, body):
        return await anyio.to_thread.run_sync(run, read)

    async def acknowledge(request, body):
        result = await anyio.to_thread.run_sync(run, read, body)
        page.audit(request, "inventory health finding acknowledged")
        return result

    return [("/spools/health", page.guard(listing), "GET"),
            ("/spools/health/acknowledge", page.guard(acknowledge, write=True), "POST")]
