"""Verify a fresh, opt-in station's observation of physical signals on an enrolled printer."""
import base64
import json
import time
from uuid import uuid4

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


SIGNALS = frozenset({"bed", "plate", "door", "power", "tool", "slot", "mapping", "configuration"})  # Required reviewed coverage.


def observe(provider, printer, generation, enrollment, event_epoch, session, reported, reviewed):
    from .fleet import PhysicalSnapshot

    if not isinstance(reviewed, dict) or enrollment is None or event_epoch is None or not session or reported is None:
        return None
    fetch = getattr(provider, "production_station_report", None)
    if not callable(fetch):
        return None
    try:
        if (reviewed["epoch"] != str(event_epoch) or type(reviewed["generation"]) is not int or reviewed["generation"] != generation
                or type(reviewed["enrollment"]) is not int or reviewed["enrollment"] != enrollment
                or not isinstance(reviewed["signals"], list) or set(reviewed["signals"]) != SIGNALS):
            return None
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(reviewed["public_key"], validate=True))
        # Each signed response binds to this read, the durable enrollment and the provider's current job-state epoch.
        challenge = {"printer": printer, "generation": generation, "enrollment": enrollment,
                     "epoch": str(event_epoch), "session": session, "nonce": uuid4().hex, "reported_at": reported}
        answer = fetch(printer, challenge)
        if not isinstance(answer, dict) or set(answer) != {"frame", "signature"}:
            return None
        frame = answer["frame"]
        if not isinstance(frame, dict) or set(frame) != {"challenge", "signals", "snapshot", "sampled_at"}:
            return None
        if frame["challenge"] != challenge or not isinstance(frame["signals"], list) or set(frame["signals"]) != SIGNALS:
            return None
        sampled = frame["sampled_at"]
        now = time.time()
        if type(sampled) not in (int, float) or not reported <= sampled <= now or now-reported > 15:
            return None
        snapshot = frame["snapshot"]
        if not isinstance(snapshot, dict) or set(snapshot) != {"tool","slot","mapping","configuration","physical_revision"}:
            return None
        if not all(type(v) is str and 1 <= len(v) <= 160 and v.isprintable() for v in snapshot.values()):
            return None
        digest = snapshot["configuration"]
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            return None
        message = json.dumps(frame, sort_keys=True, separators=(",",":"), allow_nan=False).encode("ascii")
        key.verify(base64.b64decode(answer["signature"], validate=True), message)
        return PhysicalSnapshot(**snapshot)
    except (ValueError, TypeError, KeyError, InvalidSignature, UnsupportedAlgorithm, OSError):
        return None
