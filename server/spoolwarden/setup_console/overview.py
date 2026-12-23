"""The Overview tab: `spoolwarden status` as rows.

    GET  overview           the rows with addresses and serials taken out
    POST overview {code}    the rows whole, and the station's pairing from the root helper (the service user can't read it)
"""
from __future__ import annotations

from dataclasses import asdict

import anyio

from .. import __version__, config, datastore_mode, datastore_status, hub_view, redact, status, updates
from . import jobs


_DEVICE_KEY = "devices.out-of-date"


class _Refused(dict):
    """Private cache provenance. The public fields match an ordinary warning."""


def _refusal(page, rows, exc):
    # Never reuse this base after recovery, even if it previously said all clear.
    safe = _Refused(asdict(status._refusal_row(exc, _DEVICE_KEY, "Devices")))
    result = [r for r in rows if r["key"] != _DEVICE_KEY] + [safe]
    if page.overview_cache.value is rows:
        page.overview_cache.value = result
    return result


def _checked(page, rows):
    try:
        status.guard_device_warning()
    except datastore_mode.DatastoreRefused as exc:
        return _refusal(page, rows, exc)
    return rows


def summary_rows(page):
    cache = getattr(page, "overview_cache", None)
    rows = cache.value if cache else None
    return _checked(page, rows) if rows is not None else None


def _overview_row(row: status.Row, *, include_names: bool = False) -> dict:
    result = asdict(row)
    if isinstance(row, status.DeviceWarning):
        result["device_count"] = row.count
        if include_names and row.names:
            result["device_names"] = row.names
    return result


def _rows(page, station_pairing: str | None) -> list[dict]:
    def run() -> list[dict]:
        return [_Refused(asdict(r)) if r.key == _DEVICE_KEY and isinstance(r, status.RefusalRow) else _overview_row(r)
                for r in status.collect(config.load(), page.client_factory, station_pairing)]

    cache = page.overview_cache
    if any(isinstance(r, _Refused) for r in getattr(cache, "value", None) or ()):
        # Recollect before allowing names after a refusal.
        cache.clear()
    return _checked(page, cache.get(station_pairing, run))


def _device_access(page, state, verified_admin) -> tuple[bool, bool]:
    if not state.enterprise_on:
        return True, True
    user = state.enterprise_user
    if user is None:
        return verified_admin, verified_admin
    principal = state.principal
    if principal is None or principal.restrictions:
        return False, False

    def allowed(path):
        return page._rbac_allowed(user, "GET", path) and page._step_up_check("GET", path, principal) is None

    return allowed("/setup/api/devices"), allowed("/setup/api/readers")


def answer(page, whole: bool, station_pairing: str | None = None, state=None, verified_admin=False) -> dict:
    rows = _rows(page, station_pairing)
    if whole and state is not None and any(r["key"] == _DEVICE_KEY and "device_count" in r for r in rows):
        paired, readers = _device_access(page, state, verified_admin)
        if paired or readers:
            # Never put names into the shared cache, even on an unlocked request.
            try:
                warning = status.device_warning(paired=paired, readers=readers)
            except datastore_mode.DatastoreRefused as exc:
                rows = _refusal(page, rows, exc)
            else:
                rows = [_overview_row(warning, include_names=True) if "device_count" in r else r
                        for r in rows if warning or r["key"] != _DEVICE_KEY]
    if not whole:
        known = redact.known_values()
        rows = [{**r, "text": redact.text(r["text"], known), "fix": redact.text(r["fix"], known)} for r in rows]
    return {"rows": rows, "redacted": not whole, "version": __version__, "version_text": updates.version_text(),
            "update": updates.summary(),
            "job": jobs.view(0, with_text=False)}


def routes(page) -> list[tuple]:
    async def read(request, body):
        return await anyio.to_thread.run_sync(answer, page, False)

    async def read_status(request, body):
        state = request.state
        principal = state.principal
        restricted = state.enterprise_on and (state.enterprise_user is None or principal is None
                                              or bool(principal.restrictions))      # as _device_access

        def view():
            if restricted:
                return datastore_status.withheld()
            return datastore_status.view(ready=datastore_status.ask_hub, last_backup=hub_view.last_backup)

        return await anyio.to_thread.run_sync(view)

    async def read_whole(request, body):
        r = await page._helper({"op": "station_pairing", "code": body.get("code", "")})
        state = request.state
        verified_admin = False
        if state.enterprise_on and state.enterprise_user is None:
            # The pairing operation checks the code but does not issue a client-bound grant.
            checked = await page._code_ok(request, body)
            ref = checked.get("grant_ref")
            if checked.get("db_unavailable"):
                await page.code_grant(request)  # Preserve the guard's database-unavailable refusal.
            elif checked.get("admin_level") is True and isinstance(ref, str) and ref:
                verified_admin = await page.code_grant(request) == ref
        return await anyio.to_thread.run_sync(answer, page, True, r.get("state"), state, verified_admin)

    return [("/datastore-status", page.guard(read_status), "GET"), ("/overview", page.guard(read), "GET"), ("/overview", page.guard(read_whole, write="helper"), "POST")]
