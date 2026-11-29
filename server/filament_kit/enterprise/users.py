"""Enterprise user accounts, scrypt password hashing, per-user lockout, and secrets storage."""
from __future__ import annotations

import copy
import datetime as dt
import errno
import hashlib
import hmac
import ipaddress
import math
import re
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import config, demo, safe_fs
from . import secrets_store
from .policy import _locked_file, _read_nofollow, _write_atomic, load_policy

SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1, "maxmem": 2 ** 26}
SECRET_KEYS = frozenset(
    {
        "ldap_bind_pw",
        "saml_sp_key",
        "saml_sp_cert",
        "ca_bundle",
        "siem_webhook_secret",
        "oidc_client_secret",
        "scim_token",
        "acme_account_key",
    }
)
VALID_SOURCES = frozenset({"local", "ldap", "saml", "oidc", "scim"})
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
# An administrator is never hard-locked by failed network logins (that would let anyone lock every admin out):
# after `lock_max` failures each further try waits a delay that starts at the base and doubles up to the cap.
ADMIN_BACKOFF_BASE_S = 2
ADMIN_BACKOFF_CAP_S = 300
# An administrator's failures count this long (not just the lock window), so the delay keeps climbing to the cap
# instead of resetting as failures age out: a steady guesser gets fewer tries a day than on an ordinary account.
ADMIN_FAIL_HORIZON_S = 24 * 3600
# That delay is counted per client network, so one network guessing never keeps the administrator out of another;
# across all networks the account's failures only slow each try (this much per failure past the threshold, capped).
ADMIN_TARPIT_STEP_S = 0.1
ADMIN_TARPIT_CAP_S = 3.0
# An administrator's failures are counted three ways (P9, F-067/F-068/F-106), and a try is refused while any of them
# says wait (a delay, never a hard lock, I9):
# - per client address: the back-off above starts after `lock_max` failures of that address;
# - per client network (IPv4 /24, IPv6 /64, or the shared overflow counter): the same back-off, after this many times
#   `lock_max`; an address that has itself signed in to the account (a known address) skips it, so another host in
#   its network cannot keep it out;
# - account-wide: at most `ADMIN_ACCOUNT_MAX_FAILS` failures per `ADMIN_ACCOUNT_WINDOW_S`, from any number of
#   networks; tries from a network that signed in to the account, or from inside the admin allow-list, skip it. One
#   network alone never reaches it (its own back-off keeps it below); many networks together get at most this many a
#   window (512 a day), the same for wrong passwords and wrong second-factor codes.
ADMIN_PREFIX_FACTOR = 2
ADMIN_ACCOUNT_WINDOW_S = 3 * 3600
# Tries from the D15 "known" lane (inside the admin allow-list or web.lan, from a network that never signed in) have a
# ceiling of their own, counted over their own failures only, so guessers outside can never hold them back (they are
# never refused by the outside ceiling): past this many failures of that lane each further one waits the growing
# back-off of `ADMIN_BACKOFF_BASE_S` .. `ADMIN_BACKOFF_CAP_S` (about 290 a day for the whole lane).
ADMIN_KNOWN_LANE_CEILING = 31
_KNOWN_LANE_SUFFIX = "|ceil:known"
# lockouts.xml stays bounded: typed-name and directory-entry keys are capped (oldest evicted first), every key keeps
# at most this many failures, and a file past the size cap (or unreadable) is set aside and started afresh.
_MAX_PREAUTH_KEYS = 400
_LOCKOUTS_MAX_BYTES = 1024 * 1024
# Every key keeps only the failures a decision can use: an account key up to the count where the account-wide slow-down
# reaches its cap; every other key up to where the administrator back-off reaches its cap. An account keeps its own
# counter for at most this many networks that never signed in; failures from any further one share a single
# per-account counter ("<account>|net:*"; networks inside web.lan their own, "<account>|net:lan*"). Past the soft size the store sheds, oldest first, the counters of networks
# that never signed in, then of networks that did, then unlocked typed names: it never sheds a lock, an account counter
# or a known-network marker, and never comes near the read cap (so it is never set aside by an attack).
_MAX_FAILS_ACCOUNT_KEY = 64
ADMIN_ACCOUNT_MAX_FAILS = _MAX_FAILS_ACCOUNT_KEY
_MAX_FAILS_PER_KEY = 16
_MAX_NET_KEYS_PER_ACCOUNT = 16
_LOCKOUTS_SOFT_BYTES = 256 * 1024
# The rendered size of one key element and of one failure element at most (fixed-size keys, repr of a float stamp).
_LOCKOUT_KEY_BYTES = 96
_LOCKOUT_FAIL_BYTES = 40
# A client network is "known" for an account for this long after a successful login from it (and an account keeps at
# most this many): its tries then go first in `login_gate`, ahead of every network that has never signed in.
KNOWN_NETWORK_TTL_S = 30 * 24 * 3600
MAX_KNOWN_NETWORKS_PER_USER = 32
# The addresses (not networks) that signed in to an account are remembered the same way, fewer of them.
MAX_KNOWN_ADDRESSES_PER_USER = 8
# The longest user name: refused at every login path and when an account is created or renamed.
MAX_USERNAME_LEN = 64
# The MFA state file is read whole; one this size or larger is taken as truncated, so refused (fail closed).
_MFA_STATE_MAX_BYTES = 1024 * 1024
_DUMMY_HASH_LOCK = threading.Lock()
_DUMMY_HASH: str | None = None
_AUTH_USER_LOCKS_MAX = 4096
_AUTH_USER_LOCKS_GUARD = threading.Lock()
_AUTH_USER_LOCKS: dict[str, threading.Lock] = {}
_SLOT_LOCKS_GUARD = threading.Lock()
_SLOT_LOCKS: dict[str, threading.Lock] = {}


def _auth_lock_for(clean_username: str) -> threading.Lock:
    with _AUTH_USER_LOCKS_GUARD:
        lock = _AUTH_USER_LOCKS.get(clean_username)
        if lock is None:
            if len(_AUTH_USER_LOCKS) >= _AUTH_USER_LOCKS_MAX:
                for k in list(_AUTH_USER_LOCKS):
                    if not _AUTH_USER_LOCKS[k].locked():
                        del _AUTH_USER_LOCKS[k]
                        if len(_AUTH_USER_LOCKS) < _AUTH_USER_LOCKS_MAX:
                            break
                if len(_AUTH_USER_LOCKS) >= _AUTH_USER_LOCKS_MAX:
                    del _AUTH_USER_LOCKS[next(iter(_AUTH_USER_LOCKS))]
            lock = threading.Lock()
            _AUTH_USER_LOCKS[clean_username] = lock
        return lock


class UserError(ValueError):
    """Raised on invalid user management operations."""


class AuthError(UserError):
    """Raised on authentication or lockout failures."""

    def __init__(self, message: str, *, reason: str = "auth_failed") -> None:
        super().__init__(message)
        self.reason = reason


class MfaStateError(UserError):
    """Raised when the MFA state file is corrupt or truncated: every local second factor is then unknown."""


def _users_path() -> Path:
    return demo.where(config.paths().etc / "enterprise" / "users.xml", "enterprise/users.xml")


def _ext_users_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "ext_users.xml", "enterprise/ext_users.xml")


def _mfa_state_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "mfa_state.xml", "enterprise/mfa_state.xml")


def _parse_mfa_state_xml(raw: bytes, *, strict: bool = False) -> dict[str, dict]:
    if not raw.strip():
        return {}
    if strict and len(raw) >= _MFA_STATE_MAX_BYTES:
        raise MfaStateError("MFA state file is too large (truncated read)")
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError, ValueError) as exc:
        if strict:
            raise MfaStateError(f"Malformed MFA state XML: {exc}") from exc
        return {}
    if root.tag != "enterprise-mfa-state":
        if strict:
            raise MfaStateError("Invalid MFA state root element")
        return {}
    state: dict[str, dict] = {}
    for el in root.findall("user"):
        uid = (el.attrib.get("id") or "").strip()
        if not uid:
            continue
        entry: dict = {}
        if "mfa_enabled" in el.attrib:
            entry["mfa_enabled"] = el.attrib["mfa_enabled"].strip().lower() in ("1", "true", "yes")
        if "mfa_secret_enc" in el.attrib:
            entry["mfa_secret_enc"] = el.attrib["mfa_secret_enc"]
        if "mfa_recovery_hashes" in el.attrib:
            entry["mfa_recovery_hashes"] = el.attrib["mfa_recovery_hashes"]
        if "mfa_last_step" in el.attrib:
            try:
                entry["mfa_last_step"] = int(el.attrib.get("mfa_last_step", "0") or "0")
            except ValueError:
                entry["mfa_last_step"] = 0
        state[uid] = entry
    return state


def _render_mfa_state_xml(state: dict[str, dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-mfa-state version="1">']
    for uid, entry in sorted(state.items()):
        attrs = [f"id={quoteattr(_strip_ctrl(uid))}"]
        if "mfa_enabled" in entry:
            attrs.append(f"mfa_enabled={quoteattr('1' if entry['mfa_enabled'] else '0')}")
        if "mfa_secret_enc" in entry:
            attrs.append(f"mfa_secret_enc={quoteattr(_strip_ctrl(str(entry['mfa_secret_enc'] or '')))}")
        step = int(entry.get("mfa_last_step", 0) or 0)
        raw_hashes = entry.get("mfa_recovery_hashes", "")
        if isinstance(raw_hashes, (list, tuple, set)):
            rec_str = ",".join(_strip_ctrl(str(h)) for h in raw_hashes if str(h))
        else:
            rec_str = _strip_ctrl(str(raw_hashes or ""))
        attrs.append(f"mfa_last_step={quoteattr(str(step))}")
        attrs.append(f"mfa_recovery_hashes={quoteattr(rec_str)}")
        lines.append(f"  <user {' '.join(attrs)} />")
    lines.append("</enterprise-mfa-state>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _read_mfa_state_raw(path: Path, *, strict: bool = False) -> bytes:
    """The MFA state file's bytes; one byte past the cap is read so a truncated read is detectable. Strict: a file
    that exists but is empty is damage (a written file always holds its root element); only a missing one is empty."""
    raw = _read_nofollow(path, max_bytes=_MFA_STATE_MAX_BYTES + 1)
    if strict and not raw.strip() and path.exists():
        raise MfaStateError("MFA state file is empty")
    return raw


def _read_mfa_state_file(path: Path, *, strict: bool = False) -> dict[str, dict]:
    with _locked_file(path, readonly=True):
        return _parse_mfa_state_xml(_read_mfa_state_raw(path, strict=strict), strict=strict)


def load_mfa_state_locked(path: Path) -> dict[str, dict]:
    """Strict read of the MFA state for a writer that holds the file's lock; raises `MfaStateError` when corrupt."""
    return _parse_mfa_state_xml(_read_mfa_state_raw(path, strict=True), strict=True)


def _emit_mfa_state_unreadable(username: str) -> None:
    try:
        from .. import event_sink

        event_sink.emit(
            "auth.login_failed",
            {"type": "hub", "id": username or "mfa"},
            {"username": username, "method": "local", "ip": "", "reason": "mfa_state_unreadable"},
            actor={"type": "hub", "id": "", "name": ""},
        )
    except safe_fs.LockWaitExpired:      # a root security write that gave up fails loudly (E9, E13)
        raise
    except Exception:  # noqa: BLE001 - the refusal stands whatever the sink does
        pass


def _read_users_file(path: Path) -> list[dict]:
    with _locked_file(path, readonly=True):
        return _parse_users_xml(_read_nofollow(path))


def _load_merged_users() -> list[dict]:
    etc_users = _read_users_file(_users_path())
    ext_users = _read_users_file(_ext_users_path())
    seen_ids = {u["id"] for u in etc_users}
    seen_names = {u["username"].lower() for u in etc_users}
    merged = list(etc_users)
    for u in ext_users:
        if u["id"] not in seen_ids and u["username"].lower() not in seen_names:
            merged.append(u)
            seen_ids.add(u["id"])
            seen_names.add(u["username"].lower())
    mfa_state = _read_mfa_state_file(_mfa_state_path())
    if mfa_state:
        for u in merged:
            entry = mfa_state.get(u["id"])
            if not entry:
                continue
            for k in ("mfa_enabled", "mfa_secret_enc", "mfa_recovery_hashes", "mfa_last_step"):
                if k in entry:
                    u[k] = entry[k]
    return merged


def _is_admin_role(role_id: str) -> bool:
    from . import rbac

    return rbac.is_admin_role(role_id)


def _is_rofs_error(exc: OSError) -> bool:
    return exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)


def _lockouts_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "lockouts.xml", "enterprise/lockouts.xml")


def _secrets_path() -> Path:
    return demo.where(config.paths().etc / "enterprise" / "secrets.xml", "enterprise/secrets.xml")


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _strip_ctrl(val: str | None) -> str:
    """Strip XML-illegal ASCII control characters (ord < 0x20)."""
    return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20)


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, **SCRYPT).hex()
    return f"{salt.hex()} {digest}"


