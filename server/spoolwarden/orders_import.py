"""Filament order history importer (CSV and JSON) stored in `<state>/orders.json`.

Provides `load_orders()` for analytics and reorder suggestions, plus `parse_orders()`,
`import_orders()`, and `summarize_orders()` for the Hub API.
"""
from __future__ import annotations

import contextlib
import csv
import datetime as dt
import errno
import itertools
import hashlib
import io
import json
import math
import os
import re
import uuid
from pathlib import Path
from typing import Any, Callable

from .core.registry import ContributionRegistry

from . import config, datastore_mode, locks, moved_store, pairing

FILE = "orders.json"
LOCK = "orders.lock"

_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY"}
_ALIASES: dict[str, tuple[str, ...]] = {
    "id": ("id",),
    "order_ref": ("order_id", "order_number", "order_no"),
    "date": ("date", "order_date", "purchased_at", "purchase_date"),
    "seller": ("seller", "vendor", "store", "shop", "supplier", "brand", "merchant"),
    "material": ("material", "filament", "filament_type", "type"),
    "color": ("color", "colour", "color_name", "shade"),
    "weight_g": ("weight_g", "weight", "grams", "net_g", "net_weight", "weight_grams"),
    "weight_kg": ("weight_kg", "kg", "net_kg"),
    "price": ("price", "unit_price", "cost", "amount", "total"),
    "currency": ("currency", "curr"),
    "qty": ("qty", "quantity", "count", "spools"),
    "spool_id": ("spool_id", "spool"),
    "notes": ("notes", "note", "comment", "memo"),
}
_KG_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*kg\s*$", re.I)
_G_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*g(?:rams?)?\s*$", re.I)


