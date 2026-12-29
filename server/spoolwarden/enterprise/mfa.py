"""RFC 6238 TOTP multi-factor authentication and salted recovery codes.

All credential persistence lives in PostgreSQL (`identity.credential*`, `identity.recovery_code`,
`identity.enrol_code`), verified solely by the root helper (`root_mfa` / `repos.credentials`).
Legacy unsalted recovery code hashes are refused.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import struct
import time
from typing import Any
from urllib.parse import quote

from .. import qr

log = logging.getLogger("spoolwarden.enterprise.mfa")

_PERIOD = 30
_DIGITS = 6
_SKEW_WINDOWS = (-1, 0, 1)
_RECOVERY_CLEAN_RE = re.compile(r"[\s-]+")

# A first enrolment needs a single-use code an administrator issued (Hub setup page or the root command line), so a
# password alone cannot bind an attacker's authenticator. The code lives this long; only its hash is stored in PG.
FIRST_ENROL_NEEDS_CODE = True
ENROL_CODE_TTL_S = 15 * 60


def _decode_b32(secret_b32: str) -> bytes:
    cleaned = re.sub(r"\s+", "", str(secret_b32 or "")).upper()
    if not cleaned:
        raise ValueError("Empty TOTP secret")
    padded = cleaned + ("=" * ((8 - len(cleaned) % 8) % 8))
    return base64.b32decode(padded.encode("ascii"), casefold=True)


def _hotp(key: bytes, counter: int) -> str:
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{code_int % (10 ** _DIGITS):0{_DIGITS}d}"


def generate_totp_secret() -> str:
    """Generate a random 160-bit base32-encoded TOTP secret without padding."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def totp_code(secret_b32: str, for_time: float | None = None) -> str:
    """Compute the 6-digit RFC 6238 TOTP code for `secret_b32` at `for_time`."""
    key = _decode_b32(secret_b32)
    ts = time.time() if for_time is None else float(for_time)
    step = int(ts // _PERIOD)
    return _hotp(key, step)


def verify_totp(
    secret_b32: str,
    code: str,
    *,
    last_step: int = 0,
    now: float | None = None,
) -> tuple[bool, int]:
    """Verify a 6-digit TOTP `code` with +/-1 step skew and replay protection.

    Returns `(True, matched_step)` on success or `(False, 0)` on failure.
    """
    cleaned = str(code or "").strip()
    if len(cleaned) != _DIGITS or not (cleaned.isascii() and cleaned.isdigit()):
        return False, 0
    try:
        key = _decode_b32(secret_b32)
    except (ValueError, UnicodeEncodeError):
        return False, 0

    ts = time.time() if now is None else float(now)
    current_step = int(ts // _PERIOD)
    for delta in _SKEW_WINDOWS:
        step = current_step + delta
        if step < 0:
            continue
        expected = _hotp(key, step)
        if hmac.compare_digest(expected, cleaned):
            if step <= last_step:
                return False, 0
            return True, step
    return False, 0


def _hub_issuer() -> str:
    """`Spoolwarden (<the Hub's name>)`: the entries of two Hubs in one authenticator app must not look alike."""
    try:
        from .. import config
        name = " ".join(str(config.load().get("server_name") or "").replace(":", " ").split())
    except Exception:     # the name is a label only: a settings store that cannot be read does not stop an enrolment
        name = ""
    return f"Spoolwarden ({name})" if name else "Spoolwarden"


def provisioning_uri(secret_b32: str, username: str, issuer: str | None = None) -> str:
    """Build an `otpauth://totp/...` provisioning URI for authenticator apps."""
    issuer = _hub_issuer() if issuer is None else issuer
    secret = re.sub(r"\s+", "", str(secret_b32 or "")).upper().rstrip("=")
    label = f"{quote(issuer, safe='')}:{quote(username, safe='')}"
    issuer_q = quote(issuer, safe="")
    return f"otpauth://totp/{label}?secret={secret}&issuer={issuer_q}&algorithm=SHA1&digits={_DIGITS}&period={_PERIOD}"


def qr_svg(uri: str) -> str:
    """`uri` as an SVG QR code. The page loads it as an image file, so it must carry the SVG namespace."""
    return qr.svg(uri) or ""


def _normalize_recovery_code(code: str) -> str:
    return _RECOVERY_CLEAN_RE.sub("", str(code or "")).upper()


def _hash_recovery_code(code: str, *, salt_hex: str | None = None) -> str:
    norm = _normalize_recovery_code(code)
    salt = salt_hex if salt_hex is not None else secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}:{norm}".encode("utf-8")).hexdigest()
    return f"$s1${salt}${digest}"


def generate_recovery_codes(count: int = 10) -> tuple[list[str], list[str]]:
    """Generate `count` single-use recovery codes and their salted `$s1$` SHA-256 hashes."""
    plain: list[str] = []
    hashes: list[str] = []
    for _ in range(max(0, int(count))):
        raw = secrets.token_hex(8).upper()
        code = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:]}"
        plain.append(code)
        hashes.append(_hash_recovery_code(code))
    return plain, hashes


