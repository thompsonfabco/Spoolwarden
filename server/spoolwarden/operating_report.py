"""Monthly operating reports over retained, authorized usage evidence."""
from __future__ import annotations

import csv
import datetime as dt
import html
import io
import re
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__, analytics, audit_read, demo, events, usage_cost
from .csv_io import safe_cell


def bounds(month, zone, now):
    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month):
        raise ValueError("Choose a month in YYYY-MM format.")
    try:
        tz = ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("Choose an available IANA time zone.") from None
    year, number = map(int, month.split("-"))
    today = dt.datetime.fromtimestamp(now, tz)
    age = (today.year - year) * 12 + today.month - number
    if not 0 <= age <= 12:
        raise ValueError("Choose one of the most recent 13 months.")
    start = dt.datetime(year, number, 1, tzinfo=tz)
    end = dt.datetime(year + (number == 12), number % 12 + 1, 1, tzinfo=tz)
    return start, end


def _time(row):
    value = row.get("ended")
    if usage_cost.number(value):
        return value
    try:
        if isinstance(value, str):
            if re.fullmatch(r"[0-9]{1,12}(?:[.][0-9]{1,12})?", value):
                return float(value)
            at = dt.datetime.fromisoformat(value)
        else:
            at = dt.datetime.fromisoformat(row["at"])
        return at.timestamp() if at.tzinfo is not None else None
    except (ValueError, TypeError, KeyError, OverflowError, OSError):
        return None


def _stored_grams(value):
    """Journal values are text after serialization. Missing or malformed mass stays unknown."""
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    return value if usage_cost.number(value) else None


def visible_usage(start, end, printer, decision, days):
    """Enterprise's verified database context filters rows before any use in totals."""
    if not audit_read.caller_of(decision):
        raise PermissionError("Sign in or unlock the Hub to read this report.")
    store = events.store()
    if not isinstance(store, events.PgEventStore) or events._is_root():
        raise PermissionError("The scoped Enterprise usage history is unavailable.")
    with store.workshop_access(decision, inventory=False):
        cursor, high, records = 0, store.last_id(), {}
        while cursor < high:
            page = store.read(cursor, 1000, "usage.recorded,usage.undone", since_at=start, audit=decision)
            for ev in store.workshop_rows(page["events"], decision, high):
                if ev["id"] > high:
                    break
                data = ev.get("data") or {}
                pid, eid = data.get("printer"), data.get("entry")
                if not pid or not eid or (printer and pid != printer):
                    continue
                identity = (str(data.get("spool") or ""), data.get("inventory_authority"), data.get("spool_registered"))
                key = pid, eid, identity, ev.get("workshop_occurrence")
                if ev.get("undone"):
                    continue
                if ev["kind"] == "usage.undone":
                    records.pop(key, None)
                else:
                    # Use the transaction's own clock. The event may be appended after the month closed.
                    records[key] = (pid, (ev.get("subject") or {}).get("name") or pid,
                                    {"id": eid, "ended": ev["workshop_occurrence"],
                                     "workshop_source": key,
                                     "grams": _stored_grams(data.get("grams")),
                                     "print_id": data.get("run") or data.get("printer_job")})
            if page["next"] <= cursor:
                break
            cursor = page["next"]

        candidates = {}
        for pid in {key[0] for key in records}:
            for source_pid, _, usage in analytics._collect_entries(days, pid, source_ids=True):
                identity = (str(usage.get("spool_id") or ""), usage.get("inventory_authority"), usage.get("spool_registered"))
                occurred = _time({"ended": usage.get("ended")})
                if occurred is None:
                    continue
                key = source_pid, usage.get("id"), identity, occurred
                if key not in records or not all(identity) or not _public(usage) or usage.get("undone"):
                    continue
                if records[key][2]["grams"] is None or records[key][2]["grams"] != usage.get("grams"):
                    continue
                candidates[key] = None if key in candidates else usage

        for key, usage in candidates.items():
            if usage is None:
                continue
            row = records[key][2]
            for field in ("price_amount", "price_weight_g", "price_currency", "price_source"):
                if field in usage:
                    row[field] = usage[field]
        return records.values()


