"""P4 station session routes; authenticated native station credentials only."""
from __future__ import annotations

import hashlib
import logging
import re
import subprocess
from functools import partial
from contextlib import nullcontext

from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from .. import config, demo, http_body, inventory, inventory_identity, pairing, station_flow, storage, voice_state
from ..inventory.mutations import station_add_plan, station_return_plan
from ..inventory_database import station_snapshot_digest
from ..inventory_client import InventoryError
from ..station import speech, stt, voice
from .. import station_p4_ota
from ..station_p4 import MAX_JSON, MAX_PHOTO, MAX_PCM, MIN_RECORDING_PCM, DIGEST, Refused, PreparedReview, WeightTarget, identifier, parse, short, validate_photo, receipt_authority, checked_receipt, validate_profile
from .context import get_ctx
from .middleware import _err
from .router import route

log = logging.getLogger(__name__)
BASE = "/api/station/p4/v1"


def station_only(fn):
    async def endpoint(request):
        device = getattr(request.state, "paired_device_id", None)
        if getattr(request.state, "paired_device_scope", None) != "station" or not device:
            return _err(403, "forbidden", "A paired station token is required")
        if demo.is_on():
            return _err(409, "demo_active", "Station sessions are unavailable in demo mode")
        try:
            return await fn(request, device)
        except Refused as exc:
            return _err(exc.status, "station_refused", str(exc))
    return endpoint


def reply(value):
    headers = {"Cache-Control": "no-store"}
    if value is None:
        return Response(status_code=204, headers=headers)
    return JSONResponse(value, headers=headers)


async def control(request):
    return parse(await http_body.read_bytes(request, MAX_JSON))


def session_id(request):
    return request.headers.get("X-Session", "")


def unsigned(value, name):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,10}", value) or int(value) > 2**32 - 1:
        raise Refused(422, f"Invalid {name}")
    return int(value)


@station_only
async def open_session(request, device):
    ctx = get_ctx(request)
    body = await control(request)
    validate_profile(body)
    if not await run_in_threadpool(pairing.record_p4_station, device, body["firmware"]):
        raise Refused(409, "Pair this embedded station with its own station credential")
    microphone = body.get("microphone") is True and await run_in_threadpool(stt.available)
    return reply(ctx.p4_sessions.start_session(device, body, microphone_available=microphone))


@station_only
async def poll(request, device):
    after = unsigned(request.query_params.get("after", "0"), "cursor")
    if request.query_params.get("wait", "0") != "0":
        raise Refused(422, "Only immediate polling is supported")
    return reply(get_ctx(request).p4_sessions.poll(device, session_id(request), after))


def lookup_target(client, uid):
    # Keep the legacy projection and use the identical inventory record for
    # optimistic concurrency; never grant a save on an external/v1 backend.
    authority = receipt_authority(client)
    if authority is None:
        return station_flow.tag_info(client, uid)
    try:
        capability = client.get("station-actions")
    except InventoryError:
        return station_flow.tag_info(client, uid)
    record = inventory.by_tag(client, uid)
    result = station_flow.tag_view(uid, record)
    if (not isinstance(capability, dict) or capability.get("version") not in (2, 3)
            or not isinstance(capability.get("store"), str) or not DIGEST.fullmatch(capability["store"])
            or receipt_authority(client) != authority):
        return result
    if record is None:
        result["weight_target"] = WeightTarget(authority, capability["store"], "", None, capability["version"])
    elif (not record.get("archived") and type(record.get("id")) is int and 1 <= record["id"] <= 2**31 - 1
          and getattr(record, "authority", None) == authority):
        result["weight_target"] = WeightTarget(authority, capability["store"], station_snapshot_digest(record), dict(record), capability["version"])
    return result


