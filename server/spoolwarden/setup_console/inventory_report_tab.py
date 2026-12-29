"""Print and export the authorized spool list with explicit, safe column projections."""
from __future__ import annotations

import datetime as dt

import anyio
from starlette.responses import JSONResponse, Response

from .. import csv_io, enterprise
from ..inventory_visibility import public_row
from .history_tab import _require_get_code


# Ordered public fields of the inventory listing; credential, tag and free-text metadata are never columns.
COLUMNS = ("id", "filament_id", "vendor", "name", "material", "location", "state", "remaining_g", "net_g", "tare_g")
DEFAULT_COLUMNS = ("id", "vendor", "name", "material", "location", "remaining_g")  # Default sheet and CSV order.


def projection(body, listing):
    from ..setup_page import Refused
    fmt = body.get("format", "sheet")
    if fmt not in ("sheet", "csv", "json"):
        raise Refused(400, "Choose a sheet, CSV or JSON.")
    columns = body.get("columns", list(DEFAULT_COLUMNS))
    if (not isinstance(columns, list) or not 1 <= len(columns) <= len(COLUMNS)
            or any(not isinstance(k, str) or k not in COLUMNS for k in columns) or len(set(columns)) != len(columns)):
        raise Refused(400, "Choose distinct, permitted inventory columns.", field="columns")
    if fmt == "sheet" and not {"id", "location"}.issubset(columns):
        raise Refused(400, "The print sheet requires spool ID and location.")
    selected = body.get("ids", [])
    if not isinstance(selected, list) or any(type(v) is not int or v <= 0 for v in selected):
        raise Refused(400, "Invalid spool selection.")
    authority, fid = body.get("authority"), body.get("filament_id")
    if not isinstance(authority, str) or not authority:
        raise Refused(409, "Reload the current inventory before exporting.")
    if fid is not None and (type(fid) is not int or fid <= 0):
        raise Refused(400, "Invalid filament ID.")
    if any(not isinstance(body.get(k, ""), str) for k in ("q", "filter", "sort")):
        raise Refused(400, "Invalid inventory filter.")
    answer = listing(body.get("q", ""), body.get("filter", ""), 0, None, None,
                     body.get("sort", "id_asc"), fid, authority, public_row)
    if answer.get("authority", authority) != authority:
        raise Refused(409, "Inventory changed during the export.")
    selected = set(selected)
    rows = [{key: row.get(key) for key in columns} for row in answer["spools"]
            if not selected or row.get("id") in selected]
    return {"version": 1, "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "columns": columns, "rows": rows}


def routes(page, run, listing):
    from ..setup_page import Refused

    async def export(request, body):
        token = await _require_get_code(page, request)
        user = getattr(request.state, "enterprise_user", None)
        if enterprise.auth_enabled() and user is not None and not await anyio.to_thread.run_sync(
                page._rbac_allowed, user, "GET", "/setup/api/spools"):
            raise Refused(403, "Insufficient inventory permission.")
        try:
            data = await anyio.to_thread.run_sync(run, projection, body, listing)
        except ValueError as e:
            raise Refused(400, str(e)) from None
        if token:
            request.state.set_trust = token
        fmt = body.get("format", "sheet")
        page.audit(request, f"inventory {fmt} exported ({len(data['rows'])} rows)")
        if fmt == "csv":
            columns = data["columns"]
            output = csv_io._write_csv(tuple(columns), [tuple(r[k] for k in columns) for r in data["rows"]])
            return Response(output, media_type="text/csv",
                            headers={"Content-Disposition": 'attachment; filename="inventory.csv"'})
        headers = {"Content-Disposition": 'attachment; filename="inventory.json"'} if fmt == "json" else {}
        return JSONResponse(data, headers=headers)

    return [("/spools/export/report", page.guard(export), "POST")]
