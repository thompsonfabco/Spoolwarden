"""CSV export and import for Hub data and Spoolman files (the design, Hub page).

Exports (`export_csv`):
- `usage` (`days`, `printer`)
- `locations`
- `recent`
- `activity` (`days`)
- `printers` (omits address, serial, and access codes/API keys)
- `lines`
- `inventory-spools` (the inventory's spool export; the old name `spoolman-spools` is accepted until 0.10.0)
- the old name of that set stays accepted
- `spoolman-filaments` (proxied from Spoolman's own CSV export)

Formula-injection guard (`safe_cell`): any cell value whose string form starts with
`=`, `+`, `-`, `@`, `\\t`, `\\r`, or `\\n` is prefixed with `'`.

Imports (`import_spools`, `import_locations`):
- Additive/updating only (never deletes existing spools or locations).
- Support `dry_run=True` by default.
"""
from __future__ import annotations

from spoolwarden.inventory_backends import CompatibleClient, configured_client
from spoolwarden.inventory_port import inventory_provider

import csv
import datetime
import http.client
import io
import json
import logging
import math
import re
import urllib.error
import urllib.request
from typing import Any

from . import alerts_api, config, datastore_mode, demo, events, hostaddr, intake_history, inventory, moved_store, save_identity, storage, storage_api
from .alerts_api import say
from .inventory import import_once, save_replay
from .bridge import registry, usage as bambu_usage
from .bridge.klipper import usage as klipper_usage
from .profiles import lines as lines_mod
from .profiles.errors import ProfileError
from .secret_text import secrets
from .inventory_client import InventoryError, log_refusal, refusal_body, refusal_text
from .spoolman import Spoolman, SpoolmanError
from .station.page import say as catalogue_say

log = logging.getLogger("spoolwarden.csv_io")

EXPORT_SETS = frozenset({
    "usage",
    "locations",
    "recent",
    "activity",
    "printers",
    "lines",
    "inventory-spools",      # the spool export, new name (plan 1.2)
    "spoolman-spools",       # the same export under its old name, accepted until 0.10.0
    "spoolman-filaments",
})

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
_BOOL_TRUE = frozenset({"yes", "true", "1", "y"})
_BOOL_FALSE = frozenset({"no", "false", "0", "n", ""})
_HEX_RE = re.compile(r"^#?([0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?)$")

RECENT_FILAMENT_FIELDS = (
    "vendor",
    "name",
    "material",
    "color_hex",
    "line",
    "count",
    "density",
    "net",
    "tare",
    "sealed",
    "gross",
    "nozzle",
    "bed",
    "location",
    "lot",
    "price_per_kg",
    "note",
)


class CsvError(ValueError):
    """Base error for CSV export/import failures."""

    def __init__(self, message: str, *, status: int = 400, code: str = "bad_request", spool_ids=(), rows_added=(),
                 row_unknown: int | None = None):
        super().__init__(message)
        self.spool_ids = list(spool_ids)  # the spools of a stopped import that are in the inventory
        self.rows_added = list(rows_added)  # the same by file row: {n, count, spool_ids}
        self.row_unknown = row_unknown  # the row of which one spool more may be there
        self.message = message
        self.status = status
        self.code = code


class SpoolmanExportUnavailable(CsvError):
    """Raised when Spoolman does not support its own CSV export endpoint."""

    def __init__(self, message: str | None = None):
        super().__init__(message or say("csv_export_unavailable"), status=501, code="spoolman_export_unavailable")