def _public(row):
    # Global readers have no scope argument. Never aggregate records marked for private attribution.
    return (row.get("scope") in (None, "", "public", "global") and
            not any(row.get(k) for k in ("private", "owner_id", "employee_id", "cost_center_id", "project_id")))


def project(records, start, end, now, overhead=0.0, overhead_currency=""):
    """Deduplicate transaction lines by printer and source ID. Legacy unnamed runs remain ungrouped."""
    if not usage_cost.number(overhead) or overhead > 1_000_000 or (overhead and not usage_cost.currency(overhead_currency)):
        raise ValueError("Enter a nonnegative overhead and a three-letter currency code.")
    groups, seen = {}, set()
    for pid, name, entry in records:
        if not _public(entry) or entry.get("undone"):
            continue
        when = _time(entry)
        if when is None or when > now or not start.timestamp() <= when < end.timestamp():
            continue
        eid = entry.get("id")
        identity = entry.get("workshop_source") or (pid, eid)
        if not eid or identity in seen:
            continue
        seen.add(identity)
        run = entry.get("print_id") or (entry.get("job") if entry.get("source") == "moonraker" else None)
        # Distinct old usage lines cannot establish whether they belong to the same print.
        group = groups.setdefault((pid, run or identity, bool(run)),
                                  {"printer": name, "print": run, "lines": 0, "known_mass": 0,
                                   "grams": Decimal(0), "unpriced": 0, "costs": {}, "sources": set()})
        group["lines"] += 1
        if usage_cost.number(entry.get("grams")):
            group["known_mass"] += 1
            group["grams"] += Decimal(str(entry["grams"]))
        cost = usage_cost.material_cost(entry)
        if cost is None:
            group["unpriced"] += 1
        else:
            code, amount = cost
            group["costs"][code] = group["costs"].get(code, Decimal(0)) + amount
            source = entry.get("price_source")
            rate = Decimal(str(entry["price_amount"])) * 1000 / Decimal(str(entry["price_weight_g"]))
            group["sources"].add((source if source in ("spool", "filament") else "usage", code, rate))
    costs = {}
    for group in groups.values():
        for code, value in group["costs"].items():
            costs[code] = costs.get(code, Decimal(0)) + value
    lines = sum(row["lines"] for row in groups.values())
    known_mass = sum(row["known_mass"] for row in groups.values())
    identified = sum(bool(row["print"]) for row in groups.values())
    return {"version": __version__, "start": start.isoformat(), "end": end.isoformat(), "zone": str(start.tzinfo),
            "as_of": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(), "lines": lines,
            "identified": identified, "known_mass": known_mass,
            "grams": sum((v["grams"] for v in groups.values()), Decimal(0)) if known_mass else None,
            "unpriced": sum(row["unpriced"] for row in groups.values()), "costs": costs,
            "overhead": Decimal(str(overhead)) * identified, "overhead_currency": overhead_currency,
            "overhead_per_print": overhead, "groups": list(groups.values())}


def report(month, zone, printer, now, *, decision=None, overhead=0.0, overhead_currency=""):
    start, end = bounds(month, zone, now)
    days = max(1, (now - start.timestamp()) / 86400 + 1)
    if decision is not None:
        records = visible_usage(start, end, printer, decision, days)
    else:
        # Klipper's local usage file is live-only. Demo readers use only isolated Bambu fixtures.
        readers = analytics.configured_usage_registry()
        if demo.is_on():
            from .core.registry import ContributionRegistry
            readers = ContributionRegistry()
            from functools import partial
            readers.register("bambu", partial(analytics.busage.entries, evidence=True))
            readers.seal()
        records = analytics._collect_entries(days, printer, source_ids=True, readers=readers)
    data = project(records, start, end, now, overhead, overhead_currency)
    data["source"] = "report_visible_events" if decision is not None else "report_printer_logs"
    return data


