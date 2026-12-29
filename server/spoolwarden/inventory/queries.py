"""Read-only inventory queries, view formatting, filtering, and pagination."""
from __future__ import annotations

import json
import re
import sys

from .. import spool_reuse, tags
from ..spoolman import Spoolman, SpoolmanError
from .provider import InventoryProvider, inventory_provider
from .spoolman_client import (
    FilterError,
    PageError,
    SEALED_COMMENT,
    _all_spools,
    _is_int,
    log,
)

FILTERS = ("sealed", "opened", "loaded", "low", "checked_out")


def prev_entry(s: dict) -> tuple[str, str | None]:
    """(home, since): the place a loaded spool came from and the time of the load. The home is `extra.prev_location`
    exactly as older Hubs write and read it (plain place text); the time is in `extra.prev_since` beside it, used only
    when it names that same home (an older Hub moving the spool rewrites prev_location alone). No `prev_since`: no time."""
    ex = s.get("extra") or {}
    v = ex.get("prev_location")
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            pass
    since = None
    if isinstance(v, dict):                                 # the unreleased object form: still read
        home, since = v.get("location"), v.get("since")
    else:
        home = v
        w = ex.get("prev_since")
        if isinstance(w, str):
            try:
                w = json.loads(w)
                if isinstance(w, str) and w:                # the current form: a JSON string holding the {location, since} object
                    w = json.loads(w)
            except ValueError:
                w = None
        if isinstance(w, dict) and w.get("location") == home:
            since = w.get("since")
    return (home if isinstance(home, str) else ""), (since if isinstance(since, str) and since else None)


def checked_out(s: dict) -> bool:
    """A spool is checked out from the load into a printer until it is returned, with or without a recorded home: a
    remembered home (`prev_location`, the older release's own signal) or the time of the load (`prev_since`)."""
    home, since = prev_entry(s)
    return bool(home or since)


def prev_extra(home: str, since: str | None = None) -> dict:
    """The `extra` entries for a checked-out spool: its `home` ("" when it came from no place) and the time of the load.
    `prev_location` stays the plain place, as older Hubs wrote it (empty with no place), so a rolled-back Hub still
    finds the home; the checked-out mark and its time go in `prev_since`: the {"location", "since"} object (the location
    being that same home, possibly "") as JSON text inside a JSON string, because Spoolman rejects a text extra field
    whose value is not a string (`prev_entry` also reads the object written directly by 0.7 builds). Neither home nor time: not checked out, both emptied."""
    if not home and not since:
        return {"prev_location": json.dumps(""), "prev_since": json.dumps("")}
    return {"prev_location": json.dumps(home),
            "prev_since": json.dumps(json.dumps({"location": home, "since": since}) if since else "")}


def describe(s: dict) -> str:
    f = s.get("filament") or {}
    return (f"spool {s['id']} {(f.get('vendor') or {}).get('name', '?')} {f.get('name', '?')} "
            f"@ {s.get('location')} ({s.get('remaining_weight')} g)")


def _one_byte_apart(a: str, b: str) -> bool:
    pa, pb = a.split(":"), b.split(":")
    return len(pa) == len(pb) > 1 and sum(x != y for x, y in zip(pa, pb)) == 1


def tag_neighbours(sm: Spoolman | InventoryProvider, nfc_id: str) -> list[int]:
    """Spools whose tag differs from `nfc_id` in exactly one byte: tags cut from one roll have UIDs like that
    (a:b:b:... vs a:b:c:...), so a tap may have picked up the wrong one of a batch."""
    uid = tags.normalize_uid(nfc_id)
    out = []
    for s in _all_spools(sm):
        t = tags.stored(s)
        try:
            t = tags.normalize_uid(t) if t else None
        except ValueError:
            continue
        if t and _one_byte_apart(t, uid):
            out.append(s["id"])
    return sorted(out)


