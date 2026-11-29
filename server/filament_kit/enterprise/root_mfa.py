"""The root helper's own second factors (F-066, ruling I15, design E11): the helper is the only verifier of the
factors it relies on, with secrets the kit server cannot read.

- A root-only MFA key, /etc/filament-kit/root-mfa/mfa.key (root:root 600, folder 700): NOT the enterprise master key,
  which the kit unit reads (I13). It never goes to the kit unit and never into a backup; after a restore to another
  host root's seeds cannot be read, and those accounts enrol again (fail closed).
- The seed store, root-mfa/store.xml (root:root 600): for each account its seed (AES-GCM under that key), recovery code
  hashes, the last accepted step, a pending enrolment and the administrator-issued enrolment code (I11, hash only);
  the helper's own failure counts sit beside it in root-mfa/fails.xml. Entries exist only for accounts root knows and
  only after a root-checked step; both files are bounded (MAX_PENDING, MAX_FAIL_ACCOUNTS, MAX_FILE_BYTES).
- Enrolment happens here: begin() makes the seed and the recovery codes and hands them out once (the kit shows the
  QR code and keeps no copy: the known limit is that moment, when the kit sees the seed it shows); confirm() takes it
  only with a valid code from it. A first enrolment needs the enrolment code.
- The failure gate: a try is reserved as a failure before it is checked and refunded when it is right (so parallel
  connections cannot each pass one delay window); past FREE_FAILS each further try waits a delay that doubles up to
  DELAY_CAP_S after the last failure (a growing delay, as I9 has it, not a hard lock).

Accounts enrolled before this store existed have no entry here: they sign in through the kit as before, and the helper
never seals their sessions until they enrol again through it."""
from __future__ import annotations

import base64
import hmac
import os
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import config
from .policy import _read_nofollow, _write_atomic

# The helper's failure gate (I15): the one place these choices live.
FREE_FAILS = 10                 # wrong passwords or codes per account before the helper starts to slow it down
DELAY_CAP_S = 900.0             # the longest wait between two tries of one account
FAIL_WINDOW_S = 3600.0          # failures older than this are forgotten
_MAX_FAILS_KEPT = 64
ENROL_PENDING_TTL_S = 600.0     # a begun enrolment must be confirmed within this
ENROL_CODE_TTL_S = 15 * 60      # an administrator's enrolment code (I11)
RECOVERY_CODES = 10
# Bounds of the two files (F-066 round 3): entries are made only for accounts root knows, after a root-checked step
# (the enrolment code or a factor root holds); expired ones are pruned at every write; a write that would pass the read
# cap is refused (the file stays as it was), so the file can never grow past what it can be read back at.
MAX_PENDING = 32                # enrolments begun and not yet confirmed, all accounts together (one per account)
MAX_FAIL_ACCOUNTS = 2000        # accounts with failures kept (the oldest go first)
MAX_FILE_BYTES = 2 * 1024 * 1024

# Owner, group and mode of each file here (P2): this module's entry of the root file table (perms.TABLE).
FOLDER = "root-mfa"
PERMS = {
    FOLDER: ("root", "root", 0o700),
    f"{FOLDER}/mfa.key": ("root", "root", 0o600),
    f"{FOLDER}/store.xml": ("root", "root", 0o600),
    f"{FOLDER}/store.lock": ("root", "root", 0o600),
    f"{FOLDER}/fails.xml": ("root", "root", 0o600),
}
# never in a backup (E11 a): the key; without it the store is unreadable, so a restore brings no seed back
BACKUP_EXCLUDE = (f"{FOLDER}/mfa.key", f"{FOLDER}/store.lock", f"{FOLDER}/fails.xml")

_LOCK = threading.RLock()


class RootMfaError(Exception):
    """The store or its key cannot be read or is damaged: the caller refuses (fail closed)."""


def _dir() -> Path:
    return config.paths().etc / FOLDER


def _path() -> Path:
    return _dir() / "store.xml"


def _fails_path() -> Path:
    """The helper's failure counts, apart from the factors: a damaged count never takes a factor with it."""
    return _dir() / "fails.xml"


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