def prepare_review(client, uid, target, item, gross):
    if receipt_authority(client) != target.authority:
        raise Refused(409, "Inventory generation changed. Scan again.")
    try:
        snapshot = client.get("station-actions/catalog")
        if (not isinstance(snapshot, dict) or snapshot.get("store") != target.store
                or not isinstance(snapshot.get("catalog"), dict)
                or snapshot.get("digest") != station_snapshot_digest(snapshot["catalog"])):
            raise Refused(409, "Inventory changed. Scan again.")
        with storage._LOCK:
            rules = storage.current()
            if rules.rename_pending:
                raise Refused(409, "Storage rename in progress. Try again.")
            rules_digest = hashlib.sha256(storage.to_xml(rules).encode()).hexdigest()
        if target.record is None:
            plan = station_add_plan(snapshot["catalog"], station_flow.prepare_new_item(item, gross), rules)
            kind = "create"
        else:
            plan = station_return_plan(snapshot["catalog"], target.record, rules, gross)
            kind = "return"
    except Refused:
        raise
    except (ValueError, station_flow.FlowError):
        raise Refused(422, "Spool or weight could not be reviewed. Check the label and scale.") from None
    except InventoryError:
        raise Refused(503, "Inventory review unavailable") from None
    if receipt_authority(client) != target.authority:
        raise Refused(409, "Inventory generation changed. Scan again.")
    return PreparedReview(kind, snapshot["digest"], rules_digest, plan)


def run_job(ctx, job):
    result, error = None, None
    try:
        if demo.is_on():
            error = "Station unavailable in demo mode"
        elif job.kind == "lookup":
            result = lookup_target(ctx.sm, job.uid)
        else:
            result = station_flow.recognize(ctx.sm, config.load(), list(job.photos), ctx.claude,
                                            ctx.cap, job.device, single_only=True)
    except station_flow.FlowError as exc:
        error = str(exc)
    except Exception as exc:
        # Avoid logging credentials, tag IDs, photo contents or upstream payloads.
        log.warning("P4 station %s failed: %s", job.kind, type(exc).__name__)
        error = "Label reader unavailable" if job.kind == "recognize" else "Inventory lookup failed"
    finally:
        ctx.p4_sessions.finish(job, result, error)


class JobResponse(JSONResponse):
    """Release a reserved job even if the response fails before its background task runs."""

    def __init__(self, value, ctx, job):
        super().__init__(value, headers={"Cache-Control": "no-store"}, background=BackgroundTask(run_job, ctx, job))
        self.ctx, self.job = ctx, job

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.ctx.p4_sessions.finish(self.job, error="Request interrupted. Try again.")


@station_only
async def event(request, device):
    ctx = get_ctx(request)
    body = await control(request)
    value, job = await run_in_threadpool(ctx.p4_sessions.event, device, session_id(request), body,
                                         partial(prepare_review, ctx.sm))
    return JobResponse(value, ctx, job) if job is not None else reply(value)


@station_only
async def photo(request, device):
    ctx = get_ctx(request)
    book = ctx.p4_sessions
    sid = session_id(request)
    pid = request.path_params["photo_id"]
    flow = request.headers.get("X-Flow", "")
    revision = unsigned(request.headers.get("X-Revision"), "revision")
    digest = request.headers.get("X-SHA256", "")
    length = unsigned(request.headers.get("Content-Length"), "content length")
    if request.headers.get("Content-Type", "").lower() != "image/jpeg" or not DIGEST.fullmatch(digest):
        raise Refused(422, "JPEG content type and SHA-256 are required")
    limit = book.photo_limit(device, sid, pid, flow, revision)
    if not 0 < length <= limit:
        raise Refused(413, "Photo exceeds negotiated limit")
    if not book.uploads.acquire(blocking=False):
        raise Refused(429, "Too many concurrent uploads")
    try:
        data = await http_body.read_bytes(request, limit)
        if len(data) != length or hashlib.sha256(data).hexdigest() != digest:
            raise Refused(422, "Photo length or hash mismatch")
        await run_in_threadpool(validate_photo, data)
        return reply(book.photo(device, sid, pid, flow, revision, data))
    finally:
        book.uploads.release()


def synthesize_phrase(text):
    cfg = config.load()
    opts = voice_state.handover_values(cfg)
    if not opts["speech"] or opts["volume"] == 0:
        return None
    station = cfg.get("station") or {}
    opts.setdefault("tts", station.get("tts") or "auto")
    opts.setdefault("voice", station.get("voice") or voice.DEFAULT)
    # All text starts with a Hub-owned phrase, not an option supplied by a client.
    # Use the canonical Piper/espeak fallback, without playing audio on the Hub.
    try:
        data = speech.to_p4_pcm(speech.synth(text, opts))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise Refused(503, "Speech engine unavailable") from None
    if not 0 < len(data) <= MAX_PCM or len(data) % 2:
        raise Refused(503, "Speech engine returned invalid audio")
    return speech.scale_p4_pcm(data, opts["volume"])