def safe_cell(value: Any) -> str:
    """Format a CSV cell value and guard against spreadsheet formula injection."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def _write_csv(headers: tuple[str, ...], rows: list[tuple[Any, ...]]) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([safe_cell(v) for v in row])
    return output.getvalue()


def _yes_no(value: Any) -> str:
    return "yes" if value else "no"


def _resolve_printers(printers_map: dict[str, registry.Printer], selector: str | None) -> list[registry.Printer]:
    items = sorted(printers_map.values(), key=lambda p: (registry.display_name(p).casefold(), p.serial))
    if not selector:
        return items
    sel = selector.strip()
    if not sel:
        return items
    if sel in printers_map:
        return [printers_map[sel]]
    low = sel.casefold()
    exact = [p for p in items if registry.display_name(p).casefold() == low]
    if exact:
        return exact
    prefix = [p for p in items if registry.display_name(p).casefold().startswith(low)]
    if len(prefix) == 1:
        return prefix
    if len(prefix) > 1:
        raise CsvError(say("csv_ambiguous_printer", selector=repr(selector)), status=400, code="ambiguous_printer")
    raise CsvError(say("csv_no_printer", selector=repr(selector)), status=404, code="printer_not_found")


def _export_usage(*, days: float = 30, printer: str | None = None, printers_mgr: Any = None) -> str:
    try:
        days_val = float(days)
    except (TypeError, ValueError):
        raise CsvError(say("csv_days_number"), status=400, code="bad_request") from None
    if days_val <= 0:
        raise CsvError(say("csv_days_above_zero"), status=400, code="bad_request")

    printers_map = registry.load()
    selected = _resolve_printers(printers_map, printer)
    collected: list[tuple[str, tuple[Any, ...]]] = []
    from .analytics import configured_usage_registry
    readers = configured_usage_registry()

    for p in selected:
        pname = registry.display_name(p)
        fam = getattr(p, "family", "bambu")
        entries: list[dict] = []
        try:
            if printers_mgr is not None and fam == "klipper" and getattr(printers_mgr, "klipper", None) is not None:
                entries = printers_mgr.klipper.usage(p.serial, days_val)
            elif fam == "klipper":
                entries = klipper_usage.entries(p.serial, days=days_val)
            elif fam == "bambu":
                entries = bambu_usage.entries(p.serial, days=days_val)
            elif fam in readers.keys():
                entries = readers.get(fam)(p.serial, days_val)
        except datastore_mode.DatastoreRefused:
            raise
        except Exception as exc:
            refused = datastore_mode.refusal_from(exc)
            if refused is not None:
                raise refused from None
            entries = []

        for e in entries:
            at = e.get("at") or ""
            taken_off = _yes_no(bambu_usage._written(e))
            undone = _yes_no(bool(e.get("undone")))
            row = (
                at,
                e.get("printer_name") or pname,
                e.get("job") or "",
                e.get("slot") or "",
                e.get("spool_id") if e.get("spool_id") is not None else "",
                e.get("vendor") or "",
                e.get("name") or "",
                e.get("material") or "",
                e.get("grams") if e.get("grams") is not None else "",
                e.get("outcome") or "",
                taken_off,
                undone,
            )
            collected.append((str(at), row))

    collected.sort(key=lambda item: item[0], reverse=True)
    headers = (
        "time",
        "printer",
        "job",
        "slot",
        "spool",
        "vendor",
        "name",
        "material",
        "grams",
        "outcome",
        "taken_off",
        "undone",
    )
    return _write_csv(headers, [r for _, r in collected])


def _export_locations(*, st: storage.Storage | None = None) -> str:
    cur = st if st is not None else storage.current()
    rows: list[tuple[Any, ...]] = []
    for pos, loc in enumerate(cur.locations, start=1):
        rows.append((
            loc.name,
            loc.type,
            loc.limit if loc.limit is not None else "",
            loc.count if loc.count is not None else "",
            loc.prefix if loc.prefix is not None else "",
            loc.fill,
            ";".join(loc.materials or []),
            _yes_no(loc.overflow),
            _yes_no(loc.default_overflow),
            _yes_no(loc.sealed),
            pos,
        ))
    headers = (
        "name",
        "type",
        "limit",
        "count",
        "prefix",
        "fill",
        "materials",
        "overflow",
        "default_overflow",
        "sealed",
        "position",
    )
    return _write_csv(headers, rows)


def _export_recent() -> str:
    rows: list[tuple[Any, ...]] = []
    for rid in intake_history._ids_newest_first():
        try:
            rec = intake_history._load(rid)
        except datastore_mode.DatastoreRefused:
            raise
        except moved_store.Unreachable:
            raise
        except Exception:
            continue
        revs = len(rec.get("revisions") or [])
        saved = rec.get("saved") or []
        if not saved:
            rows.append((
                rec.get("id", rid),
                rec.get("at", ""),
                *["" for _ in RECENT_FILAMENT_FIELDS],
                "",
                revs,
            ))
            continue
        for item in saved:
            vals = item.get("values") or {}
            spools = ";".join(str(sid) for sid in (item.get("spool_ids") or []))
            field_vals = []
            for key in RECENT_FILAMENT_FIELDS:
                val = vals.get(key)
                if key == "sealed" and isinstance(val, bool):
                    val = _yes_no(val)
                elif val is None:
                    val = ""
                field_vals.append(val)
            rows.append((
                rec.get("id", rid),
                rec.get("at", ""),
                *field_vals,
                spools,
                revs,
            ))
    headers = ("record", "added", *RECENT_FILAMENT_FIELDS, "spools", "revisions")
    return _write_csv(headers, rows)


def _actor_label(actor: Any) -> str:
    if isinstance(actor, dict):
        return str(actor.get("name") or actor.get("id") or actor.get("type") or "")
    return str(actor or "")


def _subject_label(subject: Any) -> str:
    if isinstance(subject, dict):
        t = subject.get("type") or ""
        i = subject.get("id") or ""
        return f"{t}:{i}" if (t and i) else str(t or i)
    return str(subject or "")


def _event_text(ev: dict) -> str:
    """The sentence the Hub page and the command line show for the event."""
    title, text = alerts_api.words(ev)
    return secrets(text or title)


def _export_activity(*, days: float = 30, exclude_prefixes: tuple[str, ...] = (), audit=None) -> str:
    try:
        days_val = float(days)
    except (TypeError, ValueError):
        raise CsvError(say("csv_days_number"), status=400, code="bad_request") from None
    if days_val <= 0:
        raise CsvError(say("csv_days_above_zero"), status=400, code="bad_request")

    since_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days_val)
    all_events: list[dict] = []
    since_id = 0
    while True:
        page = events.read(since=since_id, limit=1000, since_at=since_dt, activity=True, audit=audit)
        batch = page.get("events") or []
        if not batch:
            break
        all_events.extend(batch)
        last_id = batch[-1]["id"]
        if len(batch) < 1000 or last_id <= since_id:
            break
        since_id = last_id

    all_events.reverse()
    prefixes = tuple(exclude_prefixes)
    if prefixes:
        all_events = [
            ev for ev in all_events
            if not str(ev.get("kind") or ev.get("type") or "").startswith(prefixes)
        ]
    rows = [
        (
            ev.get("at") or "",
            secrets(_actor_label(ev.get("actor"))),
            ev.get("kind") or "",
            secrets(_subject_label(ev.get("subject"))),
            _event_text(ev),
        )
        for ev in all_events
    ]
    return _write_csv(("time", "who", "kind", "subject", "text"), rows)


def export_printer_name(name: str, kind: str, serial: str, addresses: tuple[str, ...]) -> str:
    """The printer's name in printers.csv (the kit's, the command line's and the Hub page's export alike): as the owner
    chose it, or "" when it is an address or the serial (no address, serial or code). An address is an IP
    literal, a dotted host name, the printer's own address, or a Klipper name that reads as the host it was added at
    (a Klipper name defaults to the host, which may have changed since): one lower-case DNS label with a dash, such as
    "workshop-voron". A name with a capital ("Ender-3", "Voron") was typed by the owner; a Bambu Lab name never
    defaults to a host."""
    label = re.sub(r" \d+$", "", name)
    label = hostaddr.clean(re.sub(r"^(\[[^]]+\]|[^:]+):\d+$", r"\1", label))
    host_label = kind == "klipper" and "-" in label and label == label.lower()
    address_name = ("." in label or host_label or hostaddr.is_literal(label)) and hostaddr.form_error(label) is None
    if (address_name or label.casefold() in {(a or "").casefold() for a in addresses}
            or (kind == "bambu" and name == serial)):
        return ""
    return name


def _safe_printer_name(p: registry.Printer) -> str:
    return export_printer_name(registry.display_name(p), getattr(p, "family", "bambu"), p.serial,
                               (p.ip, getattr(p, "host", "") or ""))


def _slots_from_locations(sm: Spoolman | None) -> dict[str, list[dict]]:
    """{printer id: [{label, spool: {id}}]} from the spools Spoolman holds at a printer's slot location ("<name> – AMS
    <label>", "<name> – <label>"): where a slot's spool comes from in a printer's status too. For an export made without
    the Hub's printers (the command line, as root): the slots that hold a spool, in label order."""
    if sm is None:
        sm = configured_client(config.load(), default=Spoolman)
    ctx = inventory.view_context()
    out: dict[str, list[dict]] = {}
    try:
        spools = inventory_provider(sm).list_spools() or []
    except InventoryError as exc:
        refused = datastore_mode.refusal_from(exc)
        if refused is not None:
            raise refused from None
        raise CsvError(catalogue_say("common_spoolman_unreachable"), status=502, code="spoolman_unreachable") from None
    for s in spools:
        where = ctx.slot_of(s.get("location")) if isinstance(s, dict) and not s.get("archived") else None
        if where is not None:
            out.setdefault(where["printer_id"], []).append({"label": where["slot"], "spool": {"id": s.get("id")}})
    for slots in out.values():
        slots.sort(key=lambda x: (x["label"].casefold(), x["spool"]["id"] if type(x["spool"]["id"]) is int else 0))
    return out