def _verify_password(password: str, stored: str) -> bool:
    if not stored or " " not in stored:
        return False
    try:
        salt_hex, digest_hex = stored.split(" ", 1)
        salt_b = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    got = hashlib.scrypt(password.encode("utf-8"), salt=salt_b, **SCRYPT).hex()
    return hmac.compare_digest(got, digest_hex)


def _get_dummy_hash() -> str:
    global _DUMMY_HASH
    with _DUMMY_HASH_LOCK:
        if _DUMMY_HASH is None:
            _DUMMY_HASH = _hash_password("dummy-constant-time-password-0000")
        return _DUMMY_HASH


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


def _public_user(user: dict) -> dict:
    out = copy.deepcopy(user)
    out.pop("password_hash", None)
    out.pop("fails", None)
    out.pop("mfa_secret_enc", None)
    out.pop("mfa_recovery_hashes", None)
    out.pop("password_history", None)
    return out


def _parse_users_xml(raw: bytes) -> list[dict]:
    if not raw.strip():
        return []
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise UserError(f"Malformed users XML: {exc}") from exc
    if root.tag != "enterprise-users":
        raise UserError("Invalid users root element")

    users: list[dict] = []
    for el in root.findall("user"):
        fails: list[float] = []
        for f_el in el.findall("fail"):
            try:
                fails.append(float(f_el.attrib.get("t", "0")))
            except ValueError:
                continue
        pw_history: list[str] = [
            h_el.attrib.get("h", "")
            for h_el in el.findall("pw_hist")
            if h_el.attrib.get("h", "")
        ]
        try:
            mfa_last_step = int(el.attrib.get("mfa_last_step", "0") or "0")
        except ValueError:
            mfa_last_step = 0
        users.append(
            {
                "id": el.attrib.get("id", ""),
                "username": el.attrib.get("username", ""),
                "role": el.attrib.get("role", "viewer"),
                "display_name": el.attrib.get("display_name", ""),
                "email": el.attrib.get("email", ""),
                "source": el.attrib.get("source", "local"),
                "external_id": el.attrib.get("external_id", ""),
                "active": el.attrib.get("active", "true").lower() == "true",
                "must_change_password": el.attrib.get("must_change_password", "false").lower() == "true",
                "password_hash": el.attrib.get("password_hash", ""),
                "password_changed_at": el.attrib.get("password_changed_at", ""),
                "mfa_enabled": el.attrib.get("mfa_enabled", "false").lower() == "true",
                "mfa_secret_enc": el.attrib.get("mfa_secret_enc", ""),
                "mfa_recovery_hashes": el.attrib.get("mfa_recovery_hashes", ""),
                "mfa_last_step": mfa_last_step,
                "created_at": el.attrib.get("created_at", ""),
                "updated_at": el.attrib.get("updated_at", ""),
                "last_login_at": el.attrib.get("last_login_at", ""),
                "disabled_by": el.attrib.get("disabled_by", ""),
                "fails": fails,
                "password_history": pw_history,
            }
        )
    return users


