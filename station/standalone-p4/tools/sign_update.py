#!/usr/bin/env python3
"""Offline packager for the isolated CrowPanel unstable OTA feed."""

import argparse
import getpass
import hashlib
import json
import re
import struct
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils


MAX_SIZE = 4 * 1024 * 1024
PROJECT = "spoolwarden_cp5"
BOARD = "crowpanel-p4-5-v1"
MODES = ("standard", "usb-bench")


def public_hex(key):
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("expected a P-256 private signing key")
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    ).hex()


def load_key(path):
    raw = path.read_bytes()
    try:
        return serialization.load_pem_private_key(raw, password=None)
    except TypeError:  # Encrypted PEM
        password = getpass.getpass("Test signing key passphrase: ").encode()
        return serialization.load_pem_private_key(raw, password=password)


def version(text, *, release_only=False):
    number = r"(?:0|[1-9][0-9]{0,4})"
    suffix = "" if release_only else "(?:-dev)?"
    if not re.fullmatch(rf"{number}\.{number}\.{number}{suffix}", text):
        raise ValueError(f"invalid version {text!r}")
    if any(int(n) > 65535 for n in text.removesuffix("-dev").split(".")):
        raise ValueError(f"out-of-range version {text!r}")
    return text


def app_field(data, offset):
    value, end, _ = data[offset : offset + 32].partition(b"\0")
    if not end:
        raise ValueError("unterminated application descriptor")
    return value.decode("ascii")


def make_manifest(key, data, mode, min_hub, c6):
    """Create the exact signed envelope. The paired Hub adds hub_version."""
    public = public_hex(key)
    if mode not in MODES or not 288 <= len(data) <= MAX_SIZE:
        raise ValueError("invalid profile or image size")
    # esp_image_header_t, then 8-byte segment header and esp_app_desc_t.
    if data[0] != 0xE9 or struct.unpack_from("<H", data, 12)[0] != 0x12:
        raise ValueError("expected an ESP32-P4 application image")
    if data[23] != 1 or hashlib.sha256(data[:-32]).digest() != data[-32:]:
        raise ValueError("application image must have a valid appended SHA-256")
    low, high = struct.unpack_from("<HH", data, 15)
    if (low, high) != (100, 199):
        raise ValueError("unsupported chip revision range")
    if struct.unpack_from("<I", data, 32)[0] != 0xABCD5432 or app_field(data, 80) != PROJECT:
        raise ValueError("mismatched application descriptor")
    candidate = version(app_field(data, 48))
    profile = f"sw-ota-v1|{BOARD}|{PROJECT}|unstable|esp32p4|{low}|{high}|{mode}"
    if f"SW-OTA:{profile}|{public}\0".encode("ascii") not in data:
        raise ValueError("image does not contain the requested board profile and signing key")
    digest = hashlib.sha256(data).hexdigest()
    text = "|".join(
        (profile, candidate, version(min_hub), version(c6, release_only=True), str(len(data)), digest)
    )
    der = key.sign(text.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    return {"manifest": text, "signature": f"{r:064x}{s:064x}"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    public = commands.add_parser("public-key", help="print only the public key for menuconfig")
    public.add_argument("--key", required=True, type=Path)
    sign = commands.add_parser("sign", help="stage a single unstable test package")
    sign.add_argument("--key", required=True, type=Path)
    sign.add_argument("--image", required=True, type=Path)
    sign.add_argument("--profile", required=True, choices=MODES)
    sign.add_argument("--min-hub", required=True, help="required Hub version")
    sign.add_argument("--c6", required=True, help="qualified ESP-Hosted C6 major.minor.patch")
    sign.add_argument("--out", required=True, type=Path, help="new directory, never overwritten")
    args = parser.parse_args()
    try:
        key = load_key(args.key)
        if args.action == "public-key":
            print(public_hex(key))
            return
        with args.image.open("rb") as f:
            data = f.read(MAX_SIZE + 1)
        envelope = make_manifest(key, data, args.profile, args.min_hub, args.c6)
        digest = hashlib.sha256(data).hexdigest()
        args.out.mkdir(parents=True, exist_ok=False)
        (args.out / "images").mkdir()
        (args.out / "images" / (digest + ".bin")).write_bytes(data)
        (args.out / "manifest.json").write_text(json.dumps(envelope) + "\n", encoding="ascii")
        print(f"Staged {len(data)} bytes for {args.profile}, SHA-256 {digest}")
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
