"""Sign-in IP rate limits, admin allowlist, attempt reservation/backoff, and account gate placement."""
from __future__ import annotations

import ipaddress
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from .. import pending as pending_mod, registry
from ..types import AccountRef, ClientContext, FactorResult
from . import factor_dispatch as _fd

# Uniform security control defaults (Invariant 4 & I9).
DEFAULT_IP_RATE_MAX = 20
DEFAULT_IP_RATE_WINDOW_S = 300
DEFAULT_LOCK_MAX = 5
DEFAULT_LOCK_WINDOW_S = 600
ADMIN_BACKOFF_BASE_S = 2
ADMIN_BACKOFF_CAP_S = 300
ADMIN_ACCOUNT_WINDOW_S = 3 * 3600
ADMIN_ACCOUNT_MAX_FAILS = 64
# api.attempt_reserve takes p_max 1..10000; the administrators' failure count only feeds the delay, so a count at
# the cap gets no reservation but still reports `recent` and the delay stays at its ceiling (never a hard lock)
ADMIN_FAIL_COUNT_CAP = 10_000


def _rate_and_lock_cfg(pol: dict[str, Any]) -> dict[str, Any]:
    """Extract rate-limit and lockout settings from policy without naming any provider section."""
    if not isinstance(pol, dict):
        return {}
    if any(k in pol for k in ("lock_max", "lock_window_s", "ip_rate_max", "ip_rate_window_s")):
        return pol
    for val in pol.values():
        if isinstance(val, dict) and any(
            k in val for k in ("lock_max", "lock_window_s", "ip_rate_max", "ip_rate_window_s")
        ):
            return val
    return {}


def _check_ip_rate_limit(client_ip: str, bucket: str, pol: dict[str, Any]) -> int:
    from ... import sessions as ent_sessions

    cfg = _rate_and_lock_cfg(pol)
    max_hits = int(cfg.get("ip_rate_max", DEFAULT_IP_RATE_MAX) or DEFAULT_IP_RATE_MAX)
    window_s = int(cfg.get("ip_rate_window_s", DEFAULT_IP_RATE_WINDOW_S) or DEFAULT_IP_RATE_WINDOW_S)
    return int(ent_sessions.check_ip_rate_limit(client_ip, bucket, max_hits, window_s) or 0)


def _client_network(ip_str: str) -> str:
    raw = str(ip_str or "").strip()
    if not raw:
        return "unknown"
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return raw
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        else:
            return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(ipaddress.ip_network(f"{addr}/24", strict=False))


def _ip_in_allowlist(client_ip: str, pol: dict[str, Any]) -> bool:
    net_cfg = pol.get("network") if isinstance(pol.get("network"), dict) else {}
    allowlist = net_cfg.get("admin_allowlist") or []
    if not allowlist:
        return True
    try:
        addr = ipaddress.ip_address(str(client_ip or "").strip())
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for entry in allowlist:
        try:
            net = ipaddress.ip_network(str(entry).strip(), strict=False)
        except ValueError:
            continue
        if addr in net:
            return True
    return False


def _admins_local_only_enabled(pol: dict[str, Any]) -> bool:
    if not isinstance(pol, dict):
        return False
    if "admins_local_only" in pol:
        return bool(pol.get("admins_local_only"))
    toggles = pol.get("toggles")
    if isinstance(toggles, dict) and "admins_local_only" in toggles:
        return bool(toggles.get("admins_local_only"))
    return False


def _lock_params(pol: dict[str, Any]) -> tuple[int, int]:
    cfg = _rate_and_lock_cfg(pol)
    lock_max = max(1, int(cfg.get("lock_max", DEFAULT_LOCK_MAX) or DEFAULT_LOCK_MAX))
    lock_window_s = max(1, int(cfg.get("lock_window_s", DEFAULT_LOCK_WINDOW_S) or DEFAULT_LOCK_WINDOW_S))
    return lock_max, lock_window_s


def _admin_delay_seconds(recent: int, lock_max: int) -> int:
    if recent <= lock_max:
        return 0
    exponent = min(16, recent - lock_max - 1)
    return min(ADMIN_BACKOFF_CAP_S, int(ADMIN_BACKOFF_BASE_S * (2 ** exponent)))


@dataclass(frozen=True)
class _Reservation:
    """One sign-in attempt's reservations: the lockout tiers' (`users.reserve_attempt`) and, for an administrator,
    the engine's own per-account-and-network failure count that drives the growing delay. `held`: the provider's
    reservations on other keys for the same proof (`FactorResult.held_reservations`), given back with these."""

    tiers: Any
    admin: UUID | None = None
    held: tuple[tuple[str, Any], ...] = ()


