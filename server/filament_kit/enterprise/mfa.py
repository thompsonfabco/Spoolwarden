"""RFC 6238 TOTP multi-factor authentication and recovery codes."""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import struct
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import config, demo
from .._vendor import segno
from . import secrets_store, users
from .policy import _locked_file, _read_nofollow, _write_atomic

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


def _hash_recovery_code(code: str, *, salt_hex: str | None = None) -> str:
    norm = _normalize_recovery_code(code)
    salt = salt_hex if salt_hex is not None else secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}:{norm}".encode("utf-8")).hexdigest()
    return f"$s1${salt}${digest}"


def generate_recovery_codes(count: int = 10) -> tuple[list[str], list[str]]:
    """Generate `count` single-use recovery codes and their salted SHA-256 hashes."""
    plain: list[str] = []
    hashes: list[str] = []
    for _ in range(max(0, int(count))):
        raw = secrets.token_hex(8).upper()
        code = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:]}"
        plain.append(code)
        hashes.append(_hash_recovery_code(code))
    return plain, hashes


def verify_and_consume_recovery_code(code: str, stored_hashes: list[str]) -> tuple[bool, list[str]]:
    """Verify a recovery code in constant time and return `(matched, remaining_hashes)`."""
    norm = _normalize_recovery_code(code)
    if not norm or not stored_hashes:
        return False, list(stored_hashes)
    plain_candidate = hashlib.sha256(norm.encode("utf-8")).hexdigest()
    matched_idx = -1
    for idx, stored in enumerate(stored_hashes):
        s = str(stored or "")
        if not s:
            continue
        if s.startswith("$s1$"):
            parts = s.split("$")
            if len(parts) != 4 or not parts[2] or not parts[3]:
                continue
            candidate = _hash_recovery_code(norm, salt_hex=parts[2])
        else:
            candidate = plain_candidate
        if hmac.compare_digest(s, candidate) and matched_idx == -1:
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


def _mfa_state_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "mfa_state.xml", "enterprise/mfa_state.xml")


def _parse_mfa_state_xml(raw: bytes) -> dict[str, dict]:
    return users._parse_mfa_state_xml(raw)


def _render_mfa_state_xml(state: dict[str, dict]) -> bytes:
    return users._render_mfa_state_xml(state)


def reset_user_mfa_state(user_id: str) -> None:
    """Reset `user_id`'s MFA state to "not enrolled" in `state/enterprise/mfa_state.xml`.

    The entry is kept as an explicit not-enrolled record rather than removed, because an account whose record carries
    the MFA marker but whose store entry is missing is refused (that is how a lost store fails closed)."""
    state_path = _mfa_state_path()
    with _locked_file(state_path):
        state = users.load_mfa_state_locked(state_path)
        state[user_id] = {"mfa_enabled": False, "mfa_secret_enc": "", "mfa_recovery_hashes": "", "mfa_last_step": 0}
        _write_atomic(state_path, _render_mfa_state_xml(state), 0o640)


# The kit store's mark of a factor only the root helper holds (E11 b): no seed here, every check is the helper's op
# enterprise_auth_mfa (its own lockout and replay refusal).
ROOT_SEED = "root:v1"
# How the kit reaches the root helper: None = its socket (tests set a callable that takes the request dict).
ROOT_HELPER = None


def ask_root_helper(req: dict) -> dict | None:
    """One request to the root helper; None when there is no helper here (a dev PC, tests without one)."""
    if ROOT_HELPER is not None:
        return ROOT_HELPER(dict(req))
    import os
    sock = os.environ.get("FK_SETUP_SOCKET", "/run/filament-kit-setup/setup.sock")
    if not os.path.exists(sock):
        return None
    from ..setup_page import HelperClient
    try:
        return HelperClient(sock)(dict(req))
    except OSError:
        return None


def _root_verify(user_id: str, code: str) -> bool:
    reply = ask_root_helper({"op": "enterprise_auth_mfa", "user_id": user_id, "mfa_code": str(code or "")})
    return bool(reply and reply.get("ok"))


