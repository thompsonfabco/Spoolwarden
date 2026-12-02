"""The root helper's own second factors (F-066): the helper is the only verifier of the
factors it relies on, with a root-only encryption key the kit server cannot read.

- A root-only MFA key, `/etc/filament-kit/root-mfa/mfa.key` (root:root 600, folder 700): NOT the enterprise master
  key, which the kit unit reads (I13). It never goes to the kit unit and never into a backup; after a restore to
  another host root's seeds cannot be read, and those accounts enrol again (fail closed).
- All TOTP seeds, recovery hashes, enrolment codes, and helper attempt reservations live in PostgreSQL
  (`identity.credential*`, `identity.recovery_code`, `identity.enrol_code`, `identity.helper_attempt`) via
  `enterprise.store.repos.credentials` under `sw_helper_r` / `sw_helper_w`.
"""
from __future__ import annotations

import base64
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import config, pairing, perms as perm_table, safe_fs

# The helper's failure gate (I15): the one place these choices live.
FREE_FAILS = 10                 # wrong passwords or codes per account before the helper slows it down
DELAY_CAP_S = 900.0             # longest wait between two tries of one account
FAIL_WINDOW_S = 3600.0          # failures older than this are forgotten
ENROL_PENDING_TTL_S = 600.0     # a begun enrolment must be confirmed within this
ENROL_CODE_TTL_S = 15 * 60      # an administrator's enrolment code (I11)
RECOVERY_CODES = 10

# Owner, group and mode of root's MFA key files (P2): stays a root-only file outside PG (§13.2).
FOLDER = "root-mfa"
PERMS = {
    FOLDER: ("root", "root", 0o700),
    f"{FOLDER}/mfa.key": ("root", "root", 0o600),
}
# Never in a backup (E11 a): without it the stored seeds are unreadable on another host until re-enrolment.
BACKUP_EXCLUDE = (f"{FOLDER}/mfa.key",)

_KEY_LOCK = threading.RLock()
_PENDING_META_LOCK = threading.RLock()
# In-process map holding (credential_id, sealed_seed, recovery_hashes, expires_at) between begin() and confirm()
# for callers that use the legacy 2-arg begin(user_id) / confirm(user_id, code) signatures.
_PENDING_META: dict[str, tuple[str, str, list[str], float]] = {}


class RootMfaError(Exception):
    """The root MFA key or credential store cannot be read or is damaged: the caller refuses (fail closed)."""


def _dir() -> Path:
    return config.paths().etc / FOLDER


def _key_path() -> Path:
    return _dir() / "mfa.key"


def _ensure_dir() -> None:
    d = _dir()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        st = os.lstat(d)
        if not os.path.isdir(d) or os.path.islink(d):
            raise RootMfaError("the second-factor folder is not a folder")
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise RootMfaError("the second-factor folder is not this process's own")
        os.chmod(d, 0o700)


def _read_key_bytes(path: Path) -> bytes:
    try:
        return safe_fs.read_bytes(path, max_bytes=256)
    except FileNotFoundError:
        return b""


def _write_key_bytes(path: Path, data: bytes) -> None:
    _ensure_dir()
    pairing._write_atomic(path, data, 0o600)
    if perm_table.supported() and safe_fs.supported():
        key = perm_table.key_of(path)
        if perm_table.lookup(key) is not None:
            try:
                perm_table.fix(path, key)
            except OSError:
                pass


def _key(create: bool) -> bytes:
    """The root-only MFA key; made on first need (`create=True`) by root."""
    with _KEY_LOCK:
        try:
            raw = _read_key_bytes(_key_path())
        except OSError as exc:
            raise RootMfaError(f"the MFA key cannot be read ({type(exc).__name__})") from exc
        if raw:
            try:
                key = base64.b64decode(raw.strip(), validate=True)
            except ValueError:
                key = b""
            if len(key) != 32:
                raise RootMfaError("the MFA key is damaged")
            return key
        if not create:
            raise RootMfaError("there is no MFA key")
        key = secrets.token_bytes(32)
        _write_key_bytes(_key_path(), base64.b64encode(key) + b"\n")
        return key


def _seal(user_id: str, secret: str, credential_id: str = "") -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = secrets.token_bytes(12)
    aad = (
        f"sw:totp:{credential_id}:{user_id}".encode("utf-8")
        if credential_id
        else f"sw:totp:{user_id}".encode("utf-8")
    )
    ct = AESGCM(_key(create=True)).encrypt(nonce, secret.encode("utf-8"), aad)
    return "enc:v2:" + base64.b64encode(nonce + ct).decode("ascii")