def _hold(reservation: Any, result: FactorResult) -> Any:
    """The sign-in's reservation carrying the provider's own (a directory entry's tries) for the same proof."""
    held = tuple(result.held_reservations or ())
    if not held:
        return reservation
    if isinstance(reservation, _Reservation):
        return _Reservation(tiers=reservation.tiers, admin=reservation.admin, held=(*reservation.held, *held))
    return _Reservation(tiers=reservation, held=held)


def _admin_delay_address(client: ClientContext) -> str:
    return client.address or str(client.client_ip or "")


def _admin_delay_key(user_id: str, client: ClientContext) -> str:
    """The marker of an administrator's growing delay on one address. The closing `|` makes the key its own exact
    prefix, so clearing one address's marker never clears another's that only starts like it (10.0.0.1, 10.0.0.10)."""
    return f"adm_delay:{user_id}:{_admin_delay_address(client)}|"


def _record_admin_delay(tx: Any, delay_key: str, delay_s: int) -> None:
    if not delay_key or delay_s <= 0:
        return
    from ...store.repos import lockout as lockout_repo

    lockout_repo.marker_set(tx, delay_key, datetime.now(timezone.utc) + timedelta(seconds=delay_s))


def _clear_admin_markers(tx: Any, user_id: str) -> None:
    if not user_id:
        return
    from ...store.repos import lockout as lockout_repo

    lockout_repo.marker_delete_prefix(tx, f"adm_delay:{user_id}:")


def _clear_admin_delay(tx: Any, user_id: str, client: ClientContext) -> None:
    """A success lifts the administrator's delay on the address that succeeded, never on the others: a guesser's
    delay on its own network stays when the administrator signs in elsewhere (its failure counts stay as well)."""
    if not user_id:
        return
    from ...store.repos import lockout as lockout_repo

    # the narrow database call for this one marker (api.signin_admin_delay_clear builds the same key)
    lockout_repo.signin_admin_delay_clear(tx, user_id, _admin_delay_address(client))


def _reserve_attempt(
    tx: Any,
    *,
    account: AccountRef | None,
    username: str,
    client: ClientContext,
    pol: dict[str, Any],
) -> tuple[bool, Any, int, str]:
    """Atomically reserve an authentication attempt slot via `users.reserve_attempt`.

    Returns `(allowed, reservation, retry_after_s, delay_key)`.
    """
    from ... import policy as ent_policy, users
    from ...store.repos import lockout as lockout_repo

    lock_max, lock_window_s = _lock_params(pol)
    eff_pol = dict(pol) if isinstance(pol, dict) else {}
    pw_section = next(
        (k for k, v in getattr(ent_policy, "DEFAULTS", {}).items() if isinstance(v, dict) and "lock_max" in v),
        "",
    )
    if pw_section and not isinstance(eff_pol.get(pw_section), dict):
        eff_pol[pw_section] = {"lock_max": lock_max, "lock_window_s": lock_window_s}
    elif pw_section and isinstance(eff_pol.get(pw_section), dict):
        sec_cfg = dict(eff_pol[pw_section])
        sec_cfg.setdefault("lock_max", lock_max)
        sec_cfg.setdefault("lock_window_s", lock_window_s)
        eff_pol[pw_section] = sec_cfg

    is_admin = bool(account is not None and account.admin_class)
    # the engine's own administrator delay is per address: a host on the admin's /24 or /64 never holds the admin's
    # other addresses there (F-068); the network-wide tiers, with their larger limits, are users.reserve_attempt's
    net = client.address or str(client.client_ip or "")
    delay_key = _admin_delay_key(account.id, client) if (is_admin and account is not None) else ""
    admin_res: UUID | None = None
    admin_delay_s = 0
    if is_admin and account is not None:
        now = datetime.now(timezone.utc)
        until = lockout_repo.marker_live(tx, delay_key)
        if until is not None and until > now:
            wait_s = max(1, int(math.ceil((until - now).total_seconds())))
            return False, None, wait_s, delay_key
        # administrators are never hard-locked: each attempt past lock_max in the window grows the delay the next
        # failure arms (the `adm_delay:` marker); a success refunds and clears the count
        counted = lockout_repo.attempt_reserve(
            tx, f"adm_fail:{account.id}:{net}", lock_window_s, ADMIN_FAIL_COUNT_CAP
        )
        admin_res = counted.reservation
        admin_delay_s = _admin_delay_seconds(int(counted.recent or 0), lock_max)

    key = (
        account.id
        if (account is not None and is_admin)
        else (users.lockout_key_for_account(account.id) if account is not None else users.lockout_key_for_name(username))
    )
    acct_id = account.id if account is not None else key
    gate_name = (account.username if account is not None else username) or acct_id
    try:
        with users.account_lock(gate_name):
            reservation = users.reserve_attempt(
                key,
                admin=is_admin,
                policy=eff_pol,
                client=client.client_ip,
                sleep=False,
                device=client.device_marker,
                count_account=True,
                acct=acct_id,
                tx=tx,
            )
    except users.AuthError as exc:
        wait_s = int(getattr(exc, "wait_s", 60) or 60)
        _record_admin_delay(tx, delay_key, admin_delay_s)  # a refused attempt is a failed one
        return False, None, max(wait_s, admin_delay_s), ""
    if reservation == ():
        _record_admin_delay(tx, delay_key, admin_delay_s)
        return False, None, max(60, admin_delay_s), ""
    return True, _Reservation(tiers=reservation, admin=admin_res), admin_delay_s, delay_key


