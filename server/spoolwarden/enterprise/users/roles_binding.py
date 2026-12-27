"""User exceptions, role/last-administrator guards, account lockout tiers, and E22(a) device markers."""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import ipaddress
import math
import re
import secrets
import threading
import time
from collections.abc import Iterator
from typing import Any
from uuid import UUID

from ... import config, newnames
from ..policy import load_policy

# Multi-tier administrator lockout parameters (P9, F-067 / F-068 / F-106).
ADMIN_BACKOFF_BASE_S = 2
ADMIN_BACKOFF_CAP_S = 300
ADMIN_MAX_DELAY_S = ADMIN_BACKOFF_CAP_S
ADMIN_FAIL_HORIZON_S = 24 * 3600
ADMIN_TARPIT_STEP_S = 0.1
ADMIN_TARPIT_CAP_S = 3.0
ADMIN_PREFIX_FACTOR = 2
ADMIN_ACCOUNT_WINDOW_S = 3 * 3600
ADMIN_ACCOUNT_MAX_FAILS = 64  # <= 512/day across all unknown networks (< 720/day ceiling, F-067)
ADMIN_KNOWN_LANE_CEILING = 31
_KNOWN_LANE_SUFFIX = "|ceil:known"
KNOWN_NETWORK_TTL_S = 30 * 24 * 3600
MAX_KNOWN_NETWORKS_PER_USER = 32
MAX_KNOWN_ADDRESSES_PER_USER = 8
MAX_USERNAME_LEN = 64

# E22(a) device marker (P9, F-067 / F-068): an opaque 256-bit random token the server issues; it counts as known only
# while its SHA-256 row `known:<user_id>|dev:<hex>` is live in auth.network_marker, and P7 changes delete that row.
DEVICE_COOKIE = newnames.DEVICE_COOKIE
LEGACY_DEVICE_COOKIE = "__Host-fk_device"   # the name before the rename: still set beside the new one, and read first
DEVICE_HEADER = "x-spoolwarden-device"
_DEVICE_RE = re.compile(r"[A-Za-z0-9_.-]{16,96}")

_AUTH_USER_LOCKS_MAX = 4096
_AUTH_USER_LOCKS_GUARD = threading.Lock()
_AUTH_USER_LOCKS: dict[str, threading.Lock] = {}
_SLOT_LOCKS_GUARD = threading.Lock()
_SLOT_LOCKS: dict[str, threading.Lock] = {}

_ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

# The Checks row the condition is raised on (status.admin_sign_in_rows), and its condition key
ADMIN_SIGN_IN_CHECK = "hub.admin-sign-in"
ADMIN_SIGN_IN_CONDITION = f"check:{ADMIN_SIGN_IN_CHECK}"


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


def _now_utc() -> dt.datetime:
    return dt.datetime.fromtimestamp(time.time(), tz=dt.timezone.utc)


def _strip_ctrl(val: str | None) -> str:
    """Strip ASCII control characters (ord < 0x20)."""
    return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20)


def fold_username(name: str) -> str:
    """The one username normalisation, the database's `identity.app_user.username_key`: control characters and
    surrounding white space dropped, ASCII letters lowered, nothing else. Two names are one account exactly when they
    fold equal, so a key built on this fold never names two accounts ("Éva" and "éva" are two)."""
    return _strip_ctrl(name).strip().translate(_ASCII_FOLD)


def _is_root() -> bool:
    """Root (the setup helper, the CLI) is the only OS user `pg_ident` maps to the helper's database roles."""
    from ..auth import helper_client

    return helper_client.root_process()


def _require_root(what: str) -> None:
    from ..auth import helper_client

    helper_client.require_root(what)


@contextlib.contextmanager
def open_account_read(session_token: str = "", *, what: str = "reading accounts") -> Iterator[Any]:
    """Read transaction for account rows: the helper's read role as root; in the kit server the service read role
    under the caller's own session (`ctx.begin_user`, RLS self/manager/admin, design 4.2). No live session: fails
    closed with PermissionDenied, never the helper's role."""
    from .. import store
    from ..store.errors import PermissionDenied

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
    from .. import rbac

    return rbac.is_admin_role(role_id, tx=tx)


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


