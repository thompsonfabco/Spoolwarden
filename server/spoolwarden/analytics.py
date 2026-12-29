"""Monthly filament usage analytics.

Aggregates Bambu (`usage.jsonl`) and Klipper (`usage.xml`) filament-used logs into monthly totals,
printer and material breakdowns, plain-language insights for the current month, and honesty notes.
"""
from __future__ import annotations

from spoolwarden.inventory_backends import configured_client

from spoolwarden.inventory_port import inventory_provider

import datetime as dt
import time
from typing import Any, Callable

from .core.registry import ContributionRegistry

from . import config, datastore_mode, demo, events, usage_cost
from .alerts_api import say
from .bridge import registry, usage as busage, usage_ledger
from .bridge.klipper import usage as kusage
from .inventory_client import InventoryClient, InventoryError

REMOVED_PRINTER_ID = "_removed"
REMOVED_PRINTER_NAME = say("analytics_removed_printer")
UNKNOWN_MATERIAL = say("analytics_unknown_material")
_UNFINISHED = frozenset({"failed", "cancelled", "unknown"})


def _fmt_weight(grams: float) -> str:
    if grams >= 1000:
        return f"{grams / 1000:.2f} kg"
    return f"{round(grams)} g"


def _month_keys(count: int, now: float) -> list[str]:
    cur = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    y, m = cur.year, cur.month
    keys: list[str] = []
    for _ in range(count):
        keys.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    keys.reverse()
    return keys


def _entry_month(e: dict) -> str | None:
    at = e.get("at")
    if isinstance(at, str) and len(at) >= 7 and at[4] == "-":
        return at[:7]
    ended = e.get("ended")
    if isinstance(ended, (int, float)) and not isinstance(ended, bool):
        return dt.datetime.fromtimestamp(ended, dt.timezone.utc).strftime("%Y-%m")
    return None


def _is_logged_only(e: dict) -> bool:
    if e.get("source") == "moonraker":
        return e.get("spool_id") is None
    return bool(e.get("observe")) or e.get("spool_id") is None or bool(e.get("error"))


def _default_inventory() -> InventoryClient | None:
    try:
        cfg = config.load()
        url = (cfg.get("spoolman_url") or "").strip()
        return configured_client(cfg, default=InventoryClient) if url else None
    except Exception:  # noqa: BLE001 - unconfigured or unreadable config must not break analytics
        return None


def _money_view(groups):
    parts = {code: {k: round(amount, 2) for k, amount in values.items()} for code, values in sorted(groups.items())}
    single = next(iter(parts.values())) if len(parts) == 1 else {}
    return {"by_currency": parts, "currency": next(iter(parts)) if len(parts) == 1 else None,
            "cost": single.get("cost", None if parts else 0.0),
            "unfinished_cost": single.get("unfinished_cost", None if parts else 0.0)}


def _spool_info(spool_id: Any, sm: InventoryClient | None, cache: dict[int, dict[str, Any]],
                state: dict) -> dict[str, Any] | None:
    if not isinstance(spool_id, int) or isinstance(spool_id, bool):
        return None
    if spool_id in cache:
        return cache[spool_id]
    if sm is None or state.get("down"):
        return None
    try:
        spool = inventory_provider(sm).get_spool(spool_id)
        fil = spool.get("filament") or {}
        mat = (fil.get("material") or "").strip() or None
        raw_price = spool.get("price")
        raw_weight = spool.get("initial_weight") or fil.get("weight")
        if not (isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool) and raw_price > 0):
            raw_price = fil.get("price")
            raw_weight = fil.get("weight") or spool.get("initial_weight")
        ppg: float | None = None
        if (isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool) and raw_price > 0
                and isinstance(raw_weight, (int, float)) and not isinstance(raw_weight, bool) and raw_weight > 0):
            ppg = float(raw_price) / float(raw_weight)
        info = {"material": mat, "price_per_g": ppg, "currency": usage_cost.snapshot(spool).get("price_currency"),
                "authority": getattr(spool, "authority", None), "registered": spool.get("registered")}
    except datastore_mode.DatastoreRefused:
        raise
    except InventoryError as e:
        refused = datastore_mode.refusal_from(e)
        if refused is not None:
            raise refused from e
        if e.status != 404:
            state["down"] = True
        info = {"material": None, "price_per_g": None}
    except Exception:  # noqa: BLE001
        state["down"] = True
        info = {"material": None, "price_per_g": None}
    cache[spool_id] = info
    return info