def _refund_attempt(tx: Any, reservation: Any, *, clear_key: bool = False) -> None:
    if reservation is None:
        return
    from ... import users

    if isinstance(reservation, _Reservation):
        users.refund_attempt("", reservation.tiers, clear=clear_key, tx=tx)
        if reservation.admin is not None:
            from ...store.repos import lockout as lockout_repo

            lockout_repo.attempt_refund(tx, reservation.admin, clear_key=clear_key)
        for held_key, held_res in reservation.held:
            users.refund_attempt(held_key, held_res, clear=clear_key, tx=tx)
        return
    users.refund_attempt("", reservation, clear=clear_key, tx=tx)


@dataclass(frozen=True)
class GatePlace:
    """Where a sign-in try waits in `login_gate.account_gate` before the engine verifies it (see `gate_place`)."""

    name: str = ""  # the account the gate is keyed on; "" = the try waits in no gate
    network: str = ""
    lane: str = "unknown"  # proven, known or unknown (`users.login_precheck`)
    refuse: bool = False  # the cheap refusal holds: the engine answers at once, the try never queues
    slow_down_s: float = 0.0  # outside the proven lane, the administrator's account-wide slow-down


def _gate_entry(name: str, pol: dict[str, Any]) -> tuple[str, str, str] | None:
    """The directory entry a provider resolves the typed name to before the gate (its `gate_entry`), as
    `(source, issuer, subject)`, or None. Run outside any database transaction."""
    for provider in registry.all_providers():
        resolve = getattr(provider, "gate_entry", None)
        if resolve is None:
            continue
        try:
            got = resolve(name, pol)
        except Exception:  # noqa: BLE001 - no answer: the gate keys on the typed name
            got = None
        if got:
            return (provider.id, str(got[0]), str(got[1]))
    return None


def gate_place(client: ClientContext, *, username: str = "", pending_ref: str = "") -> GatePlace:
    """The account, network and lane a login (`username`) or an MFA verification (`pending_ref`) waits in."""
    from ... import users
    from ...store.repos import lockout as lockout_repo

    name = str(username or "").strip()
    network = client.network or _client_network(client.client_ip)
    pol = _fd._load_policy()
    entry = _gate_entry(name, pol) if name else None
    entry_gate = ""
    with _fd._store().write.task("signin") as tx:
        if pending_ref:
            pend = pending_mod.get(tx, pending_ref)
            if pend is None:
                return GatePlace()
            if pend.user_id:
                found = _fd._lookup_account(tx, user_id=pend.user_id)
                if found is None:
                    return GatePlace()
                entry = None
            elif name:
                found = _fd._lookup_account(tx, username=name)
            else:
                return GatePlace()
        elif name:
            found = _fd._lookup_account(tx, username=name)
        else:
            return GatePlace()
        if entry is not None and (found is None or found[0].source == entry[0]):
            from ...store.repos import signin as signin_repo

            by_entry = signin_repo.lookup_account_by_subject(tx, *entry)
            if by_entry is not None:
                found = _fd._lookup_account(tx, user_id=by_entry["id"])
            else:
                found = None
                entry_gate = f"{entry[0]}-entry:{entry[2]}"  # no account yet: its aliases still share one gate
        user_id, admin = "", False
        if found is not None:
            acct = found[0]
            name, user_id, admin = acct.username, acct.id, bool(acct.admin_class)
        refuse, lane = users.login_precheck(
            name=name, user_id=user_id, client=client.client_ip, policy=pol, device=client.device_marker,
            admin=admin if user_id else None, tx=tx,
        )
        slow_down_s = 0.0
        if admin and lane != "proven":
            lock_max, lock_window_s = _lock_params(pol)
            slow_down_s = float(users._tarpit_s(lockout_repo.attempt_count(tx, user_id, lock_window_s), lock_max))
    return GatePlace(
        name=(entry_gate or name).lower(),
        network=network,
        lane=lane,
        refuse=bool(refuse),
        slow_down_s=slow_down_s,
    )
