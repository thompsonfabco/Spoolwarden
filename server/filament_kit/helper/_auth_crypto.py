"""PHC password hashing, TOTP seed sealing, recovery codes, and helper failure-gate helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from filament_kit import config

from .protocol import Refused
from .tx import _SECURITY_LOG, _helper_event, _helper_write_tx, _repos, _store

_HELPER_FAIL_WINDOW_S = 3600
_HELPER_FREE_FAILS = 10
_HELPER_DELAY_CAP_S = 900
_NO_ROOT_FACTOR = ("the Hub holds no second factor for this account: enrol the authenticator again to reach root "
                   "operations")


def _root_store_broken(e: Exception) -> None:
    """Root's MFA key cannot be read or decryption failed: audit event and journal line, fail closed (F-066)."""
    _helper_event(
        "check.failed",
        {"type": "hub", "id": "root_mfa"},
        {"text": f"the root helper's second-factor key cannot be used ({str(e)[:160]}); at the Hub: "
                 "sudo spoolwarden enterprise reset-mfa for the accounts concerned"},
        {"type": "page"},
    )


def _hash_password_phc(password: str) -> str:
    try:
        from filament_kit.enterprise.auth import password_hash
        return password_hash.hash_password(password)
    except ImportError:
        salt = secrets.token_bytes(16)
        ln, r, p = 17, 8, 1
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=1 << ln, r=r, p=p, maxmem=2 ** 28, dklen=32)
        s_b64 = base64.b64encode(salt).decode("ascii").rstrip("=")
        h_b64 = base64.b64encode(dk).decode("ascii").rstrip("=")
        return f"$scrypt$ln={ln},r={r},p={p}${s_b64}${h_b64}"


def _verify_password_phc(password: str, phc: str) -> tuple[bool, bool]:
    try:
        from filament_kit.enterprise.auth import password_hash
        res = password_hash.verify_password(password, phc)
        if isinstance(res, tuple):
            return bool(res[0]), bool(res[1])
        needs = password_hash.needs_rehash(phc) if hasattr(password_hash, "needs_rehash") else False
        return bool(res), bool(needs)
    except ImportError:
        if not isinstance(phc, str) or not phc.startswith("$scrypt$"):
            return False, False
        parts = phc.split("$")
        if len(parts) != 5:
            return False, False
        try:
            params = dict(kv.split("=", 1) for kv in parts[2].split(","))
            ln, r, p = int(params["ln"]), int(params["r"]), int(params["p"])
            salt = base64.b64decode(parts[3] + "=" * ((4 - len(parts[3]) % 4) % 4), validate=True)
            expected = base64.b64decode(parts[4] + "=" * ((4 - len(parts[4]) % 4) % 4), validate=True)
        except (ValueError, KeyError):
            return False, False
        if not (10 <= ln <= 20 and 1 <= r <= 32 and 1 <= p <= 16):
            return False, False
        if not (8 <= len(salt) <= 64 and 16 <= len(expected) <= 128):
            return False, False
        needed = 128 * r * ((1 << ln) + p + 2)
        if needed > 256 * 1024 * 1024:
            return False, False
        try:
            dk = hashlib.scrypt(
                password.encode("utf-8"), salt=salt, n=1 << ln, r=r, p=p,
                maxmem=min(260 * 1024 * 1024, needed + 4 * 1024 * 1024),
                dklen=len(expected),
            )
        except ValueError:
            return False, False
        ok = hmac.compare_digest(dk, expected)
        return ok, (ok and (ln < 17 or r < 8 or p < 1))


def _dummy_verify_password(password: str) -> None:
    try:
        from filament_kit.enterprise.auth import password_hash
        password_hash.dummy_verify(password)
        return
    except ImportError:
        pass
    from filament_kit.enterprise import users
    users.dummy_verify(password)


def _validate_new_password(password: str, pol: dict, *, history_phcs: list[str] | None = None) -> None:
    from filament_kit.enterprise import users
    pw_cfg = pol.get("password") or {}
    min_len = int(pw_cfg.get("min_length", 12))
    if len(password) < min_len:
        raise Refused(400, f"Password must be at least {min_len} characters", field="password")
    if pw_cfg.get("check_common", True) and password.strip().lower() in getattr(users, "_COMMON_PASSWORDS", ()):
        raise Refused(400, "Password is too common", field="password")
    for old_phc in history_phcs or ():
        ok, _ = _verify_password_phc(password, old_phc)
        if ok:
            raise Refused(400, "Password was used recently; choose a different password", field="password")


def _mfa_key(create: bool) -> bytes:
    """Load (or create when `create=True`) the root-only 32-byte MFA key."""
    try:
        from filament_kit.enterprise import root_mfa
        if hasattr(root_mfa, "_key"):
            return root_mfa._key(create=create)
    except Exception as exc:
        raise ValueError(str(exc)) from exc
    key_dir = config.paths().etc / "root-mfa"
    key_path = key_dir / "mfa.key"
    if key_path.exists():
        raw = base64.b64decode(key_path.read_bytes().strip(), validate=True)
        if len(raw) != 32:
            raise ValueError("the MFA key is damaged")
        return raw
    if not create:
        raise ValueError("there is no MFA key")
    key_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    key_path.write_bytes(base64.b64encode(key) + b"\n")
    if os.name != "nt":
        os.chmod(key_path, 0o600)
    return key


