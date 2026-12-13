"""Bounded, station-owned P4 workflow projections.

Inspection and label review are session-scoped. Inventory writes require an
explicitly provisioned native store with atomic action receipts. The legacy
station endpoints are unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from copy import deepcopy
import hashlib
import io
import json
import math
import re
import secrets
import threading
import time

from . import tags
from .inventory.mutations import weighed_remaining

MAX_JSON = 16 * 1024
MAX_PHOTO = 2 * 1024 * 1024
MAX_PHOTOS = 8
MAX_SESSIONS = 8
MAX_JOBS = 2
SESSION_TTL = 600
PRESENCE_TTL = 45
GRANT_TTL = 30
PHRASE_TTL = 60
MIC_TTL = 60
HOLD_TTL = 30
MIN_RECORDING_PCM = 3_200
MAX_PCM = 320_000
ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def identifier(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def number(value, low, high):
    return type(value) in (int, float) and low <= value <= high and math.isfinite(value)


def integer(value, low=0, high=2**32 - 1):
    return type(value) is int and low <= value <= high


def short(value, limit):
    return str(value or "").replace("\x00", "").encode("utf-8", errors="replace")[:limit].decode("utf-8", errors="ignore")


def new_id():
    return secrets.token_hex(16)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _constant(value):
    raise ValueError("nonfinite JSON")


def _check_tree(value, depth=0):
    if depth > 12:
        raise ValueError("JSON nesting")
    if isinstance(value, dict):
        for key, child in value.items():
            _check_tree(key, depth + 1)
            _check_tree(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _check_tree(child, depth + 1)
    elif isinstance(value, str):
        if "\x00" in value:
            raise ValueError("embedded NUL")
        value.encode("utf-8")
    elif type(value) is float and not math.isfinite(value):
        raise ValueError("nonfinite number")


def parse(raw):
    try:
        if len(raw) > MAX_JSON:
            raise Refused(413, "Control message too large")
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
        _check_tree(value)
        if not isinstance(value, dict):
            raise ValueError("expected object")
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise Refused(400, "Invalid control JSON") from None


def validate_photo(data):
    # Decode before sending to a configured recognizer; do not accept a marker-only image.
    if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
        raise Refused(422, "Invalid JPEG")
    try:
        from PIL import Image
    except ImportError:
        raise Refused(503, "JPEG decoder unavailable on this Hub") from None
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG"]) as image:
            if image.width > 4096 or image.height > 4096 or image.width * image.height > 8_388_608:
                raise Refused(422, "Image dimensions exceed the limit")
            image.load()
    except (OSError, ValueError, Image.DecompressionBombError):
        raise Refused(422, "Invalid JPEG") from None


def check_version(body):
    version = body.get("version")
    if not isinstance(version, dict) or type(version.get("major")) is not int or version["major"] != 1:
        raise Refused(422, "Unsupported station protocol")
    if not integer(version.get("minor", 0)):
        raise Refused(422, "Invalid protocol version")


def proof(body, minimum):
    if not isinstance(body, dict) or set(body) != {
        "epoch", "placement_id", "sample_sequence", "age_ms", "unit", "gross_g", "status"
    }:
        raise Refused(422, "Invalid weight proof")
    if (not all(integer(body[k], 1) for k in ("epoch", "placement_id", "sample_sequence"))
            or not integer(body["age_ms"], 0, 3000)
            or type(body["unit"]) is not int or body["unit"] not in (1, 2, 3, 11, 12)
            or body["status"] != "stable" or not number(body["gross_g"], minimum, 4500)):
        raise Refused(422, "Weight is stale or out of range")
    return body["gross_g"]


def receipt_authority(client):
    from . import config, demo, inventory_backends, inventory_identity

    cfg = config.load()
    if (demo.is_on() or getattr(client, "inventory_backend_key", None) != "native"
            or getattr(client, "base_url", None) != inventory_backends.NATIVE_URL or cfg.get("inventory_backend") != "native"
            or cfg.get("inventory_url") != inventory_backends.NATIVE_URL):
        return None
    try:
        return inventory_identity.client_authority(client)
    except (OSError, ValueError):
        raise Refused(503, "Inventory generation unavailable") from None



def checked_receipt(result, action_id):
    if (not isinstance(result, dict) or result.get("action_id") != action_id
            or result.get("durable") is not True
            or result.get("outcome") not in ("effects_pending", "committed", "partial", "rejected")):
        raise Refused(503, "Invalid authoritative receipt")
    outcome, spool_id = result["outcome"], result.get("spool_id")
    if (outcome == "rejected" and spool_id is not None) or (outcome != "rejected" and
            (type(spool_id) is not int or not 1 <= spool_id <= 2**31 - 1)):
        raise Refused(503, "Invalid authoritative receipt")
    answer = {"action_id": action_id, "durable": True, "outcome": outcome}
    if spool_id is not None:
        answer["spool_id"] = spool_id
    if isinstance(result.get("message"), str):
        answer["message"] = short(result["message"], 255)
    return answer



def fence_missing_action(client, device, action_id):
    """Local operator operation: preserve an existing receipt or atomically fence a missing one."""
    from . import inventory
    from .inventory_client import InventoryError

    if not identifier(action_id) or not isinstance(device, str) or not re.fullmatch(r"[a-f0-9]{12}", device):
        raise Refused(422, "Invalid station action identity")
    with inventory._LOCK:
        authority = receipt_authority(client)
        if not isinstance(authority, str) or not DIGEST.fullmatch(authority):
            raise Refused(503, "Native inventory generation unavailable")
        try:
            capability = client.get("station-actions")
            if (not isinstance(capability, dict) or capability.get("version") != 2
                    or not isinstance(capability.get("store"), str) or not DIGEST.fullmatch(capability["store"])):
                raise Refused(503, "Native station receipt service unavailable")
            result = client.post(f"station-actions/{device}/{action_id}/fence",
                                 {"authority": authority, "store": capability["store"]})
        except InventoryError as exc:
            raise Refused(409 if exc.status == 409 else 503, "Station reconciliation could not be confirmed") from None
        if receipt_authority(client) != authority:
            raise Refused(409, "Inventory generation changed during reconciliation")
        return checked_receipt(result, action_id)


@dataclass(frozen=True)
class WeightTarget:
    authority: str
    store: str
    expected_digest: str
    record: dict | None


@dataclass(frozen=True)
class PreparedReview:
    kind: str
    catalog_digest: str
    rules_digest: str
    plan: dict

    @property
    def remaining(self):
        return self.plan["spool"]["remaining_weight"] if self.kind == "create" else self.plan["remaining_g"]

    @property
    def location(self):
        return self.plan["spool"]["location"] if self.kind == "create" else self.plan["location"]


@dataclass(frozen=True)
class WeightHold:
    id: str
    confirmation: str
    until: float
    proof: dict | None
    remaining: float | None
    prepared: PreparedReview | None = None


@dataclass(frozen=True)
class WeightCommit:
    device: str
    action_id: str
    intent_digest: str
    uid: str
    target: WeightTarget
    remaining: float | None
    prepared: PreparedReview | None = None


def validate_profile(body):
    check_version(body)
    if (body.get("profile") != "crowpanel-p4-5-v1" or body.get("subtype") != "intake-station-p4"
            or not identifier(body.get("boot_nonce")) or type(body.get("usb")) is not bool
            or type(body.get("audio")) is not bool
            or type(body.get("microphone", False)) is not bool
            or not isinstance(body.get("firmware"), str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,31}", body["firmware"])
            or not integer(body.get("max_photos"), 1, MAX_PHOTOS)
            or not integer(body.get("max_photo_bytes"), 1, 3 * 1024 * 1024)):
        raise Refused(422, "Invalid station profile or limits")


@dataclass
class Session:
    device: str
    nonce: str
    usb: bool
    max_bytes: int
    max_photos: int
    seen: float
    audio: bool = False
    microphone: bool = False
    firmware: str = ""
    session_id: str = field(default_factory=new_id)
    flow_id: str = field(default_factory=new_id)
    revision: int = 1
    sequence: int = 0
    stage: str = "idle"
    uid: str = ""
    title: str = "Scan a spool tag"
    details: str = ""
    message: str = ""
    spool: dict | None = None
    item: dict | None = None
    photos: list[bytes] = field(default_factory=list)
    grant: str = ""
    grant_until: float = 0
    phrase_id: str = ""
    phrase_text: str = ""
    phrase_until: float = 0
    mic_id: str = ""
    mic_until: float = 0
    last_action: str = ""
    last_digest: str = ""
    target: WeightTarget | None = None
    hold: WeightHold | None = None
    pending_action: str = ""
    pending_digest: str = ""

    def snapshot(self):
        actions = {
            "camera": (["capture"] if self.usb and len(self.photos) < self.max_photos else [])
                      + (["recognize", "remove_last"] if self.photos else []),
            "review": ["correct", "accept", "reject"],
            "weigh": ["weigh"] if self.usb else [],
            "ready": ["weigh"] if self.usb else [],
        }.get(self.stage, [])
        if self.stage not in ("idle", "saving", "uncertain"):
            actions = actions + ["cancel"]
        returning = bool(self.spool and self.spool.get("checked_out"))
        if self.stage == "weigh" and returning and self.target:
            actions = actions + ["return_without_weight"]
        if self.stage == "ready" and self.hold:
            actions = actions + ["confirm_weighed_return" if returning else "confirm_save"]
        if self.stage == "return_check" and self.hold:
            actions = actions + ["confirm_unweighed_return"]
        if self.stage in ("camera", "review", "weigh", "ready", "error"):
            actions = actions + ["phone"]
        projection = {
            "stage": self.stage, "title": short(self.title, 99), "details": short(self.details, 319),
            "message": short(self.message, 255), "actions": actions, "min_g": 20,
            "photo_count": len(self.photos), "checked_out": bool(self.spool and self.spool.get("checked_out")),
        }
        if self.grant:
            projection.update(photo_id=self.grant, capture_ms=5000)
        if self.phrase_id:
            projection["phrase_id"] = self.phrase_id
        if self.mic_id:
            projection["request_id"] = self.mic_id
        if self.stage in ("ready", "return_check") and self.hold:
            projection["confirmation_id"] = self.hold.confirmation
            if self.hold.id:
                projection["hold_id"] = self.hold.id
        return {
            "version": {"major": 1, "minor": 0}, "session_id": self.session_id, "flow_id": self.flow_id,
            "revision": self.revision, "cursor": self.revision, "max_photo_bytes": self.max_bytes,
            "projection": projection,
        }

    def advance(self, stage=None, message=None):
        if stage is not None:
            self.stage = stage
        if message is not None:
            self.message = message
        self.grant = ""
        self.grant_until = 0
        self.phrase_id = self.phrase_text = ""
        self.phrase_until = 0
        self.hold = None
        self.revision += 1
        self.mic_id = new_id() if self.microphone and self.stage == "review" else ""
        self.mic_until = self.seen + MIC_TTL if self.mic_id else 0

    def say(self, text, now):
        if self.audio:
            self.phrase_id = new_id()
            self.phrase_text = short(text, 160)
            self.phrase_until = now + PHRASE_TTL

    def clear(self):
        self.flow_id = new_id()
        self.uid = ""
        self.spool = self.item = self.target = None
        self.pending_action = self.pending_digest = ""
        self.photos.clear()
        self.title, self.details = "Scan a spool tag", ""
        self.advance("idle", "")

    def describe_item(self):
        item = self.item or {}
        self.title = item.get("name") or "Review label"
        self.details = f"{item.get('vendor') or ''} / {item.get('material') or ''}\nTare: {item.get('tare')} g"


@dataclass(frozen=True)
class Job:
    key: str
    device: str
    session_id: str
    flow_id: str
    revision: int
    kind: str
    uid: str
    photos: tuple[bytes, ...]


class Sessions:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.entries: dict[str, Session] = {}
        self.jobs: set[str] = set()
        self.uploads = threading.BoundedSemaphore(MAX_JOBS)
        self.speech_slots = threading.BoundedSemaphore(1)
        self.microphone_slots = threading.BoundedSemaphore(1)
        self.review_slots = threading.BoundedSemaphore(MAX_JOBS)
        self.update_slots = threading.BoundedSemaphore(2)

    def _prune(self):
        now = self.clock()
        for device in tuple(self.entries):
            entry = self.entries[device]
            if entry.stage not in ("saving", "uncertain") and now - entry.seen > SESSION_TTL:
                del self.entries[device]

    def _get(self, device, session_id):
        self._prune()
        s = self.entries.get(device)
        if s is None or s.session_id != session_id:
            raise Refused(409, "Station session expired or replaced")
        s.seen = self.clock()
        if s.grant and s.seen > s.grant_until:
            s.advance(message="Capture expired. Retake the photo.")
        if s.hold and s.seen > s.hold.until:
            s.advance("weigh", "Weight review expired. Reweigh.")
        if s.mic_id and s.seen > s.mic_until:
            s.advance()
        if s.phrase_id and s.seen > s.phrase_until:
            if s.mic_id:
                s.advance()
            else:
                s.phrase_id = s.phrase_text = ""
                s.phrase_until = 0
                s.revision += 1
        return s

    def start_session(self, device, body, *, microphone_available=False):
        validate_profile(body)
        with self.lock:
            self._prune()
            if device not in self.entries and len(self.entries) >= MAX_SESSIONS:
                raise Refused(429, "Too many active stations")
            current = self.entries.get(device)
            if current is not None and current.nonce == body["boot_nonce"]:
                current.seen = self.clock()
                return current.snapshot()
            if current is not None and current.stage in ("saving", "uncertain"):
                raise Refused(409, "Resolve the pending station action first")
            s = Session(device, body["boot_nonce"], body["usb"], min(MAX_PHOTO, body["max_photo_bytes"]),
                        body["max_photos"], self.clock(), audio=body["audio"],
                        microphone=microphone_available and body["audio"] and body.get("microphone", False),
                        firmware=body["firmware"])
            self.entries[device] = s
            return s.snapshot()

    def statuses(self):
        """Bounded transport diagnostics; never expose session grants or spool data."""
        with self.lock:
            self._prune()
            now = self.clock()
            return {
                device: {"online": now - s.seen <= PRESENCE_TTL,
                         "stage": s.stage, "usb_profile": "usb-bench" if s.usb else "standard",
                         "speaker": s.audio, "voice_input_enabled": s.microphone}
                for device, s in self.entries.items()
            }

    def forget_device(self, device):
        # Running jobs retain their own reservation until completion. The
        # durable inventory receipt is independent of the in-memory session.
        with self.lock:
            self.entries.pop(device, None)

    def queue_voice_test(self, device, text):
        with self.lock:
            self._prune()
            now = self.clock()
            s = self.entries.get(device)
            if s is None or now - s.seen > PRESENCE_TTL or not s.audio:
                raise Refused(502, "The Weigh Station did not answer.")
            if s.stage != "idle" or s.pending_action:
                raise Refused(409, "The Weigh Station is in use. Try again when it is idle.")
            s.advance()
            s.say(text, now)

    def update_identity(self, device):
        with self.lock:
            self._prune()
            entry = self.entries.get(device)
            if entry is None or entry.stage != "idle" or entry.pending_action:
                raise Refused(409, "An idle CrowPanel station session is required")
            return entry.session_id, entry.revision, entry.usb, entry.firmware

    def poll(self, device, session_id, after):
        with self.lock:
            s = self._get(device, session_id)
            if after > s.revision:
                raise Refused(409, "Invalid event cursor")
            return s.snapshot() if after != s.revision else None

    def _job(self, s, kind):
        if len(self.jobs) >= MAX_JOBS:
            raise Refused(429, "Station service busy")
        s.advance("lookup" if kind == "lookup" else "recognizing", "")
        job = Job(new_id(), s.device, s.session_id, s.flow_id, s.revision, kind, s.uid, tuple(s.photos))
        self.jobs.add(job.key)
        return job

    def _start_lookup(self, s, payload):
        uid = payload.get("uid")
        if not isinstance(uid, str) or len(uid) > 29:
            raise Refused(422, "Invalid NFC tag")
        try:
            uid = tags.normalize_uid(uid)
        except ValueError:
            raise Refused(422, "Invalid NFC tag") from None
        if len(uid.split(":")) not in (4, 7, 10):
            raise Refused(422, "Unsupported NFC tag length")
        if len(self.jobs) >= MAX_JOBS:
            raise Refused(429, "Station service busy")
        s.clear()
        s.uid = uid
        s.title = "Looking up tag"
        return self._job(s, "lookup")

    def _camera(self, s, kind):
        if kind == "capture" and s.usb and len(s.photos) < s.max_photos:
            s.advance(message="")
            s.grant = new_id()
            s.grant_until = self.clock() + GRANT_TTL
        elif kind == "remove_last" and s.photos:
            s.photos.pop()
            s.advance(message="")
        elif kind == "recognize" and s.photos:
            return self._job(s, "recognize")
        else:
            raise Refused(409, "Camera action unavailable")
        return None

    def _review(self, s, kind, payload):
        if kind == "accept" and s.item:
            s.advance("weigh", "Place the spool on the scale." if s.target else "Inventory saving is not enabled.")
            s.say("Place the spool on the scale.", self.clock())
        elif kind == "reject":
            s.item = None
            s.advance("camera", "Retake label photos")
        elif kind == "correct" and s.item:
            key, value = payload.get("field"), payload.get("value")
            if key not in ("name", "vendor", "material", "tare") or not isinstance(value, str):
                raise Refused(422, "Invalid correction")
            if key == "tare":
                try:
                    value = float(value)
                except ValueError:
                    raise Refused(422, "Invalid tare") from None
                if not number(value, 0, 4500):
                    raise Refused(422, "Invalid tare")
            elif not value.strip() or len(value.encode("utf-8")) > 127:
                raise Refused(422, "Invalid label text")
            s.item[key] = value
            s.describe_item()
            s.advance(message="")
        else:
            raise Refused(409, "Review action unavailable")

    def _weigh(self, s, sample, prepared=None):
        gross = proof(sample, 20)
        if prepared is not None:
            remaining = prepared.remaining
            if not number(remaining, 0, 4500):
                raise Refused(422, "Invalid reviewed weight")
            destination = prepared.location or "No storage location"
            s.advance("ready", f"Gross {gross:g} g. Remaining {remaining:g} g.")
            s.details = short(f"{s.title}\nDestination: {destination}", 319)
            s.hold = WeightHold(new_id(), new_id(), self.clock() + HOLD_TTL, dict(sample), remaining, prepared)
        elif s.target is None:
            s.advance("ready", f"Gross {gross:g} g. Inventory saving is not enabled.")
        else:
            if s.target.record is None or (s.spool and s.spool.get("checked_out")):
                raise Refused(503, "Spool review unavailable")
            try:
                remaining = weighed_remaining(s.target.record, gross)
            except ValueError:
                raise Refused(422, "Gross weight is below spool tare") from None
            if not number(remaining, 0, 4500):
                raise Refused(422, "Invalid reviewed weight")
            s.advance("ready", f"Gross {gross:g} g. Remaining {remaining:g} g.")
            s.hold = WeightHold(new_id(), new_id(), self.clock() + HOLD_TTL, dict(sample), remaining)
        s.say(f"Gross weight {gross:g} grams.", self.clock())

    def _return_review(self, s, prepared):
        if prepared is None or prepared.kind != "return" or prepared.remaining is not None:
            raise Refused(409, "Unweighed return is unavailable")
        s.advance("return_check", "Return without changing weight?")
        s.details = short(f"{s.title}\nDestination: {prepared.location or 'No storage location'}", 319)
        s.hold = WeightHold("", new_id(), self.clock() + HOLD_TTL, None, None, prepared)

    def _event(self, s, kind, payload, prepared=None):
        if s.stage in ("saving", "uncertain"):
            raise Refused(409, "Resolve the pending station action first")
        if kind == "cancel":
            s.clear()
        elif kind == "nfc" and s.stage in ("idle", "error", "done"):
            return self._start_lookup(s, payload)
        elif kind == "phone" and s.stage in ("camera", "review", "weigh", "ready", "error"):
            s.advance("phone", "Use the Hub or phone to manage this spool. Cancel and scan again when finished.")
        elif s.stage == "camera":
            return self._camera(s, kind)
        elif s.stage == "review":
            self._review(s, kind, payload)
        elif s.stage in ("weigh", "ready") and kind == "weigh" and s.usb:
            self._weigh(s, payload.get("proof"), prepared)
        elif s.stage == "weigh" and kind == "return_without_weight" and s.target and s.spool and s.spool.get("checked_out"):
            self._return_review(s, prepared)
        else:
            raise Refused(409, "Action unavailable")
        return None

    def _review_input(self, s, kind, payload):
        returning = bool(s.spool and s.spool.get("checked_out"))
        if s.target is None:
            return None
        if kind == "weigh" and s.stage in ("weigh", "ready") and s.usb and (returning or s.target.record is None):
            gross = proof(payload.get("proof"), 20)
        elif kind == "return_without_weight" and s.stage == "weigh" and returning:
            gross = None
        else:
            return None
        return s.uid, s.target, deepcopy(s.item), gross

    def _event_state(self, device, session_id, body, action, seq, digest):
        s = self._get(device, session_id)
        replay = action == s.last_action and seq == s.sequence and digest == s.last_digest
        if not replay and (seq <= s.sequence or action == s.last_action or body.get("flow_id") != s.flow_id
                           or body["revision"] != s.revision):
            raise Refused(409, "Station state changed")
        return s, replay

    def _apply_event(self, s, kind, payload, action, seq, digest, prepared=None):
        job = self._event(s, kind, payload, prepared)
        s.sequence, s.last_action, s.last_digest = seq, action, digest
        return s.snapshot(), job

    def event(self, device, session_id, body, prepare=None):
        check_version(body)
        kind, action, seq, payload = (body.get(k) for k in ("type", "action_id", "sequence", "payload"))
        if (not identifier(action) or not identifier(kind) or not integer(seq, 1)
                or not isinstance(payload, dict) or not integer(body.get("revision"), 1)
                or body.get("session_id") != session_id):
            raise Refused(422, "Invalid station event")
        fields = {"nfc": {"uid"}, "correct": {"field", "value"}, "weigh": {"proof"}}
        if set(payload) != fields.get(kind, set()):
            raise Refused(422, "Invalid event payload")
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self.lock:
            s, replay = self._event_state(device, session_id, body, action, seq, digest)
            if replay:
                return s.snapshot(), None
            inputs = self._review_input(s, kind, payload)
            if inputs is None:
                return self._apply_event(s, kind, payload, action, seq, digest)
        # Native read and placement calculation must not hold the session lock.
        if prepare is None or not self.review_slots.acquire(blocking=False):
            raise Refused(503, "Spool review unavailable. Try again.")
        try:
            prepared = prepare(*inputs)
        finally:
            self.review_slots.release()
        with self.lock:
            s, replay = self._event_state(device, session_id, body, action, seq, digest)
            if replay:
                return s.snapshot(), None
            return self._apply_event(s, kind, payload, action, seq, digest, prepared)

    def begin_weight_action(self, device, session_id, body):
        check_version(body)
        action, seq, payload = (body.get(k) for k in ("action_id", "sequence", "payload"))
        kind = body.get("type")
        bare = kind == "confirm_unweighed_return"
        fields = {"confirmation_id"} if bare else {"hold_id", "confirmation_id", "proof"}
        if (kind not in ("confirm_save", "confirm_weighed_return", "confirm_unweighed_return")
                or not identifier(action) or not integer(seq, 1)
                or body.get("session_id") != session_id or not integer(body.get("revision"), 1)
                or not isinstance(payload, dict) or set(payload) != fields):
            raise Refused(422, "Invalid weight confirmation")
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self.lock:
            s = self._get(device, session_id)
            if s.pending_action == action:
                if digest != s.pending_digest:
                    raise Refused(409, "Station action payload changed")
                if s.stage == "saving":
                    raise Refused(409, "Station action is in progress")
                return None
            returning = bool(s.spool and s.spool.get("checked_out"))
            expected_kind = ("confirm_unweighed_return" if s.stage == "return_check" else
                             "confirm_weighed_return" if returning else "confirm_save")
            if (kind != expected_kind or s.stage != ("return_check" if bare else "ready")
                    or s.hold is None or s.target is None or s.pending_action
                    or (not bare and s.hold.id != payload["hold_id"]) or s.hold.confirmation != payload["confirmation_id"]
                    or seq <= s.sequence or action == s.last_action
                    or s.revision != body["revision"] or s.flow_id != body.get("flow_id")):
                raise Refused(409, "Weight review changed. Reweigh.")
            if not bare:
                sample = payload["proof"]
                proof(sample, 20)
                held = s.hold.proof
                if (held is None or any(sample[k] != held[k] for k in ("epoch", "placement_id", "unit", "gross_g"))
                        or sample["sample_sequence"] < held["sample_sequence"]):
                    raise Refused(409, "Weight or placement changed. Reweigh.")
            job = WeightCommit(device, action, digest, s.uid, s.target, s.hold.remaining, s.hold.prepared)
            s.sequence, s.last_action, s.last_digest = seq, action, digest
            s.pending_action, s.pending_digest = action, digest
            s.advance("saving", "Checking save")
            return job

    def finish_weight_action(self, device, action, receipt, *, recovery=False):
        with self.lock:
            s = self.entries.get(device)
            if s is None or s.pending_action != action:
                return
            if recovery and s.stage != "uncertain":
                return
            if receipt is None:
                s.advance("uncertain", "Checking save. Resolve the pending action.")
            else:
                stage = "error" if receipt["outcome"] == "rejected" else "done"
                s.advance(stage, receipt.get("message") or "Inventory action resolved")
                s.seen = self.clock()

    def phrase(self, device, session_id, phrase_id):
        with self.lock:
            s = self._get(device, session_id)
            if not s.audio or not s.phrase_id or s.phrase_id != phrase_id:
                raise Refused(404, "Speech phrase expired or unavailable")
            return s.phrase_text

    def _microphone_grant(self, device, session_id, mic_id, flow, revision):
        s = self._get(device, session_id)
        if (s.stage != "review" or not s.microphone or not s.mic_id or s.mic_id != mic_id
                or s.flow_id != flow or s.revision != revision):
            raise Refused(409, "Recording grant expired or already used")
        return s

    def check_microphone(self, device, session_id, mic_id, flow, revision):
        with self.lock:
            self._microphone_grant(device, session_id, mic_id, flow, revision)

    def begin_microphone(self, device, session_id, mic_id, flow, revision):
        with self.lock:
            s = self._microphone_grant(device, session_id, mic_id, flow, revision)
            s.advance(message="Recognizing voice correction")
            s.mic_id = ""
            s.mic_until = 0
            return s.revision

    def finish_microphone(self, device, session_id, flow, revision, correction):
        with self.lock:
            s = self._get(device, session_id)
            if s.stage != "review" or s.flow_id != flow or s.revision != revision or s.mic_id:
                raise Refused(409, "Label review changed. Record again.")
            if correction is None:
                s.advance(message="No supported correction heard. Use touch or try again.")
            else:
                field, value = correction
                if field not in ("name", "vendor", "material"):
                    raise Refused(422, "Unsupported voice correction")
                self._review(s, "correct", {"field": field, "value": value})
                s.message = "Voice correction applied. Review the label."
            return s.snapshot()

    def abandon_microphone(self, device, session_id, flow, revision):
        with self.lock:
            s = self.entries.get(device)
            if s is not None and (s.session_id, s.flow_id, s.revision) == (session_id, flow, revision):
                s.seen = self.clock()
                s.advance(message="Voice correction interrupted. Use touch or try again.")

    def photo_limit(self, device, session_id, photo_id, flow, revision):
        with self.lock:
            s = self._get(device, session_id)
            self._check_grant(s, photo_id, flow, revision)
            return s.max_bytes

    @staticmethod
    def _check_grant(s, photo_id, flow, revision):
        if (s.stage != "camera" or not s.grant or s.grant != photo_id or s.flow_id != flow
                or s.revision != revision or len(s.photos) >= s.max_photos):
            raise Refused(409, "Photo grant expired or already used")

    def photo(self, device, session_id, photo_id, flow, revision, data):
        with self.lock:
            s = self._get(device, session_id)
            self._check_grant(s, photo_id, flow, revision)
            if len(data) > s.max_bytes:
                raise Refused(413, "Photo exceeds negotiated limit")
            s.photos.append(data)
            s.advance(message="")
            return s.snapshot()

    def finish(self, job, result=None, error=None):
        with self.lock:
            if job.key not in self.jobs:
                return
            self.jobs.remove(job.key)
            self._prune()
            s = self.entries.get(job.device)
            if (s is None or (s.session_id, s.flow_id, s.revision) !=
                    (job.session_id, job.flow_id, job.revision)):
                return
            if error:
                s.advance("camera" if job.kind == "recognize" else "error", error)
            elif job.kind == "lookup":
                self._finish_lookup(s, result)
                s.say("Spool found. Place it on the scale." if result["known"] else
                      "New spool. Capture label photos." if s.usb else "New spool. Use the phone.", self.clock())
            else:
                s.seen = self.clock()
                s.item = dict(result["item"])
                s.describe_item()
                s.advance("review", "Review the recognized label")
                s.say("Review label. " + str(result.get("speak") or s.title), self.clock())

    @staticmethod
    def _finish_lookup(s, result):
        s.target = result.get("weight_target")
        if result["known"]:
            s.spool = dict(result["spool"])
            s.title = s.spool.get("name") or "Known spool"
            s.details = "\n".join(str(v) for v in (s.spool.get("vendor"), s.spool.get("material"),
                                                   s.spool.get("location")) if v)
            s.advance("weigh", "Place the spool on the scale." if s.target else "Inventory saving is not enabled.")
        else:
            s.title = "New spool"
            s.advance("camera", "Capture label photos" if s.usb else "Use the phone to identify this spool")
