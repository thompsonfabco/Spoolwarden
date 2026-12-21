"""Guarded Hub routes for the optional environment module."""
from __future__ import annotations

import anyio

from ... import config, pairing
from ...inventory_backends import configured_client
from ...inventory_identity import authority_id
from ...inventory_port import inventory_provider
from ...inventory_visibility import public_row
from ...setup_page import Refused
from ...inventory_client import InventoryError
from . import battery, manual, observations, policies


def _scope(request):
    requested = request.query_params.get("scope")
    if requested not in (None, "workshop"):
        raise Refused(400, "Unknown environment scope")
    if not getattr(request.state, "multiuser_login", False):
        return "workshop"
    user = getattr(request.state, "principal", None)
    if user and user.type == "user" and user.id and user.session_id:
        if requested == "workshop":
            if user.role_id != "administrator":
                raise Refused(403, "Workshop environment records need an administrator")
            return "workshop"
        return "user:" + user.id
    raise Refused(403, "Sign in to view drying history")


def _allowed_spools(cfg, authority):
    try:
        stock = inventory_provider(configured_client(cfg)).list_spools()
    except InventoryError as exc:
        raise Refused(502, "Inventory unavailable") from exc
    if authority_id(config.load()) != authority:
        raise Refused(409, "Inventory authority changed")
    return {row["id"] for row in stock if getattr(row, "authority", None) == authority and
            type(row.get("id")) is int and not row.get("archived") and public_row(row)}