def _open(user_id: str, blob: str, credential_id: str = "") -> str:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not isinstance(blob, str):
        raise RootMfaError("the stored seed is not root's")
    if blob.startswith("enc:v2:"):
        try:
            raw = base64.b64decode(blob[7:], validate=True)
        except ValueError as exc:
            raise RootMfaError("the stored seed cannot be decrypted (another host's key?)") from exc
        if len(raw) <= 12:
            raise RootMfaError("the stored seed is truncated")
        nonce, ct = raw[:12], raw[12:]
        aes = AESGCM(_key(create=False))
        # a seed read for a credential opens only with that credential's binding: one sealed to another credential,
        # or to the account alone, is not this credential's seed
        aad = (
            f"sw:totp:{credential_id}:{user_id}".encode("utf-8")
            if credential_id
            else f"sw:totp:{user_id}".encode("utf-8")
        )
        try:
            return aes.decrypt(nonce, ct, aad).decode("utf-8")
        except (InvalidTag, UnicodeDecodeError) as exc:
            raise RootMfaError("the stored seed cannot be decrypted (another host's key?)") from exc
    if blob.startswith("rk1:"):
        try:
            raw = base64.b64decode(blob[4:], validate=True)
            if len(raw) <= 12:
                raise RootMfaError("the stored seed is truncated")
            return AESGCM(_key(create=False)).decrypt(
                raw[:12], raw[12:], f"root-mfa:{user_id}".encode("utf-8")
            ).decode("utf-8")
        except (ValueError, InvalidTag, UnicodeDecodeError) as exc:
            raise RootMfaError("the stored seed cannot be decrypted (another host's key?)") from exc
    raise RootMfaError("the stored seed is not root's")


encrypt_seed = _seal
decrypt_seed = _open


def enrolled(user_id: str, *, tx: Any = None) -> bool:
    """True when the account holds an active TOTP second-factor credential in PostgreSQL."""
    if not user_id:
        return False
    from . import store
    from .store.repos import credentials as creds_repo

    if tx is not None:
        return bool(creds_repo.list_meta(tx, user_id, cred_type="totp", state="active"))
    with store.get("helper").read.helper() as rtx:
        return bool(creds_repo.list_meta(rtx, user_id, cred_type="totp", state="active"))


def has_entry(user_id: str, *, tx: Any = None) -> bool:
    """True when root holds an enrolled second factor for `user_id`."""
    return enrolled(user_id, tx=tx)


def clear(user_id: str, *, tx: Any = None) -> int:
    """Delete all active/pending non-password credentials for `user_id` in PostgreSQL."""
    if not user_id:
        return 0
    from . import store
    from .store.repos import credentials as creds_repo

    with _PENDING_META_LOCK:
        _PENDING_META.pop(user_id, None)
    if tx is not None:
        return creds_repo.clear_second_factors(tx, user_id)
    with store.get("helper").write.helper() as wtx:
        return creds_repo.clear_second_factors(wtx, user_id)


def issue_enrol_code(user_id: str, *, issued_by: str = "helper", tx: Any = None) -> tuple[str, float]:
    """Issue a single-use administrator enrolment code for `user_id` (salted hash stored in `identity.enrol_code`)."""
    if not user_id:
        raise RootMfaError("no account")
    from . import mfa, store
    from .store.repos import credentials as creds_repo

    raw = secrets.token_hex(8).upper()
    code = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:]}"
    code_hash = mfa._hash_recovery_code(code)
    if tx is not None:
        exp_dt = creds_repo.issue_enrol_code(tx, user_id, code_hash, issued_by, ttl_s=int(ENROL_CODE_TTL_S))
    else:
        with store.get("helper").write.helper() as wtx:
            exp_dt = creds_repo.issue_enrol_code(wtx, user_id, code_hash, issued_by, ttl_s=int(ENROL_CODE_TTL_S))
    return code, exp_dt.timestamp()


def consume_enrol_code(user_id: str, code: str, *, tx: Any = None) -> bool:
    """Consume and verify `user_id`'s single-use enrolment code from `identity.enrol_code`."""
    if not user_id or not isinstance(code, str) or not code.strip():
        return False
    from . import mfa, store
    from .store.repos import credentials as creds_repo

    if tx is not None:
        stored_hash = creds_repo.consume_enrol_code(tx, user_id)
    else:
        with store.get("helper").write.helper() as wtx:
            stored_hash = creds_repo.consume_enrol_code(wtx, user_id)
    if not stored_hash:
        return False
    return mfa.verify_recovery_code_hash(code, stored_hash)


