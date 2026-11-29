"""OWASP PHC-format scrypt hashing, constant-time verification, and transparent rehash detection."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import threading
from dataclasses import dataclass

# OWASP Password Storage minimum for scrypt: N=2^17 (ln=17), r=8, p=1 (~128 MiB).
DEFAULT_LN = 17
DEFAULT_R = 8
DEFAULT_P = 1
DEFAULT_SALT_LEN = 16
DEFAULT_DKLEN = 64

# Legacy pre-PHC parameters from users.py ("<salt_hex> <digest_hex>").
LEGACY_N = 2 ** 15
LEGACY_R = 8
LEGACY_P = 1
LEGACY_MAXMEM = 2 ** 26

# Hard parameter bounds to prevent memory/CPU DoS from malformed PHC records.
MIN_LN = 10
MAX_LN = 20
MIN_R = 1
MAX_R = 32
MIN_P = 1
MAX_P = 16
MIN_SALT_LEN = 8
MAX_SALT_LEN = 64
MIN_DKLEN = 16
MAX_DKLEN = 128
MAX_SCRYPT_BYTES = 256 * 1024 * 1024  # 256 MiB ceiling

_DUMMY_LOCK = threading.Lock()
_DUMMY_HASH: str | None = None


@dataclass(frozen=True)
class ParsedPhc:
    """Parsed components of a `$scrypt$ln=...,r=...,p=...$<salt>$<dk>` PHC string."""

    ln: int
    r: int
    p: int
    salt: bytes
    dk: bytes


def _b64_encode(raw: bytes) -> str:
    """PHC-standard base64 without trailing '=' padding."""
    return base64.b64encode(raw).rstrip(b"=").decode("ascii")


def _b64_decode(text: str) -> bytes | None:
    """Decode PHC base64 (unpadded or padded) with strict alphabet validation."""
    if not text or not isinstance(text, str):
        return None
    if any(ch.isspace() for ch in text):
        return None
    pad = (-len(text)) % 4
    try:
        return base64.b64decode(text + ("=" * pad), validate=True)
    except (binascii.Error, ValueError):
        return None


def _scrypt_maxmem(ln: int, r: int, p: int) -> int:
    """Compute a safe OpenSSL `maxmem` budget for `(2**ln, r, p)` or raise ValueError if over ceiling."""
    if not (MIN_LN <= ln <= MAX_LN):
        raise ValueError(f"scrypt ln={ln} out of bounds [{MIN_LN}, {MAX_LN}]")
    if not (MIN_R <= r <= MAX_R):
        raise ValueError(f"scrypt r={r} out of bounds [{MIN_R}, {MAX_R}]")
    if not (MIN_P <= p <= MAX_P):
        raise ValueError(f"scrypt p={p} out of bounds [{MIN_P}, {MAX_P}]")
    n = 1 << ln
    needed = 128 * r * (n + p + 2)
    if needed > MAX_SCRYPT_BYTES:
        raise ValueError(f"scrypt memory requirement ({needed} bytes) exceeds limit ({MAX_SCRYPT_BYTES})")
    # Add 4 MiB headroom for OpenSSL EVP_PBE_scrypt internal accounting.
    return min(MAX_SCRYPT_BYTES + 4 * 1024 * 1024, needed + 4 * 1024 * 1024)


def parse_phc(stored: str) -> ParsedPhc | None:
    """Parse a `$scrypt$ln=<ln>,r=<r>,p=<p>$<b64_salt>$<b64_dk>` string, or return None if invalid."""
    if not isinstance(stored, str) or not stored.startswith("$scrypt$"):
        return None
    parts = stored.split("$")
    if len(parts) != 5 or parts[0] != "" or parts[1] != "scrypt":
        return None
    param_str, salt_b64, dk_b64 = parts[2], parts[3], parts[4]
    if not param_str or not salt_b64 or not dk_b64:
        return None

    params: dict[str, int] = {}
    for item in param_str.split(","):
        if "=" not in item:
            return None
        key, val = item.split("=", 1)
        if key not in ("ln", "r", "p") or key in params:
            return None
        if not (val.isascii() and val.isdigit()):
            return None
        params[key] = int(val)
    if set(params.keys()) != {"ln", "r", "p"}:
        return None

    ln, r, p = params["ln"], params["r"], params["p"]
    try:
        _scrypt_maxmem(ln, r, p)
    except ValueError:
        return None

    salt = _b64_decode(salt_b64)
    dk = _b64_decode(dk_b64)
    if salt is None or dk is None:
        return None
    if not (MIN_SALT_LEN <= len(salt) <= MAX_SALT_LEN):
        return None
    if not (MIN_DKLEN <= len(dk) <= MAX_DKLEN):
        return None

    return ParsedPhc(ln=ln, r=r, p=p, salt=salt, dk=dk)


def hash_password(
    secret: str,
    *,
    ln: int = DEFAULT_LN,
    r: int = DEFAULT_R,
    p: int = DEFAULT_P,
    salt_len: int = DEFAULT_SALT_LEN,
    dklen: int = DEFAULT_DKLEN,
) -> str:
    """Hash a secret into OWASP PHC `$scrypt$ln=...,r=...,p=...$<b64_salt>$<b64_dk>` format."""
    if not isinstance(secret, str):
        raise TypeError("secret must be a string")
    if not (MIN_SALT_LEN <= salt_len <= MAX_SALT_LEN):
        raise ValueError(f"salt_len={salt_len} out of bounds [{MIN_SALT_LEN}, {MAX_SALT_LEN}]")
    if not (MIN_DKLEN <= dklen <= MAX_DKLEN):
        raise ValueError(f"dklen={dklen} out of bounds [{MIN_DKLEN}, {MAX_DKLEN}]")
    maxmem = _scrypt_maxmem(ln, r, p)
    salt = secrets.token_bytes(salt_len)
    dk = hashlib.scrypt(
        secret.encode("utf-8"),
        salt=salt,
        n=1 << ln,
        r=r,
        p=p,
        maxmem=maxmem,
        dklen=dklen,
    )
    return f"$scrypt$ln={ln},r={r},p={p}${_b64_encode(salt)}${_b64_encode(dk)}"


def _verify_legacy(secret: str, stored: str) -> bool:
    """Verify legacy `<salt_hex> <digest_hex>` scrypt format (N=2^15, r=8, p=1)."""
    if " " not in stored:
        return False
    salt_hex, digest_hex = stored.split(" ", 1)
    if not salt_hex or not digest_hex or " " in digest_hex:
        return False
    try:
        salt_b = bytes.fromhex(salt_hex)
        expected_dk = bytes.fromhex(digest_hex)
    except ValueError:
        return False
    if not (MIN_SALT_LEN <= len(salt_b) <= MAX_SALT_LEN):
        return False
    if not (MIN_DKLEN <= len(expected_dk) <= MAX_DKLEN):
        return False
    got = hashlib.scrypt(
        secret.encode("utf-8"),
        salt=salt_b,
        n=LEGACY_N,
        r=LEGACY_R,
        p=LEGACY_P,
        maxmem=LEGACY_MAXMEM,
        dklen=len(expected_dk),
    )
    return hmac.compare_digest(got, expected_dk)


def verify_password(secret: str, stored: str) -> bool:
    """Verify a secret in constant time against either PHC `$scrypt$` or legacy `<salt> <digest>`."""
    if not isinstance(secret, str) or not isinstance(stored, str) or not stored:
        return False
    if stored.startswith("$scrypt$"):
        parsed = parse_phc(stored)
        if parsed is None:
            return False
        try:
            maxmem = _scrypt_maxmem(parsed.ln, parsed.r, parsed.p)
            got = hashlib.scrypt(
                secret.encode("utf-8"),
                salt=parsed.salt,
                n=1 << parsed.ln,
                r=parsed.r,
                p=parsed.p,
                maxmem=maxmem,
                dklen=len(parsed.dk),
            )
        except ValueError:
            return False
        return hmac.compare_digest(got, parsed.dk)
    return _verify_legacy(secret, stored)


def needs_rehash(
    stored: str,
    *,
    ln: int = DEFAULT_LN,
    r: int = DEFAULT_R,
    p: int = DEFAULT_P,
    dklen: int = DEFAULT_DKLEN,
) -> bool:
    """Return True if `stored` is legacy, malformed, or below the target scrypt parameters."""
    parsed = parse_phc(stored)
    if parsed is None:
        return True
    if parsed.ln < ln or parsed.r < r or parsed.p < p:
        return True
    if len(parsed.dk) < dklen or len(parsed.salt) < DEFAULT_SALT_LEN:
        return True
    return False


def verify_and_check_rehash(
    secret: str,
    stored: str,
    *,
    ln: int = DEFAULT_LN,
    r: int = DEFAULT_R,
    p: int = DEFAULT_P,
    dklen: int = DEFAULT_DKLEN,
) -> tuple[bool, bool]:
    """Verify `secret` against `stored` and return `(verified, should_rehash)`."""
    ok = verify_password(secret, stored)
    if not ok:
        return False, False
    return True, needs_rehash(stored, ln=ln, r=r, p=p, dklen=dklen)


def dummy_verify(secret: str = "") -> None:
    """Spend one standard scrypt verification for timing/enumeration resistance."""
    global _DUMMY_HASH
    with _DUMMY_LOCK:
        if _DUMMY_HASH is None:
            _DUMMY_HASH = hash_password("dummy-constant-time-secret-0000")
        target = _DUMMY_HASH
    verify_password(secret if isinstance(secret, str) else "", target)
