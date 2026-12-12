"""Signed CrowPanel feed fixtures, including modified images and filesystem trust."""
import hashlib
import json
import os
import struct

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from spoolwarden import __version__, safe_fs, station_p4_ota
from spoolwarden.station_p4 import Refused

DEVICE = "aabbccddeeff"


def staged_package(tmp_path, monkeypatch, profile="standard", candidate="0.1.1-dev"):
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    monkeypatch.setattr(station_p4_ota, "TRUSTED_UID", os.getuid() if hasattr(os, "getuid") else 0)
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint).hex()
    prefix = "|".join(["sw-ota-v1", "crowpanel-p4-5-v1", "spoolwarden_cp5", "unstable", "esp32p4", "100", "199", profile])
    image = bytearray(512)
    image[0] = 0xE9
    struct.pack_into("<H", image, 12, 0x12)
    struct.pack_into("<HH", image, 15, 100, 199)
    image[23] = 1
    struct.pack_into("<I", image, 32, 0xABCD5432)
    image[48:48+len(candidate)] = candidate.encode("ascii")
    project = b"spoolwarden_cp5"
    image[80:80+len(project)] = project
    marker = ("SW-OTA:" + prefix + "|" + public + "\x00").encode("ascii")
    image[128:128+len(marker)] = marker
    image = bytes(image) + hashlib.sha256(image).digest()
    digest = hashlib.sha256(image).hexdigest()
    manifest = "|".join([prefix, candidate, __version__, "1.0.0", str(len(image)), digest])
    rr, ss = utils.decode_dss_signature(key.sign(manifest.encode("ascii"), ec.ECDSA(hashes.SHA256())))
    envelope = {"manifest": manifest, "signature": f"{rr:064x}{ss:064x}"}
    feed = tmp_path / "station-p4-updates" / DEVICE
    (feed / "images").mkdir(parents=True)
    (feed / "manifest.json").write_text(json.dumps(envelope), encoding="ascii")
    (feed / "public-key.hex").write_text(public, encoding="ascii")
    (feed / "images" / (digest + ".bin")).write_bytes(image)
    return feed, digest, image, envelope


@pytest.mark.skipif(not safe_fs.supported(), reason="production Hub feed requires POSIX descriptor support")
def test_ota_serves_only_signed_matching_station_and_image(tmp_path, monkeypatch):
    feed, digest, image, envelope = staged_package(tmp_path, monkeypatch)
    identity = ("session", 1, False, "0.1.0-dev")
    manifest = station_p4_ota.package(DEVICE, identity)
    assert json.loads(manifest) == {**envelope, "hub_version": __version__}
    assert station_p4_ota.package(DEVICE, identity, digest + ".bin") == image
    assert station_p4_ota.package("112233445566", identity) is None
    assert station_p4_ota.package(DEVICE, ("session", 1, False, "0.1.1-dev")) is None
    with pytest.raises(Refused):
        station_p4_ota.package(DEVICE, ("session", 1, True, "0.1.0-dev"))
    with pytest.raises(Refused):
        station_p4_ota.package(DEVICE, identity, "0"*64 + ".bin")
    (feed / "images" / (digest + ".bin")).write_bytes(image[:-1] + bytes([image[-1] ^ 1]))
    with pytest.raises(Refused):
        station_p4_ota.package(DEVICE, identity)


@pytest.mark.skipif(not safe_fs.supported(), reason="production Hub feed requires POSIX descriptor support")
def test_ota_refuses_symlinks_writable_files_and_modified_signature(tmp_path, monkeypatch):
    feed, digest, image, envelope = staged_package(tmp_path, monkeypatch)
    identity = ("session", 1, False, "0.1.0-dev")
    manifest = feed / "manifest.json"
    original = manifest.read_bytes()
    manifest.chmod(0o666)
    with pytest.raises(Refused):
        station_p4_ota.package(DEVICE, identity)
    manifest.chmod(0o644)
    altered = {**envelope, "signature": ("0" if envelope["signature"][0] != "0" else "1") + envelope["signature"][1:]}
    manifest.write_text(json.dumps(altered), encoding="ascii")
    with pytest.raises(Refused):
        station_p4_ota.package(DEVICE, identity)
    manifest.write_bytes(original)
    image_path = feed / "images" / (digest + ".bin")
    moved = tmp_path / "copied.bin"
    image_path.rename(moved)
    image_path.symlink_to(moved)
    with pytest.raises(Refused):
        station_p4_ota.package(DEVICE, identity)
