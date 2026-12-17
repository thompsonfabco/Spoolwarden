"""The Overview tab: `spoolwarden status` as rows.

    GET  overview           the rows with addresses and serials taken out
    POST overview {code}    the rows whole, and the station's pairing from the root helper (the service user can't read it)
"""
from __future__ import annotations

from dataclasses import asdict

import anyio

from .. import __version__, config, redact, status, updates
from . import jobs


def _rows(page, station_pairing: str | None) -> list[dict]:
    def run() -> list[dict]:
        return [asdict(r) for r in status.collect(config.load(), page.client_factory, station_pairing)]
    return page.overview_cache.get(station_pairing, run)


def _device_access(page, state) -> tuple[bool, bool]:
    if not state.enterprise_on:
        return True, True
    user = state.enterprise_user
    if user is None:
        return state.setup_code_admin_level, state.setup_code_admin_level
    principal = state.principal
    if principal is None or principal.restrictions:
        return False, False

    def allowed(path):
        return page._rbac_allowed(user, "GET", path) and page._step_up_check("GET", path, principal) is None

    return allowed("/setup/api/devices"), allowed("/setup/api/readers")


def answer(page, whole: bool, station_pairing: str | None = None, state=None) -> dict:
    rows = _rows(page, station_pairing)
    if whole and state is not None and any(r["key"] == "devices.out-of-date" for r in rows):
        paired, readers = _device_access(page, state)
        if paired or readers:
            # Never put names into the shared cache, even on an unlocked request.
            warning = status.device_warning(paired=paired, readers=readers)
            if warning:
                rows = [asdict(warning) if r["key"] == warning.key else r for r in rows]
    if not whole:
        known = redact.known_values()
        rows = [{**r, "text": redact.text(r["text"], known), "fix": redact.text(r["fix"], known)} for r in rows]
    return {"rows": rows, "redacted": not whole, "version": __version__, "version_text": updates.version_text(),
            "update": updates.summary(),
            "job": jobs.view(0, with_text=False)}


def routes(page) -> list[tuple]:
    async def read(request, body):
        return await anyio.to_thread.run_sync(answer, page, False)

    async def read_whole(request, body):
        r = await page._helper({"op": "station_pairing", "code": body.get("code", "")})
        return await anyio.to_thread.run_sync(answer, page, True, r.get("state"), request.state)

    return [("/overview", page.guard(read), "GET"), ("/overview", page.guard(read_whole, write="helper"), "POST")]
