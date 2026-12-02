"""OWASP PHC scrypt password hashing, validation, history, and verification."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import math
import re
import secrets
import threading
from typing import Any

from ..policy import load_policy
from . import roles_binding as _roles_binding
from .roles_binding import UserError, _now_utc, revoke_device_markers

# OWASP Password Storage minimum: scrypt N=2^17 (ln=17), r=8, p=1; maxmem=256 MiB covers 128*N*r = 128 MiB.
SCRYPT = {"n": 2 ** 17, "r": 8, "p": 1, "maxmem": 2 ** 28}
_PHC_RE = re.compile(
    r"^\$scrypt\$ln=([0-9]{2}),r=([0-9]{1,2}),p=([0-9]{1,2})\$([A-Za-z0-9+/]{16,})\$([A-Za-z0-9+/]{40,})$"
)

_COMMON_PASSWORDS = frozenset(
    {
        "password1234",
        "password12345",
        "password123456",
        "admin1234567",
        "admin12345678",
        "administrator",
        "123456789012",
        "1234567890123",
        "qwertyuiopas",
        "qwerty123456",
        "letmein12345",
        "welcome12345",
        "changeme1234",
        "spoolwarden1",
        "filamentkit1",
        "password",
        "12345678",
        "1234567890",
        "qwerty12345",
        "password123!",
        "admin123456!",
        "changeme12345",
        "changeme123456",
        "welcome123456",
        "letmein123456",
        "000000000000",
        "111111111111",
        "abcdefghijkl",
        "iloveyou1234",
        "monkey123456",
        "dragon123456",
        "sunshine1234",
        "princess1234",
        "football1234",
        "baseball1234",
        "trustno12345",
        "superman1234",
        "batman123456",
        "master123456",
        "shadow123456",
        "ashley123456",
        "michael12345",
        "jennifer1234",
        "jordan123456",
        "harley123456",
        "ranger123456",
        "buster123456",
        "thomas123456",
        "robert123456",
        "daniel123456",
        "andrew123456",
        "joshua123456",
        "charlie12345",
        "pepper123456",
        "ginger123456",
        "summer123456",
        "winter123456",
        "spring123456",
        "autumn123456",
        "p@ssword1234",
        "passw0rd1234",
        "p@ssw0rd1234",
        "spoolwarden12",
        "filamentkit12",
        "3dprinter123",
        "printer12345",
        "klipper12345",
        "octoprint123",
        "mainsail1234",
        "fluidd123456",
    }
)

_DUMMY_HASH_LOCK = threading.Lock()
_DUMMY_HASH: str | None = None


def _b64_nopad(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").rstrip("=")


def _b64_decode_nopad(text: str) -> bytes:
    padded = text + ("=" * ((4 - len(text) % 4) % 4))
    return base64.b64decode(padded.encode("ascii"), validate=True)


def _hash_password(password: str) -> str:
    """Hash `password` in OWASP PHC format `$scrypt$ln=17,r=8,p=1$<salt>$<hash>` matching `0001_base.sql`."""
    n = int(SCRYPT["n"])
    r = int(SCRYPT["r"])
    p = int(SCRYPT["p"])
    ln = int(round(math.log2(n)))
    if (1 << ln) != n or not (10 <= ln <= 99):
        raise ValueError(f"Unsupported scrypt cost N={n}")
    maxmem = max(int(SCRYPT.get("maxmem", 2 ** 28)), 128 * n * r * 2)
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=maxmem, dklen=32)
    return f"$scrypt$ln={ln:02d},r={r},p={p}${_b64_nopad(salt)}${_b64_nopad(dk)}"


def _verify_password(password: str, stored: str) -> bool:
    """Verify `password` against a PHC `$scrypt$ln=..,r=..,p=..$<salt>$<hash>` string in constant time."""
    if not isinstance(password, str) or not isinstance(stored, str):
        return False
    m = _PHC_RE.match(stored)
    if not m:
        return False
    ln, r, p = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if ln < 10 or ln > 22 or r < 1 or r > 32 or p < 1 or p > 16:
        return False
    try:
        salt = _b64_decode_nopad(m.group(4))
        expected = _b64_decode_nopad(m.group(5))
    except ValueError:
        return False
    n = 1 << ln
    maxmem = max(2 ** 28, 128 * n * r * 2)
    got = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=maxmem, dklen=len(expected))
    return hmac.compare_digest(got, expected)


def needs_rehash(stored: str) -> bool:
    """Return True if a PHC hash uses weaker scrypt parameters than the current `SCRYPT` target."""
    m = _PHC_RE.match(str(stored or ""))
    if not m:
        return True
    target_ln = int(round(math.log2(int(SCRYPT["n"]))))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) != (
        target_ln,
        int(SCRYPT["r"]),
        int(SCRYPT["p"]),
    )


def _get_dummy_hash() -> str:
    global _DUMMY_HASH
    with _DUMMY_HASH_LOCK:
        if _DUMMY_HASH is None:
            _DUMMY_HASH = _hash_password("dummy-constant-time-password-0000")
        return _DUMMY_HASH


def dummy_verify(password: object) -> None:
    """Spend the time of one password verification, so an early refusal looks like a wrong password."""
    _verify_password(password if isinstance(password, str) else "", _get_dummy_hash())


def _validate_new_password(
    password: object,
    pw_cfg: dict,
    *,
    min_len_override: int | None = None,
    history_hashes: list[str] | tuple[str, ...] = (),
    username: str = "",
) -> None:
    min_len = int(min_len_override if min_len_override is not None else pw_cfg.get("min_length", 12))
    if not isinstance(password, str) or len(password) < min_len:
        raise UserError(f"Password must be at least {min_len} characters")
    if len(set(password)) <= 2:
        raise UserError("Password must contain more than 2 distinct characters")
    clean_username = str(username or "").strip().lower()
    if len(clean_username) >= 3 and clean_username in password.lower():
        raise UserError("Password must not contain the username")
    if bool(pw_cfg.get("check_common", True)) and password.strip().lower() in _COMMON_PASSWORDS:
        raise UserError("Password is too common; choose a stronger password")
    history_count = max(0, int(pw_cfg.get("history_count", 5)))
    if history_count > 0 and history_hashes:
        for old_hash in history_hashes[:history_count]:
            if old_hash and _verify_password(password, old_hash):
                raise UserError("Password was used recently; choose a different password")


def set_password(
    user_id: str,
    password: str,
    min_length: int | None = None,
    *,
    keep_session_id: str | None = None,
    tx: Any = None,
) -> None:
    """Set or replace a local user's password in PostgreSQL (PHC format), revoking other sessions and E22(a)
    device markers (F-067 P7)."""
    from .. import sessions, store
    from ..store.repos import credentials as creds_repo
    from ..store.repos import users as users_repo

    def _run(wtx: Any) -> None:
        pw_cfg = load_policy(tx=wtx).get("password", {})
        history_count = max(0, int(pw_cfg.get("history_count", 5)))
        target = users_repo.get_by_id(wtx, user_id)
        if target is None:
            raise UserError(f"User {user_id!r} not found")
        if target.source != "local":
            raise UserError("Cannot set a local password on a non-local account")
        # newest first, the active password included: the window of `history_count` counts the current one
        recent_hashes: list[str] = list(creds_repo.get_password_history(wtx, user_id, limit=max(history_count, 1)))
        _validate_new_password(
            password,
            pw_cfg,
            min_len_override=min_length,
            history_hashes=recent_hashes,
            username=target.username,
        )
        phc = _hash_password(password)
        creds_repo.set_password(wtx, user_id, phc, history_keep=history_count, clear_must_change=True)

    if tx is not None:
        _run(tx)
    else:
        _roles_binding._require_root("setting a password")
        with store.get("helper").write.helper() as wtx:
            _run(wtx)

    try:
        sessions.revoke_user_sessions(user_id, except_session_id=keep_session_id)
    except Exception:  # noqa: BLE001
        pass
    # P7 / F-067 (E22a): password change invalidates all remembered server-issued device markers.
    revoke_device_markers(user_id)


def verify_local_password(user_id: str, password: str, *, tx: Any = None) -> bool:
    """Verify `password` against `user_id`'s active PHC password credential in PostgreSQL."""
    if not user_id or not isinstance(password, str) or not password:
        return False
    from .. import store
    from ..store.repos import credentials as creds_repo
    from ..store.repos import users as users_repo

    def _run(rtx: Any) -> bool:
        target = users_repo.get_by_id(rtx, user_id)
        if target is None or not target.active or target.source != "local":
            return False
        row = creds_repo.get_password_phc(rtx, user_id)
        if row is None:
            return False
        return _verify_password(password, row[1])

    if tx is not None:
        return _run(tx)
    _roles_binding._require_root("checking a password")
    with store.get("helper").read.helper() as rtx:
        return _run(rtx)


def is_password_expired(user: dict, max_age_days: int) -> bool:
    """Return True if a local user's password age meets or exceeds `max_age_days`."""
    if max_age_days <= 0 or user.get("source", "local") != "local":
        return False
    stamp = str(user.get("password_changed_at") or user.get("created_at") or "").strip()
    if not stamp:
        return False
    try:
        changed_dt = dt.datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if changed_dt.tzinfo is None:
        changed_dt = changed_dt.replace(tzinfo=dt.timezone.utc)
    age_s = (_now_utc() - changed_dt).total_seconds()
    return age_s >= max_age_days * 86400
