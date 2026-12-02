"""Enterprise user accounts, OWASP PHC scrypt password hashing, PostgreSQL-backed lockout & server-issued
device markers (F-067 / E22a), and secret delegation."""
from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import hmac
import ipaddress
import math
import re
import secrets
import threading
import time
from collections.abc import Iterator
from typing import Any
from uuid import UUID

from .. import config
from . import secrets_store
from .policy import load_policy

# OWASP Password Storage minimum: scrypt N=2^17 (ln=17), r=8, p=1; maxmem=256 MiB covers 128*N*r = 128 MiB.
SCRYPT = {"n": 2 ** 17, "r": 8, "p": 1, "maxmem": 2 ** 28}
_PHC_RE = re.compile(
    r"^\$scrypt\$ln=([0-9]{2}),r=([0-9]{1,2}),p=([0-9]{1,2})\$([A-Za-z0-9+/]{16,})\$([A-Za-z0-9+/]{40,})$"
)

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
_FEDERATED_SOURCES = ("saml", "oidc", "ldap")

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

# Multi-tier administrator lockout parameters (P9, F-067 / F-068 / F-106).
ADMIN_BACKOFF_BASE_S = 2
ADMIN_BACKOFF_CAP_S = 300
ADMIN_MAX_DELAY_S = ADMIN_BACKOFF_CAP_S
ADMIN_FAIL_HORIZON_S = 24 * 3600
ADMIN_TARPIT_STEP_S = 0.1
ADMIN_TARPIT_CAP_S = 3.0
ADMIN_PREFIX_FACTOR = 2
ADMIN_ACCOUNT_WINDOW_S = 3 * 3600
ADMIN_ACCOUNT_MAX_FAILS = 64        # <= 512/day across all unknown networks (< 720/day ceiling, F-067)
ADMIN_KNOWN_LANE_CEILING = 31
_KNOWN_LANE_SUFFIX = "|ceil:known"
KNOWN_NETWORK_TTL_S = 30 * 24 * 3600
MAX_KNOWN_NETWORKS_PER_USER = 32
MAX_KNOWN_ADDRESSES_PER_USER = 8
MAX_USERNAME_LEN = 64

# E22(a) device marker (P9, F-067 / F-068): an opaque 256-bit random token the server issues; it counts as known only
# while its SHA-256 row `known:<user_id>|dev:<hex>` is live in auth.network_marker, and P7 changes delete that row.
DEVICE_COOKIE = "__Host-fk_device"
DEVICE_HEADER = "x-spoolwarden-device"
_DEVICE_RE = re.compile(r"[A-Za-z0-9_.-]{16,96}")

_DUMMY_HASH_LOCK = threading.Lock()
_DUMMY_HASH: str | None = None
_AUTH_USER_LOCKS_MAX = 4096
_AUTH_USER_LOCKS_GUARD = threading.Lock()
_AUTH_USER_LOCKS: dict[str, threading.Lock] = {}
_SLOT_LOCKS_GUARD = threading.Lock()
_SLOT_LOCKS: dict[str, threading.Lock] = {}


class UserError(ValueError):
    """Raised on invalid user management operations."""


class LastBuiltinAdministrator(UserError):
    """Raised by every account removal (deprovisions too) that takes the active built-in administrators who can
    sign in from one or more to zero (the last-administrator rule, `policy.leaves_no_admin_who_signs_in`)."""


class AuthError(UserError):
    """Raised on authentication or lockout failures."""

    def __init__(self, message: str, *, reason: str = "auth_failed", wait_s: int | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        if wait_s is not None:
            self.wait_s = int(wait_s)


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


def account_lock(name: str) -> threading.Lock:
    """Per-account in-process lock held across administrator slow-down and verification."""
    key = fold_username(name)
    with _SLOT_LOCKS_GUARD:
        lock = _SLOT_LOCKS.get(key)
        if lock is None:
            if len(_SLOT_LOCKS) >= _AUTH_USER_LOCKS_MAX:
                for k in [k for k, v in _SLOT_LOCKS.items() if not v.locked()]:
                    del _SLOT_LOCKS[k]
            lock = threading.Lock()
            _SLOT_LOCKS[key] = lock
        return lock


def _now_utc() -> dt.datetime:
    return dt.datetime.fromtimestamp(time.time(), tz=dt.timezone.utc)


def _strip_ctrl(val: str | None) -> str:
    """Strip ASCII control characters (ord < 0x20)."""
    return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20)


def _is_root() -> bool:
    """Root (the setup helper, the CLI) is the only OS user `pg_ident` maps to the helper's database roles."""
    from .auth import helper_client

    return helper_client.root_process()


def _require_root(what: str) -> None:
    from .auth import helper_client

    helper_client.require_root(what)


@contextlib.contextmanager
def open_account_read(session_token: str = "", *, what: str = "reading accounts") -> Iterator[Any]:
    """Read transaction for account rows: the helper's read role as root; in the kit server the service read role
    under the caller's own session (`ctx.begin_user`, RLS self/manager/admin, design 4.2). No live session: fails
    closed with PermissionDenied, never the helper's role."""
    from . import store
    from .store.errors import PermissionDenied

    if _is_root():
        with store.get("helper").read.helper() as rtx:
            yield rtx
        return
    if not session_token:
        raise PermissionDenied(f"{what} needs the caller's session in the kit server")
    token_hash = hashlib.sha256(str(session_token).encode("utf-8")).digest()
    with store.get("service").read.user(token_hash) as (rtx, row):
        if row is None:
            raise PermissionDenied("session is not valid")
        yield rtx


def _is_admin_role(role_id: str, *, tx: Any = None) -> bool:
    from . import rbac

    return rbac.is_admin_role(role_id, tx=tx)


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


def _record_to_dict(rec: Any, *, mfa_enrolled: bool = False, password_changed_at: str = "") -> dict:
    issuer = rec.issuer or ""
    subject = rec.subject or ""
    ext_id = federated_external_id(issuer, subject) if (issuer or subject) else ""
    return {
        "id": rec.id,
        "username": rec.username,
        "role": rec.role_id,
        "admin_class": bool(rec.admin_class),
        "display_name": rec.display_name or "",
        "email": rec.email or "",
        "source": rec.source,
        "issuer": issuer,
        "subject": subject,
        "external_id": ext_id,
        "active": bool(rec.active),
        "must_change_password": bool(rec.must_change_password),
        "mfa_enabled": bool(mfa_enrolled),
        "password_changed_at": password_changed_at,
        "created_at": rec.created_at.isoformat(timespec="seconds") if rec.created_at else "",
        "updated_at": rec.updated_at.isoformat(timespec="seconds") if rec.updated_at else "",
        "last_login_at": rec.last_login_at.isoformat(timespec="seconds") if rec.last_login_at else "",
        "disabled_by": rec.disabled_by or "",
        "scim_managed": bool(getattr(rec, "scim_managed", False)),
    }


def _enrich_user(tx: Any, rec: Any) -> dict:
    from .store.repos import credentials as creds_repo

    mfa_enrolled = False
    pw_changed_at = ""
    if rec.source == "local":
        metas = creds_repo.list_meta(tx, rec.id, state="active")
        for m in metas:
            if m.type == "password" and m.changed_at:
                pw_changed_at = m.changed_at.isoformat(timespec="seconds")
            elif m.type != "password":
                mfa_enrolled = True
    return _record_to_dict(rec, mfa_enrolled=mfa_enrolled, password_changed_at=pw_changed_at)