def begin_credential(
    user_id: str,
    *,
    name: str = "",
    tx: Any = None,
) -> tuple[str, str, list[str], list[str], datetime]:
    """Create a pending TOTP credential in PostgreSQL and return
    `(credential_id, secret_b32, recovery_plain, recovery_hashes, expires_at)`."""
    from . import mfa, store
    from .store.repos import credentials as creds_repo

    secret = mfa.generate_totp_secret()
    plain, hashes = mfa.generate_recovery_codes(RECOVERY_CODES)
    sealed: dict[str, str] = {}

    def _seal_to(credential_id: str) -> str:      # the seed is sealed to the credential it belongs to
        sealed["seed_enc"] = _seal(user_id, secret, credential_id)
        return sealed["seed_enc"]

    if tx is not None:
        cred_id, exp_dt = creds_repo.begin_pending_totp(
            tx, user_id, _seal_to, name=name, ttl_s=int(ENROL_PENDING_TTL_S)
        )
    else:
        with store.get("helper").write.helper() as wtx:
            cred_id, exp_dt = creds_repo.begin_pending_totp(
                wtx, user_id, _seal_to, name=name, ttl_s=int(ENROL_PENDING_TTL_S)
            )
    seed_enc = sealed["seed_enc"]
    with _PENDING_META_LOCK:
        _PENDING_META[user_id] = (cred_id, seed_enc, list(hashes), exp_dt.timestamp())
    return cred_id, secret, plain, hashes, exp_dt


def begin(user_id: str, *, name: str = "", tx: Any = None) -> tuple[str, list[str]]:
    """Create a pending TOTP credential in PostgreSQL and return `(secret_b32, recovery_plain)`."""
    _cred_id, secret, plain, _hashes, _exp_dt = begin_credential(user_id, name=name, tx=tx)
    return secret, plain


def confirm(
    user_id: str,
    code: str,
    *,
    credential_id: str | None = None,
    seed_enc: str | None = None,
    recovery_hashes: list[str] | None = None,
    tx: Any = None,
) -> bool:
    """Verify `code` against the pending TOTP seed and promote it to active in PostgreSQL."""
    from . import mfa, store
    from .store.repos import credentials as creds_repo

    now = time.time()
    with _PENDING_META_LOCK:
        cached = _PENDING_META.get(user_id)
    if cached is not None and cached[3] <= now:
        with _PENDING_META_LOCK:
            _PENDING_META.pop(user_id, None)
        cached = None

    cid = credential_id or (cached[0] if cached else None)
    enc = seed_enc or (cached[1] if cached else None)
    hashes = list(recovery_hashes) if recovery_hashes is not None else (list(cached[2]) if cached else [])
    if not cid or not enc:
        return False

    ok, step = mfa.verify_totp(_open(user_id, enc, credential_id=cid), str(code or "").strip(), last_step=0)
    if not ok:
        return False

    if tx is not None:
        creds_repo.confirm_pending_totp(tx, user_id, cid, step, hashes)
    else:
        with store.get("helper").write.helper() as wtx:
            creds_repo.confirm_pending_totp(wtx, user_id, cid, step, hashes)

    with _PENDING_META_LOCK:
        _PENDING_META.pop(user_id, None)
    return True


def verify(user_id: str, code: str, *, tx: Any = None) -> bool:
    """Verify a TOTP code (updating `last_step`) or single-use salted recovery code in PostgreSQL."""
    from . import mfa, store
    from .store.repos import credentials as creds_repo

    if not user_id or not isinstance(code, str) or not code.strip():
        return False
    cleaned = code.strip()

    def _run(wtx: Any) -> bool:
        row = creds_repo.get_totp_for_update(wtx, user_id)
        if row is not None:
            cred_id, seed_enc, last_step = row
            ok, step = mfa.verify_totp(
                _open(user_id, seed_enc, credential_id=cred_id), cleaned, last_step=int(last_step)
            )
            if ok:
                creds_repo.update_totp_step(wtx, cred_id, step)
                return True
        matched_id = creds_repo.consume_recovery_code(
            wtx,
            user_id,
            lambda stored_hash: mfa.verify_recovery_code_hash(cleaned, stored_hash),
        )
        return matched_id is not None

    if tx is not None:
        return _run(tx)
    with store.get("helper").write.helper() as wtx:
        return _run(wtx)


def reserve(user_id: str, *, tx: Any = None) -> int | None:
    """Reserve a helper verification attempt in PostgreSQL (`identity.helper_attempt`); returns `attempt_id` or None."""
    if not user_id:
        return None
    from . import store
    from .store.repos import credentials as creds_repo

    if tx is not None:
        attempt_id, _recent = creds_repo.helper_attempt_reserve(tx, user_id, int(FAIL_WINDOW_S), FREE_FAILS)
        return attempt_id
    with store.get("helper").write.helper() as wtx:
        attempt_id, _recent = creds_repo.helper_attempt_reserve(wtx, user_id, int(FAIL_WINDOW_S), FREE_FAILS)
        return attempt_id


def refund(user_id: str, attempt_id: int | None, *, clear_all: bool = False, tx: Any = None) -> None:
    """Refund a reserved helper verification attempt in PostgreSQL (`identity.helper_attempt`)."""
    _ = user_id, clear_all
    if attempt_id is None:
        return
    from . import store
    from .store.repos import credentials as creds_repo

    if tx is not None:
        creds_repo.helper_attempt_refund(tx, int(attempt_id))
        return
    with store.get("helper").write.helper() as wtx:
        creds_repo.helper_attempt_refund(wtx, int(attempt_id))