@station_only
async def phrase(request, device):
    book = get_ctx(request).p4_sessions
    sid, pid = session_id(request), request.path_params["phrase_id"]
    text = book.phrase(device, sid, pid)
    if not book.speech_slots.acquire(blocking=False):
        raise Refused(429, "Speech engine busy")
    try:
        data = await run_in_threadpool(synthesize_phrase, text)
        book.phrase(device, sid, pid)  # stale or replaced flow cannot receive old audio
        token = request.headers.get("Authorization", "").partition(" ")[2].strip()
        if await run_in_threadpool(pairing.authorize, token) != (device, "station"):
            raise Refused(403, "Station credential revoked")
        if demo.is_on():
            raise Refused(409, "Station unavailable in demo mode")
        return Response(data or b"", status_code=200 if data else 204,
                        media_type="application/octet-stream", headers={"Cache-Control": "no-store"})
    finally:
        book.speech_slots.release()


@station_only
async def microphone(request, device):
    book = get_ctx(request).p4_sessions
    sid, mid = session_id(request), request.path_params["request_id"]
    flow = request.headers.get("X-Flow", "")
    revision = unsigned(request.headers.get("X-Revision"), "revision")
    length = unsigned(request.headers.get("Content-Length"), "content length")
    if request.headers.get("Content-Type", "").lower() != "application/octet-stream":
        raise Refused(422, "Mono 16 kHz PCM recording required")
    if length > MAX_PCM:
        raise Refused(413, "Recording exceeds ten seconds")
    if length < MIN_RECORDING_PCM or length % 2:
        raise Refused(422, "Invalid recording length")
    book.check_microphone(device, sid, mid, flow, revision)
    if not await run_in_threadpool(stt.available):
        raise Refused(503, "Local speech recognition unavailable")
    if not book.microphone_slots.acquire(blocking=False):
        raise Refused(429, "Speech recognition busy")
    claim = None
    try:
        data = await http_body.read_bytes(request, MAX_PCM)
        if len(data) != length:
            raise Refused(422, "Recording length mismatch")
        claim = book.begin_microphone(device, sid, mid, flow, revision)
        try:
            correction = await run_in_threadpool(stt.correction, data)
        except stt.Unavailable:
            raise Refused(503, "Local speech recognition unavailable") from None
        # Recheck the original native token after the slow, local inference.
        token = request.headers.get("Authorization", "").partition(" ")[2].strip()
        if await run_in_threadpool(pairing.authorize, token) != (device, "station"):
            raise Refused(403, "Station credential revoked")
        if demo.is_on():
            raise Refused(409, "Station unavailable in demo mode")
        return reply(book.finish_microphone(device, sid, flow, claim, correction))
    finally:
        if claim is not None:
            book.abandon_microphone(device, sid, flow, claim)
        book.microphone_slots.release()


def submit_weight(client, job):
    # Generation rotation takes the same cross-process inventory lock. The
    # native listener separately holds the maintenance admission lease.
    with inventory._LOCK, (storage._LOCK if job.prepared else nullcontext()):
        if receipt_authority(client) != job.target.authority:
            raise Refused(409, "Inventory generation changed")
        body = {"authority": job.target.authority, "store": job.target.store,
                "uid": job.uid, "intent_digest": job.intent_digest}
        if job.prepared:
            rules = storage.current()
            if rules.rename_pending or hashlib.sha256(storage.to_xml(rules).encode()).hexdigest() != job.prepared.rules_digest:
                raise Refused(409, "Storage rules changed. Review again.")
            body["plan"] = job.prepared.plan
            if job.prepared.kind == "create":
                body["expected_digest"] = job.prepared.catalog_digest
                if job.context is not None:
                    body["context"] = job.context
            else:
                body.update(spool_id=job.target.record["id"], expected_digest=job.target.expected_digest,
                            catalog_digest=job.prepared.catalog_digest)
        else:
            body.update(spool_id=job.target.record["id"], expected_digest=job.target.expected_digest,
                        remaining_g=job.remaining)
        try:
            result = client.post(f"station-actions/{job.device}/{job.action_id}", body)
        except InventoryError:
            # The response might have been lost after commit; never retry a write.
            raise Refused(503, "Inventory action outcome unresolved") from None
        if receipt_authority(client) != job.target.authority:
            raise Refused(409, "Inventory generation changed during submission")
        return checked_receipt(result, job.action_id)