# ---------- E22(a) Server-Issued Device Markers (F-067 / F-068) ----------

def issue_device_marker() -> str:
    """Issue a fresh device marker (E22a): 256-bit random from the server, never a value the client chose."""
    return secrets.token_urlsafe(32)


def new_device_marker(user_id: str = "") -> str:
    """Issue a device marker for a client after a full sign-in (E22a); `user_id` is not part of the marker."""
    _ = user_id
    return issue_device_marker()


def clean_device_marker(raw: object) -> str:
    """Return `raw` if syntactically valid as a device marker, else `""`."""
    return raw if isinstance(raw, str) and _DEVICE_RE.fullmatch(raw) else ""


def revoke_device_markers(user_id: str, *, tx: Any = None) -> int:
    """Revoke all remembered network/address/device markers for `user_id` on P7 changes (password change, role
    change, deactivation, deletion, or full session revocation — F-067 E22a)."""
    if not user_id:
        return 0
    from . import store
    from .auth import helper_client
    from .store.repos import lockout as lockout_repo

    prefix = f"known:{user_id}|"
    if tx is not None:
        return lockout_repo.marker_delete_prefix(tx, prefix)
    try:
        if helper_client.root_process():
            with store.get("helper").write.helper() as wtx:
                return lockout_repo.marker_delete_prefix(wtx, prefix)
        # the service's maintenance task deletes no prefix (that stays the helper's): it clears the one account's
        # markers (api.account_markers_clear)
        with store.get("service").write.task("maintenance") as wtx:
            return lockout_repo.account_markers_clear(wtx, user_id)
    except Exception:  # noqa: BLE001 - best-effort marker revocation when DB write handle is unavailable
        return 0


# ---------- Lockout Keys & PostgreSQL Attempt / Marker Operations (P9, F-067 / F-068 / F-106) ----------

def _client_network(client: str) -> str:
    raw = str(client or "")
    try:
        addr = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return raw[:128]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    prefix = 24 if isinstance(addr, ipaddress.IPv4Address) else 64
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))


def client_network(client: str) -> str:
    """The network a client's failures are counted under (IPv4 /24, IPv6 /64)."""
    return _client_network(client)


def _client_address(client: str) -> str:
    raw = str(client or "")
    try:
        addr = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return raw[:128]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def _net_key(key: str, client: str) -> str:
    return f"{key}|net:" + hashlib.sha256(_client_network(client).encode("utf-8")).hexdigest()[:16]


def _addr_key(key: str, client: str) -> str:
    return f"{key}|net:a:" + hashlib.sha256(_client_address(client).encode("utf-8")).hexdigest()[:16]


def _device_key(key: str, device: str) -> str:
    return f"{key}|net:d:" + hashlib.sha256(str(device or "").encode("utf-8")).hexdigest()[:16]


def _known_key(user_id: str, client: str) -> str:
    return f"known:{user_id}|net:" + hashlib.sha256(_client_network(client).encode("utf-8")).hexdigest()[:16]


def _known_addr_key(user_id: str, client: str) -> str:
    return "known:" + _addr_key(user_id, client)


def _delay_marker_prefix(key: str) -> str:
    """The prefix of every back-off delay marker on `key`'s tiers: each is `delay:` + a tier key `<key>|...`."""
    return "delay:" + key + "|"


def _known_device_key(user_id: str, marker: str) -> str:
    """The remembered-device row of `marker` for `user_id`; only the marker's SHA-256 is stored."""
    return f"known:{user_id}|dev:" + hashlib.sha256(str(marker or "").encode("utf-8")).hexdigest()


def device_marker_known(tx: Any, user_id: str, raw: object) -> bool:
    """True when `raw` is a well-formed device marker whose row for `user_id` is live (E22a). Handle: W."""
    from .store.repos import lockout as lockout_repo

    marker = clean_device_marker(raw)
    if not user_id or not marker:
        return False
    return lockout_repo.marker_live(tx, _known_device_key(user_id, marker)) is not None


def _known_lane_key(acct: str) -> str:
    return acct + _KNOWN_LANE_SUFFIX


def lockout_key_for_account(user_id: str) -> str:
    """The lockout key of a known non-administrator account. Administrators count on their bare id (the backoff
    tiers); the sign-in engine and `login_precheck` both read and write this one."""
    return f"acct:{user_id}"


_ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def fold_username(name: str) -> str:
    """The one username normalisation, the database's `identity.app_user.username_key`: control characters and
    surrounding white space dropped, ASCII letters lowered, nothing else. Two names are one account exactly when they
    fold equal, so a key built on this fold never names two accounts ("Éva" and "éva" are two)."""
    return _strip_ctrl(name).strip().translate(_ASCII_FOLD)


def lockout_key_for_name(name: str) -> str:
    """The pre-authentication lockout key of a typed login name (`fold_username`, hashed)."""
    return "name:" + hashlib.sha256(fold_username(name).encode("utf-8")).hexdigest()[:32]


def lockout_key_for_dn(dn: str) -> str:
    """The lockout key of a resolved directory entry (its subject, folded as `fold_username`, hashed)."""
    return "dn:" + hashlib.sha256(fold_username(dn).encode("utf-8")).hexdigest()[:32]


def _horizon(lock_window: int, *, admin: bool) -> int:
    return max(lock_window, ADMIN_FAIL_HORIZON_S) if admin else lock_window


def _lock_limits(pol: dict | None = None) -> tuple[int, int]:
    pw_cfg = (pol if pol is not None else load_policy()).get("password", {})
    return int(pw_cfg.get("lock_max", 5)), int(pw_cfg.get("lock_window_s", 600))


def _tarpit_s(account_fails: int, lock_max: int) -> float:
    return min(ADMIN_TARPIT_CAP_S, ADMIN_TARPIT_STEP_S * max(0, account_fails - lock_max))


def _lan_ranges() -> list:
    try:
        return list((config.load().get("web") or {}).get("lan") or [])
    except Exception:  # noqa: BLE001
        return []


def _allowlist_ranges(policy: dict | None = None) -> list:
    try:
        pol = policy if policy is not None else load_policy()
        return list((pol.get("network") or {}).get("admin_allowlist") or [])
    except Exception:  # noqa: BLE001
        return []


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


def _admin_known_lane(client: str, policy: dict | None = None) -> bool:
    return _in_ranges(client, _allowlist_ranges(policy) + _lan_ranges())


def remember_network(user_id: str, client: str, device: str = "", *, tx: Any = None) -> str:
    """Record that `user_id` completed a full sign-in from `client` in PostgreSQL `auth.network_marker`, and
    remember its device. The presented `device` marker is kept only when it is already known for `user_id`;
    otherwise a fresh server-issued marker is recorded instead. Returns the marker now remembered."""
    if not user_id or not client:
        return ""
    from . import store
    from .store.repos import lockout as lockout_repo

    until = _now_utc() + dt.timedelta(seconds=KNOWN_NETWORK_TTL_S)

    def _run(wtx: Any) -> str:
        marker = device if device_marker_known(wtx, user_id, device) else issue_device_marker()
        lockout_repo.marker_set(wtx, _known_key(user_id, client), until)
        lockout_repo.marker_set(wtx, _known_addr_key(user_id, client), until)
        lockout_repo.marker_set(wtx, _known_device_key(user_id, marker), until)
        return marker

    if tx is not None:
        return _run(tx)
    with store.get("service").write.task("signin") as wtx:
        return _run(wtx)