def device_cookie_marker(cookies: Any) -> str:
    """The device marker from a request's cookies, read old name first: the old name's value if it is a valid marker,
    else the new name's value if valid, else `""`. The one place that reads either name."""
    return clean_device_marker(cookies.get(LEGACY_DEVICE_COOKIE)) or clean_device_marker(cookies.get(DEVICE_COOKIE))


def revoke_device_markers(user_id: str, *, tx: Any = None) -> int:
    """Revoke all remembered network/address/device markers for `user_id` on P7 changes (password change, role
    change, deactivation, deletion, or full session revocation — F-067 E22a)."""
    if not user_id:
        return 0
    from .. import store
    from ..auth import helper_client
    from ..store.repos import lockout as lockout_repo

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
    from ..store.repos import lockout as lockout_repo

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
    from ... import moved_store
    try:
        return list((config.load().get("web") or {}).get("lan") or [])
    except moved_store.Unreachable:
        raise                   # a database that does not answer is not "no ranges"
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
    from .. import store
    from ..store.repos import lockout as lockout_repo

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
    from ..store.repos import lockout as lockout_repo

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
    from ..store.repos import lockout as lockout_repo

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
        if until is not None and until > (now := lockout_repo.db_now(wtx)):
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
        from ... import event_sink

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
    from .. import store
    from ..store.repos import lockout as lockout_repo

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
            if until is not None and until > (now := lockout_repo.db_now(wtx)):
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
                lockout_repo.marker_set(wtx, "delay:" + tier_key, lockout_repo.db_now(wtx) + dt.timedelta(seconds=delay_s))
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
    from .. import store
    from ..store.repos import lockout as lockout_repo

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


def _account_counter_keys(tx: Any, user_id: str, account: dict | None = None) -> list[str]:
    """Every lockout counter key one account's sign-in tries count on: its account key, an administrator's bare id,
    the typed name and, for a directory account, its entry's key (`lockout_key_for_dn` of the subject the account is
    keyed on). The row, subject included, is read through the caller's own context (`clear_user_fails`); SAML and OIDC
    accounts have no directory entry key."""
    from ..store.repos import users as users_repo

    if account is not None and str(account.get("id") or user_id) == user_id:
        name, source, subject = (
            str(account.get("username") or ""),
            str(account.get("source") or ""),
            account.get("subject"),
        )
    else:
        rec = users_repo.get_by_id(tx, user_id)
        name, source, subject = (rec.username, rec.source, rec.subject) if rec is not None else ("", "", None)
    keys = [lockout_key_for_account(user_id), user_id]
    if name:
        keys.append(lockout_key_for_name(name))
        if source == "ldap" and subject:
            keys.append(lockout_key_for_dn(subject))
    return list(dict.fromkeys(keys))


def clear_user_fails(user_id: str | None = None, *, tx: Any = None, account: dict | None = None) -> int:
    """Clear lockout counters for all users (`user_id is None`, helper write) or unlock one account: its counters,
    delays and markers."""
    from .. import store
    from ..store.repos import lockout as lockout_repo

    if user_id is None:
        if tx is not None:
            return lockout_repo.clear_all_counters(tx)
        _require_root("clearing every lockout counter")
        with store.get("helper").write.helper() as wtx:
            return lockout_repo.clear_all_counters(wtx)
    from ..store.errors import PermissionDenied

    if tx is None:
        raise PermissionDenied("unlocking an account needs the caller's own transaction")
    # Why: unlocking an account must only run in an authorized user/setup_code/helper context, never in an
    # anonymous service task like `signin` or `maintenance`.
    kind = str(getattr(tx, "context_kind", "") or "")
    root = kind == "task" and lockout_repo.is_helper_writer(tx)
    if kind not in ("user", "setup_code") and not root:
        raise PermissionDenied(f"unlocking an account is refused in a {kind or 'missing'} context")
    keys = _account_counter_keys(tx, user_id, account)
    if kind in ("user", "setup_code"):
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
    """The whole unlock of one account in root's helper write transaction `tx`."""
    from ..store.errors import PermissionDenied
    from ..store.repos import credentials as creds_repo
    from ..store.repos import lockout as lockout_repo

    if tx is None or str(getattr(tx, "context_kind", "") or "") != "task" or not lockout_repo.is_helper_writer(tx):
        raise PermissionDenied("clearing one account's lockout here needs root's helper write transaction")
    keys = _account_counter_keys(tx, user_id, None)
    removed = creds_repo.helper_attempt_clear(tx, user_id)
    removed += revoke_device_markers(user_id, tx=tx)
    removed += lockout_repo.attempt_clear(tx, keys, [f"adm_fail:{user_id}:"])
    removed += lockout_repo.marker_delete_prefix(tx, _delay_marker_prefix(user_id))
    removed += lockout_repo.marker_delete_prefix(tx, f"adm_delay:{user_id}:")
    return removed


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
    from .. import store
    from ..store.repos import lockout as lockout_repo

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