def _seal_totp_seed(user_id: str, secret: str, credential_id: str = "") -> str:
    from filament_kit.enterprise import root_mfa
    try:
        if credential_id:
            return root_mfa.encrypt_seed(user_id, secret, credential_id=credential_id)
        return root_mfa.encrypt_seed(user_id, secret)
    except root_mfa.RootMfaError as exc:
        raise ValueError(str(exc)) from exc


def _open_totp_seed(user_id: str, seed_enc: str, credential_id: str = "") -> str:
    from filament_kit.enterprise import root_mfa
    try:
        if credential_id:
            return root_mfa.decrypt_seed(user_id, seed_enc, credential_id=credential_id)
        return root_mfa.decrypt_seed(user_id, seed_enc)
    except root_mfa.RootMfaError as exc:
        raise ValueError(str(exc)) from exc


def _derive_recovery_codes(user_id: str, credential_id: str, count: int = 10) -> list[str]:
    """Derive deterministic XXXX-XXXX-XXXX-XXXX recovery codes via HMAC-SHA256(root_mfa_key,
    'sw:recovery:{user_id}:{credential_id}:{idx}')[:8] so pending enrolment display and
    confirmation hashing agree without storing plaintext recovery codes in PostgreSQL."""
    key = _mfa_key(create=True)
    codes: list[str] = []
    for idx in range(count):
        digest = hmac.new(key, f"sw:recovery:{user_id}:{credential_id}:{idx}".encode("utf-8"), hashlib.sha256).digest()
        raw = digest[:8].hex().upper()
        codes.append(f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:]}")
    return codes


def _verify_recovery_hash(code: str, stored: str) -> bool:
    from filament_kit.enterprise import mfa
    norm = mfa._normalize_recovery_code(code)
    if not norm or not isinstance(stored, str) or not stored.startswith("$s1$"):
        return False
    parts = stored.split("$")
    if len(parts) != 4 or not parts[2] or not parts[3]:
        return False
    return hmac.compare_digest(stored, mfa._hash_recovery_code(norm, salt_hex=parts[2]))


def _verify_enrol_code_hash(code: str, stored: str) -> bool:
    from filament_kit.enterprise import mfa
    if not isinstance(code, str) or not code.strip() or not isinstance(stored, str) or not stored:
        return False
    if stored.startswith("$s1$"):
        return _verify_recovery_hash(code, stored)
    norm = mfa._normalize_recovery_code(code)
    return hmac.compare_digest(stored, hashlib.sha256(norm.encode("utf-8")).hexdigest())


def _get_pending_totp(tx, user_id: str, *, credential_id: str | None = None) -> tuple[str, str] | None:
    return _repos().credentials.get_pending_totp(tx, user_id, credential_id=credential_id)


def _backoff_wait_s(recent: int) -> int:
    over = max(0, int(recent) - _HELPER_FREE_FAILS)
    return min(_HELPER_DELAY_CAP_S, max(1, 2 ** min(over, 10)))


def _session_check_limit(pol: dict | None) -> int:
    try:
        lock_max = int(((pol or {}).get("password") or {}).get("lock_max") or 0)
    except (TypeError, ValueError):
        lock_max = 0
    return min(_HELPER_FREE_FAILS, lock_max) if lock_max > 0 else _HELPER_FREE_FAILS


def _reserve_helper_attempt(user_id: str, limit: int = _HELPER_FREE_FAILS) -> int:
    return _reserve_helper_attempt_counted(user_id, limit)[0]


def _reserve_helper_attempt_counted(user_id: str, limit: int = _HELPER_FREE_FAILS) -> tuple[int, int]:
    with _store().write.helper() as tx:
        attempt_id, recent = _repos().credentials.helper_attempt_reserve(
            tx, user_id, _HELPER_FAIL_WINDOW_S, max(1, min(int(limit), _HELPER_FREE_FAILS)), _HELPER_DELAY_CAP_S,
        )
    if attempt_id is None:
        wait_s = _backoff_wait_s(recent)
        _SECURITY_LOG.warning("setup helper: try for account %s refused by failure gate (wait=%ds)", user_id, wait_s)
        raise Refused(429, "account is temporarily locked due to failed attempts",
                      code="rate_limited", verified=False, wait_s=wait_s)
    return attempt_id, int(recent)


def _refund_helper_attempt(tx, attempt_id: int | None) -> None:
    if attempt_id is not None:
        _repos().credentials.helper_attempt_refund(tx, attempt_id)


def _refund_helper_attempt_now(attempt_id: int | None) -> None:
    if attempt_id is not None:
        with _helper_write_tx() as tx:
            _refund_helper_attempt(tx, attempt_id)