class _FileLock:
    """flock on a root-only lock file in the folder (policy._locked_file would give its lock to the service user)."""

    def __init__(self, readonly: bool):
        self.readonly = readonly
        self.fd: int | None = None

    def __enter__(self):
        _LOCK.acquire()
        try:
            _ensure_dir()
            self.fd = os.open(_dir() / "store.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            if hasattr(os, "geteuid") and os.fstat(self.fd).st_uid != os.geteuid():
                raise RootMfaError("the second-factor lock is not this process's own")
            try:
                import fcntl
            except ImportError:  # Windows dev PCs: the thread lock only
                fcntl = None
            if fcntl is not None:
                fcntl.flock(self.fd, fcntl.LOCK_SH if self.readonly else fcntl.LOCK_EX)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        _LOCK.release()
        return False


def _key(create: bool) -> bytes:
    """The root-only MFA key; made on first need (create) by root."""
    try:
        raw = _read_nofollow(_key_path(), max_bytes=256)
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
    _write_atomic(_key_path(), base64.b64encode(key) + b"\n", 0o600)
    return key


def _seal(user_id: str, secret: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_key(create=True)).encrypt(nonce, secret.encode("utf-8"), f"root-mfa:{user_id}".encode("utf-8"))
    return "rk1:" + base64.b64encode(nonce + ct).decode("ascii")


def _open(user_id: str, blob: str) -> str:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not isinstance(blob, str) or not blob.startswith("rk1:"):
        raise RootMfaError("the stored seed is not root's")
    try:
        raw = base64.b64decode(blob[4:], validate=True)
        return AESGCM(_key(create=False)).decrypt(raw[:12], raw[12:], f"root-mfa:{user_id}".encode("utf-8")).decode()
    except (ValueError, InvalidTag, UnicodeDecodeError) as exc:
        raise RootMfaError("the stored seed cannot be decrypted (another host's key?)") from exc


def _blank() -> dict:
    return {"enrolled": False, "secret": "", "recovery": [], "last_step": 0, "fails": [], "pending": "",
            "pending_recovery": [], "pending_until": 0.0, "code_hash": "", "code_until": 0.0}


def _parse(raw: bytes) -> dict[str, dict]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise RootMfaError(f"Malformed second-factor store: {exc}") from exc
    if root.tag != "enterprise-mfa-root":
        raise RootMfaError("Invalid second-factor store root element")
    out: dict[str, dict] = {}
    try:
        for el in root.findall("account"):
            uid = el.attrib.get("user_id", "")
            if not uid:
                continue
            a = el.attrib
            out[uid] = {
                "enrolled": a.get("enrolled") == "true",
                "secret": a.get("secret", ""),
                "recovery": [h for h in a.get("recovery", "").split(",") if h],
                "last_step": int(a.get("last_step", "0") or 0),
                "fails": [float(t) for t in a.get("fails", "").split(",") if t],
                "pending": a.get("pending", ""),
                "pending_recovery": [h for h in a.get("pending_recovery", "").split(",") if h],
                "pending_until": float(a.get("pending_until", "0") or 0),
                "code_hash": a.get("code_hash", ""),
                "code_until": float(a.get("code_until", "0") or 0),
            }
    except ValueError as exc:
        raise RootMfaError(f"Malformed second-factor store: {exc}") from exc
    return out


def _render(state: dict[str, dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-mfa-root version="2">']
    for uid in sorted(state):
        e = state[uid]
        lines.append(
            f"  <account user_id={quoteattr(uid)} enrolled={quoteattr('true' if e.get('enrolled') else 'false')} "
            f"secret={quoteattr(str(e.get('secret') or ''))} recovery={quoteattr(','.join(e.get('recovery') or []))} "
            f"last_step={quoteattr(str(int(e.get('last_step') or 0)))} "
            f"fails={quoteattr(','.join(repr(float(t)) for t in e.get('fails') or []))} "
            f"pending={quoteattr(str(e.get('pending') or ''))} "
            f"pending_recovery={quoteattr(','.join(e.get('pending_recovery') or []))} "
            f"pending_until={quoteattr(repr(float(e.get('pending_until') or 0)))} "
            f"code_hash={quoteattr(str(e.get('code_hash') or ''))} "
            f"code_until={quoteattr(repr(float(e.get('code_until') or 0)))}/>")
    lines.append("</enterprise-mfa-root>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _read(path: Path) -> dict[str, dict]:
    try:
        raw = _read_nofollow(path, max_bytes=MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise RootMfaError(f"{path.name} cannot be read ({type(exc).__name__})") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise RootMfaError(f"{path.name} is larger than it may be")
    return _parse(raw)


def _write(path: Path, state: dict[str, dict]) -> None:
    data = _render(state)
    if len(data) > MAX_FILE_BYTES:
        raise RootMfaError(f"{path.name} would be larger than it may be; nothing was written")
    _write_atomic(path, data, 0o600)


def _prune(state: dict[str, dict], now: float) -> None:
    """Expired pending enrolments and enrolment codes go; an entry left with nothing in it goes."""
    for uid in list(state):
        e = state[uid]
        if e.get("pending") and float(e.get("pending_until") or 0) <= now:
            e["pending"], e["pending_recovery"], e["pending_until"] = "", [], 0.0
        if e.get("code_hash") and float(e.get("code_until") or 0) <= now:
            e["code_hash"], e["code_until"] = "", 0.0
        e["fails"] = []
        if not (e.get("enrolled") or e.get("secret") or e.get("pending") or e.get("code_hash")):
            del state[uid]


def _load() -> dict[str, dict]:
    return _read(_path())


def _save(state: dict[str, dict]) -> None:
    _prune(state, time.time())
    _write(_path(), state)


def _entry(state: dict, user_id: str) -> dict:
    e = state.get(user_id)
    if e is None:
        e = state[user_id] = _blank()
    return e


def enrolled(user_id: str) -> bool:
    """True when root holds an enrolled second factor for the account. Raises RootMfaError on a damaged store."""
    with _FileLock(readonly=True):
        e = _load().get(user_id)
    return bool(e and e.get("enrolled") and e.get("secret"))


def has_entry(user_id: str) -> bool:
    """True when root holds an enrolled second factor of the account (the root-held has-a-factor decision)."""
    return enrolled(user_id)


def clear(user_id: str) -> None:
    """The account's second factor is reset or disabled: root forgets the seed (the failure count stays)."""
    if not user_id:
        return
    with _FileLock(readonly=False):
        state = _load()
        if user_id not in state:
            return
        state[user_id] = _blank()
        _save(state)


# ---------- enrolment (E11 b, c) ----------

def _hash_code(code: str) -> str:
    import hashlib
    from . import mfa
    return hashlib.sha256(mfa._normalize_recovery_code(code).encode("utf-8")).hexdigest()


def issue_enrol_code(user_id: str) -> tuple[str, float]:
    """An administrator's single-use enrolment code for the account (shown once; only its hash is kept here)."""
    if not user_id:
        raise RootMfaError("no account")
    raw = secrets.token_hex(8).upper()
    code = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:]}"
    until = time.time() + ENROL_CODE_TTL_S
    with _FileLock(readonly=False):
        state = _load()
        e = _entry(state, user_id)
        e["code_hash"], e["code_until"] = _hash_code(code), until
        _save(state)
    return code, until


def consume_enrol_code(user_id: str, code: str) -> bool:
    if not isinstance(code, str) or not code.strip():
        return False
    with _FileLock(readonly=False):
        state = _load()
        e = state.get(user_id)
        if not e or not e.get("code_hash") or float(e.get("code_until") or 0) <= time.time():
            return False
        if not hmac.compare_digest(str(e["code_hash"]), _hash_code(code)):
            return False
        e["code_hash"], e["code_until"] = "", 0.0
        _save(state)
    return True


def begin(user_id: str) -> tuple[str, list[str]]:
    """A new seed and recovery codes for the account, kept pending here until confirm(); handed out once."""
    from . import mfa
    secret = mfa.generate_totp_secret()
    plain, hashes = mfa.generate_recovery_codes(RECOVERY_CODES)
    with _FileLock(readonly=False):
        state = _load()
        now = time.time()
        _prune(state, now)
        others = sum(1 for uid, x in state.items() if uid != user_id and x.get("pending"))
        if others >= MAX_PENDING:
            raise RootMfaError("too many enrolments are waiting to be confirmed; try again in a few minutes")
        e = _entry(state, user_id)
        e["pending"], e["pending_recovery"] = _seal(user_id, secret), list(hashes)
        e["pending_until"] = time.time() + ENROL_PENDING_TTL_S
        _save(state)
    return secret, plain


def confirm(user_id: str, code: str) -> bool:
    """A valid code from the pending seed makes it the account's factor (replacing any earlier one)."""
    from . import mfa
    with _FileLock(readonly=False):
        state = _load()
        e = state.get(user_id)
        if not e or not e.get("pending") or float(e.get("pending_until") or 0) <= time.time():
            return False
        ok, step = mfa.verify_totp(_open(user_id, e["pending"]), str(code or "").strip(), last_step=0)
        if not ok:
            return False
        e.update({"enrolled": True, "secret": e["pending"], "recovery": list(e.get("pending_recovery") or []),
                  "last_step": step, "pending": "", "pending_recovery": [], "pending_until": 0.0})
        _save(state)
    return True


# ---------- checks ----------

def verify(user_id: str, code: str) -> bool:
    """A TOTP code (newer than the last one root accepted: no replay) or an unused recovery code, against root's
    seed; the step or the recovery code is spent here. False for an account root holds no factor of."""
    from . import mfa
    if not isinstance(code, str) or not code.strip():
        return False
    with _FileLock(readonly=False):
        state = _load()
        e = state.get(user_id)
        if not e or not e.get("enrolled") or not e.get("secret"):
            return False
        ok, step = mfa.verify_totp(_open(user_id, e["secret"]), code.strip(), last_step=int(e.get("last_step") or 0))
        if ok:
            e["last_step"] = step
            _save(state)
            return True
        rec_ok, remaining = mfa.verify_and_consume_recovery_code(code, list(e.get("recovery") or []))
        if rec_ok:
            e["recovery"] = list(remaining)
            _save(state)
            return True
    return False


def _live_fails(e: dict | None, now: float) -> list[float]:
    return [t for t in ((e or {}).get("fails") or []) if t > now - FAIL_WINDOW_S]


def _left(fails: list[float], now: float) -> float:
    if len(fails) < FREE_FAILS:
        return 0.0
    return max(0.0, max(fails) + min(DELAY_CAP_S, 2.0 ** (len(fails) - FREE_FAILS)) - now)


def _load_fails() -> dict[str, dict]:
    return _read(_fails_path())


def _save_fails(state: dict[str, dict], now: float) -> None:
    kept = {uid: {**_blank(), "fails": _live_fails(e, now)} for uid, e in state.items() if _live_fails(e, now)}
    if len(kept) > MAX_FAIL_ACCOUNTS:
        newest = sorted(kept, key=lambda uid: max(kept[uid]["fails"]), reverse=True)[:MAX_FAIL_ACCOUNTS]
        kept = {uid: kept[uid] for uid in newest}
    _write(_fails_path(), kept)


def wait_left(user_id: str, now: float | None = None) -> float:
    """Seconds this account must still wait before the helper checks another password or code of it (0: none)."""
    now = time.time() if now is None else now
    with _FileLock(readonly=True):
        e = _load_fails().get(user_id)
    return _left(_live_fails(e, now), now)


def reserve(user_id: str) -> float | None:
    """One try, counted as a failure before it is checked (refund() takes it back when it was right); None while the
    account's delay runs. Check and count are one step under the lock, so parallel tries each count. The caller gates
    only accounts root knows (setup_helper._helper_gate)."""
    now = time.time()
    with _FileLock(readonly=False):
        state = _load_fails()
        fails = _live_fails(state.get(user_id), now)
        if _left(fails, now) > 0:
            return None
        state[user_id] = {**_blank(), "fails": (fails + [now])[-_MAX_FAILS_KEPT:]}
        _save_fails(state, now)
    return now


def refund(user_id: str, stamp: float, *, clear_all: bool = False) -> None:
    now = time.time()
    with _FileLock(readonly=False):
        state = _load_fails()
        e = state.get(user_id)
        if e is None:
            return
        fails = [] if clear_all else list(e.get("fails") or [])
        if stamp in fails:
            fails.remove(stamp)
        e["fails"] = fails
        _save_fails(state, now)