def _admin_backoff_tiers(
    wtx: Any,
    key: str,
    account_key: str,
    client: str,
    pol: dict,
    lock_max: int,
    *,
    device: str = "",
    count_account: bool = True,
) -> tuple[list[tuple[str, int]], bool, bool, bool]:
    """Return `(tiers, known_here, net_known, known_lane)` for an administrator lockout check."""
    from .store.repos import lockout as lockout_repo

    device_known = device_marker_known(wtx, account_key, device)
    addr_known = lockout_repo.marker_live(wtx, _known_addr_key(account_key, client)) is not None
    net_known = lockout_repo.marker_live(wtx, _known_key(account_key, client)) is not None
    known_here = device_known or addr_known
    known_lane = _admin_known_lane(client, pol)

    tiers: list[tuple[str, int]] = [(_addr_key(key, client), lock_max)]
    if device_known:
        tiers.append((_device_key(key, device), lock_max))
    if not known_here:
        tiers.append((_net_key(key, client), lock_max * ADMIN_PREFIX_FACTOR))
    if count_account and known_lane and not (known_here or net_known):
        tiers.append((_known_lane_key(account_key), ADMIN_KNOWN_LANE_CEILING))
    return tiers, known_here, net_known, known_lane


def _admin_refusal(
    wtx: Any,
    key: str,
    client: str,
    pol: dict,
    now: dt.datetime,
    lock_max: int,
    *,
    device: str = "",
    acct: str | None = None,
    count_account: bool = True,
) -> int | None:
    """Return `wait_s >= 1` if an admin attempt from `client` must be refused, else None."""
    if not client:
        return None
    from .store.repos import lockout as lockout_repo

    account_key = acct or key
    tiers, known_here, net_known, known_lane = _admin_backoff_tiers(
        wtx,
        key,
        account_key,
        client,
        pol,
        lock_max,
        device=device,
        count_account=count_account,
    )
    for tier_key, _threshold in tiers:
        until = lockout_repo.marker_live(wtx, "delay:" + tier_key)
        if until is not None and until > now:
            return max(1, int(math.ceil((until - now).total_seconds())))
    if count_account and not (known_here or net_known) and not known_lane:
        if lockout_repo.attempt_count(wtx, account_key, ADMIN_ACCOUNT_WINDOW_S) >= ADMIN_ACCOUNT_MAX_FAILS:
            return ADMIN_ACCOUNT_WINDOW_S
    return None


def _emit_account_ceiling(wtx: Any, account_key: str, client: str, *, use_tx_event: bool) -> None:
    subject = {"type": "user", "id": account_key}
    data = {"reason": "account_ceiling", "username": account_key, "ip": client}
    if use_tx_event and wtx is not None and hasattr(wtx, "event"):
        wtx.event("auth.login_failed", subject, {"type": "hub", "id": "", "name": ""}, data)
        return
    try:
        from .. import event_sink

        event_sink.emit("auth.login_failed", subject, data, actor={"type": "hub", "id": "", "name": ""})
    except Exception:  # noqa: BLE001
        pass


def reserve_attempt(
    key: str,
    *,
    admin: bool = False,
    policy: dict | None = None,
    client: str = "",
    sleep: bool = True,
    device: str = "",
    count_account: bool = True,
    acct: str | None = None,
    tx: Any = None,
) -> UUID | tuple[UUID, ...]:
    """Reserve a provisional authentication attempt in PostgreSQL (`auth.attempt` / `auth.attempt_counter`).

    For administrators, enforces multi-tier exponential backoff (per-address, server-issued device marker,
    per-network, known-lane ceiling) and the account-wide outside ceiling (< 720/day for F-067). Raises
    `AuthError(..., reason='locked')` with `wait_s` if any tier refuses.
    """
    from . import store
    from .store.repos import lockout as lockout_repo

    pol = policy if policy is not None else load_policy()
    lock_max, lock_window = _lock_limits(pol)
    horizon = _horizon(lock_window, admin=admin)
    account_key = acct or key

    def _run(wtx: Any) -> tuple[UUID | tuple[UUID, ...], float, bool]:
        if not admin:
            res = lockout_repo.attempt_reserve(wtx, key, lock_window, lock_max)
            if res.reservation is None:
                raise AuthError("Invalid username or password", reason="locked", wait_s=lock_window)
            return res.reservation, 0.0, False

        if not client:
            res = lockout_repo.attempt_reserve(wtx, key, horizon, 10000)
            tarpit = _tarpit_s(res.recent, lock_max)
            if res.reservation is None:
                return (), tarpit, False
            return (res.reservation,), tarpit, False

        now = _now_utc()
        tiers, known_here, net_known, known_lane = _admin_backoff_tiers(
            wtx,
            key,
            account_key,
            client,
            pol,
            lock_max,
            device=device,
            count_account=count_account,
        )

        taken: list[UUID] = []
        reserved_tiers: list[tuple[str, int, Any]] = []
        worst_recent = 0
        for tier_key, tier_threshold in tiers:
            until = lockout_repo.marker_live(wtx, "delay:" + tier_key)
            if until is not None and until > now:
                for prev in taken:
                    lockout_repo.attempt_refund(wtx, prev, clear_key=False)
                wait_s = max(1, int(math.ceil((until - now).total_seconds())))
                raise AuthError("Invalid username or password", reason="locked", wait_s=wait_s)
            res = lockout_repo.attempt_reserve(wtx, tier_key, horizon, 10000)
            if res.reservation is None:
                for prev in taken:
                    lockout_repo.attempt_refund(wtx, prev, clear_key=False)
                raise AuthError("Invalid username or password", reason="locked", wait_s=horizon)
            taken.append(res.reservation)
            worst_recent = max(worst_recent, res.recent)
            reserved_tiers.append((tier_key, tier_threshold, res))

        ceiling_hit = False
        if count_account and not (known_here or net_known) and not known_lane:
            res = lockout_repo.attempt_reserve(wtx, account_key, ADMIN_ACCOUNT_WINDOW_S, ADMIN_ACCOUNT_MAX_FAILS)
            if res.reservation is None:
                for prev in taken:
                    lockout_repo.attempt_refund(wtx, prev, clear_key=False)
                raise AuthError("Invalid username or password", reason="locked", wait_s=ADMIN_ACCOUNT_WINDOW_S)
            taken.append(res.reservation)
            worst_recent = max(worst_recent, res.recent)
            if res.recent == ADMIN_ACCOUNT_MAX_FAILS:
                ceiling_hit = True

        for tier_key, tier_threshold, res in reserved_tiers:
            if res.recent >= tier_threshold:
                delay_s = min(ADMIN_MAX_DELAY_S, 2 * (2 ** min(16, res.recent - tier_threshold)))
                lockout_repo.marker_set(wtx, "delay:" + tier_key, now + dt.timedelta(seconds=delay_s))
            if tier_key == _known_lane_key(account_key) and res.recent == ADMIN_KNOWN_LANE_CEILING:
                ceiling_hit = True

        if ceiling_hit and tx is not None:
            _emit_account_ceiling(wtx, account_key, client, use_tx_event=True)

        return tuple(taken), _tarpit_s(worst_recent, lock_max), ceiling_hit

    if admin:
        with account_lock(account_key):
            if tx is not None:
                reservation, tarpit, ceiling_hit = _run(tx)
            else:
                with store.get("service").write.task("signin") as wtx:
                    reservation, tarpit, ceiling_hit = _run(wtx)
    else:
        if tx is not None:
            reservation, tarpit, ceiling_hit = _run(tx)
        else:
            with store.get("service").write.task("signin") as wtx:
                reservation, tarpit, ceiling_hit = _run(wtx)

    if ceiling_hit and tx is None:
        _emit_account_ceiling(None, account_key, client, use_tx_event=False)

    if tarpit > 0 and sleep:
        time.sleep(tarpit)
    return reservation