class OrderImportError(ValueError):
    """Raised when order import input is empty, malformed, or contains invalid rows."""

    def __init__(self, message: str, *, code: str = "invalid_orders", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def orders_path() -> Path:
    return config.paths().state / FILE


def _lock_path() -> Path:
    return config.paths().state / LOCK


_STORE_LOCK = locks.ProcessLock(_lock_path)  # one read-merge-save of the orders file at a time, across threads and processes


def _norm_key(key: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(key or "").strip().lower())


def _pick(row: dict[str, Any], field: str) -> Any:
    norm = {_norm_key(k): v for k, v in row.items() if k is not None}
    for alias in _ALIASES[field]:
        if alias in norm:
            val = norm[alias]
            if val is not None and str(val).strip() != "":
                return val
    return None


def _parse_date(raw: Any) -> str:
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d/%m/%Y"):
        try:
            return dt.datetime.strptime(s[:10], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


_MAX_VALUE = 1e12  # Largest weight in grams or price accepted in one order row.
_MAX_QTY = 1_000_000  # Largest quantity accepted in one order row.


def _finite(val: float, what: str, idx: int) -> float:
    """Return `val` or refuse the row when it is NaN, infinite or out of range (those cannot be stored or summed)."""
    if not math.isfinite(val) or abs(val) > _MAX_VALUE:
        raise OrderImportError(f"Row {idx}: invalid {what}", code="invalid_row")
    return val


def _parse_weight_g(row: dict[str, Any], idx: int) -> float | None:
    raw_kg = _pick(row, "weight_kg")
    if raw_kg is not None:
        try:
            val = float(str(raw_kg).strip())
        except ValueError as e:
            raise OrderImportError(f"Row {idx}: invalid weight_kg {raw_kg!r}", code="invalid_row") from e
        if not _finite(val, "weight_kg", idx) > 0:
            raise OrderImportError(f"Row {idx}: weight_kg must be positive", code="invalid_row")
        return _finite(round(val * 1000.0, 2), "weight_kg", idx)

    raw_g = _pick(row, "weight_g")
    if raw_g is None:
        return None
    if isinstance(raw_g, (int, float)) and not isinstance(raw_g, bool):
        val = float(raw_g)
    else:
        s = str(raw_g).strip()
        m_kg = _KG_RE.match(s)
        m_g = _G_RE.match(s)
        try:
            if m_kg:
                val = float(m_kg.group(1)) * 1000.0
            elif m_g:
                val = float(m_g.group(1))
            else:
                val = float(s)
        except ValueError as e:
            raise OrderImportError(f"Row {idx}: invalid weight_g {raw_g!r}", code="invalid_row") from e
    if not _finite(val, "weight_g", idx) > 0:
        raise OrderImportError(f"Row {idx}: weight_g must be positive", code="invalid_row")
    return round(val, 2)


def _parse_price_and_currency(row: dict[str, Any], idx: int) -> tuple[float | None, str]:
    raw_curr = _pick(row, "currency")
    currency = str(raw_curr).strip().upper() if raw_curr is not None else ""
    raw_price = _pick(row, "price")
    if raw_price is None:
        return None, currency
    if isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool):
        price = float(raw_price)
    else:
        s = str(raw_price).strip()
        for sym, code in _CURRENCY_SYMBOLS.items():
            if s.startswith(sym):
                if not currency:
                    currency = code
                s = s[len(sym):].strip()
                break
        s = s.replace(",", "")
        try:
            price = float(s)
        except ValueError as e:
            raise OrderImportError(f"Row {idx}: invalid price {raw_price!r}", code="invalid_row") from e
    if _finite(price, "price", idx) < 0:
        raise OrderImportError(f"Row {idx}: price cannot be negative", code="invalid_row")
    if not currency:
        currency = "USD"
    return round(price, 2), currency


def _parse_qty(raw: Any, idx: int) -> int:
    if raw is None:
        return 1
    if isinstance(raw, int) and not isinstance(raw, bool):
        qty = raw
    else:
        try:
            qty = int(float(str(raw).strip()))
        except (ValueError, OverflowError) as e:
            raise OrderImportError(f"Row {idx}: invalid qty {raw!r}", code="invalid_row") from e
    if qty < 1:
        raise OrderImportError(f"Row {idx}: qty must be at least 1", code="invalid_row")
    if qty > _MAX_QTY:
        raise OrderImportError(f"Row {idx}: qty is too large", code="invalid_row")
    return qty


def _parse_spool_id(raw: Any, idx: int) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    try:
        return int(str(raw).strip())
    except ValueError as e:
        raise OrderImportError(f"Row {idx}: invalid spool_id {raw!r}", code="invalid_row") from e


def _order_id(rec: dict[str, Any], *, occurrence: int = 0, order_ref: str = "") -> str:
    key_fields: tuple[Any, ...] = (
        rec["date"], rec["seller"], rec["material"], rec["color"],
        rec["weight_g"], rec["price"], rec["currency"], rec["qty"],
        rec["spool_id"], rec["notes"],
    )
    if order_ref or occurrence:
        key_fields = key_fields + (order_ref, occurrence)
    payload = json.dumps(key_fields, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:12]


def _normalize_row(
    row: dict[str, Any],
    idx: int,
    imported_at: str,
    *,
    counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    seller = str(_pick(row, "seller") or "").strip()
    material = str(_pick(row, "material") or "").strip()
    color = str(_pick(row, "color") or "").strip()
    notes = str(_pick(row, "notes") or "").strip()
    date = _parse_date(_pick(row, "date"))
    weight_g = _parse_weight_g(row, idx)
    price, currency = _parse_price_and_currency(row, idx)
    qty = _parse_qty(_pick(row, "qty"), idx)
    spool_id = _parse_spool_id(_pick(row, "spool_id"), idx)

    if not (seller or material or price is not None or weight_g is not None or spool_id is not None):
        raise OrderImportError(
            f"Row {idx}: order must include at least seller, material, weight_g, price, or spool_id",
            code="invalid_row",
        )

    rec: dict[str, Any] = {
        "date": date,
        "seller": seller,
        "material": material,
        "color": color,
        "weight_g": weight_g,
        "price": price,
        "currency": currency,
        "qty": qty,
        "spool_id": spool_id,
        "notes": notes,
    }
    explicit_id = str(_pick(row, "id") or "").strip()
    order_ref = str(_pick(row, "order_ref") or "").strip()
    if explicit_id:
        rec["id"] = explicit_id
    else:
        base_id = _order_id(rec, occurrence=0, order_ref=order_ref)
        occ = counts.get(base_id, 0) if counts is not None else 0
        if counts is not None:
            counts[base_id] = occ + 1
        rec["id"] = base_id if occ == 0 else _order_id(rec, occurrence=occ, order_ref=order_ref)
    rec["imported_at"] = imported_at
    return rec


OrderParser = Callable[[str], list[dict[str, Any]]]


def _json_rows(stripped: str) -> list[dict[str, Any]]:
    raw_rows: list[dict[str, Any]] = []
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as e:
        raise OrderImportError(f"Invalid JSON: {e.msg}", code="invalid_format") from e
    if isinstance(parsed, dict):
        for key in ("orders", "items", "records"):
            if isinstance(parsed.get(key), list):
                parsed = parsed[key]
                break
        else:
            parsed = [parsed]
    if not isinstance(parsed, list):
        raise OrderImportError("JSON orders must be a list of objects", code="invalid_format")
    for idx, item in enumerate(parsed, start=1):
        if not isinstance(item, dict):
            raise OrderImportError(f"Row {idx}: expected a JSON object", code="invalid_row")
        raw_rows.append(item)
    return raw_rows


def _csv_rows(stripped: str) -> list[dict[str, Any]]:
    raw_rows: list[dict[str, Any]] = []
    reader = csv.DictReader(io.StringIO(stripped))
    if not reader.fieldnames or not any(f and f.strip() for f in reader.fieldnames):
        raise OrderImportError("CSV header row is missing", code="invalid_format")
    for row in reader:
        if not any(v is not None and str(v).strip() for v in row.values()):
            continue
        raw_rows.append(row)
    return raw_rows


def build_parser_registry(extra: tuple[tuple[str, OrderParser], ...] = ()) -> ContributionRegistry[OrderParser]:
    """Assemble trusted parsers; all parsed rows still pass common normalization."""
    registry: ContributionRegistry[OrderParser] = ContributionRegistry()
    for key, parser in (("csv", _csv_rows), ("json", _json_rows), *extra):
        if key == "auto" or not callable(parser):
            raise ValueError("invalid order parser")
        registry.register(key, parser)
    registry.seal()
    return registry


_PARSERS = build_parser_registry()


def parse_orders(raw: str | bytes, fmt: str = "auto", *, parsers: ContributionRegistry[OrderParser] | None = None) -> list[dict[str, Any]]:
    """Parse CSV or JSON order data into normalized order dicts."""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8-sig", errors="replace")
    elif isinstance(raw, str):
        text = raw.lstrip("\ufeff")
    else:
        raise OrderImportError("Order data must be text", code="invalid_format")

    stripped = text.strip()
    if not stripped:
        raise OrderImportError("No order data provided", code="empty_input")

    fmt_norm = (fmt or "auto").strip().lower()
    if parsers is None:
        from .core.plugins import enabled_trusted_plugins

        extra = tuple(item for plugin in enabled_trusted_plugins() for item in plugin.order_parsers)
        parsers = build_parser_registry(extra) if extra else _PARSERS
    if fmt_norm != "auto" and fmt_norm not in parsers.keys():
        raise OrderImportError(f"Unsupported order format: {fmt!r}", code="invalid_format")

    if fmt_norm == "auto":
        fmt_norm = "json" if stripped[0] in "[{\"" else "csv"

    imported_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw_rows = parsers.get(fmt_norm)(stripped)
    if not isinstance(raw_rows, list) or any(not isinstance(row, dict) for row in raw_rows):
        raise OrderImportError("Order parser must return a list of objects", code="invalid_row")

    if not raw_rows:
        raise OrderImportError("No order rows found", code="empty_input")

    counts: dict[str, int] = {}
    return [_normalize_row(row, idx, imported_at, counts=counts) for idx, row in enumerate(raw_rows, start=1)]


_STAMP = "%Y-%m-%dT%H:%M:%SZ"  # the form of `imported_at`
_COLUMNS = ("id", "seller", "material", "color", "weight_g", "price", "currency", "qty", "spool_id", "notes")  # keys that are columns of the same name
_BIGINT = 2**63  # the table's spool_id column holds values below this


def _repo():
    """The intake tables (ENTERPRISE_PG), loaded when first used."""
    from .enterprise.store.repos import intake_state_a
    return intake_state_a


def _in_database() -> bool:
    return moved_store.in_database("S12")


def _from_row(row: dict[str, Any]) -> dict[str, Any]:
    return {"date": row["ordered_on"], **{k: row[k] for k in _COLUMNS},
            "imported_at": row["imported_at"].astimezone(dt.timezone.utc).strftime(_STAMP)}


def _to_row(rec: dict[str, Any]) -> dict[str, Any]:
    at = dt.datetime.strptime(rec["imported_at"], _STAMP).replace(tzinfo=dt.timezone.utc)
    return {"ordered_on": rec["date"], **{k: rec[k] for k in _COLUMNS}, "imported_at": at}


def _unreadable() -> OrderImportError:
    """The refusal of an import while the saved history is damaged or cannot be read."""
    return OrderImportError(f"The saved order history {orders_path()} is damaged or cannot be read. Nothing was imported "
                            "and the file was left as it is. Repair it, or move it elsewhere, then import again.",
                            code="orders_unreadable", status=409)


def _qty(order: dict[str, Any]) -> int | None:
    """A saved order's quantity (1 when it has none), or None when it is no number."""
    try:
        return int(order.get("qty") or 1)
    except (TypeError, ValueError, OverflowError):
        return None


def _read_orders() -> tuple[list[dict[str, Any]], bool]:
    """The saved orders that can be read, and True when the file is damaged or cannot be read. In database mode the
    orders come from the database and the file is not looked at."""
    if _in_database():
        with moved_store.reading() as tx:
            return [_from_row(row) for row in _repo().order_rows(tx)], False
    path = orders_path()
    try:
        datastore_mode.guard_store("S12", path)     # its refusal is not caught below
        try:
            os.stat(path)
        except FileNotFoundError:
            return [], False
        if not path.is_file():
            return [], True
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return [], True
    if isinstance(data, dict):
        data = data.get("orders")
    if not isinstance(data, list):
        return [], True
    good = [dict(item) for item in data if isinstance(item, dict) and _qty(item) is not None]  # the readable orders
    return good, len(good) != len(data)


def read_orders() -> tuple[list[dict[str, Any]], bool]:
    """The readable orders and the damaged flag, both from one read of the file."""
    return _read_orders()


def load_orders() -> list[dict[str, Any]]:
    """Load saved orders from `<state>/orders.json`: those that can be read, `[]` if none are saved yet."""
    return _read_orders()[0]


def orders_damaged() -> bool:
    """True when the saved history is damaged or cannot be read; imports are then refused."""
    return _read_orders()[1]


def orders_is_folder() -> bool:
    """True when a folder stands where the history file belongs: nothing can take its place."""
    path = orders_path()
    return not _in_database() and path.is_dir() and not path.is_symlink()


def _second_name(path: Path, name: Path) -> None:
    """Give the file at `path` the further name `name`, never over an existing one; `path` stays. A link is kept as a
    link. Where a hard link is refused, a readable file is copied instead; the copy gets `name` only when it is whole."""
    try:
        if os.link in os.supports_follow_symlinks:
            os.link(path, name, follow_symlinks=False)
        else:
            os.link(path, name)
        return
    except FileExistsError:
        raise
    except OSError:
        if path.is_symlink() or not path.is_file():
            raise
    content = path.read_bytes()  # what the copy holds
    part = path.with_name(f"{path.name}.copy-{uuid.uuid4().hex[:8]}.part")  # the copy's name until it is whole
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        # no other writer of this folder's history runs meanwhile: the caller holds the lock
        if os.path.lexists(name):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(name))
        os.rename(part, name)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def _replace_damaged(orders: list[dict[str, Any]]) -> str:
    """Put `orders` in place of a damaged history, which gets a second name beside it (returned). The history's own name
    is never free: the new file is complete on disk, then takes the name in one step."""
    path = orders_path()
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    fresh = path.with_name(f"{path.name}.new")  # the new history until it takes the old one's name
    kept: Path | None = None  # the second name of the damaged file
    try:
        _save_orders_locked(orders, fresh)
        for n in itertools.count(1):
            name = path.with_name(f"{path.name}.damaged-{stamp}-{n}")
            try:
                _second_name(path, name)
            except FileExistsError:
                continue
            kept = name
            break
        datastore_mode.guard_store("S12", path)     # a seal that appeared while the new file was written
        os.replace(fresh, path)
    except BaseException:
        for left in (fresh, kept):
            if left is not None and os.path.lexists(path):
                left.unlink(missing_ok=True)
        raise
    return str(kept)


def _remove_old_parts() -> None:
    """Remove the copies a killed replace left unfinished. The caller holds the lock: no replace is running."""
    path = orders_path()
    for part in path.parent.glob(f"{path.name}.copy-*.part"):
        with contextlib.suppress(OSError):  # the new history is saved; a leftover must not fail the import
            part.unlink()


def _save_orders_locked(orders: list[dict[str, Any]], path: Path | None = None) -> None:
    path = path or orders_path()
    datastore_mode.guard_store("S12", path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(orders, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    datastore_mode.guard_store("S12", path)
    pairing._write_atomic(path, payload, 0o600, state_owned=True)


def import_orders(raw: str | bytes, fmt: str = "auto", *, replace: bool = False,
                  only_damaged: bool = False) -> dict[str, Any]:
    """Parse and persist orders to `<state>/orders.json`, deduplicating by order `id`. A damaged history refuses the
    import; with `replace` it is kept under another name (`kept_as`) and the import goes on. With `only_damaged` a
    replace of a history that is not damaged when looked at under the lock is refused (`orders_readable`)."""
    parsed = parse_orders(raw, fmt=fmt)
    if _in_database():
        if replace and only_damaged:    # a history in the database is never damaged
            raise OrderImportError("The saved order history is readable, so nothing was replaced.",
                                   code="orders_readable", status=409)
        return _import_into_database(parsed, replace)
    try:
        os.stat(orders_path())
    except FileNotFoundError:
        pass
    except OSError:  # its folder cannot be searched: the lock and the save would fail as well
        raise _unreadable() from None
    datastore_mode.guard_store("S12", orders_path())
    orders_path().parent.mkdir(parents=True, exist_ok=True)
    datastore_mode.guard_store("S12", orders_path())
    kept_as = None  # the other name of a damaged history that a replace kept
    with _STORE_LOCK:
        datastore_mode.guard_store("S12", orders_path())
        existing, damaged = _read_orders()
        if damaged and orders_is_folder():
            raise OrderImportError(f"{orders_path()} is a folder, not the order history file. Nothing was imported. "
                                   "Move the folder away or remove it, then import again.",
                                   code="orders_unreadable", status=409)
        if damaged and not replace:
            raise _unreadable()
        if replace and only_damaged and not damaged:
            if not orders_path().exists():
                raise OrderImportError(f"The saved order history {orders_path()} is missing, so there was nothing to "
                                       "replace. Nothing was imported.", code="orders_missing", status=409)
            raise OrderImportError(f"The saved order history {orders_path()} is readable again, so nothing was "
                                   "replaced.", code="orders_readable", status=409)
        if replace:
            existing = []
        merged, added, skipped = _merge(existing, parsed)
        if damaged:
            try:
                kept_as = _replace_damaged(merged)
            except OSError as exc:
                raise OrderImportError(f"The new order history could not be saved ({exc.strerror or exc}). "
                                       f"{orders_path()} was left as it is.", code="orders_not_saved", status=500) from None
        else:
            _save_orders_locked(merged)
        if replace:
            _remove_old_parts()
    return _import_result(merged, added, skipped, kept_as)


def _merge(existing: list[dict[str, Any]], parsed: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
    """`existing` followed by the rows of `parsed` with a new `id`; then how many were added and skipped."""
    seen = {str(o.get("id")) for o in existing if o.get("id")}
    added = 0
    skipped = 0
    merged = list(existing)
    for rec in parsed:
        if rec["id"] in seen:
            skipped += 1
            continue
        seen.add(rec["id"])
        merged.append(rec)
        added += 1
    return merged, added, skipped


def _import_into_database(parsed: list[dict[str, Any]], replace: bool) -> dict[str, Any]:
    for idx, rec in enumerate(parsed, start=1):
        if rec["spool_id"] is not None and not -_BIGINT <= rec["spool_id"] < _BIGINT:
            raise OrderImportError(f"Row {idx}: invalid spool_id {rec['spool_id']!r}", code="invalid_row")
    with moved_store.transaction("S12") as tx:
        existing = [] if replace else load_orders()
        merged, added, skipped = _merge(existing, parsed)
        if replace:
            _repo().clear_orders(tx)
        for rec in merged[len(existing):]:
            _repo().add_order(tx, _to_row(rec))
    return _import_result(merged, added, skipped)


def _import_result(merged: list[dict[str, Any]], added: int, skipped: int,
                   kept_as: str | None = None) -> dict[str, Any]:
    return {
        "imported": added,
        "skipped": skipped,
        "total": len(merged),
        "orders": merged,
        "kept_as": kept_as,
    }


def summarize_orders(orders: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Return compact order summary metrics for analytics and Hub UI."""
    items = load_orders() if orders is None else orders
    total_spools = sum(_qty(o) or 0 for o in items)
    by_currency: dict[str, float] = {}
    for o in items:
        price = o.get("price")
        if isinstance(price, (int, float)) and not isinstance(price, bool) and math.isfinite(price) and price > 0:
            curr = str(o.get("currency") or "USD").strip() or "USD"
            qty = _qty(o) or 0
            try:
                total = by_currency.get(curr, 0.0) + float(price) * qty
            except OverflowError:  # a quantity stored before the cap can be beyond float range
                continue
            if math.isfinite(total):
                by_currency[curr] = round(total, 2)
    recent = sorted(items, key=lambda o: (str(o.get("date") or ""), str(o.get("imported_at") or "")), reverse=True)[:5]
    return {
        "count": len(items),
        "total_spools": total_spools,
        "by_currency": by_currency,
        "recent": recent,
    }