def verify_recovery_code_hash(code: str, stored_hash: str) -> bool:
    """Verify `code` against a single salted `$s1$<salt>$<digest>` recovery hash in constant time.
    Legacy unsalted hashes are refused."""
    norm = _normalize_recovery_code(code)
    s = str(stored_hash or "")
    if not norm or not s.startswith("$s1$"):
        return False
    parts = s.split("$")
    if len(parts) != 4 or not parts[2] or not parts[3]:
        return False
    candidate = _hash_recovery_code(norm, salt_hex=parts[2])
    return hmac.compare_digest(s, candidate)


def verify_and_consume_recovery_code(code: str, stored_hashes: list[str]) -> tuple[bool, list[str]]:
    """Verify a recovery code against salted `$s1$` hashes in constant time and return `(matched, remaining_hashes)`.
    Legacy unsalted hashes are refused."""
    norm = _normalize_recovery_code(code)
    if not norm or not stored_hashes:
        return False, list(stored_hashes)
    matched_idx = -1
    for idx, stored in enumerate(stored_hashes):
        if verify_recovery_code_hash(norm, str(stored or "")) and matched_idx == -1:
            matched_idx = idx
    if matched_idx == -1:
        return False, list(stored_hashes)
    remaining = [h for i, h in enumerate(stored_hashes) if i != matched_idx]
    return True, remaining


def begin_enrollment(user_id: str, username: str) -> dict[str, Any]:
    """Generate a new TOTP secret, provisioning URI, QR SVG, and recovery codes for enrollment."""
    _ = user_id
    secret = generate_totp_secret()
    uri = provisioning_uri(secret, username)
    svg = qr_svg(uri)
    recovery_codes, _ = generate_recovery_codes()
    return {
        "secret": secret,
        "uri": uri,
        "qr_svg": svg,
        "recovery_codes": recovery_codes,
    }


def issue_enrol_code(user_id: str, *, issued_by: str = "helper", tx: Any = None) -> tuple[str, float]:
    """Issue (or replace) the single-use enrolment code of a local account in PostgreSQL (`identity.enrol_code`)."""
    from . import root_mfa, users

    u = users.get_user(user_id, tx=tx)
    if u is None:
        raise users.UserError(f"User {user_id!r} not found")
    if (u.get("source") or "local") != "local":
        raise users.UserError("MFA of an SSO account is handled by its identity provider")
    return root_mfa.issue_enrol_code(user_id, issued_by=issued_by, tx=tx)


def consume_enrol_code(user_id: str, code: str, *, tx: Any = None) -> bool:
    """Check and spend `user_id`'s enrolment code from PostgreSQL (`identity.enrol_code`)."""
    from . import root_mfa

    return root_mfa.consume_enrol_code(user_id, code, tx=tx)


def verify_user_mfa(user_id: str, code: str, *, tx: Any = None) -> bool:
    """Verify a TOTP or recovery code for `user_id` against PostgreSQL credentials (root helper)."""
    from . import root_mfa

    return root_mfa.verify(user_id, code, tx=tx)


def disable_user_mfa(user_id: str, *, tx: Any = None) -> None:
    """Clear all active/pending second factors for `user_id` in PostgreSQL."""
    from . import root_mfa

    root_mfa.clear(user_id, tx=tx)


def reset_user_mfa_state(user_id: str, *, tx: Any = None) -> None:
    """Clear all second-factor credentials for `user_id` in PostgreSQL."""
    from . import root_mfa

    root_mfa.clear(user_id, tx=tx)