def refund_attempt(
    key: str,
    reservation: UUID | tuple[UUID, ...] | list[UUID] | None,
    *,
    clear: bool = False,
    client: str = "",
    tx: Any = None,
) -> None:
    """Refund one or more provisional attempt reservations in PostgreSQL (`api.attempt_refund`)."""
    if reservation is None:
        return
    ids = [reservation] if isinstance(reservation, UUID) else [r for r in reservation if isinstance(r, UUID)]
    if not ids:
        return
    from . import store
    from .store.repos import lockout as lockout_repo

    def _run(wtx: Any) -> None:
        for idx, res_id in enumerate(ids):
            # For multi-tier admin reservations, only clear the first tier (per-address) on `clear=True` so
            # shared network/account counters only refund this single attempt.
            clear_this = bool(clear and (len(ids) == 1 or idx == 0))
            lockout_repo.attempt_refund(wtx, res_id, clear_key=clear_this)
        if clear and client:
            # the one marker of this key on this address (a prefix delete is maintenance's)
            lockout_repo.signin_address_delay_clear(wtx, "delay:" + _addr_key(key, client))

    if tx is not None:
        _run(tx)
        return
    with store.get("service").write.task("signin") as wtx:
        _run(wtx)


def clear_reservations(reservations: list[tuple[str, Any]], client: str = "") -> None:
    """Refund/clear every reservation collected during a completed login."""
    for key, stamp in reservations:
        refund_attempt(key, stamp, clear=True, client=client)


def clear_user_fails(user_id: str | None = None, *, tx: Any = None, account: dict | None = None) -> int:
    """Clear lockout counters for all users (`user_id is None`, helper write) or unlock one account: its counters,
    delays and markers.

    Unlocking one account runs only in the caller's own context, `tx`: an administrator's (or a setup-code grant's)
    transaction, or a manager's for a non-administrator account it manages, where the database's row rules decide,
    or root's helper write handle. A `signin` or `maintenance`
    task the service opens for itself is refused (PermissionDenied), and so is no `tx` at all: anonymous traffic can
    drive those, so an unlock there would be one nobody authorised. Each unlock is recorded in the same transaction
    (`enterprise.user_changed`, action `unlock`, with the number of keys cleared).

    `account`: the target as the caller read it in its own context (`get_user` through its session or grant: the
    service's write roles read no account views), for its name and directory subject; without it, `tx` reads the
    row (root's helper handle reads it directly)."""
    from . import store
    from .store.repos import lockout as lockout_repo

    if user_id is None:
        if tx is not None:
            return lockout_repo.clear_all_counters(tx)
        _require_root("clearing every lockout counter")
        with store.get("helper").write.helper() as wtx:
            return lockout_repo.clear_all_counters(wtx)
    from .store.errors import PermissionDenied

    if tx is None:
        raise PermissionDenied("unlocking an account needs the caller's own transaction")
    # the handle that opened `tx` names its context: a user's session, a setup-code grant, or a task (root's helper
    # write handle is the only task allowed); the database's row rules then decide what that caller may clear
    kind = str(getattr(tx, "context_kind", "") or "")
    root = kind == "task" and lockout_repo.is_helper_writer(tx)
    if kind not in ("user", "setup_code") and not root:
        raise PermissionDenied(f"unlocking an account is refused in a {kind or 'missing'} context")
    keys = _account_counter_keys(tx, user_id, account)
    if kind in ("user", "setup_code"):
        # a signed-in caller or a setup-code grant: one database call, which lets the built-in administrator (or an
        # administrator-level setup code) unlock any account and a caller that may manage it (ctx.may_manage) only
        # that account's own keys
        removed = lockout_repo.account_unlock(tx, user_id, keys)
    else:
        removed = revoke_device_markers(user_id, tx=tx)
        removed += lockout_repo.attempt_clear(tx, keys, [f"adm_fail:{user_id}:"])
        removed += lockout_repo.marker_delete_prefix(tx, _delay_marker_prefix(user_id))
        removed += lockout_repo.marker_delete_prefix(tx, f"adm_delay:{user_id}:")
    if root:
        actor = {"type": "cli", "id": "root", "name": "root"}
    elif kind == "user":
        actor = {"type": "user", "id": lockout_repo.caller_context(tx)[2], "name": ""}
    else:
        actor = {"type": "page", "id": "", "name": "setup code"}
    tx.event(
        "enterprise.user_changed",
        {"type": "hub", "id": user_id},
        actor,
        {"target": user_id, "action": "unlock", "role": "", "keys": str(len(keys))},
    )
    return removed


def clear_account_lockout(user_id: str, *, tx: Any) -> int:
    """The whole unlock of one account in root's helper write transaction `tx`: the helper's failure gate
    (`identity.helper_attempt`, which only the helper writes) and the service-side counters, delays and markers (the
    root branch of `clear_user_fails`), with no event of its own: the helper op that calls it (a password set, an MFA
    reset) writes the one event for the whole change. Any other transaction is refused (PermissionDenied). The
    service-side `api.account_unlock` is only the second half and never touches the helper's gate."""
    from .store.errors import PermissionDenied
    from .store.repos import credentials as creds_repo
    from .store.repos import lockout as lockout_repo

    if tx is None or str(getattr(tx, "context_kind", "") or "") != "task" or not lockout_repo.is_helper_writer(tx):
        raise PermissionDenied("clearing one account's lockout here needs root's helper write transaction")
    keys = _account_counter_keys(tx, user_id, None)
    removed = creds_repo.helper_attempt_clear(tx, user_id)
    removed += revoke_device_markers(user_id, tx=tx)
    removed += lockout_repo.attempt_clear(tx, keys, [f"adm_fail:{user_id}:"])
    removed += lockout_repo.marker_delete_prefix(tx, _delay_marker_prefix(user_id))
    removed += lockout_repo.marker_delete_prefix(tx, f"adm_delay:{user_id}:")
    return removed