def verify_user_mfa(user_id: str, code: str) -> bool:
    """Verify a TOTP or recovery code for `user_id`, updating replay/recovery state in `mfa_state.xml`. A factor the
    root helper holds (ROOT_SEED) is checked by the helper alone."""
    u = users.get_user_internal(user_id)
    if u is None or u.get("active") is not True:
        return False
    if not u.get("mfa_enabled") or not u.get("mfa_secret_enc"):
        return False
    if u.get("mfa_secret_enc") == ROOT_SEED:
        return _root_verify(user_id, code)

    try:
        secret_b32 = secrets_store.decrypt_secret(f"mfa:{user_id}", u["mfa_secret_enc"])
    except secrets_store.SecretsError as exc:
        log.warning("Failed to decrypt MFA secret for user %s: %s", user_id, exc)
        return False

    state_path = _mfa_state_path()
    with _locked_file(state_path):
        try:
            state = users.load_mfa_state_locked(state_path)
        except users.MfaStateError as exc:
            log.warning("MFA state unreadable, code for user %s refused: %s", user_id, exc)
            return False
        entry = state.get(user_id)
        if entry is None:
            last_step = int(u.get("mfa_last_step", 0) or 0)
            raw_hashes = u.get("mfa_recovery_hashes", "")
        else:
            last_step = int(entry.get("mfa_last_step", 0) or 0)
            raw_hashes = entry.get("mfa_recovery_hashes", "")
        stored_hashes = (
            [h for h in raw_hashes.split(",") if h]
            if isinstance(raw_hashes, str)
            else list(raw_hashes or [])
        )

        ok, step = verify_totp(secret_b32, code, last_step=last_step)
        if ok:
            updated = dict(entry or {})
            updated["mfa_last_step"] = step
            updated["mfa_recovery_hashes"] = ",".join(stored_hashes)
            state[user_id] = updated
            _write_atomic(state_path, _render_mfa_state_xml(state), 0o640)
            return True

        rec_ok, remaining = verify_and_consume_recovery_code(code, stored_hashes)
        if rec_ok:
            updated = dict(entry or {})
            updated["mfa_last_step"] = last_step
            updated["mfa_recovery_hashes"] = ",".join(remaining)
            state[user_id] = updated
            _write_atomic(state_path, _render_mfa_state_xml(state), 0o640)
            return True

        return False


def disable_user_mfa(user_id: str) -> None:
    """Disable MFA and clear stored MFA secret and recovery hashes for `user_id`."""
    users.set_user_mfa(user_id, False, "", "", last_step=0)
    reset_user_mfa_state(user_id)


_MFA_ENROLL_LOCK = threading.RLock()
_MFA_ENROLL_PENDING: dict[str, tuple[str, list[str], float]] = {}
_MFA_ENROLL_FAILS: dict[str, int] = {}
_MFA_CHALLENGE_LOCK = threading.RLock()
_MFA_CHALLENGE_FAILS: dict[str, int] = {}


def store_enroll_pending(
    user_id: str,
    secret: str,
    recovery_hashes: list[str],
    *,
    ttl_s: float = 600.0,
) -> None:
    """Store pending MFA enrollment secret and recovery hashes for `user_id`."""
    now = time.time()
    with _MFA_ENROLL_LOCK:
        expired = [k for k, v in _MFA_ENROLL_PENDING.items() if v[2] <= now]
        for k in expired:
            del _MFA_ENROLL_PENDING[k]
            _MFA_ENROLL_FAILS.pop(k, None)
        _MFA_ENROLL_PENDING[user_id] = (secret, list(recovery_hashes), now + ttl_s)
        _MFA_ENROLL_FAILS.pop(user_id, None)


def get_enroll_pending(user_id: str) -> tuple[str, list[str]] | None:
    """Return `(secret, recovery_hashes)` for `user_id` if pending and not expired, else `None`."""
    now = time.time()
    with _MFA_ENROLL_LOCK:
        entry = _MFA_ENROLL_PENDING.get(user_id)
        if entry is None:
            return None
        secret, recovery_hashes, expires_at = entry
        if expires_at <= now:
            _MFA_ENROLL_PENDING.pop(user_id, None)
            _MFA_ENROLL_FAILS.pop(user_id, None)
            return None
        return secret, list(recovery_hashes)


def pop_enroll_pending(user_id: str) -> tuple[str, list[str]] | None:
    """Pop and return `(secret, recovery_hashes)` for `user_id` if pending and not expired, else `None`."""
    now = time.time()
    with _MFA_ENROLL_LOCK:
        entry = _MFA_ENROLL_PENDING.pop(user_id, None)
        _MFA_ENROLL_FAILS.pop(user_id, None)
        if entry is None:
            return None
        secret, recovery_hashes, expires_at = entry
        if expires_at <= now:
            return None
        return secret, list(recovery_hashes)


def record_enroll_failure(user_id: str, *, max_attempts: int = 5) -> bool:
    """Record a failed MFA enrollment confirmation for `user_id`; invalidate pending enrollment at `>= max_attempts`."""
    with _MFA_ENROLL_LOCK:
        fails = _MFA_ENROLL_FAILS.get(user_id, 0) + 1
        if fails >= max_attempts:
            _MFA_ENROLL_PENDING.pop(user_id, None)
            _MFA_ENROLL_FAILS.pop(user_id, None)
            return True
        _MFA_ENROLL_FAILS[user_id] = fails
        return False