def routes(page):
    def read(request):
        cfg = config.load()
        authority = authority_id(cfg)
        try:
            offset = int(request.query_params.get("offset", 0))
            if offset < 0:
                raise ValueError
        except ValueError:
            raise Refused(400, "Invalid history offset") from None
        return {"authority": authority, **manual.history(manual.path_for(_scope(request), authority), offset, allowed=_allowed_spools(cfg, authority))}

    def update(request, body):
        cfg = config.load()
        authority = authority_id(cfg)
        if body.get("authority") != authority:
            raise Refused(409, "Inventory authority changed")
        path = manual.path_for(_scope(request), authority)
        try:
            sid = manual.session_id(body.get("id"))
            if body.get("action") == "start":
                definition = manual.properties(body)
                if not set(definition["spool_ids"]) <= _allowed_spools(cfg, authority):
                    raise Refused(404, "Spool unavailable")
                return manual.start(path, sid, definition)
            if body.get("action") == "end":
                records = manual.visible_records(path, _allowed_spools(cfg, authority))
                if not any(r["id"] == sid for r in records):
                    raise Refused(404, "Drying session unavailable")
                return manual.finish(path, sid, body)
            raise ValueError("Unknown session operation")
        except manual.SessionConflict as exc:
            raise Refused(409, str(exc)) from None
        except ValueError as exc:
            raise Refused(400, str(exc)) from None
        except KeyError:
            raise Refused(404, "Drying session unavailable") from None
        except InventoryError as exc:
            raise Refused(404 if exc.status == 404 else 502, "Inventory spool unavailable") from None

    async def listing(request, body):
        return await anyio.to_thread.run_sync(read, request)

    async def save(request, body):
        record = await anyio.to_thread.run_sync(update, request, body)
        page.audit(request, "manual drying history updated")
        return record

    def policy(request, body=None):
        authority = authority_id(config.load())
        path = policies.path_for(_scope(request), authority)
        if body is not None and body.get("authority") != authority:
            raise Refused(409, "Inventory authority changed")
        try:
            if body and body.get("action") == "ack_drying" and body.get("spool_id") not in _allowed_spools(config.load(), authority):
                raise Refused(404, "Spool unavailable")
            data = policies.status(path) if body is None else policies.change(path, body)
        except manual.SessionConflict as exc:
            raise Refused(409, str(exc)) from None
        except ValueError as exc:
            raise Refused(400, str(exc)) from None
        return {"authority": authority, **data}

    async def get_policies(request, body):
        return await anyio.to_thread.run_sync(policy, request)

    async def set_policy(request, body):
        data = await anyio.to_thread.run_sync(policy, request, body)
        page.audit(request, "manual environment policy updated")
        return data

    def sensors(request, body=None):
        from ...telemetry import configured_registry
        from ...telemetry_history import TelemetryHistory
        scope = _scope(request)
        devices = {d["id"]: d for d in pairing.devices() if d["type"] == "station"}
        if body is not None:
            try:
                saved = observations.enroll(body.get("device"), scope, body, devices)
            except manual.SessionConflict as exc:
                raise Refused(409, str(exc)) from None
            except (ValueError, TypeError) as exc:
                raise Refused(400, str(exc)) from None
            if saved["revision"] != body["revision"]:
                page.audit(request, "environment sensor enrollment updated")
        all_versions, foreign_active, mixed = observations.binding_view(scope)
        latest = {b["device"]: b for b in all_versions}
        device_id = request.query_params.get("device")
        samples, daily = [], []
        if device_id:
            if device_id not in latest:
                raise Refused(404, "Unknown sensor")
            history = TelemetryHistory(configured_registry())
            if device_id not in mixed:
                daily = history.daily_observations(observations.METRIC, "station:" + device_id)
                # Totals span epochs. A transfer during the read can include the new owner's samples.
                _, foreign_active, mixed = observations.binding_view(scope)
                if device_id in mixed:
                    daily = []
            limit = 10000 if device_id in mixed else 1000
            recent = history.observations(observations.METRIC, "station:" + device_id, limit=limit)
            samples = observations.scoped_evidence(recent, all_versions)[-1000:]
        # A generic client version header must not supersede the firmware in an enrolled binding.
        return {"stations": [{"id": d["id"], "name": d["name"],
                              "version": latest[d["id"]]["firmware"] if d["id"] in latest else d.get("version")}
                             for d in devices.values() if d["id"] not in foreign_active],
                "bindings": [{k: v for k, v in row.items() if k != "scope"} for row in all_versions],
                "battery": battery.present(latest[device_id]) if device_id and device_id not in foreign_active else None,
                "observations": samples, "daily": daily}

    async def get_sensors(request, body):
        return await anyio.to_thread.run_sync(sensors, request)

    async def set_sensor(request, body):
        return await anyio.to_thread.run_sync(sensors, request, body)

    def transfer_sensor(request, body):
        from ...enterprise import sessions, users

        if not getattr(request.state, "multiuser_login", False) or _scope(request) != "workshop":
            raise Refused(403, "Sign in as a workshop administrator")
        token = sessions.session_token(request.cookies)
        if not token:
            raise Refused(403, "Sign in as a workshop administrator")
        if body.get("confirm") is not True:
            raise Refused(400, "Confirm sensor transfer")
        device, target = body.get("device"), body.get("target_user_id")
        if not isinstance(device, str) or device not in {d["id"] for d in pairing.devices() if d["type"] == "station"}:
            raise Refused(404, "Unknown station")
        if not isinstance(target, str) or not target or len(target) > 64 or "\x00" in target:
            raise Refused(400, "Invalid recipient")
        recipient = users.get_user(target, session_token=token)
        if not recipient or recipient["id"] != target or recipient["active"] is not True:
            raise Refused(404, "Unknown active recipient")
        try:
            observations.transfer(device, body.get("epoch"), body.get("revision"), target, request.state.principal.id)
        except manual.SessionConflict as exc:
            raise Refused(409, str(exc)) from None
        except observations.NotAStation:    # unpaired after the list above was read
            raise Refused(404, "Unknown station") from None
        return {"ok": True}

    async def move_sensor(request, body):
        return await anyio.to_thread.run_sync(transfer_sensor, request, body)

    async def review_location(request, body):
        from ... import audit_read, enterprise
        from .review import report

        scope = _scope(request)
        enterprise_on = enterprise.auth_enabled()
        decision = None
        user = getattr(request.state, "enterprise_user", None)
        can_read_spools = (not enterprise_on or (await anyio.to_thread.run_sync(page._rbac_allowed, user, "GET", "/setup/api/spools")
                           if user is not None else await page._is_unlocked(request, propagate_explicit_refusal=True)))
        if request.query_params.get("spool_id"):
            if enterprise_on and user is not None:
                for route in ("/setup/api/activity", "/setup/api/spools"):
                    if not await anyio.to_thread.run_sync(page._rbac_allowed, user, "GET", route):
                        raise Refused(403, "Insufficient inventory history permission")
            unlocked = enterprise_on and user is None and await page._is_unlocked(request, propagate_explicit_refusal=True)
            caller = audit_read.hub_caller(request) if enterprise_on else None
            if enterprise_on and caller is None:
                raise Refused(403, "Unlock the Hub to read inventory history")
            decision = audit_read.decide(user, unlocked=unlocked, module_on=enterprise_on, caller=caller)
        return await anyio.to_thread.run_sync(report, scope, request.query_params, decision, enterprise_on, can_read_spools)

    return [("/environment/review", page.guard(review_location), "GET"),
            ("/environment/sensors", page.guard(get_sensors), "GET"),
            ("/environment/sensors", page.guard(set_sensor, write=True), "POST"),
            ("/environment/sensors/transfer", page.guard(move_sensor, write=True), "POST"),
            ("/environment/policies", page.guard(get_policies), "GET"),
            ("/environment/policies", page.guard(set_policy, write=True), "POST"),
            ("/environment/drying", page.guard(listing), "GET"),
            ("/environment/drying", page.guard(save, write=True), "POST")]