def _render_users_xml(users: list[dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-users version="1">']
    for u in users:
        attrs = (
            f"id={quoteattr(_strip_ctrl(u['id']))} "
            f"username={quoteattr(_strip_ctrl(u['username']))} "
            f"role={quoteattr(_strip_ctrl(u['role']))} "
            f"display_name={quoteattr(_strip_ctrl(u.get('display_name', '')))} "
            f"email={quoteattr(_strip_ctrl(u.get('email', '')))} "
            f"source={quoteattr(_strip_ctrl(u.get('source', 'local')))} "
            f"external_id={quoteattr(_strip_ctrl(u.get('external_id', '')))} "
            f"active={quoteattr('true' if u.get('active', True) else 'false')} "
            f"must_change_password={quoteattr('true' if u.get('must_change_password') else 'false')} "
            f"password_hash={quoteattr(_strip_ctrl(u.get('password_hash', '')))} "
            f"password_changed_at={quoteattr(_strip_ctrl(u.get('password_changed_at', '')))} "
            f"mfa_enabled={quoteattr('true' if u.get('mfa_enabled') else 'false')} "
            f"mfa_secret_enc={quoteattr(_strip_ctrl(u.get('mfa_secret_enc', '')))} "
            f"mfa_recovery_hashes={quoteattr(_strip_ctrl(u.get('mfa_recovery_hashes', '')))} "
            f"mfa_last_step={quoteattr(str(int(u.get('mfa_last_step', 0))))} "
            f"created_at={quoteattr(_strip_ctrl(u.get('created_at', '')))} "
            f"updated_at={quoteattr(_strip_ctrl(u.get('updated_at', '')))} "
            f"last_login_at={quoteattr(_strip_ctrl(u.get('last_login_at', '')))} "
            f"disabled_by={quoteattr(_strip_ctrl(u.get('disabled_by', '')))}"
        )
        fails = u.get("fails") or []
        pw_history = u.get("password_history") or []
        if fails or pw_history:
            lines.append(f"  <user {attrs}>")
            for t in fails:
                lines.append(f"    <fail t={quoteattr(repr(float(t)))}/>")
            for h in pw_history:
                if h:
                    lines.append(f"    <pw_hist h={quoteattr(_strip_ctrl(h))}/>")
            lines.append("  </user>")
        else:
            lines.append(f"  <user {attrs}/>")
    lines.append("</enterprise-users>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _parse_lockouts_xml(raw: bytes) -> dict[str, list[float]]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise UserError(f"Malformed lockouts XML: {exc}") from exc
    if root.tag != "enterprise-lockouts":
        raise UserError("Invalid lockouts root element")

    lockouts: dict[str, list[float]] = {}
    for el in root.findall("user"):
        uid = el.attrib.get("id", "")
        if not uid:
            continue
        fails: list[float] = []
        for f_el in el.findall("fail"):
            try:
                fails.append(float(f_el.attrib.get("t", "0")))
            except ValueError:
                continue
        if fails:
            lockouts[uid] = fails
    return lockouts


def _render_lockouts_xml(lockouts: dict[str, list[float]]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-lockouts version="1">']
    for uid, fails in lockouts.items():
        if not uid or not fails:
            continue
        lines.append(f"  <user id={quoteattr(_strip_ctrl(uid))}>")
        for t in fails:
            lines.append(f"    <fail t={quoteattr(repr(float(t)))}/>")
        lines.append("  </user>")
    lines.append("</enterprise-lockouts>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _is_pool_key(key: str) -> bool:
    """Keys an outsider can create (typed names, directory entries, an administrator's per-network counters): these
    are the ones capped, and evicted (never while locked) when the cap is reached."""
    return not key.startswith("known:") and (key.startswith(("name:", "dn:")) or "|net:" in key)


def _horizon(lock_window: int, *, admin: bool) -> int:
    return max(lock_window, ADMIN_FAIL_HORIZON_S) if admin else lock_window


def _client_network(client: str) -> str:
    """The network a client's failures are counted under: its IPv4 /24 or IPv6 /64 (one site holds a whole one)."""
    raw = str(client or "")
    try:
        addr = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return raw[:128]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    prefix = 24 if isinstance(addr, ipaddress.IPv4Address) else 64
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))


def _net_key(key: str, client: str) -> str:
    """An administrator key's counter for one client network (fixed size)."""
    return f"{key}|net:" + hashlib.sha256(_client_network(client).encode("utf-8")).hexdigest()[:16]


def _client_address(client: str) -> str:
    """A client's own address (an IPv4-mapped IPv6 address as IPv4; scope dropped)."""
    raw = str(client or "")
    try:
        addr = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return raw[:128]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def _addr_key(key: str, client: str) -> str:
    """An administrator key's counter for one client address (fixed size; a `|net:` key, so it is capped, shed and
    cleared with the network counters)."""
    return f"{key}|net:a:" + hashlib.sha256(_client_address(client).encode("utf-8")).hexdigest()[:16]


def _marker_live(lockouts: dict[str, list[float]], marker: str, now: float) -> bool:
    return any(t > now - KNOWN_NETWORK_TTL_S for t in lockouts.get(marker, []))


def _device_key(key: str, device: str) -> str:
    """An administrator key's counter for one device marker (the browser cookie or app header a full sign-in gave;
    hashed, fixed size). Its `known:` form marks the device as having signed in to the account."""
    return f"{key}|net:d:" + hashlib.sha256(str(device or "").encode("utf-8")).hexdigest()[:16]


def _known_lane_key(acct: str) -> str:
    return acct + _KNOWN_LANE_SUFFIX


def _account_id(key: str, merged: list[dict] | None = None) -> str:
    """The account a lockout key counts for: a local key is the account id itself; a directory account's typed-name
    and entry keys map to its Hub account, so its account-wide ceiling and its known-network, known-address and
    known-device markers (written under the account id) are those of the account (F-067, F-068)."""
    if not key.startswith(("name:", "dn:")):
        return key
    try:
        users = merged if merged is not None else _load_merged_users()
    except Exception:  # noqa: BLE001 - unreadable: the key counts for itself
        return key
    for u in users:
        if u.get("source") != "ldap":
            continue
        if key == lockout_key_for_name(u.get("username") or "") or (
            u.get("external_id") and key == lockout_key_for_dn(u["external_id"])
        ):
            return u["id"]
    return key


def _admin_known_lane(client: str, policy: dict | None = None) -> bool:
    return _in_ranges(client, _allowlist_ranges(policy) + _lan_ranges())


def _admin_counter_keys(lockouts: dict[str, list[float]], key: str, client: str, policy: dict | None = None, *,
                        device: str = "", acct: str | None = None, count_account: bool = True,
                        now: float | None = None) -> list[str]:
    """The counters an administrator key's failure from `client` is recorded on: the key, the account (when the key
    is a directory name), the address, the device (a known one), the network (or an overflow counter) and, from the
    known lane, that lane's ceiling counter."""
    acct = acct or key
    now = time.time() if now is None else now
    out = [key]
    if count_account and acct != key:
        out.append(acct)
    if not client:
        return out
    out += [_addr_key(key, client), _net_counter_key(lockouts, key, client, policy)]
    if device and _marker_live(lockouts, "known:" + _device_key(acct, device), now):
        out.append(_device_key(key, device))
    if count_account and _admin_known_lane(client, policy):
        out.append(_known_lane_key(acct))
    return out


def _admin_refusal(lockouts: dict[str, list[float]], key: str, client: str, policy: dict | None, now: float,
                   lock_max: int, lock_window: int, *, device: str = "", acct: str | None = None) -> str | None:
    """Why a try at an administrator key from `client` is refused now ("address", "device", "network", "account"),
    or None.

    The one decision of every path (reserve, precheck, the read-only checks):
    - the address's own counter (`lock_max`), always;
    - a device marker that signed in to the account before (`device`): its own counter (`lock_max`), and it skips
      the network counter and both ceilings, as a known address does (F-068: a new address inside the
      administrator's network is not kept out by another host there);
    - the network counter (`ADMIN_PREFIX_FACTOR` x `lock_max`), unless the address or device is known;
    - the account-wide ceilings, unless the network, address or device is known: tries from the known lane (admin
      allow-list, web.lan) count against that lane's own growing delay (`ADMIN_KNOWN_LANE_CEILING`), every other
      try against `ADMIN_ACCOUNT_MAX_FAILS` per `ADMIN_ACCOUNT_WINDOW_S` over all the account's failures.
    Markers and ceilings are looked up under the account (`acct`, see `_account_id`). Without a client an
    administrator is never refused."""
    if not client:
        return None
    acct = acct or key
    horizon = _horizon(lock_window, admin=True)

    def live(k: str) -> list[float]:
        return [t for t in lockouts.get(k, []) if t > now - horizon]

    if _must_wait(live(_addr_key(key, client)), now, lock_max, admin=True):
        return "address"
    device_known = bool(device) and _marker_live(lockouts, "known:" + _device_key(acct, device), now)
    if device_known and _must_wait(live(_device_key(key, device)), now, lock_max, admin=True):
        return "device"
    known_here = device_known or _marker_live(lockouts, "known:" + _addr_key(acct, client), now)
    if not known_here:
        if _must_wait(live(_net_counter_key(lockouts, key, client, policy)), now, lock_max * ADMIN_PREFIX_FACTOR,
                      admin=True):
            return "network"
    if known_here or _marker_live(lockouts, "known:" + _net_key(acct, client), now):
        return None
    if _admin_known_lane(client, policy):
        if _must_wait(live(_known_lane_key(acct)), now, ADMIN_KNOWN_LANE_CEILING, admin=True):
            return "account"
        return None
    recent = [t for t in lockouts.get(acct, []) if t > now - ADMIN_ACCOUNT_WINDOW_S]
    if len(recent) >= ADMIN_ACCOUNT_MAX_FAILS:
        return "account"
    return None


# The device marker (P9, F-068): a full sign-in gives the browser a cookie (Setup Console) or the app a value it may
# send back in a header (kit API); a later try that carries it counts on its own counter and skips its network's.
DEVICE_COOKIE = "__Host-fk_device"
DEVICE_HEADER = "x-spoolwarden-device"
_DEVICE_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")


def new_device_marker() -> str:
    """A device marker for a client that has just fully signed in (a hint for the counters, never a credential)."""
    return secrets.token_urlsafe(24)


def clean_device_marker(raw: object) -> str:
    """The device marker a client sent, or "" when it sent none or a malformed one."""
    return raw if isinstance(raw, str) and _DEVICE_RE.fullmatch(raw) else ""


def _load_lockouts(path: Path, *, writable: bool = True) -> dict[str, list[float]]:
    """The lockout counters; an oversized or unreadable file is set aside (when writable) and read as empty.

    The counters are a rate limit, not an authorization: refusing every login (and `emergency-unlock`) because the
    file is damaged would be an outage anyone with write access could cause, so the file is reset and the reset is an
    audit event instead.
    """
    raw = _read_nofollow(path, max_bytes=_LOCKOUTS_MAX_BYTES + 1)
    try:
        if len(raw) > _LOCKOUTS_MAX_BYTES:
            raise UserError("lockouts file is too large")
        return _parse_lockouts_xml(raw)
    except UserError:
        if writable:
            try:
                safe_fs.rename(path, path.with_name(f"{path.name}.damaged-{int(time.time())}"))
            except OSError:
                pass
            try:
                from .. import event_sink

                event_sink.emit(
                    "enterprise.policy_changed",
                    {"type": "hub", "id": "lockouts"},
                    {"setting": "lockouts", "state": "reset_damaged"},
                    actor={"type": "hub", "id": "", "name": ""},
                )
            except safe_fs.LockWaitExpired:      # a root security write that gave up fails loudly (E9, E13)
                raise
            except Exception:  # noqa: BLE001 - the reset stands whatever the sink does
                pass
        return {}


def _is_account_key(key: str) -> bool:
    return not key.startswith(("name:", "dn:", "known:")) and "|net:" not in key


def _overflow_key(key: str) -> str:
    return key + "|net:*"


def _lan_overflow_key(key: str) -> str:
    """The overflow counter of networks inside the configured web.lan: they share one as other networks do (F-106),
    but not the outside networks' one, so a guesser outside cannot push the home networks onto a delayed counter."""
    return key + "|net:lan*"


def _is_overflow_key(key: str) -> bool:
    return key.endswith(("|net:*", "|net:lan*"))


def _lan_ranges() -> list:
    try:
        return list((config.load().get("web") or {}).get("lan") or [])
    except Exception:  # noqa: BLE001 - an unreadable config only loses the range rule
        return []


def _allowlist_ranges(policy: dict | None = None) -> list:
    """The admin allow-list alone (the explicit, administrator-chosen networks)."""
    try:
        pol = policy if policy is not None else load_policy()
        return list((pol.get("network") or {}).get("admin_allowlist") or [])
    except Exception:  # noqa: BLE001 - an unreadable policy only loses the range rule
        return []


def _net_counter_key(lockouts: dict[str, list[float]], key: str, client: str, policy: dict | None = None) -> str:
    """The counter an administrator key's failures from `client` go to: that network's own, or (once the account
    already counts `_MAX_NET_KEYS_PER_ACCOUNT` networks that never signed in) the shared per-account overflow counter.
    Only networks that never signed in share it: a network with a known-network marker, or inside the admin
    allow-list, always keeps its own counter (bounded by the marker cap and by configuration). Networks inside the
    configured web.lan share an overflow counter too (F-106: web.lan can span many /24s), their own one."""
    own = _net_key(key, client)
    if own in lockouts:
        return own
    known = "known:" + own
    if known in lockouts or _in_ranges(client, _allowlist_ranges(policy)):
        return own
    prefix = key + "|net:"
    count = sum(1 for k in lockouts if k.startswith(prefix) and not _is_overflow_key(k)
                and not k.startswith(prefix + "a:") and ("known:" + k) not in lockouts)
    if count < _MAX_NET_KEYS_PER_ACCOUNT:
        return own
    return _lan_overflow_key(key) if _in_ranges(client, _lan_ranges()) else _overflow_key(key)


def _known_lane_fails_cap() -> int:
    steps = max(0, math.ceil(math.log2(max(1.0, ADMIN_BACKOFF_CAP_S / max(1, ADMIN_BACKOFF_BASE_S)))))
    return ADMIN_KNOWN_LANE_CEILING + steps + 1


def _net_fails_cap(lock_max: int) -> int:
    """The failures a network (or overflow) counter keeps: enough for its back-off (after `ADMIN_PREFIX_FACTOR`
    times `lock_max`) to reach `ADMIN_BACKOFF_CAP_S`."""
    steps = max(0, math.ceil(math.log2(max(1.0, ADMIN_BACKOFF_CAP_S / max(1, ADMIN_BACKOFF_BASE_S)))))
    return lock_max * ADMIN_PREFIX_FACTOR + steps + 1


def _lockouts_size(lockouts: dict[str, list[float]]) -> int:
    """An upper bound of the rendered size of `lockouts` (see `_LOCKOUT_KEY_BYTES`)."""
    return 128 + sum(_LOCKOUT_KEY_BYTES + _LOCKOUT_FAIL_BYTES * len(v) for v in lockouts.values())


def _prune_lockouts(
    lockouts: dict[str, list[float]], now: float, lock_window: int, lock_max: int = 5,
) -> dict[str, list[float]]:
    """Drop expired failures and empty keys, cap each key's failures, cap the outsider-made keys, and keep the store
    under its soft size.

    Past the key cap the unlocked pool keys go first, oldest last failure first; a locked key (as many failures as the
    lock threshold within its horizon) is never evicted, so a spray of junk names cannot buy an amnesty.
    """
    out: dict[str, list[float]] = {}
    for key, fails in lockouts.items():
        if key.startswith("known:"):
            keep = KNOWN_NETWORK_TTL_S
        elif key.startswith("name:") and "|net:" not in key:
            keep = lock_window
        else:
            keep = max(lock_window, ADMIN_FAIL_HORIZON_S)
        cap = _MAX_FAILS_ACCOUNT_KEY if _is_account_key(key) else _MAX_FAILS_PER_KEY
        if "|net:" in key and "|net:a:" not in key and "|net:d:" not in key and not key.startswith("known:"):
            cap = max(cap, _net_fails_cap(lock_max))   # a network counter must reach its larger limit's cap
        elif key.endswith(_KNOWN_LANE_SUFFIX):
            cap = _known_lane_fails_cap()
        live = sorted(t for t in fails if t > now - keep)[-cap:]
        if live:
            out[key] = live
    pool = [k for k in out if _is_pool_key(k)]
    if len(pool) > _MAX_PREAUTH_KEYS:
        unlocked = sorted((k for k in pool if len(out[k]) < lock_max), key=lambda k: out[k][-1])
        for key in unlocked[: len(pool) - _MAX_PREAUTH_KEYS]:
            del out[key]
    size = _lockouts_size(out)
    if size > _LOCKOUTS_SOFT_BYTES:
        def _net(k: str) -> bool:
            return "|net:" in k and not k.startswith("known:") and not _is_overflow_key(k)

        unseen = [k for k in out if _net(k) and ("known:" + k) not in out]
        seen = [k for k in out if _net(k) and ("known:" + k) in out]
        names = [k for k in out if k.startswith(("name:", "dn:")) and "|net:" not in k and len(out[k]) < lock_max]
        for group in (unseen, seen, names):
            for key in sorted(group, key=lambda k: out[k][-1]):
                if size <= _LOCKOUTS_SOFT_BYTES:
                    break
                size -= _LOCKOUT_KEY_BYTES + _LOCKOUT_FAIL_BYTES * len(out[key])
                del out[key]
    return out


def _lock_limits(pol: dict | None = None) -> tuple[int, int]:
    pw_cfg = (pol if pol is not None else load_policy()).get("password", {})
    return int(pw_cfg.get("lock_max", 5)), int(pw_cfg.get("lock_window_s", 600))


def _must_wait(fails: list[float], now: float, lock_max: int, *, admin: bool) -> bool:
    """True when the next try is refused: a hard lock for an ordinary account, a growing delay for an administrator."""
    if len(fails) < lock_max:
        return False
    if not admin:
        return True
    delay = min(ADMIN_BACKOFF_CAP_S, ADMIN_BACKOFF_BASE_S * 2 ** min(len(fails) - lock_max, 30))
    return now < max(fails) + delay


def _tarpit_s(account_fails: int, lock_max: int) -> float:
    """The account-wide slow-down of an administrator under attack: it slows every try, it never refuses one."""
    return min(ADMIN_TARPIT_CAP_S, ADMIN_TARPIT_STEP_S * max(0, account_fails - lock_max))


def lockout_key_for_name(name: str) -> str:
    """The pre-authentication lockout key of a typed directory login name (normalized, hashed to a fixed size)."""
    norm = _strip_ctrl(name).strip().casefold()
    return "name:" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]


def lockout_key_for_dn(dn: str) -> str:
    """The lockout key of a resolved directory entry (its DN, case-insensitive, hashed to a fixed size)."""
    norm = _strip_ctrl(dn).strip().casefold()
    return "dn:" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]


def dummy_verify(password: object) -> None:
    """Spend the time of one password verification, so an early refusal looks like a wrong password."""
    _verify_password(password if isinstance(password, str) else "", _get_dummy_hash())


def reserve_attempt(
    key: str,
    *,
    admin: bool = False,
    policy: dict | None = None,
    legacy_fails: list[float] | tuple[float, ...] = (),
    client: str = "",
    sleep: bool = True,
    device: str = "",
    count_account: bool = True,
) -> float:
    """Atomically refuse a locked `key` or record a provisional failure for it; returns the failure's stamp.

    `device` is the client's device marker, if it sent one; `count_account=False` is for a second key of the same
    try (a directory entry after its typed name), so the account counts the try once.

    The caller verifies the secret after this and calls `refund_attempt` on success, so parallel tries can never all
    pass the check before the first failure is written. An administrator's delay is counted per client address,
    per client network and account-wide (`_admin_refusal`); the account-wide count also slows each try (tarpit).
    Without a client an administrator is never refused.
    When the pool of outsider-made keys is full of locked keys, a new key is not stored and the try falls back to the
    in-memory per-client limit.
    """
    lock_max, lock_window = _lock_limits(policy)
    path = _lockouts_path()
    tarpit = 0.0
    ceiling_reached = False
    with _locked_file(path):
        now = time.time()
        lockouts = _load_lockouts(path)
        if not lockouts.get(key) and legacy_fails:
            lockouts[key] = list(legacy_fails)
        horizon = _horizon(lock_window, admin=admin)
        if admin:
            acct = _account_id(key)
            if _admin_refusal(lockouts, key, client, policy, now, lock_max, lock_window, device=device,
                              acct=acct) is not None:
                raise AuthError("Invalid username or password", reason="locked")
            counters = _admin_counter_keys(lockouts, key, client, policy, device=device, acct=acct,
                                           count_account=count_account, now=now)
            decide = _net_counter_key(lockouts, key, client, policy) if client else ""
            account_recent = len([t for t in lockouts.get(acct, []) if t > now - ADMIN_ACCOUNT_WINDOW_S])
            lane_recent = len([t for t in lockouts.get(_known_lane_key(acct), []) if t > now - horizon])
            ceiling_reached = count_account and (
                account_recent + 1 == ADMIN_ACCOUNT_MAX_FAILS
                or (_known_lane_key(acct) in counters and lane_recent + 1 == ADMIN_KNOWN_LANE_CEILING)
            )
        else:
            decide = key
            counters = [key]
            fails = [t for t in lockouts.get(decide, []) if t > now - horizon]
            if _must_wait(fails, now, lock_max, admin=admin):
                raise AuthError("Invalid username or password", reason="locked")
        if admin:
            tarpit = _tarpit_s(len([t for t in lockouts.get(key, []) if t > now - horizon]), lock_max)
        added = [k for k in dict.fromkeys(counters) if k]
        taken = {t for k in added for t in lockouts.get(k, [])}
        while now in taken:   # two tries in one clock tick are two failures, and each refund finds its own stamp
            now = math.nextafter(now, math.inf)
        for k in added:
            lockouts[k] = sorted(set(lockouts.get(k, [])) | {now})
        pruned = _prune_lockouts(lockouts, now, lock_window, lock_max)
        if decide and decide not in pruned:
            # no room: every pool slot holds a locked key, and locks are never forgotten
            from . import sessions

            if sessions.check_ip_rate_limit(client or key, "lockout_overflow:" + decide, lock_max, lock_window) > 0:
                raise AuthError("Invalid username or password", reason="locked")
        _write_atomic(path, _render_lockouts_xml(pruned), 0o640)
    if ceiling_reached:
        # the account-wide ceiling is reached: networks that never signed in now wait (an audit event, for alerting)
        try:
            from .. import event_sink

            event_sink.emit(
                "auth.login_failed",
                {"type": "hub", "id": key},
                {"username": key, "method": "local", "ip": client, "reason": "account_ceiling"},
                actor={"type": "hub", "id": "", "name": ""},
            )
        except Exception:  # noqa: BLE001 - the ceiling holds whatever the sink does
            pass
    if tarpit > 0 and sleep:
        time.sleep(tarpit)
    return now


def account_lock(name: str) -> threading.Lock:
    """The per-account lock every login path holds across the administrator slow-down and the verification, so
    parallel tries against one account (from any number of networks) are verified one after another. Keyed on the
    lower-cased login name; separate from `authenticate_local`'s own lock, so a caller may hold it around that call
    (or around the root helper's, which takes that lock itself when it runs in the same process)."""
    key = _strip_ctrl(name).strip().lower()
    with _SLOT_LOCKS_GUARD:
        lock = _SLOT_LOCKS.get(key)
        if lock is None:
            if len(_SLOT_LOCKS) >= _AUTH_USER_LOCKS_MAX:
                for k in [k for k, v in _SLOT_LOCKS.items() if not v.locked()]:
                    del _SLOT_LOCKS[k]
            lock = threading.Lock()
            _SLOT_LOCKS[key] = lock
        return lock


def client_network(client: str) -> str:
    """The network a client's failures are counted under (IPv4 /24, IPv6 /64)."""
    return _client_network(client)


def _known_key(user_id: str, client: str) -> str:
    """The marker that `client`'s network had a successful login for `user_id` (kept in lockouts.xml, the login state)."""
    return f"known:{user_id}|net:" + hashlib.sha256(_client_network(client).encode("utf-8")).hexdigest()[:16]


def _known_addr_key(user_id: str, client: str) -> str:
    """The marker that `client`'s own address had a successful login for `user_id`."""
    return "known:" + _addr_key(user_id, client)


def remember_network(user_id: str, client: str, device: str = "") -> None:
    """A login of `user_id` from `client` has fully succeeded: its network, its address and (if it sent one) its
    device marker are known for the account from now on."""
    if not user_id or not client:
        return
    path = _lockouts_path()
    prefix = f"known:{user_id}|net:"
    try:
        with _locked_file(path):
            now = time.time()
            lockouts = _load_lockouts(path)
            lockouts[_known_key(user_id, client)] = [now]
            lockouts[_known_addr_key(user_id, client)] = [now]
            if device:
                lockouts["known:" + _device_key(user_id, device)] = [now]
            nets = sorted((k for k in lockouts if k.startswith(prefix) and not k.startswith((prefix + "a:", prefix + "d:"))),
                          key=lambda k: lockouts[k][-1])
            addrs = sorted((k for k in lockouts if k.startswith(prefix + "a:")), key=lambda k: lockouts[k][-1])
            devs = sorted((k for k in lockouts if k.startswith(prefix + "d:")), key=lambda k: lockouts[k][-1])
            for k in (nets[:-MAX_KNOWN_NETWORKS_PER_USER] + addrs[:-MAX_KNOWN_ADDRESSES_PER_USER]
                      + devs[:-MAX_KNOWN_ADDRESSES_PER_USER]):
                del lockouts[k]
            lock_max, lock_window = _lock_limits()
            _write_atomic(path, _render_lockouts_xml(_prune_lockouts(lockouts, now, lock_window, lock_max)), 0o640)
    except OSError:
        pass


def _in_ranges(client: str, ranges) -> bool:
    try:
        addr = ipaddress.ip_address(str(client or "").split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for raw in ranges or ():
        try:
            if addr in ipaddress.ip_network(str(raw).strip(), strict=False):
                return True
        except ValueError:
            continue
    return False


def login_precheck(*, name: str = "", user_id: str = "", client: str = "",
                   policy: dict | None = None, device: str = "") -> tuple[bool, str]:
    """`(refuse, lane)` for a try at the account(s) named `name` (or `user_id`) from `client`, read-only.

    `refuse`: the try would be refused anyway (an ordinary account or typed name locked, or an administrator delay
    of `_admin_refusal` running), so it is answered before it queues. `lane` (see `login_gate`): "proven" when the
    network had a successful login for the account within `KNOWN_NETWORK_TTL_S`, "known" when it is inside the admin
    allow-list or the configured web.lan, else "unknown".
    """
    pol = policy if policy is not None else load_policy()
    lock_max, lock_window = _lock_limits(pol)
    clean_name = _strip_ctrl(name).strip().lower()
    keys: list[tuple[str, bool]] = []
    ids: list[str] = []
    accts: dict[str, str] = {}
    for u in _load_merged_users():
        if (user_id and u["id"] == user_id) or (clean_name and u["username"].lower() == clean_name):
            admin = _is_admin_role(u.get("role", ""))
            ids.append(u["id"])
            keys.append((u["id"], admin))
            if u.get("source") == "ldap":
                keys.append((lockout_key_for_name(u["username"]), admin))
                accts[lockout_key_for_name(u["username"])] = u["id"]
    if not keys and clean_name:
        keys.append((lockout_key_for_name(clean_name), False))
    path = _lockouts_path()
    try:
        with _locked_file(path, readonly=True):
            lockouts = _load_lockouts(path, writable=False)
    except OSError:
        return False, "unknown"
    now = time.time()
    refuse = False
    for key, admin in keys:
        if admin:
            if _admin_refusal(lockouts, key, client, pol, now, lock_max, lock_window, device=device,
                              acct=accts.get(key, key)) is not None:
                refuse = True
            continue
        fails = [t for t in lockouts.get(key, []) if t > now - _horizon(lock_window, admin=admin)]
        if _must_wait(fails, now, lock_max, admin=admin):
            refuse = True
    lane = "unknown"
    if client and any(t > now - KNOWN_NETWORK_TTL_S for uid in ids for t in lockouts.get(_known_key(uid, client), [])):
        lane = "proven"
    elif client:
        ranges = list((pol.get("network") or {}).get("admin_allowlist") or [])
        try:
            ranges += list((config.load().get("web") or {}).get("lan") or [])
        except Exception:  # noqa: BLE001 - an unreadable config only loses the range rule
            pass
        if _in_ranges(client, ranges):
            lane = "known"
    return refuse, lane


def tarpit_seconds(*, name: str = "", user_id: str = "", policy: dict | None = None) -> float:
    """The account-wide slow-down owed before the next try at an administrator account (by login name or id); 0 for
    any other account. The caller sleeps it on the event loop inside the account's gate (`login_gate`)."""
    clean = _strip_ctrl(name).strip().lower()
    keys: list[str] = []
    for u in _load_merged_users():
        if (user_id and u["id"] == user_id) or (clean and u["username"].lower() == clean):
            if _is_admin_role(u.get("role", "")):
                keys.append(u["id"])
                keys.append(lockout_key_for_name(u["username"]))
    if not keys:
        return 0.0
    lock_max, lock_window = _lock_limits(policy)
    path = _lockouts_path()
    try:
        with _locked_file(path, readonly=True):
            lockouts = _load_lockouts(path, writable=False)
    except OSError:
        return 0.0
    now = time.time()
    horizon = _horizon(lock_window, admin=True)
    worst = max(len([t for t in lockouts.get(k, []) if t > now - horizon]) for k in keys)
    return _tarpit_s(worst, lock_max)


def refund_attempt(key: str, stamp: float | None, *, clear: bool = False, client: str = "") -> None:
    """Take back the provisional failure `stamp` of `key` (the secret was right); `clear` drops every failure of it.

    With `client`, the same is done to that client address's and network's counters of the key (an administrator's);
    the other networks' counters are left as they are. For an administrator `clear` drops only the address's own
    counter: the account-wide and network counters hold other clients' failures too, so they give back this try
    only (a success never resets the budget of the networks guessing at the account)."""
    admin = bool(client) and _key_is_admin(key)
    acct = _account_id(key) if admin else key
    own = {key, _net_key(key, client), _addr_key(key, client)} if client else {key}
    if admin:
        own = {_addr_key(key, client)}
    path = _lockouts_path()
    with _locked_file(path):
        lockouts = _load_lockouts(path)
        changed = False
        # every counter of this key and its account that this try was recorded on (each try's stamp is unique)
        family = [k for k in lockouts if k in (key, acct, _known_lane_key(acct)) or k.startswith(key + "|net:")]
        for k in family:
            fails = lockouts.get(k)
            if not fails:
                continue
            if clear and k in own:   # a shared counter only gives back this try
                del lockouts[k]
                changed = True
            elif stamp in fails:
                fails.remove(stamp)
                if not fails:
                    del lockouts[k]
                changed = True
        if changed:
            _write_atomic(path, _render_lockouts_xml(lockouts), 0o640)


def clear_attempts(key: str, client: str = "", stamp: float | None = None) -> None:
    """Drop every recorded failure of `key` (a full login, every factor included, has completed); `stamp`, this
    try's own reservation, is given back from the shared counters too."""
    try:
        refund_attempt(key, stamp, clear=True, client=client)
    except OSError:
        pass


def _key_is_admin(key: str) -> bool:
    """Whether a lockout key counts for an administrator account (its id, or a directory account's name or entry)."""
    try:
        merged = _load_merged_users()
    except Exception:  # noqa: BLE001 - unknown: treated as an administrator's (shared counters are never wiped)
        return True
    for u in merged:
        if not _is_admin_role(u.get("role", "")):
            continue
        if key == u["id"] or key == lockout_key_for_name(u.get("username") or ""):
            return True
        if u.get("source") == "ldap" and u.get("external_id") and key == lockout_key_for_dn(u["external_id"]):
            return True
    return False


def authenticate_ldap_locked(
    username: str,
    password: str,
    cfg: dict,
    *,
    bind_pw: str = "",
    ca_pem: str = "",
    policy: dict | None = None,
    client: str = "",
    tarpit: bool = True,
    device: str = "",
) -> tuple[dict, list[tuple[str, float]]]:
    """An LDAP sign-in under the Hub's own lockout; returns `(directory entry, reservations)`.

    Two counters, each reserved before the password is tried: one on the normalized typed name (so names no Hub
    account has yet are counted too) and one on the resolved DN (so aliases of one entry share a counter). A failed
    directory try never counts against a local account of the same name. The caller passes the reservations to
    `clear_reservations` once the whole login has succeeded; on any failure they stay as failures.
    """
    from . import ldap_auth

    if len(username or "") > MAX_USERNAME_LEN:
        dummy_verify(password)
        raise AuthError("Invalid username or password", reason="bad_input")
    merged = _load_merged_users()
    clean_name = _strip_ctrl(username).strip().lower()
    with account_lock(clean_name):
        held: list[threading.Lock] = []
        try:
            return _authenticate_ldap_locked(
                username, password, cfg, bind_pw, ca_pem, policy, client, merged, clean_name, held, ldap_auth, tarpit,
                device,
            )
        finally:
            for lock in held:
                lock.release()


def _authenticate_ldap_locked(
    username, password, cfg, bind_pw, ca_pem, policy, client, merged, clean_name, held, ldap_auth, tarpit=True,
    device="",
) -> tuple[dict, list[tuple[str, float]]]:
    name_admin = any(u["username"].lower() == clean_name and _is_admin_role(u.get("role", "")) for u in merged)
    name_key = lockout_key_for_name(username)
    reservations: list[tuple[str, float]] = []
    try:
        reservations.append((name_key, reserve_attempt(
            name_key, admin=name_admin, policy=policy, client=client, sleep=tarpit, device=device,
        )))
    except AuthError:
        dummy_verify(password)
        raise

    def _before_bind(user_dn: str) -> None:
        dn_key = lockout_key_for_dn(user_dn)
        dn_lock = _auth_lock_for(dn_key)
        if dn_lock not in held:
            dn_lock.acquire()
            held.append(dn_lock)
        dn_admin = any(
            u.get("source") == "ldap"
            and lockout_key_for_dn(federated_subject(u)) == dn_key
            and _is_admin_role(u.get("role", ""))
            for u in merged
        )
        try:
            reservations.append((dn_key, reserve_attempt(
                dn_key, admin=dn_admin, policy=policy, client=client, sleep=tarpit, device=device, count_account=False,
            )))
        except AuthError:
            refund_attempt(name_key, reservations[0][1], client=client)
            dummy_verify(password)
            raise

    try:
        ext = ldap_auth.authenticate_ldap(
            username, password, cfg, bind_pw=bind_pw, ca_pem=ca_pem, before_bind=_before_bind,
        )
    except ldap_auth.LdapError as exc:
        raise AuthError("Invalid username or password", reason="ldap_error") from exc
    return ext, reservations


def directory_lookup_only(username: str, policy: dict | None = None) -> None:
    """With LDAP on, spend a directory search for `username` (no password sent): a login that stops at a local
    account then costs the same directory round trip as one that falls through to the directory."""
    from . import ldap_auth

    pol = policy if policy is not None else load_policy()
    if not (pol.get("toggles") or {}).get("ldap_sso"):
        return
    try:
        bind_pw = get_secret("ldap_bind_pw") or ""
        ca_pem = get_secret("ca_bundle") or ""
    except Exception:  # noqa: BLE001 - timing filler only
        return
    ldap_auth.lookup_only(username, pol.get("ldap") or {}, bind_pw=bind_pw, ca_pem=ca_pem)


def clear_reservations(reservations: list[tuple[str, float]], client: str = "") -> None:
    """A login has fully succeeded: drop every failure recorded under the keys it reserved."""
    for key, stamp in reservations:
        clear_attempts(key, client, stamp)


def _active_admin_count(users: list[dict], *, exclude_id: str | None = None) -> int:
    return sum(
        1
        for u in users
        if u["id"] != exclude_id and u.get("active", True) and u.get("role") == "administrator"
    )


def _admin_login_path_lost(remaining: list[dict]) -> bool:
    """True when, under the current policy, no active administrator in `remaining` could sign in."""
    from .policy import admin_login_lost

    return admin_login_lost(load_policy()["toggles"], remaining)


def _require_admin_login_path(remaining: list[dict]) -> None:
    """Refuse a change that would leave no active administrator able to sign in under the current policy."""
    if _admin_login_path_lost(remaining):
        raise UserError("Cannot leave no active administrator who can sign in with an enabled method")


def _check_admin_removal(target: dict, merged: list[dict], deprovision: bool, *, deleting: bool) -> bool:
    """Guard the removal of an active administrator. A Hub change is refused when it would remove the last one or
    the last one able to sign in. Deprovisioning by the directory (SCIM, LDAP sync) always goes through; the
    return value says whether it took the last admin sign-in away, so the caller raises the alarm."""
    remaining = [u for u in merged if u["id"] != target["id"]]
    if not deprovision:
        if _active_admin_count(merged, exclude_id=target["id"]) == 0:
            raise UserError(
                "Cannot delete the last active administrator" if deleting
                else "Cannot demote or disable the last active administrator"
            )
        _require_admin_login_path(remaining)
        return False
    return _active_admin_count(merged, exclude_id=target["id"]) == 0 or _admin_login_path_lost(remaining)


def _alarm_admin_login_lost(target: dict, reason: str) -> None:
    """Directory deprovisioning removed the last administrator able to sign in: a bad security event (SIEM,
    activity log). The way back is the root command line: `spoolwarden enterprise enable-local-accounts`."""
    from .. import event_sink

    event_sink.emit(
        "enterprise.admin_login_lost",
        {"type": "hub", "id": target.get("username") or target.get("id", "")},
        {"target": target.get("username") or target.get("id", ""), "reason": reason},
    )


def list_users() -> list[dict]:
    """Return all user accounts (without password hashes)."""
    return [_public_user(u) for u in _load_merged_users()]


def get_user(user_id: str) -> dict | None:
    """Return a user account by id, or None."""
    for u in _load_merged_users():
        if u["id"] == user_id:
            return _public_user(u)
    return None


def get_by_username(username: str) -> dict | None:
    """Return a user account by case-insensitive username, or None."""
    clean = (username or "").strip().lower()
    if not clean:
        return None
    for u in _load_merged_users():
        if u["username"].lower() == clean:
            return _public_user(u)
    return None


def create_user(
    username: str,
    role: str,
    password: str | None = None,
    display_name: str = "",
    email: str = "",
    source: str = "local",
    external_id: str = "",
    must_change_password: bool = False,
    active: bool = True,
) -> dict:
    """Create a new local or external user account (`active=False`: made disabled, in the same one write)."""
    clean_user = _strip_ctrl(username).strip()
    if not clean_user:
        raise UserError("Username cannot be empty")
    if len(clean_user) > MAX_USERNAME_LEN:
        raise UserError(f"Username must be at most {MAX_USERNAME_LEN} characters")
    if source not in VALID_SOURCES:
        raise UserError(f"Invalid user source: {source!r}")
    clean_role = _strip_ctrl(role).strip()
    if not clean_role:
        raise UserError("Role cannot be empty")

    pw_hash = ""
    if password is not None:
        pw_cfg = load_policy().get("password", {})
        _validate_new_password(password, pw_cfg, username=clean_user)
        pw_hash = _hash_password(password)

    now = _now_iso()
    etc_path = _users_path()
    ext_path = _ext_users_path()
    is_local = source == "local"
    target_path = etc_path if is_local else ext_path
    other_path = ext_path if is_local else etc_path
    other_users = _read_users_file(other_path)
    try:
        with _locked_file(target_path):
            users = _parse_users_xml(_read_nofollow(target_path))
            if any(u["username"].lower() == clean_user.lower() for u in users) or any(
                u["username"].lower() == clean_user.lower() for u in other_users
            ):
                raise UserError(f"Username {clean_user!r} already exists")
            user = {
                "id": f"usr_{secrets.token_hex(8)}",
                "username": clean_user,
                "role": clean_role,
                "display_name": _strip_ctrl(display_name),
                "email": _strip_ctrl(email),
                "source": source,
                "external_id": _strip_ctrl(external_id),
                "active": active is not False,
                "must_change_password": bool(must_change_password),
                "password_hash": pw_hash,
                "password_changed_at": now if pw_hash else "",
                "mfa_enabled": False,
                "mfa_secret_enc": "",
                "mfa_recovery_hashes": "",
                "mfa_last_step": 0,
                "created_at": now,
                "updated_at": now,
                "last_login_at": "",
                "fails": [],
                "password_history": [],
            }
            users.append(user)
            _write_atomic(target_path, _render_users_xml(users), 0o640)
            return _public_user(user)
    except OSError as exc:
        if is_local and _is_rofs_error(exc):
            raise UserError("User store is read-only; modify this account from the Hub Setup Console") from exc
        raise


def update_user(
    user_id: str,
    *,
    role: str | None = None,
    display_name: str | None = None,
    email: str | None = None,
    active: bool | None = None,
    must_change_password: bool | None = None,
    disabled_by: str = "hub",
    deprovision: bool = False,
) -> dict:
    """Update user metadata or role; refuses demoting or disabling the last active administrator.

    `disabled_by` records who turned the account off (`hub`, `scim`, `ldap_sync`), so SCIM can only turn back on
    an account that SCIM turned off. `deprovision=True` (SCIM or LDAP sync removing a leaver) is never refused by
    the keep-an-administrator guards; taking the last admin sign-in away then raises a bad security event.
    """
    etc_path = _users_path()
    ext_path = _ext_users_path()
    target: dict | None = None
    new_active = True
    role_changed = False
    admin_lost = [False]

    def _apply_update(users: list[dict], path: Path, merged_for_admin: list[dict]) -> dict | None:
        nonlocal new_active, role_changed
        found = next((u for u in users if u["id"] == user_id), None)
        if found is None:
            return None
        new_role = str(role).strip() if role is not None else found["role"]
        new_active = bool(active) if active is not None else found["active"]
        was_active_admin = found["active"] and found["role"] == "administrator"
        will_be_active_admin = new_active and new_role == "administrator"
        if was_active_admin and not will_be_active_admin:
            admin_lost[0] = _check_admin_removal(found, merged_for_admin, deprovision, deleting=False)
        role_changed = new_role != found["role"]
        if found["active"] and not new_active:
            found["disabled_by"] = _strip_ctrl(disabled_by) or "hub"
        elif new_active:
            found["disabled_by"] = ""
        found["role"] = new_role
        found["active"] = new_active
        if display_name is not None:
            found["display_name"] = _strip_ctrl(str(display_name))
        if email is not None:
            found["email"] = _strip_ctrl(str(email))
        if must_change_password is not None:
            found["must_change_password"] = bool(must_change_password)
        found["updated_at"] = _now_iso()
        try:
            _write_atomic(path, _render_users_xml(users), 0o640)
        except OSError as exc:
            if _is_rofs_error(exc):
                raise UserError("User store is read-only; modify this account from the Hub Setup Console") from exc
            raise
        return found

    with _locked_file(ext_path, readonly=True):
        in_ext = any(u["id"] == user_id for u in _parse_users_xml(_read_nofollow(ext_path)))

    if in_ext:
        with _locked_file(ext_path):
            ext_users = _parse_users_xml(_read_nofollow(ext_path))
            target = _apply_update(ext_users, ext_path, _read_users_file(etc_path) + ext_users)
    else:
        try:
            with _locked_file(etc_path):
                etc_users = _parse_users_xml(_read_nofollow(etc_path))
                target = _apply_update(etc_users, etc_path, etc_users + _read_users_file(ext_path))
        except OSError as exc:
            if _is_rofs_error(exc):
                raise UserError("User store is read-only; modify this account from the Hub Setup Console") from exc
            raise

    if target is None:
        raise UserError(f"User {user_id!r} not found")
    if (active is not None and not new_active) or role_changed:
        from . import sessions

        try:
            sessions.revoke_user_sessions(user_id)
        except OSError:
            # setup_helper runs with ProtectSystem=strict where /var/lib/filament-kit is read-only;
            # enterprise_tab.py in filament-kit.service handles session revocation.
            pass
    if active is not None and not new_active:
        _disable_owned_service_accounts(user_id, target.get("username", ""))
    if admin_lost[0]:
        _alarm_admin_login_lost(target, disabled_by or "deprovisioned")
    return _public_user(target)


def _disable_owned_service_accounts(user_id: str, username: str = "") -> None:
    """Disable the service accounts `user_id` owns (recorded in the state folder, writable by every process).
    Should that fail, tokens of a gone or inactive owner are still refused at verification."""
    from . import service_accounts

    try:
        service_accounts.disable_owned_by(user_id, username)
    except (OSError, service_accounts.ServiceAccountError):
        pass


def delete_user(user_id: str, *, deprovision: bool = False) -> None:
    """Delete a user account; refuses deleting the last active administrator unless `deprovision` (SCIM)."""
    admin_lost = False
    etc_path = _users_path()
    ext_path = _ext_users_path()

    with _locked_file(ext_path, readonly=True):
        in_ext = any(u["id"] == user_id for u in _parse_users_xml(_read_nofollow(ext_path)))

    if in_ext:
        with _locked_file(ext_path):
            ext_users = _parse_users_xml(_read_nofollow(ext_path))
            target = next((u for u in ext_users if u["id"] == user_id), None)
            if target is None:
                raise UserError(f"User {user_id!r} not found")
            merged = _read_users_file(etc_path) + ext_users
            if target["active"] and target["role"] == "administrator":
                admin_lost = _check_admin_removal(target, merged, deprovision, deleting=True)
            ext_users = [u for u in ext_users if u["id"] != user_id]
            _write_atomic(ext_path, _render_users_xml(ext_users), 0o640)
    else:
        try:
            with _locked_file(etc_path):
                etc_users = _parse_users_xml(_read_nofollow(etc_path))
                target = next((u for u in etc_users if u["id"] == user_id), None)
                if target is None:
                    raise UserError(f"User {user_id!r} not found")
                merged = etc_users + _read_users_file(ext_path)
                if target["active"] and target["role"] == "administrator":
                    admin_lost = _check_admin_removal(target, merged, deprovision, deleting=True)
                etc_users = [u for u in etc_users if u["id"] != user_id]
                _write_atomic(etc_path, _render_users_xml(etc_users), 0o640)
        except OSError as exc:
            if _is_rofs_error(exc):
                raise UserError("User store is read-only; modify this account from the Hub Setup Console") from exc
            raise
    from . import sessions

    try:
        sessions.revoke_user_sessions(user_id)
    except OSError:
        # setup_helper runs with ProtectSystem=strict where /var/lib/filament-kit is read-only;
        # enterprise_tab.py in filament-kit.service handles session revocation.
        pass
    _disable_owned_service_accounts(user_id, target.get("username", ""))
    if admin_lost:
        _alarm_admin_login_lost(target, "scim_deleted")
    prune_user_mfa(user_id)


def prune_user_mfa(user_id: str) -> None:
    """Drop a deleted account's MFA state and enrolment code, so neither outlives it nor grows the state files."""
    from . import mfa

    mfa_path = _mfa_state_path()
    try:
        with _locked_file(mfa_path):
            state = load_mfa_state_locked(mfa_path)
            if state.pop(user_id, None) is not None:
                _write_atomic(mfa_path, _render_mfa_state_xml(state), 0o640)
    except (OSError, MfaStateError):
        # read-only for setup_helper (enterprise_tab.py prunes in filament-kit.service); a corrupt file is left as
        # it is, so its other entries stay refused rather than rewritten
        pass
    try:
        mfa.drop_enrol_code(user_id)
    except OSError:
        pass


def set_password(
    user_id: str,
    password: str,
    min_length: int | None = None,
    *,
    keep_session_id: str | None = None,
) -> None:
    """Set or replace a user's local password, enforcing policy and revoking other sessions."""
    pw_cfg = load_policy().get("password", {})
    history_count = max(0, int(pw_cfg.get("history_count", 5)))
    path = _users_path()
    with _locked_file(path):
        users = _parse_users_xml(_read_nofollow(path))
        target = next((u for u in users if u["id"] == user_id), None)
        if target is None:
            raise UserError(f"User {user_id!r} not found")
        recent_hashes = (
            ([target["password_hash"]] if target.get("password_hash") else [])
            + list(target.get("password_history", []))
        )
        _validate_new_password(
            password,
            pw_cfg,
            min_len_override=min_length,
            history_hashes=recent_hashes,
            username=target["username"],
        )
        pw_hash = _hash_password(password)
        if target.get("password_hash") and history_count > 0:
            new_history = [target["password_hash"]] + list(target.get("password_history", []))
            target["password_history"] = new_history[:history_count]
        elif history_count == 0:
            target["password_history"] = []
        now = _now_iso()
        target["password_hash"] = pw_hash
        target["password_changed_at"] = now
        target["must_change_password"] = False
        target["fails"] = []
        target["updated_at"] = now
        _write_atomic(path, _render_users_xml(users), 0o640)

    try:
        clear_user_fails(user_id)
    except OSError:
        pass

    from . import sessions

    try:
        sessions.revoke_user_sessions(user_id, except_session_id=keep_session_id)
        sessions.sync_user_sessions(user_id, must_change_password=False)
    except OSError:
        pass


def authenticate_local(
    username: str,
    password: str,
    policy: dict | None = None,
    *,
    record_lockout: bool = True,
    check_lockout: bool = True,
    client: str = "",
    tarpit: bool = True,
    device: str = "",
) -> dict:
    """Authenticate a local user with constant-time dummy verification and per-user lockout.

    With `record_lockout` the try is reserved as a failure before the password is checked and refunded when it is
    right; the account's earlier failures are cleared only when no second factor is still to come (an MFA-enrolled
    account's failures are cleared by the caller once the code is verified). `check_lockout=False` is for a caller
    that has already reserved the try itself. A corrupt MFA state file refuses every local password login.
    """
    pol = policy if policy is not None else load_policy()
    if not pol.get("toggles", {}).get("local_accounts", True):
        raise AuthError("Local account authentication is disabled", reason="local_disabled")
    lock_max, lock_window = _lock_limits(pol)

    clean_user = (username or "").strip().lower()
    pw_str = password if isinstance(password, str) else ""
    if not clean_user or not pw_str:
        dummy_verify(pw_str)
        raise AuthError("Invalid username or password", reason="bad_input")

    users_path = _users_path()
    lockouts_path = _lockouts_path()
    _migrate_mfa_markers_once()
    with _auth_lock_for(clean_user):
        now = time.time()
        fail_reason: str | None = None
        user_id = ""
        stored_hash = ""
        is_admin = False
        mfa_marker = False
        legacy_fails: list[float] = []
        with _locked_file(users_path, readonly=True):
            users = _parse_users_xml(_read_nofollow(users_path))
            target = next((u for u in users if u["username"].lower() == clean_user), None)
            if target is None:
                fail_reason = "not_found"
            elif not target["active"]:
                fail_reason = "inactive"
            elif target["source"] != "local":
                fail_reason = "non_local"
            elif not target["password_hash"]:
                fail_reason = "no_password"
            else:
                user_id = target["id"]
                stored_hash = target["password_hash"]
                is_admin = _is_admin_role(target.get("role", ""))
                mfa_marker = bool(target.get("mfa_enabled"))
                legacy_fails = list(target.get("fails", []))

        mfa_entry: dict = {}
        if fail_reason is None:
            try:
                state = _read_mfa_state_file(_mfa_state_path(), strict=True)
                # the account record says a factor was enrolled: a store that no longer has the account is damage
                if mfa_marker and user_id not in state:
                    raise MfaStateError("MFA state of an enrolled account is missing")
                mfa_entry = state.get(user_id) or {}
            except MfaStateError:
                fail_reason = "mfa_state_unreadable"
                _emit_mfa_state_unreadable(clean_user)
        mfa_enrolled = bool(mfa_entry.get("mfa_enabled"))

        stamp: float | None = None
        if fail_reason is None and check_lockout:
            if record_lockout:
                try:
                    stamp = reserve_attempt(
                        user_id, admin=is_admin, policy=pol, legacy_fails=legacy_fails, client=client, sleep=tarpit,
                        device=device,
                    )
                except AuthError:
                    fail_reason = "locked"
            else:
                try:
                    with _locked_file(lockouts_path, readonly=True):
                        lockouts = _load_lockouts(lockouts_path, writable=False)
                except OSError:
                    lockouts = {}
                if is_admin:
                    if _admin_refusal(lockouts, user_id, client, pol, now, lock_max, lock_window,
                                      device=device) is not None:
                        fail_reason = "locked"
                else:
                    raw_fails = lockouts.get(user_id, []) or legacy_fails
                    fails = [t for t in raw_fails if t > now - _horizon(lock_window, admin=is_admin)]
                    if _must_wait(fails, now, lock_max, admin=is_admin):
                        fail_reason = "locked"

        if fail_reason is not None:
            dummy_verify(pw_str)
            raise AuthError("Invalid username or password", reason=fail_reason)

        ok = _verify_password(pw_str, stored_hash)
        if not ok:
            raise AuthError("Invalid username or password", reason="bad_password")
        if stamp is not None:
            refund_attempt(user_id, stamp, clear=not mfa_enrolled, client=client)

        login_ts = _now_iso()
        target_user: dict | None = None
        try:
            with _locked_file(users_path):
                users = _parse_users_xml(_read_nofollow(users_path))
                target = next((u for u in users if u["id"] == user_id), None)
                if target is None:
                    raise AuthError("Invalid username or password", reason="not_found")
                if not target["active"]:
                    raise AuthError("Invalid username or password", reason="inactive")
                target["fails"] = []
                target["last_login_at"] = login_ts
                # keep the account record's MFA marker in step with the store (written where /etc is writable)
                target["mfa_enabled"] = mfa_enrolled
                _write_atomic(users_path, _render_users_xml(users), 0o640)
                target_user = copy.deepcopy(target)
                marker_current = True
        except OSError:
            with _locked_file(users_path, readonly=True):
                users = _parse_users_xml(_read_nofollow(users_path))
                target = next((u for u in users if u["id"] == user_id), None)
                if target is None:
                    raise AuthError("Invalid username or password", reason="not_found")
                if not target["active"]:
                    raise AuthError("Invalid username or password", reason="inactive")
                target_user = copy.deepcopy(target)
                target_user["last_login_at"] = login_ts
                marker_current = bool(target.get("mfa_enabled")) == mfa_enrolled

        for k in ("mfa_enabled", "mfa_secret_enc", "mfa_recovery_hashes", "mfa_last_step"):
            if k in mfa_entry:
                target_user[k] = mfa_entry[k]
        out = _public_user(target_user)
        # False when the account record's MFA marker disagrees with the store and could not be written here (the kit
        # service cannot write /etc): the caller then has the root helper repeat the check, which writes it
        out["mfa_marker_current"] = marker_current
        return out


_MFA_MARKERS_MIGRATED = False


def migrate_mfa_markers() -> int:
    """Set the account record's MFA marker on every local account the MFA store shows enrolled (accounts enrolled
    before the marker existed). Needs a readable store and a writable users.xml (the root helper or root command
    line); returns how many were set, 0 when that is not possible here."""
    try:
        state = _read_mfa_state_file(_mfa_state_path(), strict=True)
    except (MfaStateError, OSError):
        return 0
    enrolled = {uid for uid, entry in state.items() if entry.get("mfa_enabled")}
    if not enrolled:
        return 0
    path = _users_path()
    try:
        with _locked_file(path):
            users = _parse_users_xml(_read_nofollow(path))
            count = 0
            for u in users:
                if u["id"] in enrolled and u.get("source") == "local" and not u.get("mfa_enabled"):
                    u["mfa_enabled"] = True
                    count += 1
            if count:
                _write_atomic(path, _render_users_xml(users), 0o640)
            return count
    except (OSError, UserError):
        return 0


def _migrate_mfa_markers_once() -> None:
    """The one-time marker migration, run when this process first authenticates a local account."""
    global _MFA_MARKERS_MIGRATED
    if _MFA_MARKERS_MIGRATED:
        return
    _MFA_MARKERS_MIGRATED = True
    migrate_mfa_markers()


def check_lockout(username: str, client: str = "") -> None:
    """Raise `AuthError(..., reason='locked')` if `username` currently exceeds the lockout threshold.

    An administrator is never hard-locked: past the threshold it is refused only while its back-off delay runs.
    """
    clean_user = (username or "").strip().lower()
    if not clean_user:
        return
    lock_max, lock_window = _lock_limits()
    lockouts_path = _lockouts_path()
    with _auth_lock_for(clean_user):
        users = _load_merged_users()
        target = next((u for u in users if u["username"].lower() == clean_user), None)
        if target is None:
            return
        user_id = target["id"]
        legacy_fails = list(target.get("fails", []))
        now = time.time()
        is_admin = _is_admin_role(target.get("role", ""))
        try:
            with _locked_file(lockouts_path, readonly=True):
                lockouts = _load_lockouts(lockouts_path, writable=False)
        except OSError:
            lockouts = {}
        if is_admin:
            if _admin_refusal(lockouts, user_id, client, None, now, lock_max, lock_window) is not None:
                raise AuthError("Invalid username or password", reason="locked")
            return
        raw_fails = lockouts.get(user_id, []) or legacy_fails
        fails = [t for t in raw_fails if t > now - _horizon(lock_window, admin=is_admin)]
        if _must_wait(fails, now, lock_max, admin=is_admin):
            raise AuthError("Invalid username or password", reason="locked")


def record_auth_failure(username: str, client: str = "") -> None:
    """Record a failed authentication attempt for `username` in `lockouts.xml`."""
    clean_user = (username or "").strip().lower()
    if not clean_user:
        return
    pw_cfg = load_policy().get("password", {})
    lock_window = int(pw_cfg.get("lock_window_s", 600))
    lockouts_path = _lockouts_path()
    with _auth_lock_for(clean_user):
        users = _load_merged_users()
        target = next((u for u in users if u["username"].lower() == clean_user), None)
        if target is None:
            return
        user_id = target["id"]
        legacy_fails = list(target.get("fails", []))
        now = time.time()
        try:
            with _locked_file(lockouts_path):
                lockouts = _load_lockouts(lockouts_path)
                raw_fails = lockouts.get(user_id, [])
                if not raw_fails and legacy_fails:
                    raw_fails = legacy_fails
                lockouts[user_id] = list(raw_fails) + [now]
                if client and _is_admin_role(target.get("role", "")):
                    for nk in _admin_counter_keys(lockouts, user_id, client)[1:]:
                        lockouts[nk] = list(lockouts.get(nk, [])) + [now]
                _write_atomic(lockouts_path, _render_lockouts_xml(_prune_lockouts(lockouts, now, lock_window)), 0o640)
        except OSError:
            pass


def reserve_session_secret(user_id: str, client: str = "", policy: dict | None = None) -> float:
    """Reserve one try of a secret checked with a session already held (password change, re-enrolment or MFA
    disable codes) exactly as a login does (F-105): refused while the account (or, for an administrator, this
    client's address, network or the account-wide ceiling) must wait, else counted at once; the caller verifies and
    gives the try back with `refund_attempt(user_id, stamp, clear=True, client=client)` when the secret was right."""
    target = next((u for u in _load_merged_users() if u["id"] == user_id), None)
    if target is None:
        raise AuthError("Invalid username or password", reason="not_found")
    return reserve_attempt(
        user_id, admin=_is_admin_role(target.get("role", "")), policy=policy,
        legacy_fails=list(target.get("fails", [])), client=client,
    )


def clear_auth_failures(username: str) -> None:
    """Clear recorded failed authentication attempts for `username` in `lockouts.xml`."""
    clean_user = (username or "").strip().lower()
    if not clean_user:
        return
    lockouts_path = _lockouts_path()
    with _auth_lock_for(clean_user):
        users = _load_merged_users()
        target = next((u for u in users if u["username"].lower() == clean_user), None)
        if target is None:
            return
        user_id = target["id"]
        try:
            with _locked_file(lockouts_path):
                lockouts = _load_lockouts(lockouts_path)
                if lockouts.pop(user_id, None) is not None:
                    _write_atomic(lockouts_path, _render_lockouts_xml(lockouts), 0o640)
        except OSError:
            pass


def clear_user_fails(user_id: str | None = None) -> int:
    """Clear recorded failed login attempts for `user_id`, or for all users if `user_id` is None."""
    cleared_ids: set[str] = set()
    lockouts_path = _lockouts_path()
    alias_keys: list[str] = []
    if user_id is not None:
        found = next((u for u in _load_merged_users() if u["id"] == user_id), None)
        if found is not None and found.get("source") == "ldap":
            # a directory account is also counted under the name it signs in with and under its entry
            alias_keys.append(lockout_key_for_name(found.get("username") or ""))
            if found.get("external_id"):
                alias_keys.append(lockout_key_for_dn(federated_subject(found)))
    with _locked_file(lockouts_path):
        lockouts = _load_lockouts(lockouts_path)
        if user_id is None:
            cleared_ids.update(uid for uid, fails in lockouts.items() if fails)
            _write_atomic(lockouts_path, _render_lockouts_xml({}), 0o640)
        else:
            popped = lockouts.pop(user_id, None)
            for key in alias_keys:
                popped = lockouts.pop(key, None) or popped
            for key in [k for k in lockouts if k.split("|net:", 1)[0] in {user_id, *alias_keys} and "|net:" in k]:
                popped = lockouts.pop(key, None) or popped
            popped = lockouts.pop(_known_lane_key(user_id), None) or popped
            if popped:
                cleared_ids.add(user_id)
                _write_atomic(lockouts_path, _render_lockouts_xml(lockouts), 0o640)

    users_path = _users_path()
    try:
        with _locked_file(users_path):
            users = _parse_users_xml(_read_nofollow(users_path))
            legacy_cleared = 0
            for u in users:
                if user_id is not None and u["id"] != user_id:
                    continue
                if u.get("fails"):
                    u["fails"] = []
                    cleared_ids.add(u["id"])
                    legacy_cleared += 1
            if legacy_cleared:
                _write_atomic(users_path, _render_users_xml(users), 0o640)
    except OSError:
        pass
    return len(cleared_ids)


def federated_external_id(issuer: str, subject: str) -> str:
    """The stored external id of a federated account: `issuer|subject` (SAML entityID|NameID, OIDC iss|sub, LDAP
    `ldap:<host>`|DN). The one place an id is qualified: sign-in, SCIM and the migration all call it, and a subject
    that itself holds "|" (Auth0's `auth0|...`) is qualified like any other. An empty issuer (SCIM while none is
    configured) gives `|subject`: a record no sign-in matches until `migrate_federated_ids` claims it."""
    return f"{(issuer or '').strip()}|{(subject or '').strip()}"


def external_id_matches(user: dict, source: str, external_id: str) -> bool:
    """Whether `user` is the account of the federated identity `external_id` (as `federated_external_id` built it):
    the one comparison sign-in, SCIM, the LDAP sync and back-channel logout make."""
    want = claimed_external_id(source, external_id)
    return bool(want) and user.get("source") == source and user.get("external_id") == want


def claimed_external_id(source: str, external_id: str) -> str:
    """`external_id` as the store keys it: an LDAP DN given without its directory belongs to the directory configured
    now, as `migrate_federated_ids` reads a bare record; every other id is taken as given."""
    probe = {"source": source, "external_id": external_id}
    if source == "ldap" and _external_id_is_bare(probe):
        server = configured_issuer("ldap")
        if server:
            return federated_external_id(server, federated_subject(probe))
    return external_id


def _external_id_is_bare(user: dict) -> bool:
    """A federated record not yet claimed by an issuer: `|subject`; or, from before every id was qualified, a SAML/OIDC
    subject with no "|" at all or an LDAP DN with no "|" ahead of its first "="."""
    stored = str(user.get("external_id") or "")
    if not stored or user.get("source") not in _FEDERATED_SOURCES:
        return False
    if stored.startswith("|"):
        return True
    if user.get("source") == "ldap":
        return "|" not in stored.split("=", 1)[0]
    return "|" not in stored


def federated_subject(user: dict, issuer: str | None = None) -> str:
    """The subject the identity provider knows for `user` (what SCIM shows as externalId, the DN of an LDAP account):
    the stored id without its issuer. With `issuer` (the configured one, which may itself hold "|") its prefix is
    taken off; otherwise, or for an id qualified under another issuer, everything after the first "|" is kept."""
    stored = str(user.get("external_id") or "")
    if user.get("source") not in _FEDERATED_SOURCES:
        return stored
    if _external_id_is_bare(user):
        return stored[1:] if stored.startswith("|") else stored
    iss = issuer or ""
    if iss and stored.startswith(f"{iss}|"):
        return stored[len(iss) + 1:]
    return stored.partition("|")[2]


def find_external_user(source: str, external_id: str) -> dict | None:
    """The account of the federated identity `external_id` (as `federated_external_id` built it), or None."""
    return next((u for u in list_users() if external_id_matches(u, source, external_id)), None)


def subject_matches(user: dict, subject: str, issuer: str | None = None) -> bool:
    """Whether `user` holds the identity-provider subject `subject` (SCIM's `externalId eq` filter): the same
    issuer-stripping as `federated_subject`, so a subject with "|" matches as it is shown."""
    return bool(subject) and federated_subject(user, issuer) == subject


def ldap_dn(user: dict, server: str) -> str | None:
    """The DN to check for an LDAP account in the directory `server` (`ldap_auth.server_identity`): "" when the
    record holds no DN (a SCIM id), None when the account belongs to another directory."""
    stored = str(user.get("external_id") or "")
    if _external_id_is_bare(user):
        subject = federated_subject(user)
    elif server and stored.startswith(f"{server}|"):
        subject = stored[len(server) + 1:]
    else:
        return None
    return subject if "=" in subject else ""


_FEDERATED_SOURCES = ("saml", "oidc", "ldap")


def configured_issuer(source: str, pol: dict | None = None) -> str:
    """The issuer the policy names for a federated source: SAML idp_entity_id, OIDC issuer_url, LDAP the directory's
    `ldap:<host>` ("" if none)."""
    pol = pol if pol is not None else load_policy()
    if source == "saml":
        return str((pol.get("saml") or {}).get("idp_entity_id") or "").strip()
    if source == "oidc":
        return str((pol.get("oidc") or {}).get("issuer_url") or "").strip().rstrip("/")
    if source == "ldap":
        from .ldap_auth import server_identity
        return server_identity(pol.get("ldap") or {})
    return ""


def _federated_ids_log_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "federated_ids.xml", "enterprise/federated_ids.xml")


def _has_bare_federated(u_list: list[dict], issuers: dict[str, str]) -> bool:
    return any(issuers.get(u.get("source", "")) and _external_id_is_bare(u) for u in u_list)


def migrate_federated_ids() -> int:
    """Rewrite SAML/OIDC/LDAP records that hold a bare subject to `issuer|subject` under the issuer configured now.

    Bare ids come from before accounts were keyed on the issuer (LDAP: on the directory), or from SCIM while no
    issuer was configured (`|subject`). A subject holding "|" is bare or not by the same rule everywhere. Each
    rewrite is recorded in `state/enterprise/federated_ids.xml`. It runs before every policy change
    (validate_policy_change), on each scheduler pass and before an SSO sign-in, so a bare record is claimed by the
    issuer configured before any switch; afterwards only the exact `issuer|subject` matches. Returns the count.
    """
    pol = load_policy()
    issuers = {src: configured_issuer(src, pol) for src in _FEDERATED_SOURCES}
    if not any(issuers.values()):
        return 0
    done: list[tuple[str, str, str]] = []
    for path in (_ext_users_path(), _users_path()):
        try:
            if not _has_bare_federated(_read_users_file(path), issuers):
                continue
            with _locked_file(path):
                u_list = _parse_users_xml(_read_nofollow(path))
                changed = False
                for u in u_list:
                    iss = issuers.get(u.get("source", ""), "")
                    if iss and _external_id_is_bare(u):
                        u["external_id"] = federated_external_id(iss, federated_subject(u))
                        done.append((u["id"], u["source"], iss))
                        changed = True
                if changed:
                    _write_atomic(path, _render_users_xml(u_list), 0o640)
        except OSError:
            # A store this process cannot write is rewritten by the other one (root helper or kit service).
            continue
    _log_federated_rewrites(done)
    return len(done)


def _log_federated_rewrites(done: list[tuple[str, str, str]]) -> None:
    """Append (user id, source, issuer) rewrites to `state/enterprise/federated_ids.xml`."""
    if not done:
        return
    log_path = _federated_ids_log_path()
    try:
        with _locked_file(log_path):
            raw = _read_nofollow(log_path)
            lines = raw.decode("utf-8").splitlines() if raw.strip() else []
            body = [ln for ln in lines if ln.strip().startswith("<migrated ")]
            now = _now_iso()
            body.extend(
                f"  <migrated user_id={quoteattr(uid)} source={quoteattr(src)} "
                f"issuer={quoteattr(_strip_ctrl(iss))} at={quoteattr(now)}/>"
                for uid, src, iss in done
            )
            out = ['<?xml version="1.0" encoding="utf-8"?>', '<federated-id-migrations version="1">', *body,
                   "</federated-id-migrations>"]
            _write_atomic(log_path, ("\n".join(out) + "\n").encode("utf-8"), 0o640)
    except OSError:
        pass


def claim_ldap_accounts(old_host: str) -> list[dict]:
    """An administrator's word that the directory once reached as `old_host` (a host name or an ldap(s):// URL) is the
    one configured now (a domain controller renamed, F-120): its LDAP accounts are re-keyed to the configured
    directory, so sync and sign-in find them again. Each rewrite is recorded in federated_ids.xml. Returns the
    accounts claimed (public). Raises UserError when no directory is configured or the two are the same."""
    from .ldap_auth import server_identity
    raw = (old_host or "").strip()
    old = server_identity({"url": raw if "://" in raw else f"ldap://{raw}"})
    new = configured_issuer("ldap")
    if not old:
        raise UserError("Name the old directory host")
    if not new:
        raise UserError("No LDAP server is configured")
    if old == new:
        raise UserError("The old host is the directory configured now")
    done: list[tuple[str, str, str]] = []
    claimed: list[dict] = []
    unwritable: list[str] = []
    for path in (_ext_users_path(), _users_path()):
        try:
            if not any(_ldap_of(u, old) for u in _read_users_file(path)):
                continue
            with _locked_file(path):
                u_list = _parse_users_xml(_read_nofollow(path))
                changed = False
                for u in u_list:
                    if _ldap_of(u, old):
                        u["external_id"] = federated_external_id(new, federated_subject(u, old))
                        done.append((u["id"], "ldap", new))
                        claimed.append(_public_user(u))
                        changed = True
                if changed:
                    _write_atomic(path, _render_users_xml(u_list), 0o640)
        except OSError as exc:
            unwritable.append(f"{path.name} ({exc.strerror or exc})")
    _log_federated_rewrites(done)
    if unwritable:
        from .. import event_sink
        event_sink.emit_stored("enterprise.sso_changed", {"type": "hub", "id": "ldap"},
                               {"provider": "ldap", "action": f"claim_failed:{len(claimed)}"})
        raise UserError(f"{len(claimed)} account(s) claimed, but {', '.join(unwritable)} could not be written; "
                        "run sudo spoolwarden enterprise ldap-claim on the Hub")
    return claimed


def _ldap_of(user: dict, server: str) -> bool:
    """Whether `user` is an LDAP account keyed on the directory `server` (`ldap_auth.server_identity`)."""
    return not _external_id_is_bare(user) and external_id_matches(
        user, "ldap", federated_external_id(server, federated_subject(user, server)))


def _jit_role_kept_if_admin(found: dict, new_role: str) -> str:
    """The role an SSO login writes. An admin-class role given on the Hub is kept: the IdP mapping can never grant
    one, so it never takes one away either (only the Hub demotes an administrator). This keeps every active
    SSO administrator a real sign-in path, which is what `policy.admin_login_path_exists` counts."""
    if found.get("role") and _is_admin_role(found["role"]):
        return found["role"]
    return new_role


def upsert_external_user(
    source: str,
    external_id: str,
    username: str,
    role: str,
    display_name: str = "",
    email: str = "",
) -> dict:
    """Create or update a JIT-provisioned external (LDAP/SAML/OIDC) user.

    SAML, OIDC and LDAP pass `external_id` as `issuer|subject` (`federated_external_id`; LDAP's issuer is the
    directory) and match only that (`external_id_matches`): records stored with a bare subject are rewritten under
    the issuer configured at the time by `migrate_federated_ids`.
    """
    if source not in ("ldap", "saml", "oidc"):
        raise UserError(f"Invalid external source: {source!r}")
    clean_user = _strip_ctrl(username).strip()
    if not clean_user:
        raise UserError("Username cannot be empty")
    if len(clean_user) > MAX_USERNAME_LEN:
        raise UserError(f"Username must be at most {MAX_USERNAME_LEN} characters")
    clean_ext_id = claimed_external_id(source, _strip_ctrl(external_id))
    clean_role = _strip_ctrl(role).strip()
    if clean_role and _is_admin_role(clean_role):
        raise UserError("SSO JIT cannot provision administrator accounts")
    clean_display = _strip_ctrl(display_name)
    clean_email = _strip_ctrl(email)
    if source in _FEDERATED_SOURCES:
        migrate_federated_ids()

    def _match_ext(u_list: list[dict]) -> dict | None:
        if clean_ext_id:
            return next((u for u in u_list if external_id_matches(u, source, clean_ext_id)), None)
        return next(
            (
                u
                for u in u_list
                if u["source"] == source and not u["external_id"] and u["username"].lower() == clean_user.lower()
            ),
            None,
        )

    now = _now_iso()
    etc_path = _users_path()
    ext_path = _ext_users_path()

    etc_users = _read_users_file(etc_path)
    etc_target = _match_ext(etc_users)
    if etc_target is not None:
        if not etc_target["active"]:
            raise AuthError("Account is disabled")
        try:
            with _locked_file(etc_path):
                etc_users = _parse_users_xml(_read_nofollow(etc_path))
                etc_target = _match_ext(etc_users)
                if etc_target is None:
                    raise UserError("External user disappeared during update")
                if not etc_target["active"]:
                    raise AuthError("Account is disabled")
                ext_users = _read_users_file(ext_path)
                if clean_user.lower() != etc_target["username"].lower() and (
                    any(u["id"] != etc_target["id"] and u["username"].lower() == clean_user.lower() for u in etc_users)
                    or any(u["username"].lower() == clean_user.lower() for u in ext_users)
                ):
                    raise UserError("Username already belongs to a different account")
                etc_target["username"] = clean_user
                etc_target["role"] = _jit_role_kept_if_admin(etc_target, clean_role or etc_target["role"])
                if clean_display:
                    etc_target["display_name"] = clean_display
                if clean_email:
                    etc_target["email"] = clean_email
                etc_target["updated_at"] = now
                etc_target["last_login_at"] = now
                _write_atomic(etc_path, _render_users_xml(etc_users), 0o640)
        except OSError as exc:
            if _is_rofs_error(exc):
                return _public_user(etc_target)
            raise
        return _public_user(etc_target)

    with _locked_file(ext_path):
        ext_users = _parse_users_xml(_read_nofollow(ext_path))
        etc_users = _read_users_file(etc_path)
        target = _match_ext(ext_users)
        if target is not None:
            if not target["active"]:
                raise AuthError("Account is disabled")
            new_role = _jit_role_kept_if_admin(target, clean_role or target["role"])
            if new_role != target["role"] and _is_admin_role(new_role):
                raise UserError("SSO JIT cannot provision administrator accounts")
            if clean_user.lower() != target["username"].lower() and (
                any(u["id"] != target["id"] and u["username"].lower() == clean_user.lower() for u in ext_users)
                or any(u["username"].lower() == clean_user.lower() for u in etc_users)
            ):
                raise UserError("Username already belongs to a different account")
            target["username"] = clean_user
            target["role"] = new_role
            if clean_display:
                target["display_name"] = clean_display
            if clean_email:
                target["email"] = clean_email
            target["updated_at"] = now
            target["last_login_at"] = now
        else:
            new_role = clean_role or "viewer"
            if _is_admin_role(new_role):
                raise UserError("SSO JIT cannot provision administrator accounts")
            if any(u["username"].lower() == clean_user.lower() for u in ext_users) or any(
                u["username"].lower() == clean_user.lower() for u in etc_users
            ):
                raise UserError("Username already belongs to a different account")
            target = {
                "id": f"usr_{secrets.token_hex(8)}",
                "username": clean_user,
                "role": new_role,
                "display_name": clean_display,
                "email": clean_email,
                "source": source,
                "external_id": clean_ext_id,
                "active": True,
                "must_change_password": False,
                "password_hash": "",
                "password_changed_at": "",
                "mfa_enabled": False,
                "mfa_secret_enc": "",
                "mfa_recovery_hashes": "",
                "mfa_last_step": 0,
                "created_at": now,
                "updated_at": now,
                "last_login_at": now,
                "fails": [],
                "password_history": [],
            }
            ext_users.append(target)

        _write_atomic(ext_path, _render_users_xml(ext_users), 0o640)
        return _public_user(target)


def get_user_internal(user_id: str) -> dict | None:
    """Return a user dict including MFA fields (for internal MFA module use only)."""
    for u in _load_merged_users():
        if u["id"] == user_id:
            out = copy.deepcopy(u)
            out.pop("password_hash", None)
            out.pop("fails", None)
            out.pop("password_history", None)
            return out
    return None


def set_user_mfa(
    user_id: str,
    enabled: bool,
    secret_enc: str,
    recovery_hashes: str | list[str] | tuple[str, ...],
    last_step: int = 0,
) -> dict:
    """Update a user's MFA enrollment state in `mfa_state.xml` and return the public user dict."""
    if isinstance(recovery_hashes, (list, tuple, set)):
        rec_str = ",".join(_strip_ctrl(str(h)) for h in recovery_hashes if str(h))
    else:
        rec_str = _strip_ctrl(str(recovery_hashes or ""))
    target = next((copy.deepcopy(u) for u in _load_merged_users() if u["id"] == user_id), None)
    if target is None:
        raise UserError(f"User {user_id!r} not found")

    mfa_path = _mfa_state_path()
    state_error: OSError | None = None
    try:
        with _locked_file(mfa_path):
            state = load_mfa_state_locked(mfa_path)
            state[user_id] = {
                "mfa_enabled": bool(enabled),
                "mfa_secret_enc": _strip_ctrl(secret_enc),
                "mfa_recovery_hashes": rec_str,
                "mfa_last_step": int(last_step),
            }
            _write_atomic(mfa_path, _render_mfa_state_xml(state), 0o640)
    except OSError as exc:
        state_error = exc
    # the kit service writes the store, the root helper the account record's marker: each does the half it can
    if not set_mfa_marker(user_id, bool(enabled)) and state_error is not None:
        raise state_error

    target["mfa_enabled"] = bool(enabled)
    target["mfa_secret_enc"] = _strip_ctrl(secret_enc)
    target["mfa_recovery_hashes"] = rec_str
    target["mfa_last_step"] = int(last_step)
    pub = _public_user(target)

    from . import sessions

    try:
        sessions.sync_user_sessions(user_id, mfa_enrolled=bool(enabled))
    except OSError:
        pass
    return pub


def set_mfa_marker(user_id: str, enrolled: bool) -> bool:
    """Set the "MFA enrolled" marker on a local account's record (users.xml), so a lost, emptied or damaged MFA store
    fails closed for it. Returns False when the record cannot be written here (the kit service cannot write /etc; the
    root helper does it) or the account is not a local one."""
    path = _users_path()
    try:
        with _locked_file(path):
            users = _parse_users_xml(_read_nofollow(path))
            target = next((u for u in users if u["id"] == user_id), None)
            if target is None:
                return False
            if bool(target.get("mfa_enabled")) != bool(enrolled):
                target["mfa_enabled"] = bool(enrolled)
                _write_atomic(path, _render_users_xml(users), 0o640)
            return True
    except OSError:
        return False


def update_user_mfa_atomic(
    user_id: str,
    fn: Callable[[dict], tuple[bool, dict | None]],
) -> bool:
    """Atomically read `user_id`, invoke `fn(user_dict)`, and persist MFA updates under lock."""
    user_view = get_user_internal(user_id)
    if user_view is None:
        return False
    mfa_path = _mfa_state_path()
    with _locked_file(mfa_path):
        state = load_mfa_state_locked(mfa_path)
        entry = dict(state.get(user_id, {}))
        for k in ("mfa_enabled", "mfa_secret_enc", "mfa_recovery_hashes", "mfa_last_step"):
            if k in entry:
                user_view[k] = entry[k]
        ok, updates = fn(user_view)
        if not ok:
            return False
        if updates:
            merged_entry = {
                "mfa_enabled": bool(user_view.get("mfa_enabled", False)),
                "mfa_secret_enc": _strip_ctrl(str(user_view.get("mfa_secret_enc") or "")),
                "mfa_recovery_hashes": _strip_ctrl(str(user_view.get("mfa_recovery_hashes") or "")),
                "mfa_last_step": int(user_view.get("mfa_last_step", 0) or 0),
            }
            if "mfa_last_step" in updates:
                merged_entry["mfa_last_step"] = int(updates["mfa_last_step"])
            if "mfa_recovery_hashes" in updates:
                rec = updates["mfa_recovery_hashes"]
                if isinstance(rec, (list, tuple, set)):
                    merged_entry["mfa_recovery_hashes"] = ",".join(_strip_ctrl(str(h)) for h in rec if str(h))
                else:
                    merged_entry["mfa_recovery_hashes"] = _strip_ctrl(str(rec or ""))
            state[user_id] = merged_entry
            _write_atomic(mfa_path, _render_mfa_state_xml(state), 0o640)
        return True


def verify_local_password(user_id: str, password: str) -> bool:
    """Verify `password` against `user_id`'s stored local scrypt hash without altering lockout state."""
    if not isinstance(password, str) or not password:
        return False
    path = _users_path()
    with _locked_file(path, readonly=True):
        users = _parse_users_xml(_read_nofollow(path))
    target = next((u for u in users if u["id"] == user_id), None)
    if target is None or not target["active"] or target["source"] != "local" or not target["password_hash"]:
        return False
    return _verify_password(password, target["password_hash"])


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
    age_s = (dt.datetime.now(dt.timezone.utc) - changed_dt).total_seconds()
    return age_s >= max_age_days * 86400


def _parse_secrets_xml(raw: bytes) -> dict[str, str]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise UserError(f"Malformed secrets XML: {exc}") from exc
    if root.tag != "enterprise-secrets":
        raise UserError("Invalid secrets root element")
    out: dict[str, str] = {}
    for el in root.findall("secret"):
        key = el.attrib.get("key", "")
        if key in SECRET_KEYS:
            out[key] = el.text or ""
    return out


def _render_secrets_xml(data: dict[str, str]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-secrets version="1">']
    for key in sorted(data):
        lines.append(f"  <secret key={quoteattr(key)}>{escape(data[key])}</secret>")
    lines.append("</enterprise-secrets>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def get_secret(key: str) -> str | None:
    """Return a decrypted enterprise secret by key, or None."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    path = _secrets_path()
    with _locked_file(path, readonly=True):
        data = _parse_secrets_xml(_read_nofollow(path))
    raw = data.get(key)
    if raw is None:
        return None
    return secrets_store.decrypt_secret(key, raw)


def set_secret(key: str, value: str) -> None:
    """Encrypt and store or overwrite an enterprise secret."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    encrypted = secrets_store.encrypt_secret(key, str(value))
    path = _secrets_path()
    with _locked_file(path):
        data = _parse_secrets_xml(_read_nofollow(path))
        data[key] = encrypted
        _write_atomic(path, _render_secrets_xml(data), 0o640)


def rotate_secrets_master_key() -> int:
    """Rotate the enterprise master KEK and re-encrypt all stored secrets and user MFA secrets."""
    users_path = _users_path()
    ext_path = _ext_users_path()
    mfa_path = _mfa_state_path()
    secrets_path = _secrets_path()
    with _locked_file(users_path):
        all_users = _parse_users_xml(_read_nofollow(users_path))
        mfa_plaintexts: dict[str, str] = {}
        for u in all_users:
            enc = u.get("mfa_secret_enc") or ""
            if enc:
                mfa_plaintexts[u["id"]] = secrets_store.decrypt_secret(f"mfa:{u['id']}", enc)

        with _locked_file(ext_path):
            ext_users = _parse_users_xml(_read_nofollow(ext_path))
            ext_mfa_plaintexts: dict[str, str] = {}
            for u in ext_users:
                enc = u.get("mfa_secret_enc") or ""
                if enc:
                    ext_mfa_plaintexts[u["id"]] = secrets_store.decrypt_secret(f"mfa:{u['id']}", enc)

            with _locked_file(mfa_path):
                mfa_state = load_mfa_state_locked(mfa_path)
                state_mfa_plaintexts: dict[str, str] = {}
                for uid, entry in mfa_state.items():
                    enc = entry.get("mfa_secret_enc") or ""
                    if enc:
                        state_mfa_plaintexts[uid] = secrets_store.decrypt_secret(f"mfa:{uid}", enc)

                with _locked_file(secrets_path):
                    data = _parse_secrets_xml(_read_nofollow(secrets_path))
                    secret_plaintexts = {k: secrets_store.decrypt_secret(k, v) for k, v in data.items()}

                    new_kek, new_path = secrets_store.prepare_new_kek()

                    rotated = {
                        k: secrets_store.encrypt_secret(k, pt, kek=new_kek)
                        for k, pt in secret_plaintexts.items()
                    }
                    if rotated:
                        _write_atomic(secrets_path, _render_secrets_xml(rotated), 0o640)

                    if mfa_plaintexts:
                        for u in all_users:
                            if u["id"] in mfa_plaintexts:
                                u["mfa_secret_enc"] = secrets_store.encrypt_secret(
                                    f"mfa:{u['id']}", mfa_plaintexts[u["id"]], kek=new_kek
                                )
                        _write_atomic(users_path, _render_users_xml(all_users), 0o640)

                    if ext_mfa_plaintexts:
                        for u in ext_users:
                            if u["id"] in ext_mfa_plaintexts:
                                u["mfa_secret_enc"] = secrets_store.encrypt_secret(
                                    f"mfa:{u['id']}", ext_mfa_plaintexts[u["id"]], kek=new_kek
                                )
                        _write_atomic(ext_path, _render_users_xml(ext_users), 0o640)

                    if state_mfa_plaintexts:
                        for uid, pt in state_mfa_plaintexts.items():
                            mfa_state[uid]["mfa_secret_enc"] = secrets_store.encrypt_secret(
                                f"mfa:{uid}", pt, kek=new_kek
                            )
                        _write_atomic(mfa_path, _render_mfa_state_xml(mfa_state), 0o640)

                    secrets_store.commit_new_kek(new_path)

                return len(rotated) + len(mfa_plaintexts) + len(ext_mfa_plaintexts) + len(state_mfa_plaintexts)


def delete_secret(key: str) -> None:
    """Delete an enterprise secret if present."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    path = _secrets_path()
    with _locked_file(path):
        data = _parse_secrets_xml(_read_nofollow(path))
        if key in data:
            del data[key]
            _write_atomic(path, _render_secrets_xml(data), 0o640)