def _leaves_no_admin_who_signs_in(target: dict, merged: list[dict], *, tx: Any = None) -> bool:
    from ..policy import leaves_no_admin_who_signs_in

    return leaves_no_admin_who_signs_in(load_policy(tx=tx)["toggles"], merged, target["id"])


def _check_admin_removal(target: dict, merged: list[dict], *, deleting: bool, tx: Any = None) -> None:
    # the last-administrator rule, for a deprovision (SCIM, LDAP sync) too
    if _leaves_no_admin_who_signs_in(target, merged, tx=tx):
        raise LastBuiltinAdministrator(
            "Cannot delete the last active administrator who can sign in"
            if deleting
            else "Cannot demote or disable the last active administrator who can sign in"
        )


def admin_sign_in_condition_raised() -> bool:
    """The `enterprise.admin_login_lost` condition is raised (its Checks row needs a look)."""
    from ... import events

    return bool(events.store().is_raised(ADMIN_SIGN_IN_CONDITION))


def raise_admin_sign_in_condition(reason: str) -> bool:
    """Raise the `enterprise.admin_login_lost` condition."""
    from ... import event_sink
    from ...alerts_api import say

    if admin_sign_in_condition_raised():
        return False
    hub = {"type": "hub", "id": "enterprise", "name": "Enterprise"}
    event_sink.emit_stored("check.failed", hub, {"text": say("check_admin_sign_in_lost")}, key=ADMIN_SIGN_IN_CHECK)
    event_sink.emit_stored("enterprise.admin_login_lost", hub, {"target": "", "reason": str(reason or "")[:64]})
    return True


def check_admin_sign_in(reason: str = "maintenance") -> bool:
    """The state check behind `enterprise.admin_login_lost` (root: the accounts are the helper role's)."""
    from ... import event_sink
    from ...alerts_api import say
    from .. import store
    from ..policy import admin_sign_in_lost
    from .crud import list_users

    _require_root("checking that an administrator can sign in")
    with store.get("helper").read.helper() as rtx:
        toggles = load_policy(tx=rtx, apply_break_glass=False)["toggles"]
        accounts = list_users(include_inactive=False, tx=rtx)
    lost = admin_sign_in_lost(toggles, accounts)
    if lost:
        raise_admin_sign_in_condition(reason)
    elif admin_sign_in_condition_raised():
        event_sink.emit_stored(
            "check.ok",
            {"type": "hub", "id": "enterprise", "name": "Enterprise"},
            {"text": say("check_admin_sign_in_ok")},
            key=ADMIN_SIGN_IN_CHECK,
        )
    return lost


def _disable_owned_service_accounts(user_id: str, username: str = "") -> None:
    from .. import service_accounts

    try:
        service_accounts.disable_owned_by(user_id, username)
    except Exception:  # noqa: BLE001
        pass


def federated_role_for_groups(source_cfg: dict, groups: tuple[str, ...] | list[str]) -> str:
    """The role a directory's groups map to, as `policy.role_for_groups` computes it inside `api.user_upsert_federated`."""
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