def _spool_material(spool_id: Any, sm: InventoryClient | None, cache: dict[int, Any], state: dict) -> str | None:
    info = _spool_info(spool_id, sm, cache, state)
    return info["material"] if info else None


UsageReader = Callable[[str, float], list[dict]]


def build_usage_registry(extra: tuple[tuple[str, UsageReader], ...] = ()) -> ContributionRegistry[UsageReader]:
    """Assemble usage readers for known printer families."""
    readers: ContributionRegistry[UsageReader] = ContributionRegistry()
    from functools import partial
    for name, reader in (("bambu", partial(busage.entries, evidence=True)), ("klipper", partial(kusage.entries, evidence=True)), *extra):
        if not callable(reader):
            raise TypeError("expected a usage reader")
        readers.register(name, reader)
    readers.seal()
    return readers


def configured_usage_registry() -> ContributionRegistry[UsageReader]:
    from .core.plugins import enabled_trusted_plugins

    extra = tuple(item for plugin in enabled_trusted_plugins() for item in plugin.usage_readers)
    return build_usage_registry(extra)


def _collect_entries(days: float, printer_filter: str | None, *,
                     readers: ContributionRegistry[UsageReader] | None = None,
                     source_ids: bool = False) -> list[tuple[str, str, dict]]:
    """Return `[(group_id, display_name, entry), ...]` across all active and removed printers, for totals: without the
    entries that are not `busage.counted`."""
    if readers is None:
        readers = configured_usage_registry()
    known = registry.load()
    printers_dir = demo.where(config.paths().state / "printers", "printers")
    seen: set[str] = set()
    sources: list[tuple[str, str, str, str]] = []

    for pid, p in known.items():
        seen.add(pid)
        sources.append((pid, pid, registry.display_name(p), p.family))

    if usage_ledger.active():      # ENTERPRISE_PG: no usage files; the ledger names the printers it has rows of
        for pid, kind in usage_ledger.printers():
            if pid not in seen:
                sources.append((pid, REMOVED_PRINTER_ID, REMOVED_PRINTER_NAME, "bambu" if kind == "bambu" else "klipper"))
    elif printers_dir.is_dir():
        for d in sorted(printers_dir.iterdir()):
            if not d.is_dir() or d.name in seen:
                continue
            has_jsonl = (d / busage.FILE).is_file() or (d / busage.DIR).is_dir()
            has_xml = (d / kusage.FILE).is_file()
            if not (has_jsonl or has_xml):
                continue
            if has_jsonl:
                sources.append((d.name, REMOVED_PRINTER_ID, REMOVED_PRINTER_NAME, "bambu"))
            if has_xml:
                sources.append((d.name, REMOVED_PRINTER_ID, REMOVED_PRINTER_NAME, "klipper"))

    out: list[tuple[str, str, dict]] = []
    for serial, gid, gname, family in sources:
        if printer_filter is not None and serial != printer_filter and gid != printer_filter:
            continue
        if family not in readers.keys():
            continue
        try:
            items = readers.get(family)(serial, days)
        except busage.UsageNotFound:
            continue
        if isinstance(items, list):
            for e in busage.counted(items):
                out.append((serial if source_ids else gid, gname, e))
    return out


def _spools_finished_in_month(month: str) -> int:
    try:
        y, m = (int(x) for x in month.split("-"))
        start = dt.datetime(y, m, 1, tzinfo=dt.timezone.utc)
        n, cur = 0, 0
        while True:
            res = events.read(cur, 1000, "spool.emptied", since_at=start, include_undo=True)
            got = res.get("events", [])
            # an undo writes a spool.emptied of its own (undo_of set), and an undone one never counted
            n += sum(1 for ev in got if str(ev.get("at") or "")[:7] == month and ev.get("undo_of") is None
                     and not ev.get("undone"))
            if len(got) < 1000 or res["next"] <= cur:
                return n
            cur = res["next"]
    except Exception as exc:  # noqa: BLE001
        refused = datastore_mode.refusal_from(exc)
        if refused is not None:
            raise refused
        return 0