def _account_counter_keys(tx: Any, user_id: str, account: dict | None = None) -> list[str]:
    """Every lockout counter key one account's sign-in tries count on: its account key, an administrator's bare id,
    the typed name and, for a directory account, its entry's key (`lockout_key_for_dn` of the subject the account is
    keyed on). The row, subject included, is read through the caller's own context (`clear_user_fails`); SAML and OIDC
    accounts have no directory entry key."""
    from .store.repos import users as users_repo

    if account is not None and str(account.get("id") or user_id) == user_id:
        name, source, subject = (str(account.get("username") or ""), str(account.get("source") or ""),
                                 account.get("subject"))
    else:
        rec = users_repo.get_by_id(tx, user_id)
        name, source, subject = (rec.username, rec.source, rec.subject) if rec is not None else ("", "", None)
    keys = [lockout_key_for_account(user_id), user_id]
    if name:
        keys.append(lockout_key_for_name(name))
        if source == "ldap" and subject:
            keys.append(lockout_key_for_dn(subject))
    return list(dict.fromkeys(keys))


def login_precheck(
    *,
    name: str = "",
    user_id: str = "",
    client: str = "",
    policy: dict | None = None,
    device: str = "",
    admin: bool | None = None,
    tx: Any = None,
) -> tuple[bool, str]:
    """Classify the `login_gate` lane (`proven`, `known`, `unknown`) and check lockout refusal using PostgreSQL."""
    from . import store
    from .store.repos import lockout as lockout_repo

    pol = policy if policy is not None else load_policy(tx=tx)
    lock_max, lock_window = _lock_limits(pol)
    now = _now_utc()
    clean_name = fold_username(name)

    def _run(wtx: Any) -> tuple[bool, str]:
        lane = "unknown"
        if client:
            if user_id and lockout_repo.marker_live(wtx, _known_key(user_id, client)) is not None:
                lane = "proven"
            elif _admin_known_lane(client, pol):
                lane = "known"

        refuse = False
        if user_id:
            if admin is False:
                if lockout_repo.attempt_count(wtx, lockout_key_for_account(user_id), lock_window) >= lock_max:
                    refuse = True
            elif client:
                if _admin_refusal(wtx, user_id, client, pol, now, lock_max, device=device) is not None:
                    refuse = True
        elif clean_name:
            name_key = lockout_key_for_name(clean_name)
            if lockout_repo.attempt_count(wtx, name_key, lock_window) >= lock_max:
                refuse = True
            elif client and _admin_refusal(
                wtx, name_key, client, pol, now, lock_max, device=device, count_account=False
            ) is not None:
                refuse = True
        return refuse, lane

    if tx is not None:
        return _run(tx)
    with store.get("service").write.task("signin") as wtx:
        return _run(wtx)


# ---------- User Management CRUD (PostgreSQL `identity.app_user` + `identity.credential*`) ----------

def _leaves_no_admin_who_signs_in(target: dict, merged: list[dict], *, tx: Any = None) -> bool:
    from .policy import leaves_no_admin_who_signs_in

    return leaves_no_admin_who_signs_in(load_policy(tx=tx)["toggles"], merged, target["id"])


def _check_admin_removal(target: dict, merged: list[dict], *, deleting: bool, tx: Any = None) -> None:
    # the last-administrator rule, for a deprovision (SCIM, LDAP sync) too
    if _leaves_no_admin_who_signs_in(target, merged, tx=tx):
        raise LastBuiltinAdministrator(
            "Cannot delete the last active administrator who can sign in"
            if deleting
            else "Cannot demote or disable the last active administrator who can sign in"
        )


# ---------- The `enterprise.admin_login_lost` condition: a state, checked, never a removal's side effect ----------

# The Checks row the condition is raised on (status.admin_sign_in_rows), and its condition key
ADMIN_SIGN_IN_CHECK = "hub.admin-sign-in"
ADMIN_SIGN_IN_CONDITION = f"check:{ADMIN_SIGN_IN_CHECK}"


def admin_sign_in_condition_raised() -> bool:
    """The `enterprise.admin_login_lost` condition is raised (its Checks row needs a look)."""
    from .. import events

    return bool(events.store().is_raised(ADMIN_SIGN_IN_CONDITION))


def raise_admin_sign_in_condition(reason: str) -> bool:
    """Raise the `enterprise.admin_login_lost` condition: the Checks row's `check.failed`, and the security event a
    person is alerted by, once per raise (`reason` says what found it). False when it was raised already."""
    from .. import event_sink
    from ..alerts_api import say

    if admin_sign_in_condition_raised():
        return False
    hub = {"type": "hub", "id": "enterprise", "name": "Enterprise"}
    event_sink.emit_stored("check.failed", hub, {"text": say("check_admin_sign_in_lost")}, key=ADMIN_SIGN_IN_CHECK)
    event_sink.emit_stored("enterprise.admin_login_lost", hub, {"target": "", "reason": str(reason or "")[:64]})
    return True


def check_admin_sign_in(reason: str = "maintenance") -> bool:
    """The state check behind `enterprise.admin_login_lost` (root: the accounts are the helper role's): raise the
    condition when multi-user login is on and no active built-in administrator can sign in
    (`policy.admin_sign_in_lost`), clear it when one can. Returns whether none can sign in."""
    from .. import event_sink
    from ..alerts_api import say
    from . import store
    from .policy import admin_sign_in_lost

    _require_root("checking that an administrator can sign in")
    with store.get("helper").read.helper() as rtx:
        toggles = load_policy(tx=rtx, apply_break_glass=False)["toggles"]
        accounts = list_users(include_inactive=False, tx=rtx)
    lost = admin_sign_in_lost(toggles, accounts)
    if lost:
        raise_admin_sign_in_condition(reason)
    elif admin_sign_in_condition_raised():
        event_sink.emit_stored("check.ok", {"type": "hub", "id": "enterprise", "name": "Enterprise"},
                               {"text": say("check_admin_sign_in_ok")}, key=ADMIN_SIGN_IN_CHECK)
    return lost


def _disable_owned_service_accounts(user_id: str, username: str = "") -> None:
    from . import service_accounts

    try:
        service_accounts.disable_owned_by(user_id, username)
    except Exception:  # noqa: BLE001
        pass


def list_users(*, include_inactive: bool = True, session_token: str = "", tx: Any = None) -> list[dict]:
    """Return user accounts from PostgreSQL (`identity.app_user`). In the kit server only the rows the caller's
    session sees (`session_token`, see `open_account_read`)."""
    from .store.repos import users as users_repo

    if tx is not None:
        rows = users_repo.list_users(tx, include_inactive=include_inactive)
        return [_record_to_dict(r) for r in rows]
    with open_account_read(session_token, what="listing accounts") as rtx:
        rows = users_repo.list_users(rtx, include_inactive=include_inactive)
        return [_record_to_dict(r) for r in rows]


def get_user(user_id: str, *, session_token: str = "", tx: Any = None) -> dict | None:
    """Return a user account by id from PostgreSQL, or None. In the kit server through the caller's session
    (`session_token`): an account that session may not see reads as None."""
    if not user_id:
        return None
    from .store.repos import users as users_repo

    if tx is not None:
        rec = users_repo.get_by_id(tx, user_id)
        return _enrich_user(tx, rec) if rec is not None else None
    with open_account_read(session_token, what="reading an account") as rtx:
        rec = users_repo.get_by_id(rtx, user_id)
        return _enrich_user(rtx, rec) if rec is not None else None