@station_only
async def action(request, device):
    ctx = get_ctx(request)
    if await run_in_threadpool(receipt_authority, ctx.sm) is None:
        return _err(503, "station_writes_unavailable", "Station inventory writes are not enabled")
    body = await control(request)
    # Preserve the no-session refusal; the station must obtain a review first.
    if not session_id(request):
        raise Refused(503, "A current station review is required")
    job = ctx.p4_sessions.begin_weight_action(device, session_id(request), body)
    if job is None:
        answer = await run_in_threadpool(recover_receipt, ctx.sm, device, body["action_id"])
        ctx.p4_sessions.finish_weight_action(device, body["action_id"], answer, recovery=True)
        return reply(answer)
    answer = None
    try:
        answer = await run_in_threadpool(submit_weight, ctx.sm, job)
        return reply(answer)
    finally:
        ctx.p4_sessions.finish_weight_action(device, job.action_id, answer)


def recover_receipt(client, device, action_id):
    if not identifier(action_id) or not isinstance(device, str) or not re.fullmatch(r"[a-f0-9]{12}", device):
        raise Refused(422, "Invalid station action identity")
    authority = receipt_authority(client)
    if authority is None:
        raise Refused(404, "No authoritative receipt is available")
    if not isinstance(authority, str) or not DIGEST.fullmatch(authority):
        raise Refused(503, "Invalid inventory generation")
    try:
        result = client.get(f"station-receipts/{device}/{action_id}?authority={authority}")
    except InventoryError as exc:
        if exc.status == 404:
            raise Refused(404, "No authoritative receipt is available") from None
        raise Refused(503, "Inventory receipt service unavailable") from None
    if receipt_authority(client) != authority:
        raise Refused(409, "Inventory generation changed during recovery")
    return checked_receipt(result, action_id)


@station_only
async def receipt(request, device):
    # Recovery requires no active session: the station may have rebooted.
    ctx = get_ctx(request)
    aid = request.path_params["action_id"]
    result = await run_in_threadpool(recover_receipt, ctx.sm, device, aid)
    ctx.p4_sessions.finish_weight_action(device, aid, result, recovery=True)
    return reply(result)


class UpdateResponse(Response):
    def __init__(self, book, *args, **kwargs):
        self.book = book
        super().__init__(*args, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.book.update_slots.release()


async def _update_package(request, device, image=None):
    book = get_ctx(request).p4_sessions
    identity = book.update_identity(device)
    if request.headers.get("range"):
        raise Refused(416, "Firmware updates require a complete transfer")
    if not book.update_slots.acquire(blocking=False):
        raise Refused(429, "Firmware update service busy")
    try:
        data = await run_in_threadpool(station_p4_ota.package, device, identity, image)
        if book.update_identity(device) != identity or demo.is_on():
            raise Refused(409, "Station state changed during update request")
        if data is None:
            response = UpdateResponse(book, status_code=204 if image is None else 404,
                                      headers={"Cache-Control": "no-store"})
        else:
            response = UpdateResponse(book, data, media_type="application/json" if image is None else "application/octet-stream",
                                      headers={"Cache-Control": "no-store", "Content-Encoding": "identity", "Accept-Ranges": "none"})
    except BaseException:
        book.update_slots.release()
        raise
    return response


@station_only
async def update_manifest(request, device):
    return await _update_package(request, device)


@station_only
async def update_image(request, device):
    return await _update_package(request, device, request.path_params["image"])


ROUTES = (
    route("POST", BASE + "/session", open_session, body_limit=MAX_JSON),
    route("GET", BASE + "/events", poll),
    route("POST", BASE + "/events", event, body_limit=MAX_JSON),
    route("PUT", BASE + "/photos/{photo_id}", photo, body_limit=MAX_PHOTO),
    route("GET", BASE + "/speech/{phrase_id}", phrase),
    route("PUT", BASE + "/speech/{request_id}", microphone, body_limit=MAX_PCM),
    route("POST", BASE + "/actions", action, body_limit=MAX_JSON),
    route("GET", BASE + "/actions/{action_id}", receipt),
    route("GET", BASE + "/update/manifest.json", update_manifest),
    route("GET", BASE + "/update/images/{image}", update_image),
)
