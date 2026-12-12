"""Exercise the production policy parser and offline signer with ephemeral keys."""

import ctypes
import hashlib
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import sign_update as signer
import pairing_header


PROFILE = "sw-ota-v1|crowpanel-p4-5-v1|spoolwarden_cp5|unstable|esp32p4|100|199|standard"


class Offer(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_char * 32),
        ("sha256", ctypes.c_char * 65),
        ("size", ctypes.c_size_t),
    ]


def image(key, *, candidate="0.1.1-dev", minimum=100, project="spoolwarden_cp5"):
    """Only descriptor and marker bytes. This fixture cannot boot."""
    data = bytearray(1024)
    data[0] = 0xE9
    data[23] = 1
    struct.pack_into("<H", data, 12, 0x12)
    struct.pack_into("<HH", data, 15, minimum, 199)
    struct.pack_into("<I", data, 32, 0xABCD5432)
    data[48:48 + len(candidate)] = candidate.encode("ascii")
    data[80:80 + len(project)] = project.encode("ascii")
    marker = f"SW-OTA:{PROFILE}|{signer.public_hex(key)}\0".encode("ascii")
    data[300:300 + len(marker)] = marker
    return bytes(data) + hashlib.sha256(data).digest()


class UpdateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        lib = Path(tmp.name) / "policy.so"
        pairing_header.generate(lib.parent / "pairing_formats.h")
        subprocess.run(
            ["cc", "-I", tmp.name, "-std=c11", "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC",
             "update_policy.c", "net_policy.c", "-lcrypto", "-o", str(lib)],
            cwd=ROOT / "main", check=True
        )
        cls.policy = ctypes.CDLL(str(lib)).ota_validate
        cls.policy.argtypes = [ctypes.c_char_p] * 5 + [ctypes.POINTER(Offer)]
        cls.policy.restype = ctypes.c_bool

    def setUp(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.data = image(self.key)
        self.envelope = signer.make_manifest(self.key, self.data, "standard", "0.8.2", "3.1.0")
        self.text = self.envelope["manifest"]
        self.offer = Offer()

    def accepts(self, text, *, running="0.1.0-dev", hub="0.8.2", radio="3.1.0"):
        fields = (text, PROFILE, running, hub, radio)
        return self.policy(*(f.encode("ascii") for f in fields), ctypes.byref(self.offer))

    def test_signer_and_device_policy_interoperate(self):
        self.assertTrue(self.accepts(self.text))
        self.assertEqual(self.offer.version, b"0.1.1-dev")
        self.assertEqual(self.offer.sha256.decode(), hashlib.sha256(self.data).hexdigest())
        self.assertEqual(self.offer.size, len(self.data))
        self.assertTrue(self.accepts(self.text, hub="0.10.0"))
        self.assertTrue(self.accepts(self.text.replace("0.1.1-dev", "0.1.0")))

    def test_raw_ecdsa_signature_binds_manifest(self):
        sig = self.envelope["signature"]
        self.assertEqual(len(sig), 128)
        der = utils.encode_dss_signature(int(sig[:64], 16), int(sig[64:], 16))
        alg = ec.ECDSA(hashes.SHA256())
        self.key.public_key().verify(der, self.text.encode("ascii"), alg)
        with self.assertRaises(InvalidSignature):
            self.key.public_key().verify(der, self.text.replace("unstable", "stable").encode(), alg)
        with self.assertRaises(InvalidSignature):
            wrong = ec.generate_private_key(ec.SECP256R1())
            wrong.public_key().verify(der, self.text.encode("ascii"), alg)

    def test_incompatible_or_downgrade(self):
        for args in [
            {"running": "0.1.1-dev"}, {"running": "0.1.1"}, {"running": "0.1.10"},
            {"hub": "0.8.2-dev"}, {"hub": "0.8.1"}, {"hub": ""},
            {"radio": "3.1.1"}, {"radio": ""}, {"running": "0.1.0-beta"},
        ]:
            with self.subTest(args=args):
                self.assertFalse(self.accepts(self.text, **args))

    def test_rejected_signed_fields(self):
        for index, value in [
            (0, "sw-ota-v2"), (1, "crowpanel-7"), (2, "other"), (3, "production"),
            (4, "esp32s3"), (5, "300"), (6, "399"), (7, "usb-bench"),
            (8, ""), (8, "01.2.3"), (8, "65536.0.0"), (8, "1.0.0-dev-extra"),
            (9, "0.8."), (10, "3.1.0 "), (11, "0"), (11, "-1"), (11, "288.0"),
            (11, "4194305"), (11, "9" * 90), (11, "0000300"), (12, "f" * 63), (12, "g" * 64),
        ]:
            with self.subTest(index=index, value=value):
                fields = self.text.split("|")
                fields[index] = value
                self.assertFalse(self.accepts("|".join(fields)))
        self.assertFalse(self.accepts(self.text + "|extra"))
        self.assertFalse(self.accepts("x" * 321))
        self.assertTrue(self.accepts(self.text.replace("|1056|", "|4194304|")))

    def test_signer_refuses_bad_packages(self):
        for data in [
            b"", self.data[:-1], self.data + bytes(signer.MAX_SIZE),
            image(self.key, minimum=300), image(self.key, project="foreign"),
            image(self.key, candidate="0.1.1+other"),
            image(ec.generate_private_key(ec.SECP256R1())),
        ]:
            with self.assertRaises(ValueError):
                signer.make_manifest(self.key, data, "standard", "0.8.2", "3.1.0")
        with self.assertRaises(ValueError):
            signer.make_manifest(self.key, self.data, "usb-bench", "0.8.2", "3.1.0")
        with self.assertRaises(ValueError):
            signer.public_hex(ec.generate_private_key(ec.SECP384R1()))


if __name__ == "__main__":
    unittest.main()