def get_by_username(username: str, *, session_token: str = "", tx: Any = None) -> dict | None:
    """Return a user account by username (`fold_username`) from PostgreSQL, or None (kit server: as `get_user`)."""
    clean = fold_username(username or "")
    if not clean:
        return None
    from .store.repos import users as users_repo

    if tx is not None:
        rec = users_repo.get_by_username(tx, clean)
        return _enrich_user(tx, rec) if rec is not None else None
    with open_account_read(session_token, what="reading an account") as rtx:
        rec = users_repo.get_by_username(rtx, clean)
        return _enrich_user(rtx, rec) if rec is not None else None


def _split_issuer_subject(source: str, external_id: str, issuer: str | None, subject: str | None) -> tuple[str, str]:
    if issuer is not None or subject is not None:
        return str(issuer or "").strip(), str(subject or "").strip()
    raw = _strip_ctrl(external_id).strip()
    if not raw:
        return "", ""
    if "|" in raw:
        iss, subj = raw.split("|", 1)
        return iss.strip(), subj.strip()
    if source in _FEDERATED_SOURCES:
        return configured_issuer(source), raw
    return "", raw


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
    *,
    issuer: str | None = None,
    subject: str | None = None,
    tx: Any = None,
) -> dict:
    """Create a local or external user account in PostgreSQL (`identity.app_user`)."""
    from . import policy as policy_mod
    from . import store
    from .store.errors import ConstraintViolation
    from .store.repos import users as users_repo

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
    clean_display = _strip_ctrl(display_name)
    clean_email = _strip_ctrl(email)

    def _run(wtx: Any) -> dict:
        # §5.6(b) #5: refuse creating a non-local admin-class account while admins_local_only is enabled.
        try:
            policy_mod.check_admins_local_only_user(source, clean_role, clean_user, tx=wtx)
        except policy_mod.PolicyError as exc:
            raise UserError(str(exc)) from exc

        if source == "local":
            pw_cfg = load_policy(tx=wtx).get("password", {})
            if password is None:
                raise UserError("Password is required for local accounts")
            _validate_new_password(password, pw_cfg, username=clean_user)
            phc = _hash_password(password)
            try:
                rec = users_repo.create_local(
                    wtx,
                    username=clean_user,
                    display_name=clean_display,
                    email=clean_email,
                    role_id=clean_role,
                    phc=phc,
                    must_change_password=bool(must_change_password),
                    active=active is not False,
                )
            except ConstraintViolation as exc:
                raise UserError(str(exc)) from exc
            return _enrich_user(wtx, rec)

        iss, subj = _split_issuer_subject(source, external_id, issuer, subject)
        try:
            rec = users_repo.create_external(
                wtx,
                source=source,  # type: ignore[arg-type]
                issuer=iss,
                subject=subj,
                username=clean_user,
                display_name=clean_display,
                email=clean_email,
                role_id=clean_role,
                active=active is not False,
            )
        except ConstraintViolation as exc:
            raise UserError(str(exc)) from exc
        return _record_to_dict(rec)

    if tx is not None:
        return _run(tx)
    _require_root("creating an account")
    with store.get("helper").write.helper() as wtx:
        return _run(wtx)


def update_user(
    user_id: str,
    *,
    role: str | None = None,
    display_name: str | None = None,
    email: str | None = None,
    active: bool | None = None,
    must_change_password: bool | None = None,
    disabled_by: str = "hub",
    keep_builtin_admin: bool = False,
    tx: Any = None,
) -> dict:
    """Update user metadata or role in PostgreSQL; enforces last-admin, `admins_local_only` (§5.6(b) #5),
    session revocation, and E22(a) device-marker revocation on P7 changes. A change that the last-administrator
    rule refuses raises `LastBuiltinAdministrator`, decided under the same row locks the helper's own user update
    and delete and a policy save take, in the transaction that writes (`keep_builtin_admin`: those locks are taken
    before the target is read)."""
    from . import policy as policy_mod
    from . import sessions, store
    from .store.errors import ConstraintViolation
    from .store.repos import users as users_repo

    deactivated = False
    role_changed = False

    def _run(wtx: Any) -> dict:
        nonlocal deactivated, role_changed
        if keep_builtin_admin:
            # locked before the target is read: a concurrent removal of another built-in administrator waits, and
            # whichever runs second sees what the first left
            local_only = bool((load_policy(tx=wtx).get("toggles") or {}).get("admins_local_only"))
            users_repo.lock_active_builtin_admins(wtx, local_only=local_only)
        found = users_repo.get_by_id(wtx, user_id)
        if found is None:
            raise UserError(f"User {user_id!r} not found")

        new_role = str(role).strip() if role is not None else found.role_id
        new_active = bool(active) if active is not None else bool(found.active)
        role_changed = new_role != found.role_id
        deactivated = bool(found.active) and not new_active

        if role_changed or new_active:
            try:
                policy_mod.check_admins_local_only_user(found.source, new_role, found.username, tx=wtx)
            except policy_mod.PolicyError as exc:
                raise UserError(str(exc)) from exc

        was_active_admin = bool(found.active) and found.role_id == "administrator"
        will_be_active_admin = new_active and new_role == "administrator"
        if was_active_admin and not will_be_active_admin:
            # under the built-in administrators' row locks a policy save also takes (the last-administrator rule)
            users_repo.lock_active_builtin_admins(wtx)
            merged = [_record_to_dict(r) for r in users_repo.list_users(wtx, include_inactive=True)]
            _check_admin_removal(_record_to_dict(found), merged, deleting=False, tx=wtx)

        dis_by: str | None = None
        if deactivated:
            dis_by = _strip_ctrl(disabled_by) or "hub"
        elif new_active and not found.active:
            dis_by = ""

        try:
            updated = users_repo.update_user(
                wtx,
                user_id,
                display_name=_strip_ctrl(display_name) if display_name is not None else None,
                email=_strip_ctrl(email) if email is not None else None,
                role_id=new_role if role is not None else None,
                active=new_active if active is not None else None,
                must_change_password=bool(must_change_password) if must_change_password is not None else None,
                disabled_by=dis_by,
            )
        except ConstraintViolation as exc:
            raise UserError(str(exc)) from exc
        return _enrich_user(wtx, updated)

    if tx is not None:
        out = _run(tx)
    else:
        _require_root("changing an account")
        with store.get("helper").write.helper() as wtx:
            out = _run(wtx)

    if deactivated or role_changed:
        try:
            sessions.revoke_user_sessions(user_id)
        except Exception:  # noqa: BLE001 - DB trigger already ended sessions on role change/deactivation
            pass
        revoke_device_markers(user_id)
    if deactivated:
        _disable_owned_service_accounts(user_id, out.get("username", ""))
    return out


