"""The root helper's own copy of each local account's second factor, and its own failure gate (F-066, ruling I15).

The kit server keeps the MFA store it checks codes against in its state folder, which the service user can rewrite,
so the root helper never takes that store as proof. When an account enrols through the helper (op enterprise_mfa_set)
the helper keeps the encrypted seed, the recovery code hashes and the last used step in
/etc/filament-kit/enterprise/mfa_root.xml, root:root 600; it checks the second factor against that copy before it
lets a sign-in seal a session (op enterprise_auth_mfa). The same file holds the helper's own count of wrong passwords
and codes per account: past FREE_FAILS, each further try waits a delay that doubles up to DELAY_CAP_S after the last
failure (a growing delay, as I9 has it for administrators, not a hard lockout). The file and its lock are root's alone.

Accounts enrolled before this copy existed have no entry: the helper then refuses to seal their sessions (fail
closed) until the account enrols its authenticator again, which writes the copy."""
from __future__ import annotations

import os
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

_LOCK = threading.RLock()


class RootMfaError(Exception):
    """The root copy cannot be read or is damaged: the caller refuses (fail closed)."""


def _path() -> Path:
    return config.paths().etc / "enterprise" / "mfa_root.xml"


class _FileLock:
    """flock on a root-only lock file beside the copy (policy._locked_file would give its lock to the service user)."""

    def __init__(self, readonly: bool):
        self.readonly = readonly
        self.fd: int | None = None

    def __enter__(self):
        _LOCK.acquire()
        try:
            path = _path()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            if hasattr(os, "geteuid") and os.fstat(self.fd).st_uid != os.geteuid():
                raise RootMfaError("the second-factor copy's lock is not this process's own")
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


def _parse(raw: bytes) -> dict[str, dict]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise RootMfaError(f"Malformed second-factor copy: {exc}") from exc
    if root.tag != "enterprise-mfa-root":
        raise RootMfaError("Invalid second-factor copy root element")
    out: dict[str, dict] = {}
    try:
        for el in root.findall("account"):
            uid = el.attrib.get("user_id", "")
            if not uid:
                continue
            out[uid] = {
                "enrolled": el.attrib.get("enrolled") == "true",
                "secret_enc": el.attrib.get("secret_enc", ""),
                "recovery": [h for h in el.attrib.get("recovery", "").split(",") if h],
                "last_step": int(el.attrib.get("last_step", "0") or 0),
                "fails": [float(t) for t in el.attrib.get("fails", "").split(",") if t],
            }
    except ValueError as exc:
        raise RootMfaError(f"Malformed second-factor copy: {exc}") from exc
    return out