def _export_printers(*, printers_mgr: Any = None, sm: Spoolman | None = None) -> str:
    printers_map = registry.load()
    held = _slots_from_locations(sm) if printers_mgr is None and any(p.configured for p in printers_map.values()) else {}
    rows: list[tuple[Any, ...]] = []
    for p in sorted(printers_map.values(), key=lambda x: (registry.display_name(x).casefold(), x.serial)):
        name = _safe_printer_name(p)
        kind = getattr(p, "family", "bambu")
        model = p.model or ""
        st = None
        if p.configured and printers_mgr is not None:
            try:
                st = printers_mgr.status(p.serial)
            except datastore_mode.DatastoreRefused:
                raise
            except Exception as exc:
                refused = datastore_mode.refusal_from(exc)
                if refused is not None:
                    raise refused from None
                st = None
        elif p.configured:
            st = {"ams": [{"slots": held.get(p.serial, [])}]}
        units = (st.get("ams") if isinstance(st, dict) else None) or []
        slots = [slot for unit in units for slot in (unit.get("slots") or [])]
        if not slots:
            rows.append((name, kind, model, "", ""))
            continue
        for slot in slots:
            spool_id = (slot.get("spool") or {}).get("id")
            rows.append((name, kind, model, slot.get("label") or "", spool_id if type(spool_id) is int else ""))
    return _write_csv(("name", "kind", "model", "slot", "spool"), rows)


def _export_lines() -> str:
    loaded = lines_mod.load()
    rows: list[tuple[Any, ...]] = []
    for ln in sorted(loaded.values(), key=lambda x: (x.vendor.casefold(), x.product.casefold(), x.material.casefold())):
        preset = ln.bambu_parent or ln.orca_parent or ""
        rows.append((ln.vendor, ln.product, ln.material, preset))
    return _write_csv(("vendor", "line", "material", "preset"), rows)