def delete_user(user_id: str, *, tx: Any = None) -> None:
    """Delete a user account in PostgreSQL; enforces last-admin guard, revokes sessions & E22(a) device markers."""
    from . import sessions, store
    from .store.repos import users as users_repo

    target_dict: dict | None = None

    def _run(wtx: Any) -> None:
        nonlocal target_dict
        found = users_repo.get_by_id(wtx, user_id)
        if found is None:
            raise UserError(f"User {user_id!r} not found")
        target_dict = _record_to_dict(found)
        if found.active and found.role_id == "administrator":
            users_repo.lock_active_builtin_admins(wtx)      # as update_user: the lock a policy save also takes
            merged = [_record_to_dict(r) for r in users_repo.list_users(wtx, include_inactive=True)]
            _check_admin_removal(target_dict, merged, deleting=True, tx=wtx)
        users_repo.delete_user(wtx, user_id)

    if tx is not None:
        _run(tx)
    else:
        _require_root("deleting an account")
        with store.get("helper").write.helper() as wtx:
            _run(wtx)

    try:
        sessions.revoke_user_sessions(user_id)
    except Exception:  # noqa: BLE001
        pass
    revoke_device_markers(user_id)
    if target_dict is not None:
        _disable_owned_service_accounts(user_id, target_dict.get("username", ""))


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
    from . import sessions, store
    from .store.repos import credentials as creds_repo
    from .store.repos import users as users_repo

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
        _require_root("setting a password")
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
    from . import store
    from .store.repos import credentials as creds_repo
    from .store.repos import users as users_repo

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
    _require_root("checking a password")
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


# ---------- Federated Identity Helpers & Upsert (PostgreSQL `issuer`/`subject`) ----------

def federated_external_id(issuer: str, subject: str) -> str:
    """Format `issuer|subject` for compatibility callers."""
    return f"{(issuer or '').strip()}|{(subject or '').strip()}"


def configured_issuer(source: str, pol: dict | None = None) -> str:
    """The issuer the policy names for a federated source: SAML idp_entity_id, OIDC issuer_url, LDAP `ldap:<host>`."""
    pol = pol if pol is not None else load_policy()
    if source == "saml":
        return str((pol.get("saml") or {}).get("idp_entity_id") or "").strip()
    if source == "oidc":
        return str((pol.get("oidc") or {}).get("issuer_url") or "").strip().rstrip("/")
    if source == "ldap":
        from .ldap_auth import server_identity

        return server_identity(pol.get("ldap") or {})
    return ""


def federated_subject(user: dict, issuer: str | None = None) -> str:
    """Return the identity-provider subject for `user` (from separate `subject` column or `issuer|subject`)."""
    subj = str(user.get("subject") or "").strip()
    if subj:
        return subj
    stored = str(user.get("external_id") or "")
    if user.get("source") not in _FEDERATED_SOURCES:
        return stored
    iss = issuer or str(user.get("issuer") or "")
    if iss and stored.startswith(f"{iss}|"):
        return stored[len(iss) + 1 :]
    if "|" in stored:
        return stored.partition("|")[2]
    return stored


def external_id_matches(user: dict, source: str, external_id: str) -> bool:
    """Whether `user` matches `(source, external_id)` (`issuer|subject`)."""
    if user.get("source") != source:
        return False
    iss, subj = _split_issuer_subject(source, external_id, None, None)
    if user.get("issuer") is not None and user.get("subject") is not None:
        return str(user.get("issuer") or "") == iss and str(user.get("subject") or "") == subj
    return bool(external_id) and user.get("external_id") == federated_external_id(iss, subj)


def subject_matches(user: dict, subject: str, issuer: str | None = None) -> bool:
    """Whether `user` holds the identity-provider subject `subject`."""
    return bool(subject) and federated_subject(user, issuer) == subject


def ldap_dn(user: dict, server: str) -> str | None:
    """Return the DN to check for an LDAP account in directory `server`, `""` if no DN (SCIM id), or `None` if
    the account belongs to another directory."""
    user_issuer = str(user.get("issuer") or "").strip()
    user_subject = str(user.get("subject") or "").strip()
    if user_issuer or user_subject:
        if user_issuer and server and user_issuer != server:
            return None
        return user_subject if "=" in user_subject else ""
    stored = str(user.get("external_id") or "")
    if server and stored.startswith(f"{server}|"):
        subj = stored[len(server) + 1 :]
        return subj if "=" in subj else ""
    return None


def find_external_user(
    source: str,
    external_id: str = "",
    *,
    issuer: str | None = None,
    subject: str | None = None,
    session_token: str = "",
    tx: Any = None,
) -> dict | None:
    """Look up a federated account by `(source, issuer, subject)` in PostgreSQL (kit server: as `get_user`)."""
    from .store.repos import users as users_repo

    iss, subj = _split_issuer_subject(source, external_id, issuer, subject)
    if not subj:
        return None
    if tx is not None:
        rec = users_repo.get_by_federated(tx, source, iss, subj)
        return _record_to_dict(rec) if rec is not None else None
    with open_account_read(session_token, what="looking up a federated account") as rtx:
        rec = users_repo.get_by_federated(rtx, source, iss, subj)
        return _record_to_dict(rec) if rec is not None else None


def claim_ldap_accounts(old_host: str, *, tx: Any = None) -> list[dict]:
    """Re-key LDAP accounts from `old_host` to the currently configured directory issuer in PostgreSQL
    (`repos.users.claim_ldap_issuer`)."""
    from . import store
    from .ldap_auth import server_identity
    from .store.repos import users as users_repo

    raw = (old_host or "").strip()
    old = server_identity({"url": raw if "://" in raw else f"ldap://{raw}"})
    new = configured_issuer("ldap")
    if not old:
        raise UserError("Name the old directory host")
    if not new:
        raise UserError("No LDAP server is configured")
    if old == new:
        raise UserError("The old host is the directory configured now")

    def _run(wtx: Any) -> list[dict]:
        claimed_ids = users_repo.claim_ldap_issuer(wtx, old, new)
        out: list[dict] = []
        for uid in claimed_ids:
            rec = users_repo.get_by_id(wtx, uid)
            if rec is not None:
                out.append(_record_to_dict(rec))
        return out

    if tx is not None:
        return _run(tx)
    _require_root("claiming LDAP accounts")
    with store.get("helper").write.helper() as wtx:
        return _run(wtx)


def federated_role_for_groups(source_cfg: dict, groups: tuple[str, ...] | list[str]) -> str:
    """The role a directory's groups map to, as `policy.role_for_groups` computes it inside `api.user_upsert_federated`
    (design 4.3): `group_rules` in order (exact or case-insensitive), then `group_map` in the order of the user's
    groups (exact before case-insensitive, the later entry winning), then the default role. For root's LDAP pass,
    which holds the helper's roles and so cannot call that function."""
    names = [str(g) for g in (groups or ()) if str(g)]
    exact = set(names)
    lower = {g.lower() for g in names}
    for rule in source_cfg.get("group_rules") or []:
        grp = str(rule.get("group") or "")
        if grp and (grp in exact or grp.lower() in lower) and rule.get("role"):
            return str(rule["role"])
    gmap = [(str(k), str(v)) for k, v in (source_cfg.get("group_map") or {}).items()]
    for grp in names:
        hits = [role for key, role in gmap if key == grp] or [role for key, role in gmap if key.lower() == grp.lower()]
        if hits:
            return hits[-1]
    return str(source_cfg.get("default_role") or "viewer")


