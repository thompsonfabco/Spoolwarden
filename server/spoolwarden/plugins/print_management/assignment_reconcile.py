"""Multi-spool allocation planner and live/terminal reservation reconciliation."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from ... import config, demo, inventory_identity, modules
from ...enterprise import store
from ...enterprise.store.repos import production_assignment
from ...inventory_backends import configured_client
from ...inventory_port import inventory_provider
from ...inventory_client import InventoryError
from . import assignment_engine, control_gate, service

_MASS_QUANT = Decimal("0.001")  # Mass precision (0.001 g) for spool allocation and deduction.
_HELD_PAGE = 50  # Held reservations one reconciliation tick looks at.
_held_cursor: str | None = None  # Last reservation id of the previous tick's page; the next tick continues after it.


def _spool_free(spool: dict) -> Decimal:
    stock = spool.get("stock") or {}
    raw_lower = spool.get("lower_g", stock.get("lower_g", "0"))
    raw_out = spool.get("outstanding_g", "0")
    lower = Decimal(str(raw_lower))
    outstanding = Decimal(str(raw_out))
    return max(Decimal("0"), lower - outstanding).quantize(_MASS_QUANT, rounding=ROUND_FLOOR)


def plan_multi_spool(
    channels: list[dict],
    spools: list[dict],
    *,
    authority_id: str,
    buffer_percent: Decimal | int | str = Decimal("10"),
    buffer_g: Decimal | int | str = Decimal("10"),
) -> dict:
    """Select minimal verified/provisional spool sets per channel with sorted guard keys."""
    if not channels:
        return {"outcome": "invalid", "reason_code": "material_unavailable"}

    available: dict[str, Decimal] = {}
    spool_meta: dict[str, dict] = {}
    for sp in spools:
        if sp.get("authority_id") != authority_id or int(sp.get("uncertain_count") or 0) > 0:
            continue
        sid = str(sp["spool_id"])
        free = _spool_free(sp)
        if free > 0:
            available[sid] = free
            spool_meta[sid] = sp

    allocations: list[dict] = []
    guard_keys_set: set[tuple[str, str, str]] = set()

    for ch in sorted(channels, key=lambda c: int(c["channel"])):
        ch_num = int(ch["channel"])
        raw_req = Decimal(str(ch.get("estimated_print_g", 0))) + Decimal(str(ch.get("estimated_purge_g", 0)))
        req_g = assignment_engine.compute_required_mass_g(
            raw_req,
            buffer_percent=buffer_percent,
            buffer_g=buffer_g,
        )
        material = ch.get("material")
        color_hex = str(ch.get("color_hex") or "").lstrip("#").upper()

        matching = []
        for sid, free in available.items():
            if free <= 0:
                continue
            sp = spool_meta[sid]
            stock = sp.get("stock") or {}
            sp_mat = sp.get("material", stock.get("material"))
            sp_color = str(sp.get("color_hex", stock.get("color_hex") or "")).lstrip("#").upper()
            if material is not None and sp_mat != material:
                continue
            if color_hex and sp_color != color_hex:
                continue
            matching.append((sid, free))

        # Prefer a single spool that covers the full channel demand; else greedy largest-free-first.
        single = [item for item in matching if item[1] >= req_g]
        if single:
            single.sort(key=lambda item: (item[1], item[0]))
            chosen = [(single[0][0], req_g)]
        else:
            matching.sort(key=lambda item: (-item[1], item[0]))
            chosen = []
            remaining = req_g
            for sid, free in matching:
                if remaining <= 0:
                    break
                take = min(free, remaining).quantize(_MASS_QUANT, rounding=ROUND_CEILING)
                if take > 0:
                    chosen.append((sid, take))
                    remaining -= take
            if remaining > 0:
                return {
                    "outcome": "shortage",
                    "reason_code": "material_shortage",
                    "channel": ch_num,
                    "shortfall_g": str(remaining.quantize(_MASS_QUANT, rounding=ROUND_CEILING)),
                }

        for seq, (sid, grams) in enumerate(chosen):
            available[sid] -= grams
            sp = spool_meta[sid]
            marker = str(sp["registration_marker"])
            guard_keys_set.add((authority_id, sid, marker))
            allocations.append({
                "channel": ch_num,
                "spool_sequence": seq,
                "spool_id": sid,
                "marker": marker,
                "grams": float(grams),
                "verified": bool(sp.get("slot_verified", True)),
            })

    guard_keys = [
        {"authority_id": a, "spool_id": s, "registration_marker": m}
        for a, s, m in sorted(guard_keys_set)
    ]
    return {"outcome": "ok", "allocations": allocations, "guard_keys": guard_keys}


def reconcile_live_usage(
    tx,
    *,
    attempt_id: str,
    authority_id: str,
    generation: int,
    spool_id: str,
    marker: str,
    confirmed_g: Decimal | int | str | None,
    observed_lower_g: Decimal | int | str | None,
    source_revision: str | None = None,
) -> dict:
    """Reconcile verified live Moonraker deduction without writing to inventory."""
    return production_assignment.reconcile_live_deduction(
        tx,
        attempt_id,
        authority_id,
        int(generation),
        str(spool_id),
        str(marker),
        Decimal(str(confirmed_g)) if confirmed_g is not None else None,
        Decimal(str(observed_lower_g)) if observed_lower_g is not None else None,
        source_revision,
    )


def reconcile_terminal_usage(
    tx,
    *,
    attempt_id: str,
    authority_id: str,
    generation: int,
    spool_id: str,
    marker: str,
) -> dict:
    """Retire held reservations to consumed when a writer_confirmed terminal link exists."""
    return production_assignment.reconcile_terminal_usage(
        tx,
        attempt_id,
        authority_id,
        int(generation),
        str(spool_id),
        str(marker),
    )


def expire_prestart_reservations(tx, now_at: datetime | None = None) -> dict:
    """Expire uncommanded not-started reservations past expires_at."""
    return production_assignment.expire_prestart_reservations(
        tx,
        now_at or datetime.now(timezone.utc),
    )


def _fetch_inventory_snapshot(cfg: dict) -> tuple[str | None, dict[str, dict]]:
    try:
        authority = inventory_identity.authority_id(cfg)
        port = inventory_provider(configured_client(cfg, timeout=5))
        rows = port.list_spools(archived=True)
    except (ValueError, InventoryError, OSError, KeyError):
        return None, {}
    by_id: dict[str, dict] = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and type(row.get("id")) is int:
                by_id[str(row["id"])] = row
    return authority, by_id


def reconcile_tick() -> None:
    """Bounded maintenance tick for pre-start expiry and held reservation reconciliation."""
    global _held_cursor
    if demo.is_on():
        return
    try:
        cfg = service.require_capability("assignment", during_drain=True)
    except modules.ModuleError:
        return

    # Fetch inventory observations outside PostgreSQL locks.
    current_authority, spools_by_id = _fetch_inventory_snapshot(cfg)
    writer = store.get("service").write
    with control_gate.forbid_printer_actuation():
        with writer.task("production_cost_capture") as tx:
            expire_prestart_reservations(tx)
            held_res = production_assignment.active_held_reservations(tx, limit=_HELD_PAGE, after=_held_cursor)
            items = held_res.get("items", []) if isinstance(held_res, dict) else []
            # A full page means more may follow: the next tick continues after this page, so a reservation that
            # stays held cannot keep the later ones from ever being looked at. A short page starts over.
            _held_cursor = str(items[-1]["reservation_id"]) if len(items) >= _HELD_PAGE else None
            for item in items:
                attempt_id = item["attempt_id"]
                auth_id = item["authority_id"]
                auth_gen = int(item["authority_generation"])
                spool_id = str(item["spool_id"])
                marker = item["registration_marker"]
                spool = spools_by_id.get(spool_id)
                if current_authority is None:
                    continue
                if current_authority != auth_id or spool is None:
                    reconcile_live_usage(
                        tx,
                        attempt_id=str(attempt_id),
                        authority_id=auth_id,
                        generation=auth_gen,
                        spool_id=spool_id,
                        marker=marker,
                        confirmed_g=None,
                        observed_lower_g=None,
                        source_revision=str((spool or {}).get("last_used") or "") or None,
                    )
                    continue
                obs = inventory_identity.observation(spool)
                if obs.get("inventory_authority") != auth_id or obs.get("spool_registered") != marker:
                    reconcile_live_usage(
                        tx,
                        attempt_id=str(attempt_id),
                        authority_id=auth_id,
                        generation=auth_gen,
                        spool_id=spool_id,
                        marker=marker,
                        confirmed_g=None,
                        observed_lower_g=None,
                        source_revision=str(spool.get("last_used") or "") or None,
                    )
                else:
                    link = production_assignment.latest_writer_confirmed_link(tx, str(attempt_id), spool_id)
                    if isinstance(link, dict) and link.get("found"):
                        reconcile_terminal_usage(
                            tx,
                            attempt_id=str(attempt_id),
                            authority_id=auth_id,
                            generation=auth_gen,
                            spool_id=spool_id,
                            marker=marker,
                        )
