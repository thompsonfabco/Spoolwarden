"""Scoped location reports and spool exposure, including conservative gaps and manual reminder acknowledgements."""
from __future__ import annotations

from datetime import datetime, timezone

from ... import config, demo, inventory, spool_passport
from ...inventory_backends import configured_client
from ...inventory_identity import authority_id
from ...inventory_port import inventory_provider
from ...inventory_visibility import public_row
from ...iso_time import parse_utc
from ...setup_page import Refused
from ...inventory_client import InventoryError
from ...telemetry import configured_registry
from ...telemetry_history import TelemetryHistory
from . import manual, observations, policies, projection
from .metrics import CONTACT


def _time(value):
    when = parse_utc(value)
    return when.timestamp() if when else None


def drying_reminder(spool, evaluation, policy, sessions, ack, now):
    if spool.get("archived"):
        return "archived"
    if not policy or not evaluation["fresh"] or evaluation["score"] is None:
        return "unknown_exposure"
    confirmed = [_time(row["ended_at"]) for row in sessions if row["state"] == "completed"
                 and spool["id"] in row["spool_ids"]]
    since = max((t for t in confirmed if t is not None), default=0)
    if ack and now - ack < policy["reminder_cooldown_days"] * 86400:
        return "acknowledged"
    if any(row["sustained"] and _time(row["from"]) > since for row in evaluation["excursions"]):
        return "inspect_spool"
    return "no_current_reminder"


def report(scope, params, decision, enterprise_on, can_read_spools=True):
    cfg = config.load()
    authority = authority_id(cfg)
    if not params.get("authority"):     # missing is the caller's mistake, not a changed inventory
        raise Refused(400, "Send the authority this page read with the review request")
    if authority != params.get("authority"):
        raise Refused(409, "Inventory authority changed")
    try:
        days = int(params.get("days", "1"))
        if not 1 <= days <= 30:
            raise ValueError
    except (TypeError, ValueError):
        raise Refused(400, "Choose a window of one to thirty days") from None
    now = datetime.now(timezone.utc)
    end, start = now.timestamp(), now.timestamp() - days * 86400
    device = params.get("device", "")
    versions = observations.bindings(scope)
    sources = {row["device"] for row in versions}
    if device and device not in sources:
        raise Refused(404, "Unknown sensor")
    raw_id = params.get("spool_id")
    material, variant = params.get("material", ""), params.get("variant", "")
    if len(material) > 120 or len(variant) > 120:
        raise Refused(400, "Invalid material or variant")
    spool, moves, opened = None, None, None
    if raw_id:
        try:
            spool_id = int(raw_id)
            if spool_id < 1:
                raise ValueError
        except ValueError:
            raise Refused(400, "Invalid spool number") from None
        try:
            spool = inventory_provider(configured_client(cfg)).get_spool(spool_id)
        except InventoryError as exc:
            raise Refused(404 if exc.status == 404 else 502, "Inventory spool unavailable") from None
        if getattr(spool, "authority", None) != authority or not public_row(spool) or spool.get("id") != spool_id:
            raise Refused(404, "Inventory spool unavailable")
        filament = spool.get("filament") or {}
        material = filament.get("material") or ""
        try:
            passport = spool_passport.read(spool, authority, decision, enterprise=enterprise_on, demo_mode=demo.is_on())
        except PermissionError:
            raise Refused(403, "Inventory history unavailable") from None
        moves = [(_time(row["at"]), row["after_location"]) for row in passport["events"] if not row["undone"]
                 and isinstance(row.get("after_location"), str)]
        times = [_time(row["at"]) for row in passport["events"] if row["kind"] == "spool.opened" and not row["undone"]]
        times.append(_time(spool.get("first_used")))
        opened = min((t for t in times if t is not None), default=None)
        # External inventory changes cannot establish their own effective date.
        if inventory.state_of(spool) == "sealed" or (moves and moves[-1][1] != spool.get("location")):
            moves = []
    elif not device:
        raise Refused(400, "Choose a station or spool")
    history = TelemetryHistory(configured_registry(cfg))
    allowed = [device] if device else sources
    try:
        samples = observations.scoped_evidence(
            history.projection_evidence(observations.METRIC, {"station:" + d for d in allowed}, start, end), versions,
        )
        contacts = observations.scoped_evidence(
            history.projection_evidence(CONTACT, {"contact:" + d for d in allowed}, start, end), versions,
        )
    except ValueError as exc:
        raise Refused(422, str(exc)) from None
    policy_data = policies._load(policies.path_for(scope, authority))
    thresholds = [row for row in policy_data["thresholds"] if row["material"].casefold() == material.casefold()]
    from .hub import _allowed_spools
    session_path = manual.path_for(scope, authority)
    sessions = (manual.visible_records(session_path, _allowed_spools(cfg, authority))
                if can_read_spools and manual.records(session_path) else [])
    result = projection.evaluate(samples, thresholds, material, variant, start, end, movements=moves,
                                 opened=opened, drying=sessions, contacts=contacts)
    result["material"], result["variant"] = material, variant
    result["retained_count"] = len(samples)
    result["retained_from"] = min((s["received_at"] for s in samples), default=None)
    result["retained_to"] = max((s["received_at"] for s in samples), default=None)
    reminders = policies.status(policies.path_for(scope, authority))["desiccant"]
    inspections = []
    for loc in reminders:
        # For a date-only replacement, same-day past crossings cannot be placed after it.
        cutoff = min(_time(loc["effective_at"]), _time(loc["replaced_on"]) + 86400)
        if any(e["sustained"] and e["location"].casefold() == loc["location"].casefold() and _time(e["from"]) > cutoff
               for e in result["excursions"]):
            inspections.append(loc["location"])
    result["inspect_desiccant"] = inspections
    if spool is not None:
        policy = policies.threshold_at(thresholds, material, variant, now.isoformat())
        ack = _time(policy_data.get("drying_ack", {}).get(str(spool["id"])))
        result["drying_reminder"] = drying_reminder(spool, result, policy, sessions, ack, end)
    if authority_id(config.load()) != authority:
        raise Refused(409, "Inventory authority changed")
    return result