def state_of(s: dict) -> str:
    """"empty" (archived, or no filament left), "sealed" (the sealed note is still on it) or "opened"."""
    left = s.get("remaining_weight")
    if s.get("archived") or (isinstance(left, (int, float)) and left <= 0):
        return "empty"
    return "sealed" if SEALED_COMMENT in (s.get("comment") or "") else "opened"


def filter_names() -> list[str]:
    """The filter names this Hub applies: the list answers' top-level `filters` (an interface shows "Checked out" only
    when it is there; an answer without it is an older Hub). Present even when no spool is returned."""
    return list(FILTERS)


def filter_counts(sm: Spoolman | InventoryProvider) -> dict[str, int]:
    """How many spools each filter keeps (empty spools never count), from the same `spool_view` the filters use: the
    "Running low" count with `checked_out` (and the others) beside it."""
    ctx = view_context()
    out = dict.fromkeys(FILTERS, 0)
    for sp in find(sm, "", False):
        v = spool_view(sp, ctx)
        if v["state"] == "empty":
            continue
        for f in FILTERS:
            out[f] += bool(v["state"] == f if f in ("sealed", "opened") else v["loaded"] is not None
                           if f == "loaded" else v[f])
    return out


class ViewContext:
    """What `spool_view` needs beyond the spool: the running-low threshold and the printers a slot location can
    name. Build one per list (`view_context()`), so a list reads the registry and the alert settings once."""

    def __init__(self, low_g: float, printers: list[tuple[str, str, str, str]]):
        self.low_g = low_g
        self.printers = printers            # (location prefix, printer id, printer name, family), longest prefix first

    def slot_of(self, location) -> dict | None:
        """`{printer_id, printer, slot}` when `location` is a printer's slot ("<name> – AMS <label>" on a Bambu Lab
        printer, "<name> – <label>" on a Klipper one), else None."""
        loc = location or ""
        for prefix, pid, name, family in self.printers:
            if loc.startswith(prefix) and len(loc) > len(prefix) and family in ("bambu", "klipper"):
                return {"printer_id": pid, "printer": name, "slot": loc[len(prefix):]}
        return None


def view_context() -> ViewContext:
    from .. import alerts, moved_store
    from ..bridge import registry, status
    rows = []
    # The web unit never has the printer registry: the files are root and Hub only, and `sw_web_r` has no right on
    # the schema (a row holds the printer's address, its id is the serial). Its spools name no printer.
    with moved_store.shared():
        low = alerts.load()["running_low_g"]    # first: it reads under its own lock, before anything is held here
        for pid, p in ({} if moved_store.web_unit() else registry.load()).items():
            name = registry.display_name(p)
            rows.append((f"{name} {status.DASH} " + ("" if p.family == "klipper" else "AMS "), pid, name, p.family))
    rows.sort(key=lambda r: -len(r[0]))
    return ViewContext(low, rows)


def spool_view(s: dict, ctx: ViewContext | None = None) -> dict:
    """One spool as the phones read it (GET spools/{id}, and `view` / `before` of an edit): location, remaining, net and
    empty spool weight, tag, state, filament (number, brand, name, material, colour) and lot, and two more: `loaded`
    ({printer_id, printer, slot} when the spool is recorded in a printer's slot, else None) and `low` (opened and at
    or under the running-low threshold), and the checked-out trio: `checked_out` (loaded into a printer and not yet
    returned, home or no home), `home` (the place it came from, else None) and `checked_out_since` (the time of the
    load; None for an older entry). Weights are grams. Give `ctx` (`view_context()`) when viewing a list."""
    ctx = ctx or view_context()
    f = s.get("filament") or {}
    tare = s.get("spool_weight")
    if tare is None:
        tare = f.get("spool_weight")
    state = state_of(s)
    left = s.get("remaining_weight")
    home, since = prev_entry(s)
    low = (state == "opened" and isinstance(left, (int, float)) and not isinstance(left, bool)
           and left <= ctx.low_g)
    return {"id": s.get("id"), "location": s.get("location"), "remaining_g": left,
            "net_g": f.get("weight"), "tare_g": tare, "tag": tags.stored(s) or None, "state": state,
            "filament_id": f.get("id"), "vendor": (f.get("vendor") or {}).get("name"), "name": f.get("name"),
            "material": f.get("material"), "color_hex": f.get("color_hex"), "lot": s.get("lot_nr"),
            "loaded": ctx.slot_of(s.get("location")), "low": low,
            "checked_out": bool(home or since), "home": home or None, "checked_out_since": since}