def _render(state: dict[str, dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-mfa-root version="1">']
    for uid in sorted(state):
        e = state[uid]
        lines.append(f"  <account user_id={quoteattr(uid)} enrolled={quoteattr('true' if e.get('enrolled') else 'false')} "
                     f"secret_enc={quoteattr(str(e.get('secret_enc') or ''))} "
                     f"recovery={quoteattr(','.join(e.get('recovery') or []))} "
                     f"last_step={quoteattr(str(int(e.get('last_step') or 0)))} "
                     f"fails={quoteattr(','.join(repr(float(t)) for t in e.get('fails') or []))}/>")
    lines.append("</enterprise-mfa-root>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _load() -> dict[str, dict]:
    try:
        return _parse(_read_nofollow(_path()))
    except OSError as exc:
        raise RootMfaError(f"the second-factor copy cannot be read ({type(exc).__name__})") from exc


def _save(state: dict[str, dict]) -> None:
    _write_atomic(_path(), _render(state), 0o600)


def _blank() -> dict:
    return {"enrolled": False, "secret_enc": "", "recovery": [], "last_step": 0, "fails": []}


def enrolled(user_id: str) -> bool:
    """True when root holds an enrolled second factor for the account. Raises RootMfaError on a damaged copy."""
    with _FileLock(readonly=True):
        e = _load().get(user_id)
    return bool(e and e.get("enrolled") and e.get("secret_enc"))


def has_entry(user_id: str) -> bool:
    """True when root holds any record of the account's second factor (enrolled or reset)."""
    with _FileLock(readonly=True):
        e = _load().get(user_id)
    return bool(e and (e.get("enrolled") or e.get("secret_enc")))


def enrol(user_id: str, secret_enc: str, recovery_hashes, last_step: int = 0) -> None:
    """Root's copy of a new enrolment (the helper's enterprise_mfa_set)."""
    if not user_id or not isinstance(secret_enc, str) or not secret_enc:
        raise RootMfaError("an enrolment needs the account and its encrypted seed")
    with _FileLock(readonly=False):
        state = _load()
        e = state.get(user_id) or _blank()
        e.update({"enrolled": True, "secret_enc": secret_enc,
                  "recovery": [str(h) for h in (recovery_hashes or []) if str(h) and "," not in str(h)],
                  "last_step": int(last_step or 0)})
        state[user_id] = e
        _save(state)


def clear(user_id: str) -> None:
    """The account's second factor is reset or disabled: root forgets the seed (the failure count stays)."""
    if not user_id:
        return
    with _FileLock(readonly=False):
        state = _load()
        if user_id not in state:
            return
        fails = state[user_id].get("fails") or []
        state[user_id] = _blank() | {"fails": fails}
        _save(state)


def wait_left(user_id: str, now: float | None = None) -> float:
    """Seconds this account must still wait before the helper checks another password or code of it (0: none)."""
    now = time.time() if now is None else now
    with _FileLock(readonly=True):
        e = _load().get(user_id)
    fails = [t for t in ((e or {}).get("fails") or []) if t > now - FAIL_WINDOW_S]
    if len(fails) < FREE_FAILS:
        return 0.0
    delay = min(DELAY_CAP_S, 2.0 ** (len(fails) - FREE_FAILS))
    return max(0.0, max(fails) + delay - now)


def record_failure(user_id: str) -> None:
    if not user_id:
        return
    now = time.time()
    with _FileLock(readonly=False):
        state = _load()
        e = state.get(user_id) or _blank()
        e["fails"] = ([t for t in e.get("fails") or [] if t > now - FAIL_WINDOW_S] + [now])[-_MAX_FAILS_KEPT:]
        state[user_id] = e
        _save(state)


def clear_failures(user_id: str) -> None:
    with _FileLock(readonly=False):
        state = _load()
        e = state.get(user_id)
        if e is None or not e.get("fails"):
            return
        e["fails"] = []
        _save(state)


def verify(user_id: str, code: str) -> bool:
    """A TOTP code (newer than the last one root accepted) or an unused recovery code, checked against root's copy;
    the step or the recovery code is spent here. False for an account root holds no second factor of."""
    from . import mfa, secrets_store
    if not isinstance(code, str) or not code.strip():
        return False
    with _FileLock(readonly=False):
        state = _load()
        e = state.get(user_id)
        if not e or not e.get("enrolled") or not e.get("secret_enc"):
            return False
        try:
            secret = secrets_store.decrypt_secret(f"mfa:{user_id}", e["secret_enc"])
        except secrets_store.SecretsError as exc:
            raise RootMfaError(f"the root copy of the seed cannot be decrypted ({type(exc).__name__})") from exc
        ok, step = mfa.verify_totp(secret, code.strip(), last_step=int(e.get("last_step") or 0))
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


def decrypt_all() -> dict[str, str]:
    """Root command line, before a master-key rotation: each enrolled account's seed in clear (kept in memory only)."""
    from . import secrets_store
    with _FileLock(readonly=True):
        state = _load()
    out: dict[str, str] = {}
    for uid, e in state.items():
        if e.get("enrolled") and e.get("secret_enc"):
            try:
                out[uid] = secrets_store.decrypt_secret(f"mfa:{uid}", e["secret_enc"])
            except secrets_store.SecretsError:
                continue            # already undecryptable: it stays refused, and the account enrols again
    return out


def encrypt_all(plain: dict[str, str]) -> int:
    """Root command line, after a master-key rotation: the seeds again, under the new key."""
    from . import secrets_store
    if not plain:
        return 0
    with _FileLock(readonly=False):
        state = _load()
        n = 0
        for uid, secret in plain.items():
            if uid in state and state[uid].get("enrolled"):
                state[uid]["secret_enc"] = secrets_store.encrypt_secret(f"mfa:{uid}", secret)
                n += 1
        _save(state)
    return n