def formatted(value):
    return format(value.normalize(), "f") if isinstance(value, Decimal) and value else str(value or 0)


def cells(data, say):
    """Both the print view and CSV use the same units, evidence and totals."""
    unknown = say("report_unknown")
    def mass(value):
        return formatted(value) if value is not None else unknown

    def prices(costs):
        # Round after adding original-currency values at full decimal precision.
        values = []
        for code, value in sorted(costs.items()):
            places = 2
            if code in ("BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "UYI", "VND", "VUV", "XAF", "XOF", "XPF"):
                places = 0
            elif code in ("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"):
                places = 3
            elif code in ("CLF", "UYW"):
                places = 4
            values.append(f"{code} {value:.{places}f}")
        return ", ".join(values) or unknown

    meta = [
        (say("report_period"), f"{data['start']} / {data['end']}"),
        (say("report_time_zone"), data["zone"]), (say("report_as_of"), data["as_of"]),
        (say("report_version"), data["version"]), (say("report_source"), say(data["source"])),
        (say("report_coverage"), say("report_coverage_note")),
        (say("report_identified_prints"), data["identified"]),
    ]
    if data["overhead_per_print"]:
        meta.append((say("report_overhead"), f"{data['overhead_currency']} {formatted(data['overhead'])} "
                     f"({formatted(data['overhead_per_print'])} × {data['identified']})"))
    headings = [say(k) for k in ("report_printer", "report_print", "report_lines", "report_known_mass",
                                "report_grams", "report_unpriced", "report_cost", "report_price_source")]
    rows = [(r["printer"], r["print"] or unknown, r["lines"], r["known_mass"],
             mass(r["grams"] if r["known_mass"] else None), r["unpriced"], prices(r["costs"]),
             ", ".join(f"{say('report_price_' + source)} ({code} {rate:.4f}/kg)"
                       for source, code, rate in sorted(r["sources"])) or unknown)
            for r in data["groups"]]
    totals = (say("report_total"), "", data["lines"], data["known_mass"], mass(data["grams"]),
              data["unpriced"], prices(data["costs"]), "")
    return meta, headings, rows, totals


def render(data, say, *, csv_format=False):
    meta, head, rows, totals = cells(data, say)
    if csv_format:
        out = io.StringIO(newline="")
        writer = csv.writer(out)
        for row in (*meta, (), head, *rows, totals):
            writer.writerow([safe_cell(v) for v in row])
        return out.getvalue()

    def esc(value):
        return html.escape(str(value), quote=True)

    def body_row(row):
        return "<tr><th scope='row'>" + esc(row[0]) + "</th>" + "".join(f"<td>{esc(v)}</td>" for v in row[1:]) + "</tr>"

    return ("<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<link rel='stylesheet' href='/setup/shared/tokens.css'><link rel='stylesheet' href='/setup/setup_analytics.css'>"
            f"<title>{esc(say('report_title'))}</title></head><body class='an-report'><main>"
            f"<h1>{esc(say('report_title'))}</h1><button id='print'>{esc(say('report_print_button'))}</button><dl>"
            + "".join(f"<dt>{esc(k)}</dt><dd>{esc(v)}</dd>" for k, v in meta) + "</dl><table>"
            f"<caption>{esc(say('report_lines'))}</caption><thead><tr>"
            + "".join(f"<th scope='col'>{esc(v)}</th>" for v in head) + "</tr></thead><tbody>"
            + "".join(body_row(row) for row in rows) + "</tbody><tfoot>" + body_row(totals) + "</tfoot></table>"
            "<script src='/setup/print_operating_report.js'></script></main></body></html>")