def with_spools(entries: list[dict], sm: Spoolman | InventoryProvider) -> list[dict]:
    """Each usage entry with `spool`: the spool it was taken from (id, brand, name, material, colour, state), or None
    when it names none or Spoolman no longer has it (a spool id can be reused: `spool_id` stays the entry's own record).
    An inventory that cannot be read leaves `spool` None, so the log still lists. So does an entry taken off an earlier
    spool of the same number. Give it entries read with their evidence (`spool_registered` tells the spool); the answer
    has none of it."""
    from ..bridge.usage import EVIDENCE
    found: dict = {}
    spools: dict = {}       # id -> the spool as read, to tell an entry of an earlier spool
    down = False
    ctx = view_context()
    for sid in {e.get("spool_id") for e in entries if _is_int(e.get("spool_id"))}:
        try:
            spools[sid] = None if down else inventory_provider(sm).get_spool(sid)
            found[sid] = None if down else spool_view(spools[sid], ctx)
        except SpoolmanError as e:
            if e.status != 404:
                log.warning("usage: cannot name spool %s: %s", sid, e)
                down = True
            found[sid] = None
    keys = ("id", "vendor", "name", "material", "color_hex", "state")
    return [{**{k: v for k, v in e.items() if k not in EVIDENCE}, "spool": {k: found[e["spool_id"]][k] for k in keys}
             if found.get(e.get("spool_id")) and not spool_reuse.other_spool(e, spools[e["spool_id"]]) else None}
            for e in entries]


def spool_number(q: str) -> int | None:
    """The spool number a search is, when all of it is one ("10" or "#10"), else None. Such a search also finds that
    spool when it is emptied; no list and no other search shows an emptied spool."""
    m = re.fullmatch(r"#?([0-9]{1,18})", q.strip())
    return int(m[1]) if m else None


def find(sm: Spoolman | InventoryProvider, q: str, sealed_only: bool) -> list[dict]:
    words = q.lower().split()
    named = spool_number(q)  # the one archived spool this search may show
    out = []
    for s in inventory_provider(sm).list_spools(archived=named is not None):
        if s.get("archived") and s.get("id") != named:
            continue
        if sealed_only and SEALED_COMMENT not in (s.get("comment") or ""):
            continue
        f = s.get("filament") or {}
        hay = " ".join([str((f.get("vendor") or {}).get("name") or ""), str(f.get("name") or ""), f.get("material") or "",
                        s.get("location") or "", tags.stored(s) or ""]).lower()
        if all(w in hay or w.lstrip("#") == str(s.get("id")) for w in words):
            out.append(s)
    return out


def search(sm: Spoolman | InventoryProvider, q: str, sealed_only: bool, flt: str | None = None) -> list[dict]:
    """`find`, narrowed by `flt` (GET /api/spools `filter`): sealed, opened, loaded (recorded in a printer slot) or
    low (running low) or checked_out (loaded into a printer, not yet returned). None: every spool that is not empty. Each row is Spoolman's spool plus `view`, its
    `spool_view`."""
    if flt not in (None, "") and flt not in FILTERS:
        raise FilterError(f"filter must be one of {', '.join(FILTERS)}")
    ctx = view_context()
    out = []
    for sp in find(sm, q, sealed_only):
        v = spool_view(sp, ctx)
        if flt in (None, ""):
            keep = v["state"] != "empty"
        elif flt in ("sealed", "opened"):
            keep = v["state"] == flt
        elif flt == "loaded":
            keep = v["loaded"] is not None and v["state"] != "empty"
        elif flt == "checked_out":
            keep = v["checked_out"] and v["state"] != "empty"
        else:
            keep = v["low"]
        if keep:
            out.append({**sp, "view": v})
    return out