def _sanitize_csv_text(raw_text: str) -> str:
    reader = csv.reader(io.StringIO(raw_text))
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    for row in reader:
        writer.writerow([
            v if v.startswith("'") else safe_cell(v)
            for v in row
        ])
    return output.getvalue()


def _export_spoolman(kind: str, sm: Spoolman | None) -> str:
    demo.stop()                  # this reads Spoolman's own export (not its client): the demo has none
    if sm is None:
        cfg = config.load()
        sm = configured_client(cfg, default=Spoolman)
    if isinstance(sm, CompatibleClient):
        try:
            exported = sm.export_csv(kind)
        except SpoolmanError as e:
            refused = datastore_mode.refusal_from(e)
            if refused is not None:
                raise refused from None
            if e.status in (404, 405, 501):
                raise SpoolmanExportUnavailable() from None
            raise
        if exported is not None:
            return _sanitize_csv_text(exported.decode("utf-8-sig", errors="replace"))
    url = f"{sm.base_url}/api/v1/export/{kind}?fmt=csv"
    req = urllib.request.Request(url, method="GET", headers={"Accept": "text/csv, */*"})
    try:
        with urllib.request.urlopen(req, timeout=sm.timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        if e.code in (404, 405, 501):
            raise SpoolmanExportUnavailable() from e
        sent = refusal_body(e, 4000)
        detail = sent.decode(errors="replace")
        if e.code == 503:
            try:
                body = json.loads(detail)
            except (ValueError, RecursionError):
                body = None
            if isinstance(body, dict):
                refused = datastore_mode.refusal_from(InventoryError("inventory export unavailable", status=503, body=body))
                if refused is not None:
                    raise refused from None
        failed = InventoryError(refusal_text("GET", f"export/{kind}", e.code), status=e.code)
        log_refusal(failed, len(sent))
        raise failed from e
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        raise SpoolmanError("spoolman_unreachable", status=None) from e

    text = raw.decode("utf-8-sig", errors="replace")
    return _sanitize_csv_text(text)


def export_csv(
    export_set: str,
    *,
    days: float = 30,
    printer: str | None = None,
    sm: Spoolman | None = None,
    printers_mgr: Any = None,
    st: storage.Storage | None = None,
    exclude_prefixes: tuple[str, ...] = (),
    audit=None,
) -> str:
    """Generate a UTF-8 CSV string for one of the 8 supported export sets (activity: security events only with
    `audit`, an audit_read Decision or token)."""
    if export_set not in EXPORT_SETS:
        raise CsvError(say("csv_unknown_set", name=repr(export_set)), status=404, code="not_found")
    if export_set == "usage":
        return _export_usage(days=days, printer=printer, printers_mgr=printers_mgr)
    if export_set == "locations":
        return _export_locations(st=st)
    if export_set == "recent":
        return _export_recent()
    if export_set == "activity":
        return _export_activity(days=days, exclude_prefixes=exclude_prefixes, audit=audit)
    if export_set == "printers":
        return _export_printers(printers_mgr=printers_mgr, sm=sm)
    if export_set == "lines":
        return _export_lines()
    if export_set in ("inventory-spools", "spoolman-spools"):
        return _export_spoolman("spools", sm)
    return _export_spoolman("filaments", sm)


# ---------------------------------------------------------------------------
# CSV Import
# ---------------------------------------------------------------------------

def _decode_csv(data: bytes | str, exact: tuple[str, ...] = ()) -> list[dict[str, str]]:
    """The rows as header -> text, every cell trimmed except the columns named in `exact` (text whose spaces count)."""
    if isinstance(data, bytes):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise CsvError(say("csv_not_readable")) from None
    elif isinstance(data, str):
        text = data.lstrip("\ufeff")
    else:
        raise CsvError(say("csv_not_readable"))

    if not text.strip():
        raise CsvError(say("csv_not_readable"))
    try:
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise CsvError(say("csv_not_readable"))
        # Normalize header names
        fieldnames = [h.strip() if isinstance(h, str) else "" for h in reader.fieldnames]
        if any(not h for h in fieldnames):
            raise CsvError(say("csv_not_readable"))
        rows: list[dict[str, str]] = []
        for raw_row in reader:
            if None in raw_row:
                raise CsvError(say("csv_not_readable"))
            cleaned = {
                (k.strip() if isinstance(k, str) else k): (v.strip() if isinstance(v, str) else "")
                for k, v in raw_row.items()
            }
            for k, v in raw_row.items():
                if isinstance(k, str) and k.strip() in exact and isinstance(v, str) and v.strip():
                    cleaned[k.strip()] = v
            if any(cleaned.values()):
                rows.append(cleaned)
        return rows
    except csv.Error:
        raise CsvError(say("csv_not_readable")) from None


def _parse_bool(raw: str, column: str, problems: list[dict[str, str]], default: bool = False) -> bool:
    low = raw.strip().lower()
    if not low:
        return default
    if low in _BOOL_TRUE:
        return True
    if low in _BOOL_FALSE:
        return False
    problems.append({"column": column, "text": say("csv_enter_yes_no", column=column)})
    return default


def _parse_int(raw: str, column: str, problems: list[dict[str, str]], *, default: int | None = None,
               min_val: int | None = None) -> int | None:
    s = raw.strip()
    if not s:
        return default
    try:
        val = int(s)
    except ValueError:
        problems.append({"column": column, "text": say("csv_enter_whole", column=column)})
        return default
    if min_val is not None and val < min_val:
        problems.append({"column": column, "text": say("csv_enter_whole_min", column=column, min=min_val)})
        return default
    return val


def _parse_float(raw: str, column: str, problems: list[dict[str, str]], *, default: float | None = None,
                 above_zero: bool = False) -> float | None:
    s = raw.strip()
    if not s:
        return default
    try:
        val = float(s)
        if not math.isfinite(val):      # "nan" and "inf" are no weight, and no record or answer can carry them
            raise ValueError
    except ValueError:
        problems.append({"column": column, "text": say("csv_enter_number", column=column)})
        return default
    if above_zero and val <= 0:
        problems.append({"column": column, "text": say("csv_enter_number_above_zero", column=column)})
        return default
    return val


def _spool_row_to_item(row: dict[str, str]) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    problems: list[dict[str, str]] = []
    vendor = row.get("vendor", "").strip()
    name = row.get("name", "").strip()
    material = row.get("material", "").strip()
    if not vendor:
        problems.append({"column": "vendor", "text": say("csv_need_vendor")})
    if not name:
        problems.append({"column": "name", "text": say("csv_need_name")})
    if not material:
        problems.append({"column": "material", "text": say("csv_need_material")})

    net_raw = row.get("net", "").strip()
    if not net_raw:
        problems.append({"column": "net", "text": say("csv_need_net")})
        net = None
    else:
        net = _parse_float(net_raw, "net", problems, above_zero=True)
        if net is not None and net <= 0:
            problems.append({"column": "net", "text": say("csv_need_net")})

    count = _parse_int(row.get("count", ""), "count", problems, default=1, min_val=1)
    tare = _parse_float(row.get("tare", ""), "tare", problems, default=None, above_zero=True)     # blank: the add uses the filament's or vendor's
    from .local_reader import DENSITY  # the usual density of each material, shared with the label reader
    usual = DENSITY.get(material.upper().split()[0] if material else "", 1.24)
    density = _parse_float(row.get("density", ""), "density", problems, default=usual, above_zero=True)
    sealed = _parse_bool(row.get("sealed", ""), "sealed", problems, default=True)
    gross = _parse_float(row.get("gross", ""), "gross", problems, default=None, above_zero=True)
    nozzle = _parse_int(row.get("nozzle", ""), "nozzle", problems, default=None)
    bed = _parse_int(row.get("bed", ""), "bed", problems, default=None)
    price_per_kg = _parse_float(row.get("price_per_kg", ""), "price_per_kg", problems, default=None)
    if price_per_kg is not None and price_per_kg < 0:
        problems.append({"column": "price_per_kg", "text": say("csv_enter_number_above_zero", column="price_per_kg")})
        price_per_kg = None
    elif price_per_kg == 0:                      # 0 means no price, as before
        price_per_kg = None

    color_raw = row.get("color_hex", "").strip()
    color_hex = ""
    if color_raw:
        m = _HEX_RE.fullmatch(color_raw)
        if not m:
            problems.append({"column": "color_hex", "text": say("csv_bad_color")})
        else:
            color_hex = m.group(1)

    if gross is not None and count != 1:
        problems.append({"column": "gross", "text": say("csv_gross_count")})
    if gross is not None and tare is not None and gross <= tare:
        problems.append({"column": "gross", "text": say("csv_gross_tare")})

    if problems:
        return None, problems

    item: dict[str, Any] = {
        "vendor": vendor,
        "name": name,
        "material": material,
        "count": count,
        "net": net,
        "density": density,
        "sealed": sealed,
    }
    if tare is not None:
        item["tare"] = tare
    if color_hex:
        item["color_hex"] = color_hex
    if gross is not None:
        item["gross"] = gross
    if nozzle is not None:
        item["nozzle"] = nozzle
    if bed is not None:
        item["bed"] = bed
    if price_per_kg is not None:
        item["price_per_kg"] = price_per_kg
    for opt in ("line", "location", "lot", "note", "bambu_parent"):
        val = row.get(opt, "").strip()
        if val:
            item[opt] = val

    return item, []


def rows_of_spools(data: bytes | str, spool_ids: list[int]) -> list[dict[str, Any]]:
    """The rows of a spools CSV that `spool_ids` came from: [{n, count, spool_ids}]. An import that stopped made the spools
    in the order of its rows, so the last row may have fewer than its `count`."""
    left = list(spool_ids)
    out: list[dict[str, Any]] = []
    for n, raw_row in enumerate(_decode_csv(data), start=1):
        item, problems = _spool_row_to_item(raw_row)
        if not left:
            break
        if item is None or problems:
            continue
        out.append({"n": n, "count": item["count"], "spool_ids": left[:item["count"]]})
        left = left[item["count"]:]
    return out


def _imported_text(known: import_once.Known, total: int, hint: str) -> str:
    """Why a repeat of this import adds nothing, and how to add the file again."""
    state = "old" if not known.date else known.state      # without a record there is no day to tell
    text = catalogue_say(f"csv_import_{state}", date=known.date, count=total, there=known.there, total=total,
                         times=known.turn + 1)      # how often and when last: after a lost answer this tells what happened
    return f"{text} {catalogue_say(hint, count=total)}"


def import_spools(
    sm: Spoolman,
    data: bytes | str,
    *,
    dry_run: bool = True,
    rules: dict | None = None,
    import_id: str | None = None,
    again: bool = False,
    hint: str = "csv_again_api",
) -> dict[str, Any]:
    """Parse and validate a spools CSV, optionally adding new spools to the inventory (additive only). With `import_id`
    or `again` the file's spools are added once, however often and by whomever it is asked
    (`inventory.import_once`): `before` is how many of them are there from an earlier try, `add` leaves them out, and
    `message` says what happened. `imported` (whole, old, ended, changed) means nothing is added without `again`; `unfinished`,
    that a repeat still has records to write up. `hint`: the sentence that tells this client how to say `again`."""
    rows_raw = _decode_csv(data)
    if not rows_raw:
        return {"rows": [], "add": 0, "dry": bool(dry_run)}

    required = {"vendor", "name", "material", "net"}
    header_keys = set(rows_raw[0].keys())
    if not required.issubset(header_keys):
        raise CsvError(say("csv_not_readable"))

    rules_eff = rules if rules is not None else storage.current()
    results: list[dict[str, Any]] = []
    valid_entries: list[tuple[int, dict[str, Any]]] = []

    for idx, raw_row in enumerate(rows_raw, start=1):
        item, problems = _spool_row_to_item(raw_row)
        if problems:
            results.append({"n": idx, "ok": False, "problems": problems, "line": say("csv_left_out")})
            continue
        assert item is not None
        valid_entries.append((idx - 1, item))
        net_str = f"{int(item['net']) if float(item['net']).is_integer() else item['net']} g"
        desc = say("csv_line_add_spools_at" if item.get("location") else "csv_line_add_spools", count=item["count"],
                   vendor=item["vendor"], name=item["name"], material=item["material"], net=net_str,
                   location=item.get("location") or "")
        results.append({"n": idx, "ok": True, "problems": [], "line": desc})

    total_add = sum(item["count"] for _, item in valid_entries)
    if total_add > import_once.MOST:        # before anything is asked about its parts: a mistyped count would take minutes
        raise CsvError(catalogue_say("csv_too_many_spools", count=total_add, most=import_once.MOST), code="too_many_spools")
    out: dict[str, Any] = {"rows": results, "add": total_add, "dry": bool(dry_run)}

    if valid_entries:
        items_only = [item for _, item in valid_entries]
        known = None
        if import_id is not None:
            try:
                save_identity.save_id(import_id)
            except ValueError as e:
                raise CsvError(str(e), status=400, code="invalid_import_id") from e
        if import_id is not None or again:
            try:
                known = import_once.status(sm, items_only, again=again)
            except save_replay.SaveUnsupported:     # another inventory or the demo: no marks, so as without an id
                pass
            except save_replay.SaveError as e:
                cause = e.__cause__
                if isinstance(cause, (InventoryError, datastore_mode.DatastoreRefused)):
                    raise cause
                else:
                    raise CsvError(str(e), status=503, code=e.code) from e
        rows = [valid_entries[place][0] + 1 for place in range(len(items_only))]
        stands = known is not None and known.state in import_once.NEEDS_WORD
        there = [0] * len(items_only)
        if known is not None:
            there = [len(ids) for ids in import_once.by_item(items_only, known.have)]
            before = sum(there)
            out.update(add=0 if stands else total_add - before, before=before, total=total_add)
            if stands:
                out.update(imported=known.state, unfinished=known.state == "whole" and bool(known.todo),
                           message=_imported_text(known, total_add, hint))
            elif known.state == "open":
                out["message"] = catalogue_say("csv_import_some_there", count=before)
        # what is still to be added, and the place of each of these items in `items_only`
        rest: list[tuple[int, dict[str, Any]]] = []
        for place, item in enumerate(items_only):
            if there[place] >= item["count"]:
                results[valid_entries[place][0]]["line"] = catalogue_say("csv_line_added_before")
                continue
            if there[place]:
                results[valid_entries[place][0]]["line"] = catalogue_say("csv_line_added_part", made=there[place],
                                                                         count=item["count"])
            elif stands:
                results[valid_entries[place][0]]["line"] = catalogue_say("csv_line_not_added")
            if not stands:
                rest.append((place, {**item, "count": item["count"] - there[place]}))

        def tell(add_res, places: list[int], texts: dict[int, list[str]]) -> None:
            # the add's other lines ("new vendor ...") belong to no row: a row's line is the sentence of its own item
            sentences = [t for t in add_res.lines if t.startswith(("Added ", "Would add "))]
            taken = 0
            for entry in add_res.items:
                pieces = max(len(entry.get("placements") or ()), 1)       # an item split over boxes has a sentence per box
                text = "; ".join(sentences[taken:taken + pieces])
                taken += pieces
                pos = entry.get("index")
                if text and isinstance(pos, int) and 0 <= pos < len(places):
                    texts.setdefault(places[pos], []).append(text)

        texts: dict[int, list[str]] = {}
        try:
            if rest and (known is None or dry_run or not out["before"]):
                # add_and_link, as the app's add does: it also records each item's product line and its base preset.
                # With an id the whole file is checked by a preview first, so that it is taken whole or not at all
                try:
                    add_res = inventory.add_and_link(sm, [dict(it) for _, it in rest], rules_eff,
                                                     bool(dry_run) or known is not None, None)
                except inventory.ItemsInvalid as e:
                    e.problems = [{**p, "item": rest[p["item"]][0]}
                                  if isinstance(p.get("item"), int) and 0 <= p["item"] < len(rest) else p
                                  for p in e.problems]
                    raise
                tell(add_res, [place for place, _ in rest], texts)
                if not dry_run and known is None:
                    out["spool_ids"] = list(add_res.spool_ids)
            if not dry_run and known is not None:
                ids: list[int] = []
                if not stands or known.state == "whole":
                    texts = {}
                    for part, res, made_now in import_once.add(sm, items_only, rules_eff, rows, known):
                        tell(res, [place for place, _ in part if there[place] < items_only[place]["count"]], texts)
                        ids += made_now
                out.update(add=len(ids), spool_ids=ids)
                if not ids and not stands and total_add:     # another try made them meanwhile
                    now = import_once.status(sm, items_only)
                    if now.state in import_once.NEEDS_WORD:
                        out.update(imported=now.state, message=_imported_text(now, total_add, hint))
            for place, text in texts.items():
                results[valid_entries[place][0]]["line"] = "; ".join(text)
        except import_once.Stopped as e:
            text = str(e)
            if again and hint == "csv_again_api" and e.code == "csv_import_stopped":
                text = f"{text} {catalogue_say('csv_import_no_again_api')}"      # its "again" would add all once more
            raise CsvError(text, status=502 if e.code == "csv_import_stopped" else 409, code=e.code,
                           spool_ids=e.spool_ids, rows_added=e.rows_added, row_unknown=e.row_unknown) from e
        except inventory.ItemsInvalid as e:
            for prob in e.problems:
                item_pos = prob.get("item")
                if isinstance(item_pos, int) and 0 <= item_pos < len(valid_entries):
                    res_idx = valid_entries[item_pos][0]
                    results[res_idx]["ok"] = False
                    results[res_idx]["line"] = say("csv_left_out")
                    results[res_idx]["problems"].append({
                        "column": prob.get("field") or "row",
                        "text": prob.get("message") or str(e),
                    })
            out["add"] = 0          # the add takes the whole file or none: the preview says what the commit does
            if not dry_run:
                raise CsvError(str(e), status=400, code="invalid_items") from e
        except ProfileError as e:   # a Bambu Studio parent the uploaded system presets do not have
            parent = str(e.extra.get("parent") or "").strip()
            for row_idx, item in valid_entries:
                if parent and str(item.get("bambu_parent") or "").strip() == parent:
                    results[row_idx].update(ok=False, line=say("csv_left_out"))
                    results[row_idx]["problems"].append({"column": "bambu_parent", "text": e.message})
            out["add"] = 0
            if not dry_run:
                raise CsvError(e.message, status=e.status, code=e.code) from e

    return out


def import_locations(
    data: bytes | str,
    *,
    dry_run: bool = True,
    before: storage.Storage | None = None,
    sm: Spoolman | None = None,
) -> dict[str, Any]:
    """Parse and validate a locations CSV; adds new locations and updates same-named ones (never deletes). With `sm`
    the change is held to what the spools forbid (`storage_api.check_change`) and a set whose prefix changes has its
    spools renamed, as a save of the list does; without it the list alone is checked."""
    rows_raw = _decode_csv(data, exact=("prefix",))
    if not rows_raw:
        return {"rows": [], "add": 0, "change": 0, "dry": bool(dry_run)}

    if "name" not in rows_raw[0]:
        raise CsvError(say("csv_not_readable"))

    try:
        before_st = before if before is not None else (storage.current() if dry_run else storage.peek())
    except storage.Unreadable:
        raise CsvError(storage_api.say("storage_nothing_saved"), status=409, code="storage_changed") from None
    merged = storage.copy_of(before_st)

    results: list[dict[str, Any]] = []
    # Map index in merged.locations -> CSV row index (0-based in results)
    loc_to_csv: dict[int, int] = {}
    row_kind: dict[int, str] = {}                 # results index -> "add" or "change" (not read back from the text)
    add_count = 0
    change_count = 0

    for idx, raw_row in enumerate(rows_raw, start=1):
        problems: list[dict[str, str]] = []
        name = raw_row.get("name", "").strip()
        if not name:
            problems.append({"column": "name", "text": say("csv_need_location_name")})

        loc_type = raw_row.get("type", "").strip().lower() or storage.BULK
        if loc_type not in (storage.BULK, storage.CONTAINERS):
            problems.append({"column": "type", "text": say("csv_bad_type")})

        limit = _parse_int(raw_row.get("limit", ""), "limit", problems, default=None, min_val=1)
        count = _parse_int(raw_row.get("count", ""), "count", problems, default=None, min_val=1)
        prefix = raw_row.get("prefix", "") or None          # the exact text before the number, spaces included
        fill = raw_row.get("fill", "").strip().lower() or storage.NONE
        if fill not in (storage.NONE, storage.ANY, storage.MATERIALS):
            problems.append({"column": "fill", "text": say("csv_bad_fill")})

        mats_raw = raw_row.get("materials", "").strip()
        materials = [m.strip() for m in re.split(r"[;,]", mats_raw) if m.strip()] if mats_raw else []
        overflow = _parse_bool(raw_row.get("overflow", ""), "overflow", problems, default=False)
        default_overflow = _parse_bool(raw_row.get("default_overflow", ""), "default_overflow", problems, default=False)
        sealed = _parse_bool(raw_row.get("sealed", ""), "sealed", problems, default=False)

        if problems:
            results.append({"n": idx, "ok": False, "problems": problems, "line": say("csv_left_out")})
            continue

        existing = merged.by_name(name)
        if (prefix is None and existing is not None and existing.type == storage.CONTAINERS
                and loc_type == storage.CONTAINERS):
            prefix = existing.prefix                       # an empty cell leaves the set's own prefix alone
        new_loc = storage.Location(
            name=name,
            type=loc_type,
            id=existing.id if existing is not None else None,
            limit=limit if loc_type == storage.BULK else None,
            count=count if loc_type == storage.CONTAINERS else None,
            prefix=prefix if loc_type == storage.CONTAINERS else None,
            fill=fill,
            materials=materials,
            overflow=overflow,
            default_overflow=default_overflow,
            sealed=sealed,
        )
        if existing is not None:
            pos = merged.locations.index(existing)
            merged.locations[pos] = new_loc
            loc_to_csv[pos] = idx - 1
            change_count += 1
            desc = say("csv_line_change_location", name=name, type=loc_type)
            row_kind[idx - 1] = "change"
        else:
            pos = len(merged.locations)
            merged.locations.append(new_loc)
            loc_to_csv[pos] = idx - 1
            add_count += 1
            desc = say("csv_line_add_location", name=name, type=loc_type)
            row_kind[idx - 1] = "add"
        results.append({"n": idx, "ok": True, "problems": [], "line": desc})

    val_problems = storage.validate(merged.locations, before_st.locations)
    positions = {}
    unread: list = []        # why the spools could not be counted
    taken = (storage_api.taken_or_unknown(sm, plan=before_st.rename_plan, positions=positions, why=unread)
             if sm is not None else None)
    if taken is not None:
        val_problems = [*val_problems, *storage_api.check_change(before_st, merged, taken)]
    for vp in val_problems:
        if vp.row is not None and vp.row in loc_to_csv:
            r_idx = loc_to_csv[vp.row]
            results[r_idx]["ok"] = False
            results[r_idx]["line"] = say("csv_left_out")
            results[r_idx]["problems"].append({"column": vp.field, "text": say("csv_problem_line", field=vp.field, error=vp.error)})
        elif vp.row is None and results:
            results[0]["ok"] = False
            results[0]["problems"].append({"column": vp.field, "text": say("csv_problem_line", field=vp.field, error=vp.error)})

    has_errors = any(not r["ok"] for r in results)
    if has_errors:
        add_count = sum(1 for i, r in enumerate(results) if r["ok"] and row_kind.get(i) == "add")
        change_count = sum(1 for i, r in enumerate(results) if r["ok"] and row_kind.get(i) == "change")

    if not dry_run:
        if has_errors:
            first_msg = next(
                (p["text"] for r in results for p in r["problems"]),
                say("csv_locations_invalid"),
            )
            raise CsvError(first_msg, status=400, code="invalid_locations")
        renamed = storage.renames(before_st, merged)
        if renamed and before_st.rename_pending:
            bound = before_st.rename_plan.keys() & {"authority", "registered"}
            fix = storage_api.say("storage_fix_review_inventory") if bound else storage_api.say("storage_fix_rename_unfinished")
            raise CsvError(f"{storage_api.say('storage_error_rename_unfinished')} {fix}",
                           status=409, code="rename_unfinished")
        try:
            if renamed and sm is not None:
                if taken is None:
                    from .api.middleware import maintenance_text
                    busy = maintenance_text(unread[0]) if unread else None
                    if busy is not None:
                        raise CsvError(busy, status=503, code="inventory_maintenance")
                    raise CsvError(storage_api.say("storage_error_spoolman_unreachable"), status=502,
                                   code="spoolman_unreachable")
                inventory.rename_locations(sm, renamed, publication=(before_st, merged))
            else:
                storage.save(merged, before=before_st, expected=before_st, positions=positions)
        except storage.InventoryChanged as failure:
            raise CsvError(storage_api.inventory_conflict(before_st, failure), status=409, code="storage_changed") from None
        except (storage.StorageChanged, storage.Unreadable):
            raise CsvError(storage_api.say("storage_nothing_saved"), status=409, code="storage_changed") from None

    return {
        "rows": results,
        "add": add_count,
        "change": change_count,
        "dry": bool(dry_run),
    }
