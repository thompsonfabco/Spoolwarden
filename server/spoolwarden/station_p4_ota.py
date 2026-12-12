"""Read an explicitly staged, per-station CrowPanel unstable OTA package."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
import re
import stat
import struct

from . import __version__, config, safe_fs
from .station_p4 import DIGEST, Refused

MAX_IMAGE = 4 * 1024 * 1024
MAX_ENVELOPE = 767
TRUSTED_UID = 0


def version(value, *, release_only=False):
    if not isinstance(value, str):
        raise ValueError("invalid firmware version")
    dev = value.endswith("-dev")
    raw = value[:-4] if dev else value
    if (dev and release_only) or not re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", raw):
        raise ValueError("invalid firmware version")
    parts = raw.split(".")
    nums = tuple(int(x) for x in parts)
    if any(str(n) != x or n > 65535 for n, x in zip(nums, parts)):
        raise ValueError("invalid firmware version")
    return (*nums, not dev)


def _trust(fd, directory):
    info = os.fstat(fd)
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if info.st_uid != TRUSTED_UID or info.st_mode & 0o022 or not kind(info.st_mode):
        raise ValueError("untrusted firmware feed entry")
    if not directory and info.st_nlink != 1:
        raise ValueError("untrusted firmware feed file")
    return info


def _dir(stack, root, *parts):
    fd = safe_fs.open_dir(root)
    stack.callback(os.close, fd)
    _trust(fd, True)
    here = root
    for part in parts:
        here = here / part
        seen = os.stat(part, dir_fd=fd, follow_symlinks=False)
        fd = safe_fs.open_dir_at(fd, part, seen, here)
        stack.callback(os.close, fd)
        _trust(fd, True)
    return fd


def _read(fd, name, maximum):
    file_fd = safe_fs.open_file(fd, name, os.O_RDONLY)
    try:
        before = _trust(file_fd, False)
        if not 0 < before.st_size <= maximum:
            raise ValueError("firmware feed size out of bounds")
        chunks = []
        left = before.st_size
        while left:
            chunk = os.read(file_fd, min(left, 65536))
            if not chunk:
                raise ValueError("truncated firmware feed")
            chunks.append(chunk)
            left -= len(chunk)
        after = _trust(file_fd, False)
        if os.read(file_fd, 1) or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("firmware feed changed during read")
        return b"".join(chunks)
    finally:
        os.close(file_fd)


@dataclass(frozen=True)
class Offer:
    manifest: str
    signature: str
    candidate: str
    digest: str
    size: int
    profile: str

    def response(self):
        out = json.dumps({"manifest": self.manifest, "signature": self.signature, "hub_version": __version__},
                         separators=(",", ":"), ensure_ascii=True).encode("ascii")
        if len(out) > MAX_ENVELOPE:
            raise ValueError("firmware envelope too large")
        return out


def parse_offer(data, key_bytes, usb, running):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    def pairs(items):
        value = {}
        for k, v in items:
            if k in value:
                raise ValueError("duplicate firmware envelope key")
            value[k] = v
        return value

    value = json.loads(data.decode("ascii"), object_pairs_hook=pairs)
    if (not isinstance(value, dict) or set(value) != {"manifest", "signature"}
            or not isinstance(value["manifest"], str) or not isinstance(value["signature"], str)
            or not re.fullmatch(r"[0-9a-f]{128}", value["signature"])):
        raise ValueError("invalid firmware envelope")
    manifest, signature = value["manifest"], value["signature"]
    if not manifest.isascii():
        raise ValueError("invalid signed firmware fields")
    fields = manifest.split("|")
    mode = "usb-bench" if usb else "standard"
    prefix = ["sw-ota-v1", "crowpanel-p4-5-v1", "spoolwarden_cp5", "unstable", "esp32p4", "100", "199", mode]
    if len(fields) != 13 or fields[:8] != prefix:
        raise ValueError("firmware board or USB profile mismatch")
    candidate, minimum, radio, length, digest = fields[8:]
    next_version = version(candidate)
    minimum_version = version(minimum)
    version(radio, release_only=True)
    if not re.fullmatch(r"[0-9]{1,7}", length) or not DIGEST.fullmatch(digest):
        raise ValueError("invalid firmware image fields")
    size = int(length)
    if str(size) != length or not 288 <= size <= MAX_IMAGE:
        raise ValueError("firmware image size out of bounds")
    key_text = key_bytes.decode("ascii").strip()
    if not re.fullmatch(r"04[0-9a-f]{128}", key_text):
        raise ValueError("invalid firmware public key")
    key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), bytes.fromhex(key_text))
    der = utils.encode_dss_signature(int(signature[:64], 16), int(signature[64:], 16))
    try:
        key.verify(der, manifest.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise ValueError("invalid firmware signature") from exc
    if next_version <= version(running) or minimum_version > version(__version__):
        return None, key_text
    return Offer(manifest, signature, candidate, digest, size, "|".join(prefix)), key_text


def _app_field(data, offset):
    value, end, _ = data[offset:offset + 32].partition(b"\x00")
    if not end:
        raise ValueError("invalid application descriptor")
    return value.decode("ascii")


def validate_image(offer, key_text, data):
    if len(data) != offer.size or hashlib.sha256(data).hexdigest() != offer.digest:
        raise ValueError("firmware image hash or size mismatch")
    if (data[0] != 0xE9 or struct.unpack_from("<H", data, 12)[0] != 0x12
            or struct.unpack_from("<HH", data, 15) != (100, 199)
            or data[23] != 1 or hashlib.sha256(data[:-32]).digest() != data[-32:]
            or struct.unpack_from("<I", data, 32)[0] != 0xABCD5432
            or _app_field(data, 48) != offer.candidate or _app_field(data, 80) != "spoolwarden_cp5"):
        raise ValueError("firmware application descriptor mismatch")
    marker = ("SW-OTA:" + offer.profile + "|" + key_text + "\x00").encode("ascii")
    if marker not in data:
        raise ValueError("firmware trust/profile marker mismatch")


def package(device, identity, requested=None):
    """Return a signed offer or exact image; no path comes from station input."""
    if not re.fullmatch(r"[a-f0-9]{12}", device):
        raise Refused(404, "No station update is staged")
    if requested is not None and not re.fullmatch(r"[a-f0-9]{64}\.bin", requested):
        raise Refused(404, "No station update is staged")
    if not safe_fs.supported():
        raise Refused(503, "Secure firmware feed unavailable on this Hub")
    _, _, usb, running = identity
    try:
        with ExitStack() as stack:
            try:
                feed = _dir(stack, config.paths().etc, "station-p4-updates", device)
                manifest = _read(feed, "manifest.json", MAX_ENVELOPE)
            except FileNotFoundError:
                return None
            key = _read(feed, "public-key.hex", 132)
            offer, key_text = parse_offer(manifest, key, usb, running)
            if offer is None:
                return None
            if requested is not None and requested != offer.digest + ".bin":
                raise Refused(404, "No station update is staged")
            seen = os.stat("images", dir_fd=feed, follow_symlinks=False)
            images = safe_fs.open_dir_at(feed, "images", seen, "station update images")
            stack.callback(os.close, images)
            _trust(images, True)
            data = _read(images, offer.digest + ".bin", MAX_IMAGE)
            validate_image(offer, key_text, data)
            return offer.response() if requested is None else data
    except Refused:
        raise
    except (ValueError, OSError, ImportError, OverflowError, RecursionError):
        raise Refused(503, "Staged firmware package failed validation") from None