def clear_enroll_failures(user_id: str) -> None:
    """Clear recorded MFA enrollment failure count for `user_id`."""
    with _MFA_ENROLL_LOCK:
        _MFA_ENROLL_FAILS.pop(user_id, None)


def record_challenge_failure(token: str, max_fails: int = 5) -> bool:
    """Record a failed MFA challenge attempt for `token`; return True if `>= max_fails` reached."""
    with _MFA_CHALLENGE_LOCK:
        fails = _MFA_CHALLENGE_FAILS.get(token, 0) + 1
        if fails >= max_fails:
            _MFA_CHALLENGE_FAILS.pop(token, None)
            return True
        _MFA_CHALLENGE_FAILS[token] = fails
        return False


def clear_challenge_failures(token: str) -> None:
    """Clear recorded MFA challenge failure count for `token`."""
    with _MFA_CHALLENGE_LOCK:
        _MFA_CHALLENGE_FAILS.pop(token, None)


# A first enrolment needs a single-use code an administrator issued (Hub setup page or the root command line), so a
# password alone cannot bind an attacker's authenticator. The code lives this long; only its hash is stored.
FIRST_ENROL_NEEDS_CODE = True
ENROL_CODE_TTL_S = 15 * 60


def _enrol_codes_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "mfa_enrol_codes.xml", "enterprise/mfa_enrol_codes.xml")


def _hash_enrol_code(code: str) -> str:
    return hashlib.sha256(f"enrol:{_normalize_recovery_code(code)}".encode("utf-8")).hexdigest()


def _parse_enrol_codes_xml(raw: bytes) -> dict[str, tuple[str, float]]:
    """`{user_id: (code_hash, expires_at)}`; an unreadable file holds no valid code (every code is refused)."""
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError, ValueError):
        return {}
    if root.tag != "enterprise-mfa-enrol-codes":
        return {}
    out: dict[str, tuple[str, float]] = {}
    for el in root.findall("code"):
        uid = (el.attrib.get("user_id") or "").strip()
        digest = (el.attrib.get("hash") or "").strip()
        try:
            expires_at = float(el.attrib.get("expires_at", "0") or "0")
        except ValueError:
            continue
        if uid and digest:
            out[uid] = (digest, expires_at)
    return out


def _render_enrol_codes_xml(codes: dict[str, tuple[str, float]]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-mfa-enrol-codes version="1">']
    for uid, (digest, expires_at) in sorted(codes.items()):
        lines.append(
            f"  <code user_id={quoteattr(users._strip_ctrl(uid))} hash={quoteattr(users._strip_ctrl(digest))} "
            f"expires_at={quoteattr(repr(float(expires_at)))} />"
        )
    lines.append("</enterprise-mfa-enrol-codes>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def issue_enrol_code(user_id: str) -> tuple[str, float]:
    """Issue (or replace) the single-use enrolment code of a local account; returns `(code, expires_at)`."""
    u = users.get_user(user_id)
    if u is None:
        raise users.UserError(f"User {user_id!r} not found")
    if (u.get("source") or "local") != "local":
        raise users.UserError("MFA of an SSO account is handled by its identity provider")
    raw = secrets.token_hex(8).upper()
    code = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:]}"
    now = time.time()
    expires_at = now + ENROL_CODE_TTL_S
    path = _enrol_codes_path()
    with _locked_file(path):
        codes = {k: v for k, v in _parse_enrol_codes_xml(_read_nofollow(path)).items() if v[1] > now}
        codes[user_id] = (_hash_enrol_code(code), expires_at)
        _write_atomic(path, _render_enrol_codes_xml(codes), 0o640)
    return code, expires_at


def consume_enrol_code(user_id: str, code: str) -> bool:
    """Check and spend `user_id`'s enrolment code; False when it is wrong, expired or none was issued."""
    if not isinstance(code, str) or not _normalize_recovery_code(code):
        return False
    now = time.time()
    path = _enrol_codes_path()
    with _locked_file(path):
        codes = _parse_enrol_codes_xml(_read_nofollow(path))
        entry = codes.get(user_id)
        if entry is None or entry[1] <= now:
            return False
        if not hmac.compare_digest(entry[0], _hash_enrol_code(code)):
            return False
        del codes[user_id]
        codes = {k: v for k, v in codes.items() if v[1] > now}
        _write_atomic(path, _render_enrol_codes_xml(codes), 0o640)
    return True


def drop_enrol_code(user_id: str) -> None:
    """Forget any enrolment code of `user_id` (the account was deleted)."""
    path = _enrol_codes_path()
    with _locked_file(path):
        codes = _parse_enrol_codes_xml(_read_nofollow(path))
        if codes.pop(user_id, None) is not None:
            _write_atomic(path, _render_enrol_codes_xml(codes), 0o640)