def upsert_external_user(
    source: str,
    external_id: str,
    username: str,
    role: str = "",
    display_name: str = "",
    email: str = "",
    *,
    issuer: str | None = None,
    subject: str | None = None,
    groups: tuple[str, ...] | list[str] = (),
    tx: Any = None,
) -> dict:
    """Create or update a JIT-provisioned external (LDAP/SAML/OIDC) user via PostgreSQL `api.user_upsert_federated`."""
    from . import store
    from .store.errors import ConstraintViolation, PermissionDenied
    from .store.repos import users as users_repo

    if source not in ("ldap", "saml", "oidc"):
        raise UserError(f"Invalid external source: {source!r}")
    clean_user = _strip_ctrl(username).strip()
    if not clean_user:
        raise UserError("Username cannot be empty")
    if len(clean_user) > MAX_USERNAME_LEN:
        raise UserError(f"Username must be at most {MAX_USERNAME_LEN} characters")
    if role and _is_admin_role(role, tx=tx):
        raise UserError("SSO JIT cannot provision administrator accounts")
    iss, subj = _split_issuer_subject(source, external_id, issuer, subject)
    clean_display = _strip_ctrl(display_name)
    clean_email = _strip_ctrl(email)

    def _run(wtx: Any) -> dict:
        try:
            res = users_repo.upsert_federated(
                wtx,
                source=source,  # type: ignore[arg-type]
                issuer=iss,
                subject=subj,
                username=clean_user,
                display_name=clean_display,
                email=clean_email,
                groups=tuple(groups),
            )
        except PermissionDenied as exc:
            raise AuthError(str(exc), reason="disabled") from exc
        except ConstraintViolation as exc:
            raise UserError(str(exc)) from exc
        return {
            "id": res.user_id,
            "username": clean_user,
            "role": res.role_id,
            "display_name": clean_display,
            "email": clean_email,
            "source": source,
            "issuer": iss,
            "subject": subj,
            "external_id": federated_external_id(iss, subj),
            "active": True,
            "created": bool(res.created),
        }

    if tx is not None:
        return _run(tx)
    with store.get("service").write.task("signin") as wtx:
        return _run(wtx)


def directory_lookup_only(username: str, policy: dict | None = None) -> None:
    """With LDAP on, spend a directory search for `username` (timing filler only)."""
    from . import ldap_auth

    pol = policy if policy is not None else load_policy()
    if not (pol.get("toggles") or {}).get("ldap_sso"):
        return
    try:
        bind_pw = secrets_store.get_config_secret("ldap_bind_pw") or ""
        ca_pem = secrets_store.get_config_secret("ca_bundle") or ""
    except Exception:  # noqa: BLE001 - timing filler only
        return
    ldap_auth.lookup_only(username, pol.get("ldap") or {}, bind_pw=bind_pw, ca_pem=ca_pem)


# ---------- Enterprise Secrets Delegation (PostgreSQL `policy.config_secret`, `federation.scim_token`, `ops.acme_account`) ----------

def get_secret(key: str, *, tx: Any = None) -> str | None:
    """Return a decrypted enterprise secret from PostgreSQL, or None."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    if key in secrets_store.CONFIG_SECRET_NAMES:
        return secrets_store.get_config_secret(key, tx=tx)
    if key == "scim_token":
        from . import store
        from .store.repos import federation as fed_repo

        if tx is not None:
            raw_hash = fed_repo.scim_token_get_hash(tx)
        else:
            _require_root("reading the SCIM token")
            with store.get("helper").read.helper() as rtx:
                raw_hash = fed_repo.scim_token_get_hash(rtx)
        return raw_hash.hex() if raw_hash is not None else None
    if key == "acme_account_key":
        from . import acme_client, store
        from .store.repos import ops as ops_repo

        dir_url = str((load_policy(tx=tx).get("acme") or {}).get("directory_url") or acme_client._DEFAULT_DIRECTORY_URL)
        if tx is not None:
            row = ops_repo.acme_account_get(tx, dir_url)
        else:
            with store.get("service").write.task("acme") as wtx:
                row = ops_repo.acme_account_get(wtx, dir_url)
        if row is None or not row.key_enc:
            return None
        return secrets_store.decrypt_secret("acme_account_key", row.key_enc)
    return None


def set_secret(key: str, value: str, *, updated_by: str = "helper", tx: Any = None) -> None:
    """Encrypt and store an enterprise secret in PostgreSQL."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    if key in secrets_store.CONFIG_SECRET_NAMES:
        secrets_store.set_config_secret(key, str(value), updated_by=updated_by, tx=tx)
        return
    if key == "scim_token":
        from . import store
        from .store.repos import federation as fed_repo

        digest = hashlib.sha256(str(value).encode("utf-8")).digest()
        if tx is not None:
            fed_repo.scim_token_set_hash(tx, digest)
            return
        _require_root("setting the SCIM token")
        with store.get("helper").write.helper() as wtx:
            fed_repo.scim_token_set_hash(wtx, digest)
        return
    if key == "acme_account_key":
        from . import acme_client

        dir_url = str((load_policy(tx=tx).get("acme") or {}).get("directory_url") or acme_client._DEFAULT_DIRECTORY_URL)
        acme_client._store_account_key(str(value), directory_url=dir_url, tx=tx)


def delete_secret(key: str, *, tx: Any = None) -> None:
    """Delete an enterprise secret from PostgreSQL if present."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    if key in secrets_store.CONFIG_SECRET_NAMES:
        secrets_store.delete_config_secret(key, tx=tx)
        return
    if key == "scim_token":
        from . import store
        from .store.repos import federation as fed_repo

        if tx is not None:
            fed_repo.scim_token_set_hash(tx, None)
            return
        _require_root("removing the SCIM token")
        with store.get("helper").write.helper() as wtx:
            fed_repo.scim_token_set_hash(wtx, None)


def rotate_secrets_master_key(*, updated_by: str = "cli", tx: Any = None) -> int:
    """Rotate the enterprise master KEK and re-encrypt all PostgreSQL `policy.config_secret` and `ops.acme_account`
    rows in one helper transaction."""
    return secrets_store.rotate_all_secrets(updated_by=updated_by, tx=tx)


def list_credentials(
    user_id: str,
    *,
    session_token: str = "",
    cred_type: str | None = None,
    state: str | None = "active",
    tx: Any = None,
) -> list[Any]:
    """Return credential metadata rows for `user_id` via `repos.credentials.list_meta`."""
    from . import store
    from .store.repos import credentials as cred_repo

    if tx is not None:
        return list(cred_repo.list_meta(tx, user_id, cred_type=cred_type, state=state))  # type: ignore[arg-type]
    if _is_root():
        with store.get("helper").read.helper() as rtx:
            return list(cred_repo.list_meta(rtx, user_id, cred_type=cred_type, state=state))  # type: ignore[arg-type]
    if session_token:
        token_hash = hashlib.sha256(str(session_token).encode("utf-8")).digest()
        with store.get("service").read.user(token_hash) as (rtx, _row):
            return list(cred_repo.list_meta(rtx, user_id, cred_type=cred_type, state=state))  # type: ignore[arg-type]
    return []
