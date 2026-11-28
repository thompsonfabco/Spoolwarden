"""RFC 6238 TOTP multi-factor authentication and recovery codes."""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import struct
import time
from urllib.parse import quote

from .._vendor import segno
from . import secrets_store, users

log = logging.getLogger("filament_kit.enterprise.mfa")

_PERIOD = 30
_DIGITS = 6
_SKEW_WINDOWS = (-1, 0, 1)
_RECOVERY_CLEAN_RE = re.compile(r"[\s-]+")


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
    if len(cleaned) != _DIGITS or not cleaned.isdigit():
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


def provisioning_uri(secret_b32: str, username: str, issuer: str = "Spoolwarden") -> str:
    """Build an `otpauth://totp/...` provisioning URI for authenticator apps."""
    secret = re.sub(r"\s+", "", str(secret_b32 or "")).upper().rstrip("=")
    label = f"{quote(issuer, safe='')}:{quote(username, safe='')}"
    issuer_q = quote(issuer, safe="")
    return f"otpauth://totp/{label}?secret={secret}&issuer={issuer_q}&algorithm=SHA1&digits={_DIGITS}&period={_PERIOD}"


def qr_svg(uri: str) -> str:
    """Render `uri` as an inline SVG QR code using vendored `segno`."""
    return segno.make(uri).svg_inline(scale=4)


def _normalize_recovery_code(code: str) -> str:
    return _RECOVERY_CLEAN_RE.sub("", str(code or "")).upper()


def _hash_recovery_code(code: str) -> str:
    norm = _normalize_recovery_code(code)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def generate_recovery_codes(count: int = 10) -> tuple[list[str], list[str]]:
    """Generate `count` single-use recovery codes and their SHA-256 hex hashes."""
    plain: list[str] = []
    hashes: list[str] = []
    for _ in range(max(0, int(count))):
        raw = secrets.token_hex(4).upper()
        code = f"{raw[:4]}-{raw[4:]}"
        plain.append(code)
        hashes.append(_hash_recovery_code(code))
    return plain, hashes


def verify_and_consume_recovery_code(code: str, stored_hashes: list[str]) -> tuple[bool, list[str]]:
    """Verify a recovery code in constant time and return `(matched, remaining_hashes)`."""
    norm = _normalize_recovery_code(code)
    if not norm or not stored_hashes:
        return False, list(stored_hashes)
    candidate_hash = hashlib.sha256(norm.encode("utf-8")).hexdigest()
    matched_idx = -1
    for idx, stored in enumerate(stored_hashes):
        if stored and hmac.compare_digest(str(stored), candidate_hash) and matched_idx == -1:
            matched_idx = idx
    if matched_idx == -1:
        return False, list(stored_hashes)
    remaining = [h for i, h in enumerate(stored_hashes) if i != matched_idx]
    return True, remaining


def begin_enrollment(user_id: str, username: str) -> dict:
    """Generate a new TOTP secret, QR SVG, and recovery codes for enrollment."""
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


def confirm_enrollment(
    user_id: str,
    secret_b32: str,
    code: str,
    recovery_hashes: list[str],
) -> bool:
    """Verify the initial TOTP code and persist encrypted MFA enrollment for `user_id`."""
    ok, step = verify_totp(secret_b32, code)
    if not ok:
        return False
    secret_enc = secrets_store.encrypt_secret(f"mfa:{user_id}", secret_b32)
    users.set_user_mfa(user_id, True, secret_enc, recovery_hashes, last_step=step)
    return True


def verify_user_mfa(user_id: str, code: str) -> bool:
    """Verify a TOTP or recovery code for `user_id`, updating replay/recovery state."""
    user = users.get_user_internal(user_id)
    if not user or not user.get("mfa_enabled") or not user.get("mfa_secret_enc"):
        return False

    secret_enc = user["mfa_secret_enc"]
    try:
        secret_b32 = secrets_store.decrypt_secret(f"mfa:{user_id}", secret_enc)
    except secrets_store.SecretsError as exc:
        log.warning("Failed to decrypt MFA secret for user %s: %s", user_id, exc)
        return False

    last_step = int(user.get("mfa_last_step", 0) or 0)
    raw_hashes = user.get("mfa_recovery_hashes", "")
    stored_hashes = [h for h in raw_hashes.split(",") if h] if isinstance(raw_hashes, str) else list(raw_hashes or [])

    ok, step = verify_totp(secret_b32, code, last_step=last_step)
    if ok:
        users.set_user_mfa(user_id, True, secret_enc, stored_hashes, last_step=step)
        return True

    rec_ok, remaining = verify_and_consume_recovery_code(code, stored_hashes)
    if rec_ok:
        users.set_user_mfa(user_id, True, secret_enc, remaining, last_step=last_step)
        return True

    return False


def disable_user_mfa(user_id: str) -> None:
    """Disable MFA and clear stored MFA secret and recovery hashes for `user_id`."""
    users.set_user_mfa(user_id, False, "", "", last_step=0)