def listing(sm: Spoolman | InventoryProvider, q: str, sealed_only: bool, flt: str | None = None) -> list[dict]:
    """The rows of `GET api/spools` (and its web twin), each Spoolman's spool plus `view`: with a `flt` the filter's
    (`search`, empty spools left out); without one every spool, as before, now with its `view`."""
    if flt:
        return search(sm, q, sealed_only, flt)
    ctx = view_context()
    pkg = sys.modules.get(__package__)
    find_fn = pkg.find if pkg is not None else find
    return [{**s, "view": spool_view(s, ctx)} for s in find_fn(sm, q, sealed_only)]


def page_args(params) -> tuple[int, int | None]:
    """`offset` (default 0) and `limit` (default none: all the rest) from query parameters."""
    out = []
    for key, low, default in (("offset", 0, 0), ("limit", 1, None)):
        raw = params.get(key)
        if raw in (None, ""):
            out.append(default)
            continue
        try:
            n = int(raw)
        except (TypeError, ValueError):
            n = None
        if n is None or n < low:
            raise PageError(f"{key} must be a whole number of at least {low}", key)
        out.append(n)
    return out[0], out[1]


def page(rows: list, offset: int, limit: int | None) -> tuple[list, dict]:
    """The rows from `offset` (at most `limit`), and the paging fields of the reply: `total` (all matches),
    `offset`, and `has_more` (more rows after this page)."""
    end = len(rows) if limit is None else offset + limit
    return rows[offset:end], {"total": len(rows), "offset": offset, "has_more": end < len(rows)}


def filaments(sm: Spoolman | InventoryProvider, q: str = "") -> list[dict]:
    """Spoolman's filaments matching every word of `q` (vendor, name, material), with or without spools, for a
    manual add's picker. Fields carry an add item's names (net, tare, nozzle, bed), so a client copies them; `tare`
    is the filament's spool weight, else its vendor's empty spool weight. A filament without a vendor is listed with
    vendor ""."""
    words = (q or "").lower().split()
    counts: dict = {}
    for s in inventory_provider(sm).list_spools():
        fid = (s.get("filament") or {}).get("id")
        counts[fid] = counts.get(fid, 0) + 1
    out = []
    for f in inventory_provider(sm).list_filaments():
        v = f.get("vendor") or {}
        vendor = str(v.get("name") or "")
        if any(w not in f"{vendor} {f.get('name') or ''} {f.get('material') or ''}".lower() for w in words):
            continue
        tare = f.get("spool_weight")
        out.append({"id": f["id"], "vendor": vendor, "name": f.get("name"), "material": f.get("material"),
                    "density": f.get("density"), "net": f.get("weight"),
                    "tare": tare if tare is not None else v.get("empty_spool_weight"),
                    "color_hex": f.get("color_hex"), "nozzle": f.get("settings_extruder_temp"),
                    "bed": f.get("settings_bed_temp"), "spools": counts.get(f["id"], 0)})
    return sorted(out, key=lambda f: (f["vendor"].lower(), str(f["name"] or "").lower()))


def vendors(sm: Spoolman | InventoryProvider) -> list[dict]:
    """Spoolman's vendors (name and empty spool weight as `tare`), for a manual add's vendor choice."""
    return sorted(({"id": v["id"], "name": str(v.get("name") or ""), "tare": v.get("empty_spool_weight")}
                   for v in inventory_provider(sm).list_vendors()), key=lambda v: str(v["name"]).lower())