def view(months: int = 12, printer: str | None = None, *, sm: InventoryClient | None = None,
         now: float | None = None) -> dict:
    """Return `{months, insights, notes}` for the last `months` (1..13) months, optionally filtered to one printer."""
    if isinstance(months, bool) or not isinstance(months, int) or not 1 <= months <= 13:
        raise ValueError("months must be 1 to 13")
    printer_filter = (printer or "").strip() or None
    ts = time.time() if now is None else float(now)
    keys = _month_keys(months, ts)
    oldest_y, oldest_m = (int(x) for x in keys[0].split("-"))
    oldest_ts = dt.datetime(oldest_y, oldest_m, 1, tzinfo=dt.timezone.utc).timestamp()
    days = max(1.0, (ts - oldest_ts) / 86400.0 + 1.0)

    raw_entries = _collect_entries(days, printer_filter)
    spool_client = sm if sm is not None else _default_inventory()
    spool_cache: dict[int, dict[str, Any]] = {}
    sm_state: dict = {}

    buckets: dict[str, dict] = {
        k: {
            "month": k,
            "grams": 0.0,
            "prints": 0,
            "unfinished_prints": 0,
            "unfinished_grams": 0.0,
            "_money": {},
            "logged_only_grams": 0.0,
            "no_weight_prints": 0,
            "_printers": {},
            "_materials": {},
            "_biggest": None,
        }
        for k in keys
    }

    def printer_row(bucket: dict, gid: str, gname: str) -> dict:
        return bucket["_printers"].setdefault(gid, {"id": gid, "name": gname, "grams": 0.0, "prints": 0})

    groups = {id(e): (gid, gname) for gid, gname, e in raw_entries}
    for m, rows in busage.by_print([e for _, _, e in raw_entries]):
        if m not in buckets:
            continue
        b = buckets[m]
        b["prints"] += 1
        printer_row(b, *groups[id(rows[0])])["prints"] += 1
        if any(e.get("outcome") in _UNFINISHED for e in rows):  # without an outcome (before it was kept): not counted
            b["unfinished_prints"] += 1
        weights = [e["grams"] for e in rows
                   if isinstance(e.get("grams"), (int, float)) and not isinstance(e["grams"], bool)]
        if not weights:
            b["no_weight_prints"] += 1
        total = float(sum(w for w in weights if w > 0))
        if total > 0 and (b["_biggest"] is None or total > b["_biggest"]):
            b["_biggest"] = total

    for gid, gname, e in raw_entries:
        if e.get("undone"):
            continue
        m = _entry_month(e)
        if m not in buckets:
            continue
        b = buckets[m]

        raw_g = e.get("grams")
        has_weight = isinstance(raw_g, (int, float)) and not isinstance(raw_g, bool)
        g = float(raw_g) if (has_weight and raw_g > 0) else 0.0
        if g > 0:
            b["grams"] += g
            if _is_logged_only(e):
                b["logged_only_grams"] += g

        is_unfinished = e.get("outcome") in _UNFINISHED
        if is_unfinished:
            b["unfinished_grams"] += g

        printer_row(b, gid, gname)["grams"] += g

        if g > 0:
            info = _spool_info(e.get("spool_id"), spool_client, spool_cache, sm_state)
            original = usage_cost.material_cost(e)
            if (original is None and "price_amount" not in e and info and info.get("price_per_g") is not None
                    and (not e.get("inventory_authority") or e["inventory_authority"] == info.get("authority"))
                    and (not e.get("spool_registered") or e["spool_registered"] == info.get("registered"))):
                original = (info.get("currency") or "", g * info["price_per_g"])
            if original:
                currency, amount = original
                grouped = b["_money"].setdefault(currency, {"cost": 0.0, "unfinished_cost": 0.0})
                grouped["cost"] += float(amount)
                if is_unfinished:
                    grouped["unfinished_cost"] += float(amount)
            mat = (e.get("material") or "").strip() if isinstance(e.get("material"), str) else ""
            if not mat:
                mat = (info["material"] if info else None) or UNKNOWN_MATERIAL
            b["_materials"][mat] = b["_materials"].get(mat, 0.0) + g

    months_out: list[dict] = []
    cur_biggest: float | None = None
    for k in keys:
        b = buckets[k]
        by_printer = sorted(
            ({"id": p["id"], "name": p["name"], "grams": round(p["grams"], 2), "prints": p["prints"]}
             for p in b["_printers"].values()),
            key=lambda p: (-p["grams"], -p["prints"], p["name"]),
        )
        by_material = sorted(
            ({"material": mat, "grams": round(mg, 2)} for mat, mg in b["_materials"].items()),
            key=lambda x: (-x["grams"], x["material"]),
        )
        row: dict[str, Any] = {
            "month": k,
            "grams": round(b["grams"], 2),
            "prints": b["prints"],
            "unfinished_prints": b["unfinished_prints"],
            "unfinished_grams": round(b["unfinished_grams"], 2),
            **_money_view(b["_money"]),
            "logged_only_grams": round(b["logged_only_grams"], 2),
            "no_weight_prints": b["no_weight_prints"],
            "by_printer": by_printer,
            "by_material": by_material,
        }
        if by_material:
            row["top_material"] = by_material[0]["material"]
        if k == keys[-1]:
            cur_biggest = b["_biggest"]
        months_out.append(row)

    cur = months_out[-1]
    prev = months_out[-2] if len(months_out) >= 2 else None
    insights: list[dict[str, str]] = []

    if cur["grams"] > 0:
        if prev is not None and prev["grams"] > 0:
            text = say("analytics_insight_total_prev", used=_fmt_weight(cur["grams"]), last=_fmt_weight(prev["grams"]))
        else:
            text = say("analytics_insight_total", used=_fmt_weight(cur["grams"]))
        insights.append({"key": "total", "text": text})

    known_mats = [m for m in cur["by_material"] if m["material"] != UNKNOWN_MATERIAL]
    if known_mats:
        fav = known_mats[0]
        insights.append({"key": "favourite_material",
                         "text": say("analytics_insight_favourite", material=fav["material"],
                                     used=_fmt_weight(fav["grams"]))})

    if cur["by_printer"] and (cur["by_printer"][0]["grams"] > 0 or cur["by_printer"][0]["prints"] > 0):
        bp = cur["by_printer"][0]
        insights.append({"key": "busiest_printer",
                         "text": say("analytics_insight_busiest", printer=bp["name"], used=_fmt_weight(bp["grams"]),
                                     count=bp["prints"])})

    if cur["unfinished_prints"] > 0:
        insights.append({"key": "unfinished",
                         "text": say("analytics_insight_unfinished", count=cur["unfinished_prints"],
                                     total=cur["prints"], used=_fmt_weight(cur["unfinished_grams"]))})

    if cur_biggest is not None:
        insights.append({"key": "biggest_print",
                         "text": say("analytics_insight_biggest", used=_fmt_weight(cur_biggest))})

    finished_spools = _spools_finished_in_month(cur["month"])
    if finished_spools > 0:
        insights.append({"key": "spools_finished", "text": say("analytics_insight_finished", count=finished_spools)})

    notes: list[str] = []
    logged_total = sum(m["logged_only_grams"] for m in months_out)
    if logged_total > 0:
        notes.append(say("analytics_note_logged", grams=round(logged_total)))
    no_weight_total = sum(m["no_weight_prints"] for m in months_out)
    if no_weight_total > 0:
        notes.append(say("analytics_note_no_weight", count=no_weight_total))

    money = {}
    for bucket in buckets.values():
        for code, amounts in bucket["_money"].items():
            group = money.setdefault(code, {"cost": 0.0, "unfinished_cost": 0.0})
            for k, amount in amounts.items():
                group[k] += amount

    totals = {
        "grams": round(sum(m["grams"] for m in months_out), 2),
        "prints": sum(m["prints"] for m in months_out),
        "unfinished_prints": sum(m["unfinished_prints"] for m in months_out),
        "unfinished_grams": round(sum(m["unfinished_grams"] for m in months_out), 2),
        **_money_view(money),
    }

    result = {"months": months_out, "totals": totals, "insights": insights, "notes": notes}
    from .analytics_metrics import configured_registry, collect

    metrics = collect(configured_registry(), tuple(keys), printer_filter, ts)
    if metrics:
        result["metrics"] = metrics
    return result
